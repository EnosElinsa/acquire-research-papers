"""Offline checks of provider responses through research discovery and extension."""
from __future__ import annotations

from pathlib import Path

import pytest

from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.discovery.crossref import CrossrefClient
from acquire_research_papers.discovery.openalex import OpenAlexClient
from acquire_research_papers.discovery.semantic_scholar import (
    SemanticScholarClient,
    SemanticScholarRequestPacer,
)
from acquire_research_papers.research.followup import PriorDiscovery, request_id
from acquire_research_papers.research.planner import ResearchPlanner
from acquire_research_papers.research.workflow import (
    ResearchDiscoverer,
    ResearchWorkflow,
    ScopedSearcher,
    scope_request,
)

BRIEF = {"schema_version": 1, "mode": "research", "question_type": "related-work",
         "research_question": "Planning", "analysis": {"graph_seed_limit": 0}}
JOURNAL = "IEEE Transactions on Robotics"


class Responses:
    def __init__(self, *payloads):
        self.payloads = iter(payloads)

    def get(self, url, headers=None):
        return self

    def post_json(self, url, payload, headers=None):
        return self

    def json(self):
        return next(self.payloads)


def semantic(*payloads):
    pacer = SemanticScholarRequestPacer(minimum_interval_seconds=0)
    return SemanticScholarClient(client=Responses(*payloads), request_pacer=pacer)


def test_openalex_issns_are_kept_for_scope_checks_and_followups(tmp_path):
    def record(key, **source):
        return {"id": key, "title": key, "publication_year": 2025,
                "primary_location": {"source": source}}

    provider = OpenAlexClient(client=Responses({"results": [
        record("W1", display_name="IEEE Trans. Robot.", issn=[None, "1552-3098", "bogus"],
               issn_l="1552-3098"),
        record("W2", issn=None, issn_l="1552-3098"),
        record("W3", display_name=JOURNAL, issn=["1234-5678"]),
        record("W4", issn="1552-3098", issn_l=42),
    ]}), api_key="fixture")
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [ScopedSearcher("openalex", provider.filtered_search)]))
    brief = {**BRIEF, "scope": {"venues": ["1552-3098"]}}
    workflow.run(brief, tmp_path / "first")
    result = workflow.run(brief, tmp_path / "second", extend=tmp_path / "first")
    assert result.follow_up["reused_requests"] == 1
    assert result.follow_up["retained_candidates"] == 2


@pytest.mark.parametrize(("venues", "name", "issns", "expected"), [
    (["1552-3098"], JOURNAL, [], True),
    (["1552-3098"], JOURNAL, ["1941-0468"], False),
    (["1552-3098"], "T-RO", [], False),
    (["T-RO"], JOURNAL, ["1941-0468"], True),
    (["T-RO"], JOURNAL, ["9876-5432"], False),
    (["9876-5432"], JOURNAL, [], False),
    (["9876-5432"], "", ["9876-5432"], True),
    (["1552-3098", "Other"], "Other", ["9999-9999"], True),
    (["1552-3098", "Other"], JOURNAL, [], True),
])
def test_venue_scopes(venues, name, issns, expected):
    paper = CandidateMetadata("p", "T", 2025, name, 0.5, True, ("title",),
                              source_records=({"issn": issns},))
    assert ResearchDiscoverer.in_scope(paper, {"venues": venues}) is expected


@pytest.mark.parametrize(("first", "second", "old", "new"), [
    ("1063-6692", "2998-4157", "IEEE/ACM Transactions on Networking",
     "IEEE Transactions on Networking"),
    ("2771-3989", "2997-1101", "Field Robotics", "IEEE Transactions on Field Robotics"),
])
def test_a_single_issn_does_not_cover_a_renamed_journal(first, second, old, new):
    for issn, title, other in [(first, old, new), (second, new, old)]:
        scope = {"venues": [issn]}
        assert scope_request(scope).query_filters.venue_names == (title,)
        for name in (title, other):
            paper = CandidateMetadata("p", "T", 2025, name, 0.5, True, ("title",))
            assert ResearchDiscoverer.in_scope(paper, scope) is (name == title)


def test_graph_neighbors_keep_secondary_review_types():
    def item(key):
        return {"paperId": key, "title": key, "year": 2025, "venue": JOURNAL,
                "publicationTypes": ["JournalArticle", "Review"]}

    client = semantic({"data": [{"citedPaper": item("a")}]},
                      {"data": [{"citingPaper": item("b")}]},
                      {"recommendedPapers": [item("c")]})
    plan = ResearchPlanner().build({**BRIEF, "seed_papers": ["10.1000/seed"]})
    discovery = ResearchDiscoverer([], graph_expanders=[client.expand])(
        plan, scope={"publication_types": ["review"], "venues": ["1552-3098"]})
    assert sorted(c.key for c in discovery) == ["a", "b", "c"]


