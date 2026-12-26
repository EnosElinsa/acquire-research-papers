"""Per-query measurements from verified search plans and saturation records."""
import json

import pytest

from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.comparison import compare_research
from acquire_research_papers.research.state import write_json
from acquire_research_papers.research.workflow import ResearchDiscoverer, ResearchWorkflow

BRIEF = {"schema_version": 1, "mode": "research", "question_type": "related-work",
         "research_question": "Planning", "analysis": {"graph_seed_limit": 0}}


def paper(key):
    return CandidateMetadata(key, key, 2024, "Venue", 0.8, True, ("title",), doi=f"10.1000/{key}")


def test_count_only_executed_queries_and_keep_same_kind_distinct(tmp_path):
    def search(q, n):
        return [paper("common"), paper(q + str(n))] if q != "none" else []
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([search]))
    a, b, c = (tmp_path / name for name in "abc")
    brief = {**BRIEF, "synonyms": ["routes", "none"]}
    workflow.run(brief, a)
    workflow.run(brief, b, extend=a)
    workflow.run({**brief, "analysis": {**brief["analysis"], "rows_per_query": 40}},
                 c, extend=b)
    result = compare_research([a, b, c])["query_trends"]
    assert result["unmeasured_runs"] == []
    rows = {row["query"]: row for row in result["queries"]}
    assert set(rows) == {"Planning", "routes", "none"}
    assert rows["Planning"]["rounds_with_new"] == 2
    assert rows["Planning"]["new"] == 3
    assert rows["routes"]["new"] == 2
    assert rows["none"]["new"] == 0
    for row in rows.values():
        assert row["measured_rounds"] == 2
        assert [r["run"] for r in row["rounds"]] == [1, 2, 3]
        assert row["rounds"][1]["status"] == "reused"
        assert row["rounds"][1]["new"] is None
        assert row["rounds"][2]["attempted"] == 1
        assert row["rounds"][2]["rows_per_query"] == 40
    assert rows["none"]["rounds"][0]["new"] == 0
    assert rows["none"]["rounds"][0]["status"] == "complete"


def test_distinguish_failed_partial_retry_and_absent_queries(tmp_path):
    def ok(q, n):
        return [paper(q)]
    count = 0
    def flaky(q, n):
        nonlocal count
        count += 1
        if count == 1:
            raise RuntimeError("do not disclose")
        return [paper("retry")]
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([ok, flaky]))
    a, b = tmp_path / "a", tmp_path / "b"
    workflow.run(BRIEF, a)
    workflow.run({**BRIEF, "synonyms": ["extra"]}, b, extend=a)
    rows = compare_research([a, b])["query_trends"]["queries"]
    assert "do not disclose" not in json.dumps(rows)
    first, retry = rows[0]["rounds"]
    assert first["status"] == "partial" and first["failed"] == 1 and first["new"] == 1
    assert retry["reused"] == retry["attempted"] == 1
    assert retry["new"] == 1
    assert len(rows[1]["rounds"]) == 1 and rows[1]["rounds"][0]["run"] == 2

    def fail(q, n):
        raise RuntimeError("offline")
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([fail]))
    c = tmp_path / "c"
    workflow.run(BRIEF, c, extend=b)
    row = compare_research([a, b, c])["query_trends"]["queries"][0]
    assert row["rounds"][-1]["status"] == "failed"
    assert row["measured_rounds"] == 2


@pytest.mark.parametrize("mode", ["legacy", "bad_route", "bad_count", "duplicate", "missing"])
def test_legacy_snapshots_and_inconsistent_measurements(tmp_path, mode):
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("a")]]))
    a, b = tmp_path / "a", tmp_path / "b"
    workflow.run(BRIEF, a)
    path = a / "search-saturation.json"
    record = json.loads(path.read_bytes())
    metrics = record["query_activity"]
    if mode == "legacy":
        del record["query_activity"]
    elif mode == "bad_route":
        metrics[0]["route_id"] = "0" * 64
    elif mode == "bad_count":
        metrics[0]["new"] = True
    elif mode == "duplicate":
        metrics.extend(metrics)
    else:
        metrics.clear()
    write_json(path, record)
    manifest = a / "research-run.json"
    write_json(manifest, {**json.loads(manifest.read_bytes()),
                          "search_saturation_sha256": sha256_file(path)})
    workflow.run(BRIEF, b, extend=a)
    if mode != "legacy":
        with pytest.raises(ValueError, match="query activity"):
            compare_research([a, b])
        return
    result = compare_research([a, b])["query_trends"]
    assert result["unmeasured_runs"] == [1]
    assert result["queries"][0]["measured_rounds"] == 0
    assert result["queries"][0]["rounds"][0]["run"] == 2


def test_measure_before_ranking_and_distinguish_absent_sources(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    first = ResearchDiscoverer([lambda q, n: [paper("a"), paper("b")]], maximum=1)
    ResearchWorkflow(discoverer=first).run(BRIEF, a)
    ResearchWorkflow(discoverer=ResearchDiscoverer([])).run(BRIEF, b, extend=a)
    row = compare_research([a, b])["query_trends"]["queries"][0]
    assert row["measured_rounds"] == 1 and row["new"] == 2
    measured, unavailable = row["rounds"]
    assert measured["returned"] == 2
    assert unavailable["status"] == "unavailable" and unavailable["new"] is None
    assert len((a / "research-candidates.jsonl").read_bytes().splitlines()) == 1
