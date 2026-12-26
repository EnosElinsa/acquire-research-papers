"""Offline attribution from a query through ranking to the frozen review."""
from __future__ import annotations

import json

import pytest

from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.cli import run_cli
from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.comparison import compare_research
from acquire_research_papers.research.review import ResearchReviewWorkflow
from acquire_research_papers.research.state import write_json
from acquire_research_papers.research.workflow import ResearchDiscoverer, ResearchWorkflow

BRIEF = {"schema_version": 1, "mode": "research", "question_type": "related-work",
         "research_question": "Planning", "synonyms": ["Routing"],
         "analysis": {"graph_seed_limit": 0, "max_candidates": 3, "rows_per_query": 10}}


def paper(key, score):
    return CandidateMetadata(key, "Paper " + key, 2025, "Venue", score, True,
                             ("title", "abstract"), doi="10.1000/" + key, abstract="Evidence")


def search(query, depth):
    if query == "Planning":
        return [paper("a", .9), paper("d", .99)] if depth > 10 else [paper("a", .9)]
    return [paper("a", .9), paper("b", .8), paper("c", .7), paper("cut", .1)]


def make_runs(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([search]))
    workflow.run(BRIEF, a)
    workflow.run({**BRIEF, "analysis": {**BRIEF["analysis"], "rows_per_query": 20}}, b, extend=a)
    return a, b


def review(root, verdicts):
    rows = []
    for line in (root / "research-candidates.jsonl").read_bytes().splitlines():
        packet = json.loads(line)
        key = packet["candidate"]["key"]
        if key in verdicts:
            rows.append({"candidate_id": packet["candidate_id"],
                         "candidate_sha256": packet["candidate_sha256"],
                         "decision": verdicts[key], "claims": ["research-question"],
                         "reason": "SENSITIVE REVIEW TEXT", "reviewer": "codex"})
    path = root.parent / "decisions.jsonl"
    path.write_text("".join(json.dumps(item) + "\n" for item in rows))
    ResearchReviewWorkflow().run(root, path)


def test_query_contributions_end_at_this_rounds_review(tmp_path, capsys):
    a, b = make_runs(tmp_path)
    review(a, {"a": "exclude", "b": "include", "c": "include"})
    review(b, {"a": "include", "b": "include", "d": "include"})
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    output = tmp_path / "report.json"
    assert run_cli(["compare", "research", "--include-review", "--run", str(a),
                    "--run", str(b), "--result-file", str(output)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert json.loads(output.read_bytes()) == report
    assert "SENSITIVE REVIEW TEXT" not in json.dumps(report)
    assert "codex" not in json.dumps(report["review_trends"])
    assert all(path.read_bytes() == content for path, content in before.items())
    first, second = report["review_trends"]["runs"]
    assert first["status"] == "frozen" and first["selected"] == 2
    assert second["selected"] == 3
    assert report["steps"][0]["selection_changes"] == {
        "retained": 1, "added": 2, "removed": 1, "added_from_new_candidates": 1,
    }
    direct, synonym = report["query_trends"]["queries"]
    assert [r["rows_per_query"] for r in direct["rounds"]] == [10, 20]
    assert direct["frozen_rounds"] == 2 and direct["selected"] == 1
    assert direct["rounds"][0]["review"]["selected"] == 0
    assert direct["rounds"][1]["review"]["selected"] == 1
    assert synonym["rounds"][0]["review"] == {
        "ranked": 2, "dropped_by_limit": 1, "included": 2, "excluded": 0,
        "pending": 0, "selected": 2,
    }
    assert synonym["rounds"][1]["review"]["ranked"] == 0
    assert synonym["rounds"][1]["review"]["dropped_by_limit"] == 1


def test_partial_and_unreviewed_runs_do_not_claim_a_final_selection(tmp_path):
    a, b = make_runs(tmp_path)
    review(a, {"a": "include"})
    report = compare_research([a, b], include_review=True)
    first, second = report["review_trends"]["runs"]
    assert first["status"] == "partial" and first["pending"] == 2
    assert second["status"] == "unreviewed" and second["pending"] == 3
    assert first["selected"] is second["selected"] is None
    assert report["steps"][0]["selection_changes"] is None
    query = report["query_trends"]["queries"][0]
    assert query["frozen_rounds"] == 0 and query["selected"] is None
    direct = query["rounds"]
    assert direct[0]["review"]["included"] == 1 and direct[0]["review"]["selected"] is None
    assert direct[1]["review"]["pending"] == 1 and direct[1]["review"]["selected"] is None


def test_reused_query_and_graph_candidate_get_no_extra_credit(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    brief = {**BRIEF, "synonyms": [], "analysis": {"graph_seed_limit": 1},
             "seed_papers": ["10.1000/seed"]}
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [paper("a", .9)]],
        graph_expanders=[lambda seed, d, n: [paper("g", .8)] if d == "related" else []]))
    workflow.run(brief, a)
    workflow.run(brief, b, extend=a)
    for root in (a, b):
        review(root, {"a": "include", "g": "include"})
    report = compare_research([a, b], include_review=True)
    assert report["review_trends"]["runs"][0]["selected"] == 2
    first, second = report["query_trends"]["queries"][0]["rounds"]
    assert first["review"]["selected"] == 1
    assert second["status"] == "reused" and second["review"] is None


