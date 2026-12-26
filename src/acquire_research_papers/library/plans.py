"""Reviewable hash-bound file plans with backups, preflight, resume, and rollback."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import sys
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from pypdf import PdfReader, PdfWriter

from acquire_research_papers.bibliography import decode_bibtex_bytes, parse_bibtex
from acquire_research_papers.models import doi_reference, normalize_doi
from .audit import scan_library
from .metadata import clean, digest, read_json, write_json


def title_case(value: str) -> str:
    """Capitalize ordinary words while retaining GPU, iPhone, LaTeX, and CJK."""
    def word(match):
        text = match.group()
        if text.isupper() or any(c.isupper() for c in text[1:]):
            return text
        return text[:1].upper() + text[1:]
    return re.sub(r"[^\W\d_]+(?:['’][^\W\d_]+)?", word, value)


def _shorten(stem: str, budget: int, suffix: str) -> str:
    # Windows counts UTF-16 code units. Common POSIX filesystems limit a component to
    # 255 bytes, including the longest extension we write for the pair.
    max_bytes = 255 - len(".provenance.json")
    if len(stem.encode("utf-16-le")) <= 2 * budget and len(stem.encode()) <= max_bytes:
        return stem
    prefix = stem.encode("utf-16-le")[:2 * (budget - len(suffix))].decode("utf-16-le", "ignore")
    prefix = prefix.encode()[:max_bytes - len(suffix)].decode("utf-8", "ignore")
    return prefix.rstrip(" .") + suffix


def filename_stem(fields: dict, *, path_budget: int = 180) -> str:
    title = title_case(clean(fields.get("title") or "Untitled"))
    venue = fields.get("venue_abbreviation") or fields.get("venue") or "Unknown Venue"
    if len(venue) > 32 and not fields.get("venue_abbreviation"):
        venue = " ".join(word if word.isupper() else word[:1].upper()
                         for word in str(venue).split() if word.casefold() not in {"of", "the", "on", "and"})
    year = str(fields.get("issue_date") or fields.get("year") or fields.get("online_date") or "Unknown")[:4]
    stem = f"{title} - {clean(venue)} - {year}"
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).rstrip(" .")
    stem = re.sub(r"\s+", " ", stem)
    if stem.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                                       *(f"LPT{i}" for i in range(1, 10))}:
        stem = "_" + stem
    suffix = " --" + hashlib.sha256(stem.encode()).hexdigest()[:10]
    return _shorten(stem, path_budget, suffix)


def _plan_digest(plan: dict) -> str:
    body = {key: value for key, value in plan.items() if key != "sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def save_plan(actions: list[dict], *, source_root: Path, target_root: Path,
              output: Path, mode: str, diagnostics: list[dict] | None = None) -> dict:
    plan = {"schema_version": 1, "mode": mode, "source_root": str(source_root.resolve()),
            "target_root": str(target_root.resolve()), "actions": actions,
            "diagnostics": diagnostics or []}
    plan["sha256"] = _plan_digest(plan)
    write_json(output, plan)
    return plan


def _destination_stem(fields: dict, root: Path, reserved: set[str], identity: str) -> str:
    budget = min(180, 235 - len(str(root).encode("utf-16-le")) // 2 - 16)
    if budget < 24:
        raise ValueError("destination directory leaves insufficient filename space")
    stem = filename_stem(fields, path_budget=budget)
    original = stem
    index = 0
    while stem.casefold() in reserved:
        key = hashlib.sha256((identity + str(index)).encode()).hexdigest()[:8]
        stem = _shorten(original + " --" + key, budget, " --" + key)
        index += 1
    reserved.add(stem.casefold())
    return stem


def plan_library(directory: Path | str, destination: Path | str, *, output: Path | str,
                 mode: str, metadata: dict | None = None, chapters: list[dict] | None = None) -> dict:
    report = scan_library(directory)
    source_root = Path(report["root"])
    target_root = Path(destination).resolve()
    output = Path(output).resolve()
    if output.suffix.casefold() != ".json":
        raise ValueError("plan output must be a .json file")
    if mode == "import" and (source_root == target_root or source_root in target_root.parents
                             or target_root in source_root.parents):
        raise ValueError("import source and destination directories must not overlap")
    occupied = list(target_root.glob("*"))
    reserved = {p.stem.casefold() for p in occupied}
    proofs = {p.name.casefold().removesuffix(".provenance.json"): p for p in occupied
              if p.name.casefold().endswith(".provenance.json")}
    reserved.update(proofs)
    if metadata:
        metadata = {normalize_doi(k): v for k, v in metadata.items()}
    actions, diagnostics = [], []
    # A book may itself mention the chapter DOI. Never import the entire book
    # as that chapter in addition to the explicit page extraction below.
    chapter_citations = {(source_root / chapter["bib_file"]).resolve()
                         for chapter in chapters or [] if chapter.get("bib_file")}
    for item in report["items"]:
        if item.get("bib") and Path(item["bib"]) in chapter_citations:
            continue
        if item["status"] != "paired":
            diagnostics.append({"source": item.get("bib") or item.get("pdf"),
                                "status": "skipped", "reason": item["status"]})
            continue
        fields = dict(item["local"])
        if metadata and item["doi"] in metadata:
            official = metadata[item["doi"]]
            if normalize_doi(official.get("doi", item["doi"])) != item["doi"]:
                raise ValueError("official metadata DOI mismatch")
            fields.update({k: v for k, v in official.items() if v not in (None, "", [])})
        # The existing pair's stem may be reused for a case-only rename.
        original_stem = Path(item["bib"]).stem
        if mode == "organize" and Path(item["bib"]).parent == target_root:
            proof_at_stem = proofs.get(original_stem.casefold())
            if proof_at_stem is None or str(proof_at_stem) == item.get("provenance"):
                reserved.discard(original_stem.casefold())
        stem = _destination_stem(fields, target_root, reserved, item["doi"] + item["bib"])
        for suffix in ("pdf", "bib"):
            source = Path(item[suffix])
            target = target_root / (stem + "." + suffix)
            if str(source) == str(target):
                continue
            actions.append({"operation": "move" if mode == "organize" else "copy",
                "source": str(source), "target": str(target),
                "sha256": item[suffix + "_sha256"], "doi": item["doi"],
                "identity_evidence": item.get("identity_confidence"),
                "citation_source": item.get("citation_source", "manual_import")})
        if item.get("provenance"):
            proof = Path(item["provenance"])
            proof_target = target_root / (stem + ".provenance.json")
            if str(proof) == str(proof_target):
                continue
            actions.append({"operation": "move" if mode == "organize" else "copy",
                            "source": str(proof), "target": str(proof_target),
                            "sha256": item["provenance_sha256"], "doi": item["doi"]})
    if chapters:
        staging = output.parent / ".arp-staging" / (output.stem + "-chapters")
        # Explicit chapter identity and boundaries are mandatory; no automatic TOC inference.
        for index, chapter in enumerate(chapters):
            required = ("source", "doi", "title", "year", "start_page", "end_page")
            if (any(not chapter.get(field) for field in required)
                    or not (chapter.get("bib_file") or chapter.get("bib"))):
                raise ValueError("chapter map requires source, identity, official BibTeX, and page boundaries")
            book = (source_root / chapter["source"]).resolve()
            _contained(book, source_root)
            start, end = int(chapter["start_page"]), int(chapter["end_page"])
            reader = PdfReader(book)
            if not 1 <= start <= end <= len(reader.pages):
                raise ValueError("chapter page boundaries are outside the source PDF")
            citation_file = None
            if chapter.get("bib_file"):
                citation_file = (source_root / chapter["bib_file"]).resolve()
                _contained(citation_file, source_root)
                bib = citation_file.read_bytes()
            else:
                bib = str(chapter["bib"]).encode("utf-8")
            parsed = parse_bibtex(decode_bibtex_bytes(bib)[0])
            chapter_doi = doi_reference(chapter["doi"])
            if not chapter_doi or parsed.doi_candidate != chapter_doi:
                raise ValueError("chapter citation DOI does not match explicit chapter identity")
            def key(value):
                return re.sub(r"\W", "", str(value)).casefold()
            if (key(parsed.fields.get("title")) != key(chapter["title"])
                    or str(parsed.fields.get("year")) != str(chapter["year"])):
                raise ValueError("chapter title/year conflicts with supplied citation")
            staging.mkdir(parents=True, exist_ok=True)
            writer = PdfWriter()
            for page in reader.pages[start - 1:end]:
                writer.add_page(page)
            staged_pdf = staging / f"chapter-{index}.pdf"
            staged_bib = staging / f"chapter-{index}.bib"
            # Never overwrite a previous staged source referenced by a reviewable plan.
            if staged_pdf.exists() or staged_bib.exists():
                raise ValueError("chapter staging already exists; choose a new plan output path")
            with staged_pdf.open("xb") as stream:
                writer.write(stream)
            staged_bib.write_bytes(bib)
            stem = _destination_stem(chapter, target_root, reserved, chapter_doi)
            provenance = {"kind": "derived_chapter", "source_book": str(book),
                          "source_book_sha256": digest(book), "page_range": [start, end],
                          "chapter_doi": chapter_doi,
                          "bibtex_source": "manual_import" if citation_file else "manual_import_text",
                          "bibtex_sha256": digest(staged_bib), "pdf_sha256": digest(staged_pdf),
                          "metadata": {"doi": chapter_doi}}
            if citation_file:
                provenance.update(citation_source_file=str(citation_file),
                                  citation_source_sha256=digest(citation_file))
            staged_provenance = staging / f"chapter-{index}.provenance.json"
            write_json(staged_provenance, provenance)
            for path in (staged_pdf, staged_bib, staged_provenance):
                suffix = ".provenance.json" if path == staged_provenance else path.suffix
                actions.append({"operation": "copy", "source": str(path),
                    "target": str(target_root / (stem + suffix)), "sha256": digest(path),
                    "doi": chapter_doi, "provenance": provenance})
    return save_plan(actions, source_root=source_root, target_root=target_root,
                     output=output, mode=mode, diagnostics=diagnostics)


def organize_library(directory: Path | str, *, output: Path | str,
                     metadata: dict | None = None) -> dict:
    return plan_library(directory, directory, output=output, mode="organize", metadata=metadata)


def import_library(directory: Path | str, destination: Path | str, *, output: Path | str,
                   metadata: dict | None = None, chapters: list[dict] | None = None) -> dict:
    return plan_library(directory, destination, output=output, mode="import",
                        metadata=metadata, chapters=chapters)


def _contained(path: Path, root: Path) -> None:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("plan path escapes its declared root") from exc
    current = path
    while True:
        if current.is_symlink():
            raise ValueError("symbolic links are not accepted in file plans")
        if current == current.parent or current == root:
            break
        current = current.parent


def _same_file(first: Path, second: Path) -> bool:
    try:
        return first.samefile(second)
    except OSError:
        return False


def _copy_exclusive(source: Path, target: Path) -> None:
    with source.open("rb") as incoming:
        # Keep backup, restore and no-hardlink copies as private as the staged
        # file. Set the mode on creation so a permissive umask cannot expose it.
        outgoing = open(target, "xb", opener=lambda path, flags: os.open(path, flags, 0o600))
        created = os.fstat(outgoing.fileno())
        try:
            with outgoing:
                shutil.copyfileobj(incoming, outgoing)
        except BaseException:
            # A failed backup must not block a retry or remove someone else's file.
            if target.exists() and os.path.samestat(created, target.stat()):
                target.unlink()
            raise


def _target_spelling_exists(path: Path) -> bool:
    return path.parent.is_dir() and path.name in os.listdir(path.parent)


def _atomic_copy(source: Path, target: Path, expected: str) -> None:
    # Keep the temporary filename short even when the target is close to NAME_MAX.
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".arp-", suffix=".tmp",
                                     delete=False) as outgoing:
        temporary = Path(outgoing.name)
        try:
            with source.open("rb") as incoming:
                shutil.copyfileobj(incoming, outgoing)
        except BaseException:
            outgoing.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        if digest(temporary) != expected:
            raise ValueError("temporary output hash mismatch")
        # Windows rename fails if the target exists, including on exFAT. POSIX
        # rename replaces the target, so use a link or an exclusive copy there.
        if sys.platform == "win32":
            temporary.rename(target)
        else:
            try:
                os.link(temporary, target)
            except OSError as exc:
                if exc.errno not in {errno.ENOTSUP, errno.ENOSYS, errno.EPERM}:
                    raise
                _copy_exclusive(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _rollback_changes(action: dict, backup_root: Path, index: int) -> list[str]:
    """Validate backups and identify only the changes still needed after interruption."""
    source, target = Path(action["source"]), Path(action["target"])
    target_hash = digest(target) if target.exists() else None
    if action["operation"] == "replace":
        if target_hash is not None and target_hash == action.get("target_sha256"):
            # No replacement took place or rollback finished before the journal write.
            return []
        old_target = backup_root / f"{index}.target"
        if not old_target.is_file() or digest(old_target) != action.get("target_sha256"):
            raise ValueError("original destination backup hash mismatch; refusing rollback")
        if not target.parent.is_dir():
            raise ValueError("original destination directory is missing")
    source_backup = backup_root / f"{index}.source"
    if not source_backup.is_file() or digest(source_backup) != action["sha256"]:
        raise ValueError("source backup hash mismatch; refusing rollback")
    if target_hash is not None and target_hash != action["sha256"]:
        raise ValueError("destination changed after apply; refusing rollback")
    changes = []
    same = _same_file(source, target)
    if same and action["operation"] != "move":
        raise ValueError("destination aliases an existing source; refusing rollback")
    if action["operation"] == "move":
        if same and _target_spelling_exists(target):
            # Only a case-only rename requires unlinking before restoring the source.
            if not _target_spelling_exists(source):
                return ["remove_target", "restore_source"]
            return ["remove_target"]
        if not source.exists():
            if any(parent.is_file() for parent in source.parents):
                raise ValueError("a file blocks the original source directory")
            changes.append("restore_source")
        elif not same and digest(source) != action["sha256"]:
            raise ValueError("source changed after apply; refusing rollback")
    if target_hash is not None and not same:
        changes.append("remove_target")
    if action["operation"] == "replace":
        changes.append("restore_target")
    return changes


def _restore(plan: dict, journal: dict, backup_root: Path) -> dict:
    results = []
    for index in reversed(range(len(plan["actions"]))):
        action = plan["actions"][index]
        state = journal["items"].get(str(index))
        if not state or state.get("status") == "rolled_back":
            continue
        source, target = Path(action["source"]), Path(action["target"])
        try:
            for change in _rollback_changes(action, backup_root, index):
                if change == "restore_source":
                    source.parent.mkdir(parents=True, exist_ok=True)
                    _copy_exclusive(backup_root / f"{index}.source", source)
                elif change == "remove_target":
                    target.unlink()
                elif change == "restore_target":
                    _copy_exclusive(backup_root / f"{index}.target", target)
            state["status"] = "rolled_back"
            results.append({"index": index, "status": "rolled_back"})
        except Exception as exc:
            results.append({"index": index, "status": "failed", "diagnostic": clean(str(exc))})
    return {"status": "failed" if any(i["status"] == "failed" for i in results) else "rolled_back",
            "items": results}


@contextmanager
def _apply_lock(path: Path, *, preview: bool = False):
    """Read an existing lock for previews without creating a file or its parent."""
    if preview and not path.exists():
        yield
        if path.exists():
            raise ValueError("library changed during preview; retry after the writer finishes")
        return
    if not preview:
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("rb" if preview else "a+b") as stream:
        if not preview:
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBRLCK if preview else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                mode = fcntl.LOCK_SH if preview else fcntl.LOCK_EX
                fcntl.flock(stream.fileno(), mode | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("another apply/rollback is using this library") from None
        try:
            yield
        finally:
            stream.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def read_plan(path: Path | str) -> dict:
    """Verify the plan itself without opening the library, staging area or backup journal."""
    from acquire_research_papers.contracts import validate_contract

    plan = read_json(path)
    if not isinstance(plan, dict) or plan.get("sha256") != _plan_digest(plan):
        raise ValueError("plan digest mismatch; regenerate the plan")
    validate_contract(plan, "library-plan.schema.json")
    return plan


def _apply_changes(action: dict, status: str | None, backup_root: Path,
                   index: int) -> tuple[str, list[str]]:
    """Check one operation, including the two places where an interrupted write can resume."""
    source, target = Path(action["source"]), Path(action["target"])
    operation = action["operation"]
    if status == "applied":
        if not target.is_file():
            raise ValueError("applied destination is missing")
        if digest(target) != action["sha256"]:
            raise ValueError("applied destination hash changed")
        return "unchanged", []
    source_backup = backup_root / f"{index}.source"
    if source_backup.exists() and digest(source_backup) != action["sha256"]:
        raise ValueError("source backup hash mismatch")
    original = backup_root / f"{index}.target"
    if operation == "replace" and original.exists() and digest(original) != action.get("target_sha256"):
        raise ValueError("original destination backup hash mismatch")
    prepared = status == "prepared"
    if prepared and target.is_file() and _target_spelling_exists(target):
        target_hash = digest(target)
        if target_hash == action["sha256"]:
            if not source_backup.is_file():
                raise ValueError("source backup missing during resume")
            if operation == "replace" and not original.is_file():
                raise ValueError("original destination backup missing during resume")
            if operation == "move" and source.exists() and not _same_file(source, target):
                if digest(source) != action["sha256"]:
                    raise ValueError("source hash changed during resume")
                return "resume", ["remove_source"]
            return "resume", []
        if operation != "replace" or target_hash != action.get("target_sha256"):
            raise ValueError("applied destination hash changed")
    recoverable = prepared and not source.exists() and source_backup.is_file()
    if not recoverable and (not source.is_file() or digest(source) != action["sha256"]):
        raise ValueError("source hash changed or source is missing")
    if target.is_dir():
        raise ValueError("destination is a directory")
    if target.exists():
        if _same_file(source, target):
            if operation != "move" or _target_spelling_exists(target):
                raise ValueError("destination aliases an existing source")
        elif operation != "replace" or digest(target) != action.get("target_sha256"):
            raise ValueError("destination already exists; refusing to clobber")
    elif operation == "replace" and not (prepared and original.is_file()):
        raise ValueError("original replacement destination is missing")
    elif any(parent.is_file() for parent in target.parents):
        raise ValueError("a file blocks the destination directory")
    return "resume" if prepared else "apply", [operation]


def _preflight(plan: dict, journal: dict, backup_root: Path, rollback: bool) -> list[dict]:
    items = []
    for index in range(len(plan["actions"])):
        action = plan["actions"][index]
        status = journal["items"].get(str(index), {}).get("status")
        item = {"index": index, **{key: action[key] for key in ("operation", "source", "target")}}
        try:
            if not rollback:
                decision, changes = _apply_changes(action, status, backup_root, index)
            elif status in {None, "rolled_back"}:
                decision, changes = "unchanged", []
            else:
                decision, changes = "rollback", _rollback_changes(action, backup_root, index)
            item.update(action=decision, changes=changes)
        except (ValueError, OSError) as exc:
            item.update(action="conflict", changes=[], diagnostic=clean(str(exc)))
        items.append(item)
    return items[::-1] if rollback else items


def apply_plan(path: Path | str, *, rollback: bool = False, preview: bool = False) -> dict:
    plan = read_plan(path)
    root = Path(plan["target_root"])
    if not root.is_absolute() or not Path(plan["source_root"]).is_absolute():
        raise ValueError("plan roots must be absolute")
    lock = root / ".arp-backups" / ".apply.lock"
    _contained(lock, root)
    if lock.is_dir() or any(parent.is_file() for parent in lock.parents):
        raise ValueError("invalid library lock path")
    with _apply_lock(lock, preview=preview):
        return _apply_plan(Path(path).resolve(), plan, rollback=rollback, preview=preview)


def _apply_plan(plan_path: Path, plan: dict, *, rollback: bool, preview: bool) -> dict:
    root = Path(plan["target_root"])
    source_root = Path(plan["source_root"])
    staging = plan_path.parent / ".arp-staging"
    seen = set()
    for action in plan["actions"]:
        source, target = Path(action["source"]), Path(action["target"])
        if not source.is_absolute() or not target.is_absolute():
            raise ValueError("plan paths must be absolute")
        _contained(target, root)
        _contained(source, staging if action.get("provenance") else source_root)
        if str(target).casefold() in seen:
            raise ValueError("plan has colliding destinations")
        seen.add(str(target).casefold())
        provenance = action.get("provenance")
        if provenance and not rollback:
            book = Path(provenance["source_book"])
            _contained(book, source_root)
            if digest(book) != provenance["source_book_sha256"]:
                raise ValueError("chapter source book hash changed")
            if provenance.get("citation_source_file"):
                original_citation = Path(provenance["citation_source_file"])
                _contained(original_citation, source_root)
                if digest(original_citation) != provenance["citation_source_sha256"]:
                    raise ValueError("chapter source citation hash changed")
    backup_root = root / ".arp-backups" / plan["sha256"][:16]
    _contained(backup_root, root)
    if backup_root.exists() and not backup_root.is_dir():
        raise ValueError("invalid library backup directory")
    journal_path = backup_root / "journal.json"
    _contained(journal_path, root)
    journal = read_json(journal_path) if journal_path.exists() else {"plan": plan["sha256"], "items": {}}
    if not isinstance(journal, dict) or journal.get("plan") != plan["sha256"]:
        raise ValueError("backup journal belongs to a different plan")
    indexes = {str(i) for i in range(len(plan["actions"]))}
    if not isinstance(journal.get("items"), dict) or any(
        key not in indexes or not isinstance(state, dict)
        or state.get("status") not in ("prepared", "applied", "rolled_back")
        for key, state in journal["items"].items()
    ):
        raise ValueError("invalid backup journal entries")
    if backup_root.is_dir() and any(entry.is_symlink() for entry in backup_root.iterdir()):
        raise ValueError("symbolic links are not accepted in plan backups")

    items = _preflight(plan, journal, backup_root, rollback)
    failures = [{"index": item["index"], "status": "failed", "diagnostic": item["diagnostic"]}
                for item in items if item["action"] == "conflict"]
    if preview:
        if read_plan(plan_path)["sha256"] != plan["sha256"]:
            raise ValueError("plan changed during preview")
        counts = dict.fromkeys(("apply", "resume", "rollback", "unchanged", "conflict"), 0)
        for item in items:
            counts[item["action"]] += 1
        return {"status": "preview", "direction": "rollback" if rollback else "apply",
                "mode": plan["mode"], "plan": str(plan_path), "sha256": plan["sha256"],
                "ready": not failures, "total": len(items), "counts": counts, "items": items}
    if failures:
        return {"status": "failed", "items": failures, "plan": str(plan_path)}
    if rollback:
        # Recheck each file at mutation time. Failure recovery during apply is best effort.
        result = _restore(plan, journal, backup_root)
        if journal_path.exists():
            write_json(journal_path, journal)
        return result
    backup_root.mkdir(parents=True, exist_ok=True)
    results = []
    for index, action in enumerate(plan["actions"]):
        source, target = Path(action["source"]), Path(action["target"])
        state = journal["items"].get(str(index), {})
        if state.get("status") == "applied":
            results.append({"index": index, "status": "already_applied"})
            continue
        try:
            if (state.get("status") == "prepared" and target.exists()
                    and digest(target) == action["sha256"] and _target_spelling_exists(target)):
                if action["operation"] == "move" and source.exists() and not _same_file(source, target):
                    if digest(source) != action["sha256"]:
                        raise ValueError("source hash changed during resume")
                    source.unlink()
                journal["items"][str(index)] = {"status": "applied"}
                write_json(journal_path, journal)
                results.append({"index": index, "status": "resumed"})
                continue
            # Recheck immediately before touching this item, after all-item preflight.
            source_backup = backup_root / f"{index}.source"
            recovery = (state.get("status") == "prepared" and not source.exists()
                        and source_backup.exists() and digest(source_backup) == action["sha256"])
            if not recovery and digest(source) != action["sha256"]:
                raise ValueError("source hash changed during apply")
            if not source_backup.exists():
                _copy_exclusive(source, source_backup)
            if digest(source_backup) != action["sha256"]:
                raise ValueError("source backup hash mismatch")
            same = _same_file(source, target)
            target_backup = backup_root / f"{index}.target"
            if action["operation"] == "replace":
                if target.exists():
                    if digest(target) != action.get("target_sha256"):
                        raise ValueError("replacement destination hash changed")
                    if not target_backup.exists():
                        _copy_exclusive(target, target_backup)
                elif state.get("status") != "prepared":
                    raise ValueError("original replacement destination is missing")
                if (not target_backup.exists()
                        or digest(target_backup) != action.get("target_sha256")):
                    raise ValueError("original destination backup hash mismatch")
            journal["items"][str(index)] = {"status": "prepared"}
            write_json(journal_path, journal)
            target.parent.mkdir(parents=True, exist_ok=True)
            if same:
                if action["operation"] != "move" or _target_spelling_exists(target):
                    raise ValueError("destination aliases an existing source")
                # The backup is the source for a case-only rename; Windows cannot open target exclusively.
                source.unlink()
            elif action["operation"] == "replace" and target.exists():
                if digest(target) != action.get("target_sha256"):
                    raise ValueError("replacement destination hash changed during apply")
                target.unlink()
            _atomic_copy(source_backup, target, action["sha256"])
            if digest(target) != action["sha256"]:
                raise ValueError("destination hash mismatch")
            if action["operation"] == "move" and source.exists() and not same:
                if digest(source) != action["sha256"]:
                    raise ValueError("source hash changed during move")
                source.unlink()
            journal["items"][str(index)] = {"status": "applied"}
            write_json(journal_path, journal)
            results.append({"index": index, "status": "applied", "target": str(target)})
        except Exception as exc:
            results.append({"index": index, "status": "failed", "diagnostic": clean(str(exc))})
            restored = _restore(plan, journal, backup_root)
            write_json(journal_path, journal)
            return {"status": "failed", "items": results, "rollback": restored,
                    "backup": str(backup_root), "plan": str(plan_path)}
    return {"status": "applied", "items": results, "backup": str(backup_root), "plan": str(plan_path)}
