"""Offline, adjacent comparisons of immutable research discovery snapshots."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from acquire_research_papers.artifacts import sanitize_artifact_value
from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.followup import discovery_hash, request_id
from acquire_research_papers.research.state import read_run_manifest, run_packets
from acquire_research_papers.research.workflow import ResearchDiscoverer


@dataclass(frozen=True)
class Snapshot:
    root: Path
    manifest: dict[str, Any]
    papers: dict[str, dict[str, Any]]
    signals: list[str] | None
    activity: list[dict[str, Any]] | None

    @classmethod
    def load(cls, root: Path, queries: dict[str, str]) -> Snapshot:
        manifest = read_run_manifest(root)
        brief = manifest["brief"]
        for key in ("question_type", "research_question"):
            if not isinstance(brief.get(key), str) or not brief[key].strip():
                raise ValueError(f"missing research {key}")
        packets = run_packets(root, manifest)
        if not isinstance(brief.get("scope", {}), dict):
            raise ValueError("invalid research scope")
        if "follow_up" in manifest and not all(
            name in manifest for name in (
                "research_plan_sha256", "citation_graph_sha256", "search_saturation_sha256"
            )
        ):
            raise ValueError("follow-up requires verified discovery files")
        routes = []
        if "research_plan_sha256" in manifest:
            plan = json.loads((root / "research-plan.json").read_text(encoding="utf8"))
            if not isinstance(plan, dict) or not isinstance(plan.get("queries"), list):
                raise ValueError("invalid research query plan")
            for item in plan["queries"]:
                if not isinstance(item, dict) or not isinstance(item.get("query"), str):
                    raise ValueError("invalid research query")
                route = request_id("route", item["query"])
                queries[route] = item["query"]
                routes.append(route)
        signals = None
        activity = None
        if "search_saturation_sha256" in manifest:
            record = json.loads((root / "search-saturation.json").read_text(encoding="utf8"))
            if not isinstance(record, dict) or record.get("follow_up") != manifest.get("follow_up"):
                raise ValueError("research follow-up does not match search saturation")
            signals = record.get("signals")
            if not isinstance(signals, list) or not all(isinstance(s, str) for s in signals):
                raise ValueError("invalid search saturation signals")
            if "query_activity" in record:
                activity = _activity(record["query_activity"], routes)
        return cls(root, manifest, {p["candidate_id"]: p["candidate"] for p in packets},
                   signals, activity)


def _activity(rows: object, routes: list[str]) -> list[dict[str, Any]]:
    """Bind each measurement to this run's plan, including fully reused queries."""
    error = "invalid research query activity"
    if not isinstance(rows, list) or len(rows) != len(routes) or len(routes) != len(set(routes)):
        raise ValueError(error)
    checked = []
    for row, route in zip(rows, routes, strict=True):
        if not isinstance(row, dict) or row.get("route_id") != route:
            raise ValueError(error)
        counts: dict[str, int] = {}
        for name in ("attempted", "reused", "failed", "rows_per_query"):
            count = row.get(name)
            if type(count) is not int or count < 0:
                raise ValueError(error)
            counts[name] = count
        attempted, failed = counts["attempted"], counts["failed"]
        if failed > attempted or not counts["rows_per_query"]:
            raise ValueError(error)
        returned, new = row.get("returned"), row.get("new")
        if attempted:
            if type(returned) is not int or type(new) is not int or not 0 <= new <= returned:
                raise ValueError(error)
            # An identity conflict may leave usable rows even if every request
            # has to be retried. Preserve the partial observation in that case.
            status = ("complete" if not failed else
                      "failed" if failed == attempted and not returned else "partial")
        else:
            if returned is not None or new is not None:
                raise ValueError(error)
            status = "reused" if counts["reused"] else "unavailable"
        checked.append({"route_id": route, **counts, "returned": returned,
                        "new": new, "status": status})
    return checked


def _query_trends(
    runs: list[list[dict[str, Any]] | None], queries: dict[str, str],
) -> dict[str, Any]:
    """Sum per-round observations before ranking. Never infer yield from retained papers."""
    unknown = []
    grouped: dict[str, dict[str, Any]] = {}
    for index, activity in enumerate(runs, 1):
        if activity is None:
            unknown.append(index)
            continue
        for entry in activity:
            key = entry["route_id"]
            row = grouped.setdefault(key, {
                "route_id": key, "query": queries[key], "measured_rounds": 0,
                "rounds_with_new": 0, "new": 0, "rounds": [],
            })
            row["rounds"].append({"run": index, **{k: v for k, v in entry.items()
                                                   if k != "route_id"}})
            if entry["status"] in {"complete", "partial"}:
                row["measured_rounds"] += 1
                row["rounds_with_new"] += int(entry["new"] > 0)
                row["new"] += entry["new"]
    return {"unmeasured_runs": unknown, "queries": list(grouped.values())}


def _routes(paper: dict[str, Any]) -> set[tuple[str, ...]]:
    provenance = paper.get("provenance", {})
    if not isinstance(provenance, dict):
        raise ValueError("invalid research provenance")
    # Pre-0.18 candidates only identify the pass. Follow-ups preserve those labels
    # alongside new route hashes. Never infer a specific query from a pass name.
    routes = provenance.get("query_routes", provenance.get("query_passes", []))
    paths = provenance.get("graph_paths", [])
    if not isinstance(routes, list) or not isinstance(paths, list) or not all(
        isinstance(key, str) and key for key in routes
    ):
        raise ValueError("invalid research routes")
    result: set[tuple[str, ...]] = {("query", key) for key in routes}
    for path in paths:
        if not isinstance(path, dict) or not all(
            isinstance(path.get(k), str) and path[k] for k in ("seed", "direction", "provider")
        ):
            raise ValueError("invalid research graph path")
        result.add(("graph", path["seed"], path["direction"], path["provider"]))
    return result


