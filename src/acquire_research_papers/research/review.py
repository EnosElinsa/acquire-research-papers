from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from acquire_research_papers.artifacts import (
    atomic_write_bytes,
    sha256_bytes,
    sha256_file,
)
from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.state import (
    claim_ids,
    load_research_selection,
    read_run_manifest,
    run_packets,
    update_run_manifest,
    validate_record,
)
from acquire_research_papers.review_contracts import review_metadata
from acquire_research_papers.selection import SelectionStore, build_selection_records


@dataclass(frozen=True)
class ResearchReviewResult:
    status: str
    manifest_path: Path
    reviewed_path: Path
    pending_path: Path | None
    selection_manifest_path: Path | None
    included: int
    excluded: int
    pending: int


def _load_decisions(path: Path) -> dict[str, dict[str, Any]]:
    decisions: dict[str, dict[str, Any]] = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").split("\n")
        for line in lines:
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("research decision must be an object")
            validate_record(value, "research-review-decision.schema.json")
            review_metadata(value)
            candidate_id = str(value.get("candidate_id") or "")
            if not candidate_id or candidate_id in decisions:
                raise ValueError("research decisions contain a missing or duplicate candidate_id")
            decisions[candidate_id] = value
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("research decisions could not be read as JSON Lines") from exc
    return decisions


def _write_pending(path: Path, rows: list[dict[str, Any]]) -> None:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=["candidate_id", "title", "reason"])
    writer.writeheader()
    writer.writerows(rows)
    atomic_write_bytes(path, buffer.getvalue().encode("utf-8-sig"))


_AUDIT = "reviewed-research.jsonl"
_REVIEW = "research-review.json"
_PENDING = "pending-research-review.csv"
_SELECTION = "selection/selection-manifest.json"


@dataclass(frozen=True)
class _Review:
    manifest: dict[str, Any]
    audit: bytes
    included: list[CandidateMetadata]
    pending: list[dict[str, Any]]


