"""Compare the paths a library plan would change with frozen delivery layouts."""
from __future__ import annotations

from dataclasses import dataclass
from os.path import normpath
from pathlib import Path
from typing import Any

from acquire_research_papers.acquisition.corpus import AcquisitionDecision, managed_artifact
from acquire_research_papers.acquisition.reuse import PriorDelivery
from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.selection import SelectionRecord


@dataclass(frozen=True)
class _Artifact:
    scope: str
    record: SelectionRecord
    kind: str
    relative: str
    row: dict[str, Any] | None
    verified: bool

    def reason(self, action: dict, path: Path, *, moving: bool) -> str | None:
        if not self.row or self.row["state"] != "delivered":
            return None if moving else "reserved_target"
        digest = self.row.get(self.kind + "_sha256")
        # Removed papers are not verified for reuse. Check only the actual files
        # touched by this plan, never an arbitrary path supplied in the ledger.
        if not self.verified and (not path.is_file() or sha256_file(path) != digest):
            return "hash_conflict"
        if moving:
            return "move_source" if digest == action["sha256"] else "hash_conflict"
        if action["operation"] != "replace":
            return "occupied_target"
        if action.get("target_sha256") != digest:
            return "hash_conflict"
        return "replace_target" if digest != action["sha256"] else None


def plan_impact(plan: dict, decisions: list[AcquisitionDecision], destination: Path,
                source: PriorDelivery | None) -> dict[str, Any]:
    """Project changes, without preflighting the library or altering acquisition decisions."""
    index: dict[Path, _Artifact] = {}

    def register(root: Path, scope: str, record: SelectionRecord, row: dict[str, Any] | None,
                 verified: bool) -> None:
        for kind, relative in (("pdf", record.relative_pdf), ("bibtex", record.relative_bibtex),
                               ("provenance", record.relative_provenance)):
            index[root / relative] = _Artifact(scope, record, kind, relative, row, verified)

    for decision in decisions:
        register(destination, "output", decision.record, decision.row, True)
    if source:
        for record in source.selection.records:
            register(source.root, "prior", record, source.ledger[record.selection_id],
                     record.selection_id in source.pairs)

    details: list[dict[str, Any]] = []
    directory_conflicts: list[dict[str, Any]] = []
    unbound = not any((destination / name).is_file()
                      for name in ("selection-binding.json", "delivery-manifest.json"))
    invalidated: set[Path] = set()
    conflicts = 0
    for i, action in enumerate(plan["actions"]):
        # Plan generators emit absolute paths. Normalize syntactically to avoid
        # accessing any library or staging directories outside the frozen layouts.
        target = Path(normpath(action["target"]))
        paths = [target]
        if action["operation"] == "move":
            origin = Path(normpath(action["source"]))
            if origin == target:
                continue
            paths.insert(0, origin)
        if (unbound and action["operation"] in {"copy", "move"} and target not in index
                and target.is_relative_to(destination)):
            relative = target.relative_to(destination)
            if managed_artifact(relative):
                directory_conflicts.append({
                    "action_index": i, "operation": action["operation"],
                    "path": relative.as_posix(), "reason": "unbound_output",
                })
        for path in paths:
            artifact = index.get(path)
            if artifact is None:
                continue
            reason = artifact.reason(action, path, moving=path != target)
            if reason is None:
                continue
            if reason in {"move_source", "replace_target"}:
                invalidated.add(path)
            else:
                conflicts += 1
            details.append({
                "action_index": i, "operation": action["operation"], "scope": artifact.scope,
                "selection_id": artifact.record.selection_id, "key": artifact.record.key,
                "artifact": artifact.kind, "path": artifact.relative, "reason": reason,
            })
    return {
        "affected_papers": len({item["selection_id"] for item in details}),
        "affected_actions": len({item["action_index"] for item in details + directory_conflicts}),
        "invalidated_files": len(invalidated), "conflicts": conflicts + len(directory_conflicts),
        "details": details,
        **({"directory_conflicts": directory_conflicts} if directory_conflicts else {}),
    }