def _describe(route: tuple[str, ...], queries: dict[str, str]) -> dict[str, str]:
    if route[0] == "graph":
        return dict(zip(("kind", "seed", "direction", "provider"), route, strict=True))
    key = route[1]
    if key in queries:
        return {"kind": "query", "query": queries[key], "route_id": key}
    if len(key) == 64:
        return {"kind": "query", "route_id": key}
    return {"kind": "pass", "pass": key}


def _sources(paper: dict[str, Any]) -> set[str]:
    records = paper.get("source_records", [])
    fields = paper.get("field_provenance", {})
    if not isinstance(records, list) or not isinstance(fields, dict):
        raise ValueError("invalid research source records")
    sources = set()
    for record in [paper.get("provenance", {}), *records]:
        if not isinstance(record, dict):
            raise ValueError("invalid research source record")
        source = record.get("source")
        if isinstance(source, str) and source:
            sources.add(source)
    for values in fields.values():
        if not isinstance(values, list) or not all(isinstance(s, str) for s in values):
            raise ValueError("invalid research field provenance")
        sources.update(values)
    return sources


def _step(before: Snapshot, after: Snapshot, queries: dict[str, str]) -> dict[str, Any]:
    old, new = before.manifest, after.manifest
    for key in ("question_type", "research_question"):
        if old["brief"][key] != new["brief"][key]:
            raise ValueError(f"comparison requires the same {key}")
    link = new.get("follow_up")
    if (not isinstance(link, dict) or link.get("parent_brief_sha256") != old["brief_sha256"]
            or link.get("parent_candidates_sha256") != old["candidates_sha256"]
            or link.get("parent_candidates") != len(before.papers)):
        raise ValueError("supply consecutive research snapshots in --extend order")

    lineage = "brief_and_candidates_only"
    if "parent_discovery_sha256" in link:
        if link["parent_discovery_sha256"] != discovery_hash(old):
            raise ValueError("parent discovery SHA-256 mismatch, check the --run order")
        lineage = "discovery_hashes"

    old_rank = {key: i for i, key in enumerate(before.papers, 1)}
    new_rank = {key: i for i, key in enumerate(after.papers, 1)}
    rows: dict[str, list[dict[str, Any]]] = {"added": [], "removed": [], "changed": []}
    limited = False
    reranked = routes_changed = sources_changed = metadata_changed = 0
    # Dict union iterates current papers in their saved order, then departed
    # papers in the previous order. Ranks come from the separate maps.
    for key in new_rank | old_rank:
        prior = before.papers.get(key, {})
        current = after.papers.get(key, {})
        a, b = _routes(prior), _routes(current)
        old_sources, new_sources = _sources(prior), _sources(current)
        limited |= any(route[0] == "query" and route[1] not in queries for route in a | b)
        both = key in old_rank and key in new_rank
        fields = sorted(
            field for field in prior.keys() | current.keys()
            if field not in {"provenance", "source_records", "field_provenance"}
            and prior.get(field) != current.get(field)
        ) if both else []
        if both:
            moved = old_rank[key] != new_rank[key]
            reranked += int(moved)
            routes_changed += int(a != b)
            sources_changed += int(old_sources != new_sources)
            metadata_changed += int(bool(fields))
            if not (moved or fields or a != b or old_sources != new_sources):
                continue
        paper = current or prior
        row = {
            "candidate_id": key, "title": paper["title"], "doi": paper.get("doi"),
            "year": paper["year"], "before_rank": old_rank.get(key),
            "after_rank": new_rank.get(key), "changed_fields": fields,
            "sources_added": sorted(new_sources - old_sources),
            "sources_removed": sorted(old_sources - new_sources),
            "routes_added": [_describe(r, queries) for r in sorted(b - a)],
            "routes_removed": [_describe(r, queries) for r in sorted(a - b)],
        }
        if not current:
            in_scope = ResearchDiscoverer.in_scope(
                CandidateMetadata.from_dict(prior), new["brief"].get("scope", {}))
            row["reason"] = "dropped_by_limit" if in_scope else "outside_scope"
            rows["removed"].append(row)
        elif not prior:
            rows["added"].append(row)
        else:
            rows["changed"].append(row)

    retained = len(new_rank) - len(rows["added"])
    return {
        **rows, "counts": {"added": len(rows["added"]), "removed": len(rows["removed"]),
                           "retained": retained, "reranked": reranked,
                           "routes_changed": routes_changed,
                           "sources_changed": sources_changed,
                           "metadata_changed": metadata_changed,
                           "unchanged": retained - len(rows["changed"])},
        "from_run": str(before.root), "to_run": str(after.root), "lineage": lineage,
        "signals_before": before.signals, "signals_after": after.signals,
        "limited_route_detail": limited,
    }


def compare_research(roots: Sequence[Path]) -> dict[str, Any]:
    if len(roots) < 2:
        raise ValueError("compare research requires at least two --run directories")
    queries: dict[str, str] = {}
    steps = []
    seen: set[tuple[int, int] | Path] = set()
    previous = None
    activity = []
    for root in roots:
        root = root.resolve()
        info = root.stat()
        identity = (info.st_dev, info.st_ino) if info.st_ino else root
        if identity in seen:
            raise ValueError("each --run must name a different snapshot")
        seen.add(identity)
        current = Snapshot.load(root, queries)
        activity.append(current.activity)
        if previous is not None:
            steps.append(_step(previous, current, queries))
        previous = current
    return sanitize_artifact_value({"schema_version": 1, "status": "compared", "steps": steps,
                                    "query_trends": _query_trends(activity, queries)})
