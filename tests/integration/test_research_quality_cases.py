"""Synthetic searches with independent labels, including papers neither search found."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.comparison import compare_research
from acquire_research_papers.research.workflow import ResearchDiscoverer, ResearchWorkflow


LABELS = Path(__file__).parents[1] / "fixtures" / "research-quality"
BRIEF = {"schema_version": 1, "mode": "research", "question_type": "related-work"}


def paper(key, title, score, venue):
    return CandidateMetadata(key, title, 2025, venue, score, True, ("title",),
                             doi=f"10.1000/{key}")


def ranking(root):
    rows = (root / "research-candidates.jsonl").read_bytes().splitlines()
    return [json.loads(row)["candidate"]["doi"] for row in rows]


def check_metrics(run, relevant, irrelevant, precision, recall):
    assert (run["relevant"], run["irrelevant"], run["unjudged"]) == (relevant, irrelevant, 0)
    assert run["precision"] == pytest.approx(precision)
    assert run["recall"] == pytest.approx(recall)


def test_deeper_search_can_displace_a_relevant_paper_at_a_fixed_cutoff(tmp_path):
    venue = "Energy Storage Studies"
    rows = [
        paper("outside", "Storage in district heating", 1.0, "Other Journal"),
        paper("borehole", "Seasonal heat storage in boreholes", .9, venue),
        paper("aquifer", "Winter heating with summer heat in aquifers", .8, venue),
        paper("hourly-storage", "Hourly thermal storage for peak loads", .95, venue),
    ]
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: rows[:n]]))
    brief = {**BRIEF, "research_question": "Seasonal thermal energy storage",
             "scope": {"venues": [venue]}}
    limits = {"max_candidates": 2, "graph_seed_limit": 0}
    a, b = tmp_path / "shallow", tmp_path / "deep"
    workflow.run({**brief, "analysis": {**limits, "rows_per_query": 3}}, a)
    workflow.run({**brief, "analysis": {**limits, "rows_per_query": 4}}, b, extend=a)
    assert ranking(a) == ["10.1000/borehole", "10.1000/aquifer"]
    assert ranking(b) == ["10.1000/hourly-storage", "10.1000/borehole"]

    report = compare_research([a, b], labels_path=LABELS / "thermal-storage.json")
    first, second = report["evaluation"]["runs"]
    check_metrics(first, 2, 0, 1, 2 / 3)
    check_metrics(second, 1, 1, 1 / 2, 1 / 3)
    step = report["steps"][0]
    assert step["removed"][0]["reason"] == "dropped_by_limit"
    assert step["evaluation"]["relevant_removed"] == 1
    deeper = report["query_trends"]["queries"][0]["rounds"][1]
    assert deeper["new"] == deeper["evaluation"]["irrelevant"] == 1


def test_retry_adds_a_relevant_paper_while_reusing_the_successful_query(tmp_path):
    question = "Streaming speech recognition"
    synonym = "Online speech transcription"
    shared = paper("streaming", "Streaming speech decoding", .9, "Speech Research")
    calls = []

    def search(query, depth):
        calls.append(query)
        if query == question:
            return [shared, paper("offline", "Offline transcription", .6, "Speech Research")]
        if calls.count(synonym) == 1:
            raise TimeoutError
        return [shared, paper("online", "Online speech decoding", .8, "Speech Research")]

    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([search]))
    brief = {**BRIEF, "research_question": question, "synonyms": [synonym],
             "analysis": {"graph_seed_limit": 0}}
    a, b = tmp_path / "partial", tmp_path / "retry"
    workflow.run(brief, a)
    workflow.run(brief, b, extend=a)
    assert calls == [question, synonym, synonym]
    assert ranking(a) == ["10.1000/streaming", "10.1000/offline"]
    assert ranking(b) == ["10.1000/streaming", "10.1000/online", "10.1000/offline"]

    report = compare_research([a, b], labels_path=LABELS / "speech-recognition.json")
    first, second = report["evaluation"]["runs"]
    check_metrics(first, 1, 1, 1 / 2, 1 / 3)
    check_metrics(second, 2, 1, 2 / 3, 2 / 3)
    direct, retry = report["query_trends"]["queries"]
    assert direct["rounds"][1]["status"] == "reused"
    assert direct["rounds"][1]["evaluation"] is None
    assert [r["status"] for r in retry["rounds"]] == ["failed", "complete"]
    assert retry["rounds"][1]["evaluation"]["relevant"] == 1
    assert report["steps"][0]["evaluation"]["relevant_first_seen"] == 1


def test_rank_limits_count_only_retained_distinct_papers_and_keep_recall_denominator(tmp_path):
    venue = "Forest Mapping"
    lidar = paper("lidar", "Airborne lidar canopy heights", .8, venue)
    rows = [
        paper("unknown", "Satellite forest monitoring", .9, venue),
        lidar,
        replace(lidar, doi="10.1000/LIDAR"),
        # The tied papers are ordered by canonical identity, independent of response order.
        paper("radar", "Canopy height from radar", .7, venue),
        paper("land-cover", "Classifying land cover", .7, venue),
    ]
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: rows[:n]]))
    brief = {**BRIEF, "research_question": "Mapping forest canopy height"}
    runs = []
    for i, limit in enumerate([1, 2, 3, 4, 1000, 1, 4]):
        root = tmp_path / f"run-{i}"
        analysis = {"max_candidates": limit, "graph_seed_limit": 0, "rows_per_query": 5}
        workflow.run({**brief, "analysis": analysis}, root, extend=runs[-1] if runs else None)
        runs.append(root)

    report = compare_research(runs, labels_path=LABELS / "forest-mapping.json", include_review=True)
    evaluation = report["evaluation"]
    assert (evaluation["relevant_total"], evaluation["relevant_seen"], evaluation["never_seen"]) == (3, 2, 1)
    expected = ["10.1000/unknown", "10.1000/lidar", "10.1000/land-cover", "10.1000/radar"]
    sizes = [1, 2, 3, 4, 4, 1, 4]
    for root, run, size in zip(runs, evaluation["runs"], sizes, strict=True):
        assert ranking(root) == expected[:size]
        assert run["candidates"] == size and run["unjudged"] == 1
        assert run["judged_fraction"] == pytest.approx((size - 1) / size)
    assert [r["precision"] for r in evaluation["runs"]] == [None, 1, 1/2, 2/3, 2/3, None, 2/3]
    assert [r["recall"] for r in evaluation["runs"]] == [0, 1/3, 1/3, 2/3, 2/3, 0, 2/3]

    rounds = report["query_trends"]["queries"][0]["rounds"]
    assert rounds[0]["returned"] == rounds[0]["new"] == 4
    assert rounds[0]["review"]["dropped_by_limit"] == 3
    assert rounds[0]["evaluation"] == {"relevant": 0, "irrelevant": 0, "unjudged": 1}
    # Exactly filling the ranking permits reuse. Cutting the reused ranking forces a fresh call.
    assert [r["status"] for r in rounds[4:]] == ["reused", "reused", "complete"]
    assert rounds[-1]["evaluation"] == {"relevant": 2, "irrelevant": 1, "unjudged": 0}
    shrink, restore = report["steps"][-2:]
    assert shrink["evaluation"]["relevant_removed"] == 2
    assert all(row["reason"] == "dropped_by_limit" for row in shrink["removed"])
    assert restore["evaluation"]["relevant_added"] == 2
    assert restore["evaluation"]["relevant_first_seen"] == 0


def test_empty_ranking_with_known_positives_has_zero_recall(tmp_path):
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: []]))
    brief = {**BRIEF, "research_question": "Mapping forest canopy height",
             "analysis": {"graph_seed_limit": 0, "max_candidates": 1}}
    a, b = tmp_path / "empty", tmp_path / "retry"
    workflow.run(brief, a)
    workflow.run(brief, b, extend=a)
    result = compare_research([a, b], labels_path=LABELS / "forest-mapping.json")["evaluation"]
    assert result["never_seen"] == 3
    for run in result["runs"]:
        assert run["missed"] == 3 and run["recall"] == 0
        assert run["precision"] is run["judged_fraction"] is None
