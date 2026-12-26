"""Offline evaluation of saved rankings against independent local labels."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from acquire_research_papers.artifacts import sha256_bytes
from acquire_research_papers.contracts import validate_contract
from acquire_research_papers.models import normalize_doi
from acquire_research_papers.research.state import research_identity_id

if TYPE_CHECKING:
    from acquire_research_papers.research.comparison import Snapshot


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field in research labels")
    return result


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


@dataclass(frozen=True)
class ResearchLabels:
    digest: str
    question_type: str
    research_question: str
    positives: set[str]
    negatives: set[str]

    @classmethod
    def load(cls, path: Path) -> ResearchLabels:
        try:
            raw = path.read_bytes()
            data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("could not read --labels as a UTF-8 JSON file") from exc
        validate_contract(data, "research-labels.schema.json")
        if type(data["schema_version"]) is not int:
            raise ValueError("invalid research label schema version")
        positives: set[str] = set()
        negatives: set[str] = set()
        for index, label in enumerate(data["labels"], 1):
            if "doi" in label:
                doi = normalize_doi(label["doi"])
                key = research_identity_id(f"doi:{doi}")
            else:
                key = label["candidate_id"]
            if key in positives or key in negatives:
                raise ValueError(f"duplicate paper in research labels at entry {index}")
            (positives if label["relevant"] else negatives).add(key)
        return cls(sha256_bytes(raw), data["question_type"], data["research_question"],
                   positives, negatives)

    def counts(self, ids: set[str]) -> dict[str, int]:
        relevant = len(ids & self.positives)
        irrelevant = len(ids & self.negatives)
        return {"relevant": relevant, "irrelevant": irrelevant,
                "unjudged": len(ids) - relevant - irrelevant}

    def metrics(self, ids: set[str]) -> dict[str, Any]:
        counts = self.counts(ids)
        hits = counts["relevant"]
        judged = hits + counts["irrelevant"]
        return {**counts, "missed": len(self.positives) - hits,
                "judged_fraction": _rate(judged, len(ids)), "precision": _rate(hits, judged),
                "recall": _rate(hits, len(self.positives))}

    def measure_providers(
        self, record: dict[str, Any], ranked: set[str], queries: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]]:
        """Score in-scope hits from live requests, before and after the shared cutoff."""
        entries = record["provider_activity"]
        error = "invalid research provider activity"
        if not isinstance(entries, list):
            raise ValueError(error)
        seen: set[tuple[str, str]] = set()
        observed: dict[str, set[str]] = {"keyword": set(), "graph": set()}
        rows = []
        truncated = "candidate_limit_reached" in record["signals"]
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(error)
            kind, provider = entry.get("kind"), entry.get("provider")
            if (kind not in ("keyword", "graph") or not isinstance(provider, str)
                    or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", provider)
                    or (kind, provider) in seen):
                raise ValueError(error)
            seen.add((kind, provider))
            if not all(type(entry.get(k)) is int and entry[k] >= 0
                       for k in ("attempted", "reused", "failed")):
                raise ValueError(error)
            attempted, reused, failed = entry["attempted"], entry["reused"], entry["failed"]
            if failed > attempted or not (attempted or reused):
                raise ValueError(error)
            ids = entry.get("candidate_ids")
            if (not isinstance(ids, list) or (ids and not attempted)
                    or not all(isinstance(k, str) and re.fullmatch("[0-9a-f]{24}", k) for k in ids)):
                raise ValueError(error)
            hits = set(ids)
            retained = hits & ranked
            if len(ids) != len(hits) or (not truncated and retained != hits):
                raise ValueError(error)
            observed[kind].update(hits)
            status = ("reused" if not attempted else "complete" if not failed else
                      "failed" if failed == attempted and not hits else "partial")
            measured = status in {"complete", "partial"}
            rows.append({
                "kind": kind, "provider": provider, "status": status,
                "attempted": attempted, "reused": reused, "failed": failed,
                "returned": len(hits) if measured else None,
                "ranked": len(retained) if measured else None,
                "dropped_by_limit": len(hits) - len(retained) if measured else None,
                "evaluation": self.metrics(hits) if measured else None,
                "ranked_evaluation": self.metrics(retained) if measured else None,
            })
        if queries is not None:
            keyword = [row for row in rows if row["kind"] == "keyword"]
            for field in ("attempted", "reused", "failed"):
                if sum(row[field] for row in keyword) != sum(q[field] for q in queries):
                    raise ValueError(error)
            # The union may overlap across queries. It must include every first
            # hit, and cannot exceed the sum of distinct returns per query.
            if not (sum(q["new"] or 0 for q in queries) <= len(observed["keyword"])
                    <= sum(q["returned"] or 0 for q in queries)):
                raise ValueError(error)
            for query in record["query_activity"]:
                if not observed["keyword"].issuperset(query.get("ranked_new_ids", [])):
                    raise ValueError(error)
        if "follow_up" in record:
            if not isinstance(record["follow_up"], dict):
                raise ValueError(error)
            for field in ("attempted", "reused"):
                if sum(row[field] for row in rows) != record["follow_up"].get(field + "_requests"):
                    raise ValueError(error)
        elif not ranked.issubset(observed["keyword"] | observed["graph"]):
            raise ValueError(error)
        return rows

    def measure(self, snapshot: Snapshot, index: int) -> dict[str, Any]:
        brief = snapshot.manifest["brief"]
        if (brief["question_type"] != self.question_type
                or brief["research_question"] != self.research_question):
            raise ValueError("--labels requires the same question_type and research_question")
        papers = snapshot.papers
        missing = set()
        for key, paper in papers.items():
            abstract = paper.get("abstract")
            if abstract is not None and not isinstance(abstract, str):
                raise ValueError("invalid abstract in research snapshot")
            if not abstract or not abstract.strip():
                missing.add(key)

        def ranking(ids: set[str]) -> dict[str, Any]:
            return {"candidates": len(ids), **self.metrics(ids),
                    "missing_abstract_rate": _rate(len(ids & missing), len(ids))}

        # A merged record can have several sources. Measure each subset against
        # the same labels and never sum source rows to obtain a run total.
        groups = snapshot.source_groups()
        result = {"run": index, **ranking(set(papers)), "providers": snapshot.providers, "sources": [
            {"source": source, **ranking(groups[source])}
            for source in sorted(groups, key=lambda name: name or "")
        ]}
        review = snapshot.review
        if review is not None:
            result["selection"] = ranking(review.included) if review.status == "frozen" else None
            assessed = self.counts(review.included | review.excluded)
            judged = assessed["relevant"] + assessed["irrelevant"]
            disagreements = len(review.included & self.negatives) + len(review.excluded & self.positives)
            result["review_comparison"] = {
                "judged_decisions": judged, "disagreements": disagreements,
                "disagreement_rate": _rate(disagreements, judged),
            }
        return result

    def changes(self, before: Snapshot, after: Snapshot, seen: set[str]) -> dict[str, Any]:
        """First seen refers only to rankings supplied in this comparison."""
        old = self.positives.intersection(before.papers)
        new = self.positives.intersection(after.papers)
        return {
            "relevant_added": len(new - old), "relevant_removed": len(old - new),
            "relevant_first_seen": len(new - seen),
            "scope_changed": before.manifest["brief"].get("scope", {})
            != after.manifest["brief"].get("scope", {}),
        }
