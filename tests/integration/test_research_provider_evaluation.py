"""Compare actual keyword and graph calls independently of merged field provenance."""
import json
from dataclasses import replace

import pytest

from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.cli import run_cli
from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.comparison import compare_research
from acquire_research_papers.research.state import research_candidate_id, write_json
from acquire_research_papers.research.workflow import (
    ResearchDiscoverer, ResearchWorkflow, ScopedSearcher,
)


BRIEF = {"schema_version": 1, "mode": "research", "question_type": "related-work",
         "research_question": "Forest maps", "analysis": {"graph_seed_limit": 0}}
LABELS = {"schema_version": 1, "question_type": "related-work", "research_question": "Forest maps",
          "labels": [{"doi": "10.1000/lidar", "relevant": True},
                     {"doi": "10.1000/radar", "relevant": True},
                     {"doi": "10.1000/absent", "relevant": True},
                     {"doi": "10.1000/maps", "relevant": False}]}


def paper(key, score=.8):
    return CandidateMetadata(key, "Study " + key, 2025, "Journal", score, True, ("title",),
                             doi="10.1000/" + key, provenance={"source": "metadata"})


def run_pair(root, *searchers, graph=(), brief=BRIEF, next_brief=None):
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(searchers, graph_expanders=graph))
    a, b, labels = root / "a", root / "b", root / "labels.json"
    workflow.run(brief, a)
    workflow.run(next_brief or brief, b, extend=a)
    write_json(labels, LABELS)
    return a, b, labels


