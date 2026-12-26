"""Synthetic searches with independent labels, including papers neither search found."""

import json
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