def test_crossref_replay_avoids_duplicate_issn_provenance(tmp_path: Path):
    payload = {"message": {"items": [
        {"DOI": f"10.1000/{key}", "title": [key], "ISSN": ["1552-3098"],
         "published": {"date-parts": [[2025]]}} for key in ("x", "y")
    ]}}
    client = CrossrefClient(client=Responses(payload, payload))
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [ScopedSearcher("crossref", client.filtered_search)]))
    brief = {**BRIEF, "analysis": {"max_candidates": 1, "graph_seed_limit": 0}}
    a, b = tmp_path / "first", tmp_path / "second"
    workflow.run(brief, a)
    result = workflow.run(brief, b, extend=a)
    assert result.follow_up["attempted_requests"] == 1
    assert (a / "research-candidates.jsonl").read_bytes() == (
        b / "research-candidates.jsonl").read_bytes()


@pytest.mark.parametrize("source", ["crossref", "openalex", "semantic-scholar"])
@pytest.mark.parametrize("bad", [{"error": "no results field"}, None])
def test_malformed_result_is_retried_but_empty_result_is_reused(source, bad, tmp_path):
    empty = {"crossref": {"message": {"items": []}}, "openalex": {"results": []},
             "semantic-scholar": {"data": []}}
    client = Responses(bad, empty[source])
    searchers = {"crossref": CrossrefClient(client=client),
                 "openalex": OpenAlexClient(client=client, api_key="fixture"),
                 "semantic-scholar": SemanticScholarClient(
                     client=client,
                     request_pacer=SemanticScholarRequestPacer(minimum_interval_seconds=0))}
    good = CandidateMetadata("p", "Planning", 2025, JOURNAL, 0.5, True, ("title",))
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([
        ScopedSearcher(source, searchers[source].filtered_search),
        ScopedSearcher("other", lambda *args: [good]),
    ]))
    a, b, c = [tmp_path / name for name in ("a", "b", "c")]
    first = workflow.run(BRIEF, a)
    assert "provider_failures" in first.saturation_signals
    assert "no results field" not in (a / "citation-graph.json").read_text(encoding="utf8")
    second = workflow.run(BRIEF, b, extend=a)
    assert second.follow_up["attempted_requests"] == 1
    assert second.follow_up["reused_requests"] == 1
    assert "provider_failures" not in second.saturation_signals
    third = workflow.run(BRIEF, c, extend=b)
    assert third.follow_up["attempted_requests"] == 0
    assert third.follow_up["reused_requests"] == 2


def test_failed_graph_queries_recover_on_extension(tmp_path):
    item = {"paperId": "a", "title": "Planning", "year": 2025}
    client = semantic({"data": [{"unexpected": True}]}, {"data": []},
                      {"recommendedPapers": {"error": "bad-response"}},
                      {"data": [{"citedPaper": item}]}, {"recommendedPapers": []})
    good = CandidateMetadata("p", "Seed", 2025, JOURNAL, 0.5, True, ("title",))
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [good]], graph_expanders=[client.expand]))
    brief = {**BRIEF, "seed_papers": ["10.1000/seed"], "analysis": {"graph_seed_limit": 1}}
    first = workflow.run(brief, tmp_path / "a")
    assert "provider_failures" in first.saturation_signals
    second = workflow.run(brief, tmp_path / "b", extend=tmp_path / "a")
    assert second.follow_up["attempted_requests"] == 2
    assert second.follow_up["reused_requests"] == 2
    assert second.follow_up["added_candidates"] == 1
    assert "provider_failures" not in second.saturation_signals


def test_bad_openalex_graph_payload_is_distinct_from_empty_results():
    provider = OpenAlexClient(client=Responses({"results": {}}, {"results": []}),
                              api_key="fixture")
    with pytest.raises(ValueError):
        provider.expand("W1", "references", 1)
    assert provider.expand("W1", "references", 1) == ()


def test_explicit_errors_are_not_results_even_with_a_valid_list():
    crossref = CrossrefClient(client=Responses({"status": "failed", "message": {"items": []}}))
    with pytest.raises(ValueError):
        crossref.search("q")
    with pytest.raises(ValueError):
        semantic([{"error": "unavailable"}]).lookup_dois(["10.1000/a"])
    with pytest.raises(ValueError):
        semantic({"data": [{"error": "unavailable"}]}).corpus_searcher("q", 10)
    with pytest.raises(ValueError):
        semantic({"data": [{"citedPaper": {"error": "unavailable"}}]}).expand(
            "10.1000/a", "references", 1)


def test_legacy_completions_cannot_hide_previously_dropped_results():
    plan = ResearchPlanner().build(BRIEF)
    legacy = request_id("query", "openalex", {}, "Planning", 25)
    prior = PriorDiscovery((), frozenset({legacy}), "", "", "", None)
    good = CandidateMetadata("p", "Planning", 2025, JOURNAL, 0.5, True, ("title",))
    result = ResearchDiscoverer([ScopedSearcher("openalex", lambda *args: [good])])(
        plan, prior=prior)
    assert result.follow_up["attempted_requests"] == 1
    assert result.follow_up["added_candidates"] == 1
    assert legacy not in result.completed_requests