def test_distinct_live_results_and_merged_ranking_use_separate_denominators(tmp_path, capsys):
    shared = paper("lidar", .95)
    a, b, labels = run_pair(
        tmp_path,
        ScopedSearcher("crossref", lambda *_: [
            shared, replace(shared, doi="10.1000/LIDAR"), paper("maps", .9),
            replace(paper("absent"), year=2020)]),
        ScopedSearcher("openalex", lambda *_: [
            shared, replace(paper("radar"), title="PRIVATE unranked title"), paper("unknown")]),
        brief={**BRIEF, "synonyms": ["Canopy"], "scope": {"years": [2025]},
               "analysis": {"graph_seed_limit": 0, "max_candidates": 2}},
        next_brief=BRIEF,
    )
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}
    assert run_cli(["compare", "research", "--labels", str(labels),
                    "--run", str(a), "--run", str(b)]) == 0
    assert {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")} == before
    output = capsys.readouterr().out
    # The title is visible in the second ranking, but excluded from the scores.
    assert "PRIVATE" not in json.dumps(json.loads(output)["evaluation"])
    assert "candidate_ids" not in output
    assert b"PRIVATE" not in (a / "search-saturation.json").read_bytes()
    first, second = json.loads(output)["evaluation"]["runs"]
    assert first["candidates"] == 2 and first["relevant"] == 1
    assert [s["source"] for s in first["sources"]] == ["metadata"]
    crossref, openalex = first["providers"]
    assert [p["provider"] for p in first["providers"]] == ["crossref", "openalex"]
    assert all(p["attempted"] == 2 and p["kind"] == "keyword" for p in first["providers"])
    assert crossref["returned"] == crossref["ranked"] == 2
    assert crossref["evaluation"]["precision"] == .5
    assert crossref["evaluation"]["recall"] == 1 / 3
    assert openalex["returned"] == 3 and openalex["ranked"] == 1
    assert openalex["dropped_by_limit"] == 2
    assert openalex["evaluation"] == {
        "relevant": 2, "irrelevant": 0, "unjudged": 1, "missed": 1,
        "precision": 1, "recall": 2 / 3, "judged_fraction": 2 / 3,
    }
    assert openalex["ranked_evaluation"]["recall"] == 1 / 3
    assert second["providers"][1]["ranked_evaluation"]["recall"] == 2 / 3


def test_inherited_metadata_and_cached_requests_are_not_provider_hits(tmp_path):
    def search(query, *_):
        return [paper("lidar")] if query == "Forest maps" else [paper("maps")]

    a, b, labels = run_pair(tmp_path, ScopedSearcher("crossref", search),
                            next_brief={**BRIEF, "synonyms": ["Canopy"]})
    snapshots = compare_research([a, b], labels_path=labels)["evaluation"]["runs"]
    row, = snapshots[1]["providers"]
    assert row["attempted"] == row["reused"] == row["returned"] == row["ranked"] == 1
    assert row["status"] == "complete" and row["evaluation"]["relevant"] == 0
    assert snapshots[1]["relevant"] == 1


def test_failed_partial_empty_and_reused_requests_are_distinguishable(tmp_path):
    def fail(*_):
        raise TimeoutError("PRIVATE")

    a, b, labels = run_pair(tmp_path,
                            ScopedSearcher("broken", fail),
                            ScopedSearcher("empty", lambda *_: []),
                            ScopedSearcher("partial", lambda *_: [paper("unknown"), None]))
    first, second = compare_research([a, b], labels_path=labels)["evaluation"]["runs"]
    broken, empty, partial = first["providers"]
    assert broken["status"] == "failed" and broken["failed"] == 1
    assert broken["returned"] is broken["ranked"] is broken["evaluation"] is None
    assert empty["status"] == "complete" and empty["returned"] == 0
    assert empty["evaluation"]["precision"] is None and empty["evaluation"]["recall"] == 0
    assert partial["status"] == "partial" and partial["returned"] == 1
    assert partial["evaluation"]["precision"] is None and partial["evaluation"]["unjudged"] == 1
    cached = second["providers"][1]
    assert cached["status"] == "reused" and cached["reused"] == 1
    assert cached["returned"] is cached["ranked_evaluation"] is None


def test_keyword_and_graph_are_distinct_even_for_the_same_service(tmp_path):
    class Graph:
        graph_provider_id = "openalex"

        def expand(self, seed, direction, n):
            return [paper("radar"), paper("lidar")]

    a, b, labels = run_pair(tmp_path,
                            ScopedSearcher("openalex", lambda *_: [paper("lidar")]),
                            graph=[Graph().expand], brief={**BRIEF, "seed_papers": ["10.1000/seed"],
                                                           "analysis": {"graph_seed_limit": 1}})
    first, second = compare_research([a, b], labels_path=labels)["evaluation"]["runs"]
    rows = {r["kind"]: r for r in first["providers"]}
    assert set(rows) == {"keyword", "graph"}
    assert rows["keyword"]["evaluation"]["relevant"] == 1
    assert rows["graph"]["attempted"] == 3 and rows["graph"]["evaluation"]["relevant"] == 2
    assert first["relevant"] == 2
    assert all(r["status"] == "reused" for r in second["providers"])


def test_doi_less_candidate_and_no_positive_labels(tmp_path):
    item = replace(paper("alias"), doi=None)
    a, b, labels = run_pair(tmp_path, lambda *_: [item])
    write_json(labels, {**LABELS, "labels": [
        {"candidate_id": research_candidate_id(item), "relevant": False}]})
    row, = compare_research([a, b], labels_path=labels)["evaluation"]["runs"][0]["providers"]
    assert row["evaluation"]["recall"] is None and row["evaluation"]["precision"] == 0


def test_no_requests_and_prior_versions_have_distinct_missing_data(tmp_path):
    a, b, labels = run_pair(tmp_path)
    path = b / "search-saturation.json"
    saved = json.loads(path.read_bytes())
    saved.pop("provider_activity")
    refresh(b, saved)
    first, second = compare_research([a, b], labels_path=labels)["evaluation"]["runs"]
    assert first["providers"] == []
    assert second["providers"] is None


def refresh(root, record):
    path = root / "search-saturation.json"
    write_json(path, record)
    manifest = root / "research-run.json"
    write_json(manifest, {**json.loads(manifest.read_bytes()),
                          "search_saturation_sha256": sha256_file(path)})


@pytest.mark.parametrize("issue", [
    "invalid_id", "unknown_id", "duplicate_id", "duplicate_service", "bad_count",
    "wrong_counts", "invalid_provider", "reused_hits", "bad_kind", "missing_provider",
    "missing_hit",
])
def test_inconsistent_provider_activity_does_not_produce_scores(tmp_path, issue):
    a, b, labels = run_pair(tmp_path, ScopedSearcher("crossref", lambda q, *_: [
        paper("lidar") if q == "Forest maps" else paper("radar")]),
                            next_brief={**BRIEF, "synonyms": ["Canopy"]})
    record = json.loads((b / "search-saturation.json").read_bytes())
    entries = record["provider_activity"]
    row, = entries
    if issue == "duplicate_id":
        row["candidate_ids"] *= 2
    elif issue == "duplicate_service":
        entries.append(row)
    elif issue == "missing_provider":
        entries.clear()
    else:
        row.update({
            "invalid_id": {"candidate_ids": ["PRIVATE"]},
            "missing_hit": {"candidate_ids": [research_candidate_id(paper("lidar"))]},
            "unknown_id": {"candidate_ids": ["f" * 24]},
            "bad_count": {"attempted": True},
            "wrong_counts": {"failed": 1},
            "invalid_provider": {"provider": "PRIVATE?token=invalid"},
            "reused_hits": {"attempted": 0},
            "bad_kind": {"kind": "other"},
        }[issue])
    refresh(b, record)
    assert "evaluation" not in compare_research([a, b])
    with pytest.raises(ValueError, match="provider activity") as failure:
        compare_research([a, b], labels_path=labels)
    assert "PRIVATE" not in str(failure.value)
