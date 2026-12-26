"""Read-only checks and byte-preserving copies between frozen acquisition outputs."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from acquire_research_papers.acquisition.manual_handoff import (
    bibtex_matches, document_from_selection, validate_pdf_identity,
)
from acquire_research_papers.acquisition.router import landing_url_key
from acquire_research_papers.artifacts import atomic_write_bytes, sha256_bytes, sha256_file
from acquire_research_papers.bibliography import decode_bibtex_bytes, parse_bibtex, verify_bibliography
from acquire_research_papers.models import PaperMetadata, doi_reference, normalize_doi
from acquire_research_papers.paths import inside_directories, resolve_path
from acquire_research_papers.selection import SelectionRecord, SelectionStore


REUSE_KEY = "reused_from_selection_sha256"
SOURCE_FILES = ("selection-binding.json", "delivery-manifest.json", "acquisition-manifest.jsonl")


def check_reuse_paths(source: Path | None, manifest: Path | None, output: Path,
                      *writers: Path | None) -> None:
    if (source is None) != (manifest is None):
        raise ValueError("provide --reuse-from and --reuse-selection together")
    if source is None or manifest is None:
        return
    root = resolve_path(source)
    if not root.is_dir():
        raise ValueError("--reuse-from must be an existing acquisition directory")
    target = resolve_path(output)
    if inside_directories(root, [target]) or inside_directories(target, [root]):
        raise ValueError("--output and --reuse-from must be separate, non-nested directories")
    if inside_directories(manifest, [target]):
        raise ValueError("--reuse-selection must be outside --output")
    for directory in writers:
        if directory is not None and inside_directories(directory, [root]):
            raise ValueError("run and job directories must stay outside --reuse-from")


@dataclass(frozen=True)
class PriorPair:
    paths: dict[str, Path]
    row: dict[str, Any]

    def verify(self, original: SelectionRecord, current: SelectionRecord) -> None:
        """Check the publisher's citation against its metadata and both frozen identities."""
        try:
            proof = json.loads(self.paths["provenance"].read_bytes())
            raw = proof["metadata"]
            if (not isinstance(raw, dict) or not isinstance(raw.get("authors"), list)
                    or not isinstance(raw.get("authors_complete", True), bool)
                    or type(raw.get("year")) is not int):
                raise ValueError
            metadata = PaperMetadata(**raw)
            source = proof["bibtex_source"]
            if (proof["selection_id"] != current.selection_id
                    or proof["official_landing_url"] != metadata.landing_url
                    or source not in {"publisher_download", "publisher_page_embedded",
                                      "publisher_export_api", "manual_publisher_download"}
                    or any(proof[k] != self.row[k] for k in ("pdf_sha256", "bibtex_sha256"))):
                raise ValueError
            validate_pdf_identity(self.paths["pdf"], document_from_selection(current))
            citation = parse_bibtex(decode_bibtex_bytes(self.paths["bibtex"].read_bytes())[0])
            verify_bibliography(metadata, citation)
            for record in (original, current):
                document = document_from_selection(record)
                url = record.official_url or ""
                doi = normalize_doi(record.doi)
                if doi:
                    if (doi != metadata.doi or doi_reference(doi) != doi
                            or doi_reference(url) not in {None, doi}):
                        raise ValueError
                elif not url or landing_url_key(url) != landing_url_key(metadata.landing_url):
                    raise ValueError
                next_issue = (
                    source == "manual_publisher_download"
                    and proof.get("acquisition_method") == source
                    and proof.get("selection_year") == record.year
                    and proof.get("publisher_bibliographic_year") == metadata.year == record.year + 1
                )
                bibtex_matches(citation, document, allow_next_issue_year=next_issue)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(
                f"cannot confirm prior paper identity for {current.selection_id}. "
                "Check the original files or rerun without the reuse options."
            ) from exc

    def copy_to(self, targets: dict[str, Path]) -> dict[str, Any]:
        # Recheck the exact bytes being published. Keep only one file in memory and
        # publish provenance last so an interruption cannot look like a complete pair.
        result: dict[str, Any] = {"status": "delivered"}
        for kind in ("pdf", "bibtex", "provenance"):
            target = targets[kind]
            data = self.paths[kind].read_bytes()
            digest = self.row[kind + "_sha256"]
            if sha256_bytes(data) != digest:
                raise ValueError("prior delivery changed during copy")
            if target.exists() or target.is_symlink():
                raise ValueError("reuse destination already contains a reserved artifact")
            atomic_write_bytes(target, data)
            result[kind] = str(target)
            result[kind + "_sha256"] = digest
        return result


@dataclass(frozen=True)
class PriorDelivery:
    root: Path
    selection: SelectionStore
    pairs: dict[str, PriorPair]
    ledger: dict[str, dict[str, Any]]

    def inputs(self) -> list[Path]:
        return [self.selection.selected_path, *(self.root / name for name in SOURCE_FILES),
                *(path for pair in self.pairs.values() for path in pair.paths.values())]

    def check_counts(self) -> None:
        rows = self.ledger
        manifest = json.loads((self.root / "delivery-manifest.json").read_bytes())
        counts = {state: sum(row["state"] == state for row in rows.values())
                  for state in ("delivered", "manual_required", "retryable", "contract_error")}
        complete = counts["delivered"] == len(rows)
        expected = {**counts, "total": len(rows), "complete": complete,
                    "status": "delivered" if complete else "partial",
                    "selection_binding": SOURCE_FILES[0], "acquisition_manifest": SOURCE_FILES[2]}
        reused = sum(REUSE_KEY in row for row in rows.values())
        if reused or (isinstance(manifest, dict) and "reused_from_prior" in manifest):
            expected["reused_from_prior"] = reused
        if (not isinstance(manifest, dict)
                or any(type(manifest.get(k)) is not type(v) or manifest[k] != v
                       for k, v in expected.items())
                or sha256_file(self.selection.selected_path) != self.selection.manifest["selected_sha256"]):
            raise ValueError("prior delivery manifest disagrees with the frozen selection or ledger")