def _prepare(
    run: Mapping[str, Any],
    packets: tuple[dict[str, Any], ...],
    decisions: dict[str, dict[str, Any]],
) -> _Review:
    packet_ids = {str(packet["candidate_id"]) for packet in packets}
    if set(decisions) - packet_ids:
        raise ValueError("research decisions reference an unknown candidate")
    valid_claims = set(claim_ids(run["brief"]))
    reviewed: list[dict[str, Any]] = []
    pending_rows: list[dict[str, Any]] = []
    included_candidates: list[CandidateMetadata] = []
    excluded = 0
    for packet in packets:
        candidate_id = str(packet["candidate_id"])
        candidate = CandidateMetadata.from_dict(packet["candidate"])
        decision = decisions.get(candidate_id)
        if decision is None:
            pending_rows.append(
                {
                    "candidate_id": candidate_id,
                    "title": candidate.title,
                    "reason": "explicit agent relevance decision required",
                }
            )
            continue
        if decision.get("candidate_sha256") != packet["candidate_sha256"]:
            raise ValueError("research decision candidate SHA-256 mismatch")
        verdict = str(decision.get("decision") or "")
        if verdict not in {"include", "exclude"}:
            raise ValueError("research decision must be include or exclude")
        reason = str(decision.get("reason") or "").strip()
        if not reason:
            raise ValueError("research decision reason is required")
        claims = tuple(str(value) for value in decision.get("claims") or ())
        if set(claims) - valid_claims:
            raise ValueError("research decision references an unknown claim")
        if verdict == "include":
            if (not all(isinstance(text, str) and text.strip()
                        for text in (candidate.title, candidate.abstract))
                    or not {"title", "abstract"}.issubset(candidate.evidence_fields)):
                raise ValueError(
                    "research inclusion requires title and abstract evidence"
                )
            included_candidates.append(candidate)
        else:
            excluded += 1
        reviewed.append(
            {
                "candidate_id": candidate_id,
                "candidate_sha256": packet["candidate_sha256"],
                "decision": verdict,
                "claims": list(claims),
                "reason": reason,
                **review_metadata(decision),
            }
        )
    analysis = run["brief"].get("analysis", {})
    maximum = analysis.get("max_full_text_papers", 20) if isinstance(analysis, dict) else None
    if type(maximum) is not int or maximum < 1:
        raise ValueError("invalid analysis.max_full_text_papers")
    if len(included_candidates) > maximum:
        raise ValueError("research review exceeds analysis.max_full_text_papers")
    reviewed_bytes = b"".join(
        json.dumps(row, ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n"
        for row in reviewed
    )
    reviewed_sha256 = sha256_bytes(reviewed_bytes)

    if type(run.get("output_version", 1)) is not int:
        raise ValueError("invalid research output version")
    if not pending_rows and not included_candidates:
        raise ValueError("research review must include at least one closest paper")
    manifest = {
        "schema_version": 1,
        "phase": "research-review",
        "status": "review_required" if pending_rows else "acquisition_required",
        "candidate_snapshot_sha256": run["candidates_sha256"],
        "brief_sha256": run["brief_sha256"],
        "reviewed": len(reviewed),
        "reviewed_sha256": reviewed_sha256,
        "included": len(included_candidates),
        "excluded": excluded,
        "pending": len(pending_rows),
        "reviewed_file": _AUDIT,
        "pending_file": _PENDING if pending_rows or run.get("output_version", 1) < 2 else None,
        "selection_manifest": None if pending_rows else _SELECTION,
    }
    return _Review(manifest, reviewed_bytes, included_candidates, pending_rows)


def _review_paths(root: Path) -> tuple[Path, ...]:
    selection_dir = root / "selection"
    if selection_dir.is_symlink() or selection_dir.resolve() != selection_dir:
        raise ValueError("invalid research selection directory")
    paths = (root / _AUDIT, root / _REVIEW, root / _PENDING, root / _SELECTION,
             selection_dir / "selected-papers.jsonl", root / "research-run.json")
    if any(p.is_symlink() or (p.exists() and not p.is_file()) for p in paths):
        raise ValueError("invalid research review artifact")
    return paths


def load_review_decisions(
    root: Path, run: Mapping[str, Any], packets: tuple[dict[str, Any], ...],
) -> dict[str, dict[str, Any]] | None:
    """Read a verified partial or frozen audit. A discovery-only run has no decisions."""
    destination = root.resolve()
    audit, manifest_path, _, selection_file, selected, _ = _review_paths(destination)
    if not run.get("review_manifest"):
        if (run.get("phase") != "discovery" or run.get("status") != "review_required"
                or run.get("selection_manifest") or "selection_sha256" in run
                or "review_sha256" in run or any(p.exists() for p in (
                    audit, manifest_path, selection_file, selected))):
            raise ValueError("incomplete research review; check the original run directory")
        return None
    if run["review_manifest"] != _REVIEW or not manifest_path.is_file():
        raise ValueError("research review manifest is missing")
    if "review_sha256" in run and sha256_file(manifest_path) != run["review_sha256"]:
        raise ValueError("research review manifest SHA-256 mismatch")
    try:
        prior = json.loads(manifest_path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError("research review manifest could not be read") from exc
    if (not isinstance(prior, dict) or not audit.is_file()
            or sha256_file(audit) != prior.get("reviewed_sha256")):
        raise ValueError("research review audit SHA-256 mismatch")
    try:
        decisions = _load_decisions(audit)
    except ValueError as exc:
        # Schema errors can include an entire decision. Keep audit text out of reports.
        raise ValueError("research review audit is invalid") from exc
    expected = _prepare(run, packets, decisions)
    for key, value in expected.manifest.items():
        # Older reviews predate the explicit binding to the research question.
        if key == "brief_sha256" and key not in prior and "review_sha256" not in run:
            continue
        if key not in prior or type(prior[key]) is not type(value) or prior[key] != value:
            raise ValueError(f"research review manifest mismatch: {key}")
    if expected.pending:
        if (run.get("phase") != "research-review" or run.get("status") != "review_required"
                or run.get("selection_manifest") or "selection_sha256" in run
                or selection_file.exists() or selected.exists()):
            raise ValueError("partial research review has inconsistent selection state")
    else:
        if run.get("phase") not in ("research-review", "full-text", "evidence") or (
            run["phase"] == "research-review" and run.get("status") != "acquisition_required"
        ):
            raise ValueError("frozen research selection has inconsistent review state")
        selection = load_research_selection(destination, run)
        records = build_selection_records(expected.included, venues=(), delivery={"profile": "generic"})
        if (selection.records != records
                or selection.manifest.get("reviewed_count") != len(decisions)):
            raise ValueError("frozen research selection differs from review decisions")
    return decisions


@contextmanager
def _review_write(root: Path) -> Iterator[None]:
    """Preserve the last committed review if one of the atomic replacements fails."""
    before = {path: path.read_bytes() if path.is_file() else None for path in _review_paths(root)}
    try:
        yield
    except BaseException:
        failed: list[str] = []
        for path, data in before.items():
            try:
                if data is None:
                    path.unlink(missing_ok=True)
                elif not path.is_file() or path.read_bytes() != data:
                    atomic_write_bytes(path, data)
            except OSError:
                failed.append(path.name)
        if failed:
            raise OSError("research review rollback incomplete for " + ", ".join(failed))
        raise


class ResearchReviewWorkflow:
    """Validate explicit semantic decisions and freeze the closest-paper set."""

    def run(self, root: Path, decisions_path: Path) -> ResearchReviewResult:
        destination = root.resolve()
        run = read_run_manifest(destination)
        packets = run_packets(destination, run)
        prior = load_review_decisions(destination, run, packets)
        if decisions_path.resolve() in _review_paths(destination):
            raise ValueError("research decisions must use a separate input file")
        decisions = {**(prior or {}), **_load_decisions(decisions_path)}
        review = _prepare(run, packets, decisions)
        manifest = review.manifest
        reviewed_path = destination / _AUDIT
        manifest_path = destination / _REVIEW
        pending_path = destination / _PENDING if manifest["pending_file"] else None
        selection_manifest = destination / _SELECTION if not review.pending else None
        changed = prior is None or manifest["reviewed_sha256"] != sha256_file(reviewed_path)
        if run.get("selection_manifest") and changed:
            raise ValueError("frozen research review differs from review decisions")
        if changed:
            manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
                              + "\n").encode("utf-8")
            digest = sha256_bytes(manifest_bytes)
            with _review_write(destination):
                atomic_write_bytes(reviewed_path, review.audit)
                if pending_path is None:
                    (destination / _PENDING).unlink(missing_ok=True)
                else:
                    _write_pending(pending_path, review.pending)
                atomic_write_bytes(manifest_path, manifest_bytes)
                changes: dict[str, Any] = {}
                if selection_manifest:
                    selection = SelectionStore.write(
                        destination / "selection", run["brief"],
                        build_selection_records(review.included, venues=(), delivery={"profile": "generic"}),
                        discovery_summary={
                            "phase": "research-review",
                            "candidate_snapshot_sha256": run["candidates_sha256"],
                            "reviewed_count": manifest["reviewed"],
                            "reviewed_file": _AUDIT,
                            "reviewed_sha256": manifest["reviewed_sha256"],
                            "review_manifest_file": _REVIEW,
                            "review_manifest_sha256": digest,
                        },
                    )
                    changes["selection_sha256"] = selection.manifest["selected_sha256"]
                update_run_manifest(
                    destination, phase="research-review", status=manifest["status"],
                    review_manifest=_REVIEW, review_sha256=digest,
                    selection_manifest=manifest["selection_manifest"], **changes,
                )
        elif review.pending and pending_path and not pending_path.is_file():
            # The CSV is a derived work list. Older clients could delete it before
            # rejecting an invalid review that excluded every paper.
            _write_pending(pending_path, review.pending)
        return ResearchReviewResult(
            status=run["status"] if run.get("selection_manifest") else manifest["status"],
            manifest_path=manifest_path,
            reviewed_path=reviewed_path,
            pending_path=pending_path,
            selection_manifest_path=selection_manifest,
            included=manifest["included"],
            excluded=manifest["excluded"],
            pending=manifest["pending"],
        )
