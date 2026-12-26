"""Offline projections of a frozen acquisition. Nothing here binds or mutates an output."""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from acquire_research_papers.acquisition.corpus import (
    acquisition_decisions, acquisition_inputs, read_destination,
)
from acquire_research_papers.acquisition.plan_impact import plan_impact
from acquire_research_papers.acquisition.retry import RETRY_FILE, WORK_DIRECTORY, RetrySchedule, earliest_retry
from acquire_research_papers.acquisition.reuse import SOURCE_FILES
from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.library.metadata import read_json
from acquire_research_papers.library.plans import read_plan
from acquire_research_papers.models import doi_reference
from acquire_research_papers.paths import inside_directories, resolve_path
from acquire_research_papers.run_context import lock_state


def check_preview_writer(args: argparse.Namespace, target: Path, option: str) -> None:
    """Keep explicit reports and job files out of the directories being inspected."""
    target = resolve_path(target)
    plan_path = getattr(args, "library_plan", None)
    if args.command == "library" and args.library_mode == "apply":
        plan_path = args.plan_option or args.plan
        if plan_path is None or (args.plan and args.plan_option and args.plan != args.plan_option):
            raise ValueError("provide one plan path using --plan or the positional argument")
        roots = [plan_path]
    else:
        roots = [args.directory] if args.command == "library" else [args.output]
    if getattr(args, "reuse_from", None) is not None:
        roots.append(args.reuse_from)
    if plan_path is not None:
        # Derived chapters may also live outside both declared roots.
        roots.append(plan_path.resolve().parent / ".arp-staging")
        try:
            plan = read_json(plan_path)
        except ValueError:
            # A separate report can still receive the plan error from dispatch.
            plan = None
        if isinstance(plan, dict):
            for field in ("source_root", "target_root"):
                root = plan.get(field)
                if isinstance(root, str) and root:
                    roots.append(Path(root))
    if inside_directories(target, roots):
        raise ValueError(f"{option} must stay outside the directories being previewed")


def _destination_state(destination: Path) -> list[str | None]:
    if lock_state(destination / WORK_DIRECTORY)["state"] == "held":
        raise ValueError("acquisition output is in use. Retry the preview after the writer finishes.")
    return [sha256_file(path) if path.is_file() else None
            for path in (destination / name for name in (*SOURCE_FILES, RETRY_FILE))]


def preview_acquisition(
    selection_manifest: Path, output: Path, *, deferred_hosts: Iterable[str] = (),
    retry_manual: bool = False, reuse_from: Path | None = None,
    reuse_selection: Path | None = None, library_plan: Path | None = None,
) -> dict[str, Any]:
    """Use exactly the checks a normal acquisition will repeat under its writer lock."""
    selection, destination, source, deferred = acquisition_inputs(
        selection_manifest, output, reuse_from, reuse_selection, deferred_hosts,
    )
    state = _destination_state(destination)
    schedule = RetrySchedule(destination)
    snapshot = read_destination(selection, destination)
    decisions = acquisition_decisions(
        selection, destination, snapshot, deferred, retry_manual, source, schedule,
    )
    counts = dict.fromkeys(("keep", "adopt", "copy", "acquire", "defer", "not_retried"), 0)
    items: list[dict[str, Any]] = []
    for decision in decisions:
        record = decision.record
        counts[decision.action] = counts.get(decision.action, 0) + 1
        items.append({
            "selection_id": record.selection_id, "key": record.key, "title": record.title,
            "doi": record.doi, "publisher": decision.publisher, "ordinal": record.ordinal,
            "target_pdf": record.relative_pdf, "target_bibtex": record.relative_bibtex,
            "action": decision.action, "reason": decision.reason,
            "quarantine": decision.quarantine,
            **({"retry_at": decision.retry_at} if decision.retry_at else {}),
        })
    result: dict[str, Any] = {
        "status": "preview", "selection_sha256": selection.manifest["selected_sha256"],
        "total": len(items), "counts": counts, "items": items, "removed": [],
    }
    if next_retry := earliest_retry(items):
        result["next_retry_at"] = next_retry
    if source:
        retained = {r.selection_id for r in selection.records}
        result["prior_selection_sha256"] = source.selection.manifest["selected_sha256"]
        result["removed"] = [
            {"selection_id": r.selection_id, "key": r.key, "title": r.title, "doi": r.doi}
            for r in source.selection.records if r.selection_id not in retained
        ]
    if library_plan is not None:
        plan = read_plan(library_plan)
        result["library_plan"] = _plan_matches(plan, items)
        result["library_plan"]["impact"] = plan_impact(plan, decisions, destination, source)
    if sha256_file(selection.selected_path) != result["selection_sha256"]:
        raise ValueError("frozen selection changed during preview")
    if _destination_state(destination) != state:
        raise ValueError("acquisition output changed during preview. Retry after the writer finishes.")
    return result


def _plan_matches(plan: dict, items: list[dict[str, Any]]) -> dict[str, Any]:
    """Count file operations once per DOI. A plan never authorizes a copy."""
    actions = Counter(doi for action in plan["actions"]
                      if (doi := doi_reference(action.get("doi") or "")))
    matched = set()
    for item in items:
        doi = doi_reference(item["doi"] or "")
        item["library_actions"] = actions[doi] if doi else 0
        if doi and actions[doi]:
            matched.add(doi)
    return {
        "mode": plan["mode"], "sha256": plan["sha256"],
        "matched_papers": len(matched), "matched_actions": sum(actions[d] for d in matched),
        "total_actions": len(plan["actions"]),
    }
