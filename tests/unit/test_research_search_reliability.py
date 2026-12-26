"""A broken provider response must not become a reusable empty search."""

import json
from dataclasses import replace

import pytest

from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.comparison import compare_research
from acquire_research_papers.research.state import research_candidate_id, write_json
from acquire_research_papers.research.workflow import (
    ResearchDiscoverer, ResearchWorkflow, ScopedSearcher,
)


BRIEF = {"schema_version": 1, "mode": "research", "question_type": "related-work",
         "research_question": "Planning", "analysis": {"graph_seed_limit": 0}}


def paper(key):
    return CandidateMetadata(key, "Paper " + key, 2025, "Venue", .8, True, ("title",),
                             doi="10.1000/" + key)


@pytest.mark.parametrize("bad", [{}, "", b"", {"private-response": "text"}, [None]])
@pytest.mark.parametrize("graph", [False, True])
def test_invalid_response_retries_only_the_failed_request(tmp_path, bad, graph):
    responses = iter((bad, [paper("recovered")]))
    a, b, c = (tmp_path / name for name in "abc")
    brief = BRIEF
    searchers = [ScopedSearcher("working", lambda *args: [paper("a")])]
    expanders = []
    if graph:
        brief = {**BRIEF, "analysis": {"graph_seed_limit": 1}}
        expanders.append(lambda seed, direction, n: next(responses) if direction == "related" else [])
    else:
        searchers.append(ScopedSearcher("flaky", lambda *args: next(responses)))
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(searchers, graph_expanders=expanders))
    first = workflow.run(brief, a)
    assert "provider_failures" in first.saturation_signals
    assert "stable_within_bounds" not in first.saturation_signals
    graph_data = json.loads((a / "citation-graph.json").read_bytes())
    assert "private-response" not in json.dumps(graph_data)
    assert len(graph_data["diagnostics"]) == 1
    assert len(graph_data["completed_requests"]) == (3 if graph else 1)
    second = workflow.run(brief, b, extend=a)
    assert second.follow_up["attempted_requests"] == 1
    assert second.follow_up["added_candidates"] == 1
    assert "provider_failures" not in second.saturation_signals
    third = workflow.run(brief, c, extend=b)
    assert third.follow_up["attempted_requests"] == 0
    comparison = compare_research([a, b, c], include_review=True)
    rounds = comparison["query_trends"]["queries"][0]["rounds"]
    assert [r["status"] for r in rounds] == (
        ["complete", "reused", "reused"] if graph else ["partial", "complete", "reused"])


@pytest.mark.parametrize("bad", [
    None,
    {"private-response": "text"},
    replace(paper("bad"), year="2025"),
    replace(paper("bad"), relevance_score=float("nan")),
    replace(paper("bad"), citation_count=None),
    replace(paper("bad"), keywords=(None,)),
    replace(paper("bad"), source_records=(None,)),
    replace(paper("bad"), source_records={}),
    replace(paper("bad"), provenance={"source": "provider", "issn": {1}}),
    replace(paper("bad"), field_provenance={"title": (None,)}),
    replace(paper("bad"), doi=None, official_url="https://[broken"),
    replace(paper("bad"), title="", doi=None),
])
def test_bad_row_does_not_discard_neighbors_or_contribute_to_ranking(tmp_path, bad):
    good = paper("first"), paper("last")
    responses = iter(([good[0], bad, good[1]], [paper("fixed")]))
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: next(responses)]))
    a, b = tmp_path / "a", tmp_path / "b"
    workflow.run(BRIEF, a)
    data = json.loads((a / "search-saturation.json").read_bytes())
    query, = data["query_activity"]
    assert query["failed"] == 1
    assert query["returned"] == query["new"] == 2
    assert query["ranked_new_ids"] == [research_candidate_id(p) for p in good]
    assert not json.loads((a / "citation-graph.json").read_bytes())["completed_requests"]
    assert b"private-response" not in (a / "research-candidates.jsonl").read_bytes()
    retry = workflow.run(BRIEF, b, extend=a)
    assert retry.follow_up["added_candidates"] == retry.follow_up["attempted_requests"] == 1
    row = compare_research([a, b], include_review=True)["query_trends"]["queries"][0]
    assert row["rounds"][0]["status"] == "partial"
    assert row["rounds"][0]["review"]["ranked"] == 2


def test_all_bad_rows_cannot_claim_zero_yield(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [{}]]))
    workflow.run(BRIEF, a)
    workflow.run(BRIEF, b, extend=a)
    row = compare_research([a, b], include_review=True)["query_trends"]["queries"][0]
    assert row["measured_rounds"] == 0
    assert all(r["status"] == "failed" and r["review"] is None for r in row["rounds"])


@pytest.mark.parametrize("limit", [0, 1])
def test_incomplete_snapshot_cannot_reuse_stray_completions(tmp_path, limit):
    a, b, full = (tmp_path / name for name in ("first", "second", "full"))
    rows = [paper("a"), paper("b")]
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: list(rows)]))
    workflow.run(BRIEF, full)
    if limit == 0:
        rows.clear()
    workflow.run({**BRIEF, "analysis": {**BRIEF["analysis"], "max_candidates": 1}}, a)
    graph = a / "citation-graph.json"
    graph.write_bytes((full / graph.name).read_bytes())
    manifest = a / "research-run.json"
    write_json(manifest, {**json.loads(manifest.read_bytes()), "citation_graph_sha256": sha256_file(graph)})
    rows[:] = [paper("a"), paper("b")]
    retry = workflow.run(BRIEF, b, extend=a)
    assert retry.follow_up["attempted_requests"] == 1
    assert retry.follow_up["added_candidates"] == 2 - limit


@pytest.mark.parametrize("changes", [
    {"signals": None},
    {"signals": ["search_still_growing"], "next_actions": [None]},
])
def test_invalid_prior_measurements_stop_before_contacting_sources(tmp_path, changes):
    calls = []
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([
        lambda q, n: calls.append(q) or [paper("p")],
    ]))
    a, b = tmp_path / "a", tmp_path / "b"
    workflow.run(BRIEF, a)
    path = a / "search-saturation.json"
    write_json(path, {**json.loads(path.read_bytes()), **changes})
    manifest = a / "research-run.json"
    write_json(manifest, {**json.loads(manifest.read_bytes()),
                          "search_saturation_sha256": sha256_file(path)})
    with pytest.raises(ValueError, match="saturation"):
        workflow.run({**BRIEF, "queries": ["added"]}, b, extend=a)
    assert calls == ["Planning"]
    assert not b.exists()
