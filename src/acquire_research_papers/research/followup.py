"""Immutable inputs for a follow-up discovery. Review decisions never carry over."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from acquire_research_papers.artifacts import sha256_bytes
from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.state import canonical_json, read_run_manifest, run_packets


def discovery_hash(manifest: Mapping[str, Any]) -> str:
    """Bind the immutable discovery inputs, including any earlier link in saturation.

    Review, acquisition and evidence updates leave these fields unchanged.
    """
    return sha256_bytes(canonical_json({
        key: manifest.get(key)
        for key in ("brief_sha256", "candidates_sha256", "research_plan_sha256",
                    "citation_graph_sha256", "search_saturation_sha256")
    }))


def request_id(*parts: object) -> str:
    """Bind work to its provider, scope, query or graph direction, and requested depth."""
    return sha256_bytes(canonical_json(parts))


@dataclass(frozen=True)
class PriorDiscovery:
    candidates: tuple[CandidateMetadata, ...]
    completed: frozenset[str]
    brief_hash: str
    candidates_hash: str
    discovery_hash: str
    saturation: dict[str, Any] | None

    @classmethod
    def load(cls, root: Path, brief: dict[str, Any]) -> PriorDiscovery:
        manifest = read_run_manifest(root)
        previous = manifest["brief"]
        for key in ("question_type", "research_question"):
            if previous.get(key) != brief.get(key):
                raise ValueError(f"follow-up requires the same {key}")
        packets = run_packets(root, manifest)
        # Old runs have no verified request history. Keep their candidates but repeat
        # the calls. Truncated runs likewise cannot vouch for the discarded results.
        completed: frozenset[str] = frozenset()
        if "citation_graph_sha256" in manifest:
            graph = json.loads((root / "citation-graph.json").read_text(encoding="utf-8"))
            if not isinstance(graph, dict):
                raise ValueError("invalid research graph")
            calls = graph.get("completed_requests", [])
            if not isinstance(calls, list) or not all(isinstance(k, str) for k in calls):
                raise ValueError("invalid research request history")
            if packets:
                completed = frozenset(calls)
        saturation = None
        if "search_saturation_sha256" in manifest and (
            brief.get("scope", {}) == previous.get("scope", {})
        ):
            saturation = json.loads((root / "search-saturation.json").read_text(encoding="utf-8"))
            if not isinstance(saturation, dict):
                raise ValueError("invalid search saturation record")
            signals = saturation.get("signals")
            actions = saturation.get("next_actions", [])
            if (not isinstance(signals, list) or not all(isinstance(v, str) for v in signals)
                    or not isinstance(actions, list) or not all(
                        isinstance(item, dict) and isinstance(item.get("action"), str)
                        and isinstance(item.get("reason"), str) for item in actions
                    )):
                raise ValueError("invalid search saturation record")
            if "candidate_limit_reached" in signals:
                completed = frozenset()
        return cls(tuple(CandidateMetadata.from_dict(p["candidate"]) for p in packets),
                   completed, manifest["brief_sha256"], manifest["candidates_sha256"],
                   discovery_hash(manifest), saturation)