def test_discovery_only_comparison_does_not_need_valid_reviews(tmp_path, capsys):
    a, b = make_runs(tmp_path)
    review(a, {"a": "include", "b": "exclude", "c": "exclude"})
    (a / "reviewed-research.jsonl").write_bytes(b"broken")
    default = compare_research([a, b])
    assert "review_trends" not in default
    assert "review" not in default["query_trends"]["queries"][0]["rounds"][0]
    assert run_cli(["compare", "research", "--include-review", "--run", str(a),
                    "--run", str(b)]) == 64
    assert json.loads(capsys.readouterr().out)["error_code"] == "invalid_input"


@pytest.mark.parametrize("mode", ["old", "wrong_id", "duplicate", "wrong_route", "wrong_count"])
def test_older_attribution_or_malformed_candidate_bindings(tmp_path, mode):
    a, b = make_runs(tmp_path)
    path = b / "search-saturation.json"
    record = json.loads(path.read_bytes())
    rows = record["query_activity"]
    if mode == "old":
        for row in rows:
            del row["ranked_new_ids"]
    elif mode == "wrong_id":
        rows[0]["ranked_new_ids"] = ["x" * 24]
    elif mode == "duplicate":
        rows[1]["ranked_new_ids"] = rows[0]["ranked_new_ids"]
    elif mode == "wrong_route":
        rows[1]["ranked_new_ids"] = rows[0]["ranked_new_ids"]
        rows[0]["ranked_new_ids"] = []
    else:
        rows[0]["new"] = 0
    write_json(path, record)
    manifest = b / "research-run.json"
    write_json(manifest, {**json.loads(manifest.read_bytes()),
                          "search_saturation_sha256": sha256_file(path)})
    if mode == "old":
        report = compare_research([a, b], include_review=True)
        assert report["review_trends"]["unattributed_runs"] == [2]
        assert report["query_trends"]["queries"][0]["rounds"][1]["review"] is None
    else:
        with pytest.raises(ValueError, match="attribution"):
            compare_research([a, b], include_review=True)


def test_start_comparison_at_an_extension_and_count_a_returning_paper(tmp_path):
    a, b = make_runs(tmp_path)
    c = tmp_path / "c"
    wider = {**BRIEF, "analysis": {**BRIEF["analysis"], "max_candidates": 4,
                                    "rows_per_query": 30}}
    ResearchWorkflow(discoverer=ResearchDiscoverer([search])).run(wider, c, extend=b)
    review(b, {"a": "include", "b": "include", "d": "exclude"})
    review(c, {"a": "include", "b": "exclude", "c": "include", "d": "exclude"})
    short = compare_research([b, c], include_review=True)
    full = compare_research([a, b, c], include_review=True)
    assert short["steps"][0] == full["steps"][1]
    assert short["steps"][0]["selection_changes"]["added_from_new_candidates"] == 1
    synonym = full["query_trends"]["queries"][1]
    assert synonym["frozen_rounds"] == 2 and synonym["selected"] == 1
    assert synonym["rounds"][2]["review"]["selected"] == 1


def test_status_marks_a_damaged_partial_audit_stale(tmp_path):
    from acquire_research_papers.legacy_runs import status

    a, _ = make_runs(tmp_path)
    review(a, {"a": "include"})
    assert status(a)["steps"]["research"]["status"] == "review_required"
    (a / "reviewed-research.jsonl").write_bytes(b"broken")
    assert status(a)["steps"]["research"]["status"] == "stale"
