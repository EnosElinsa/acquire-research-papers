"""Independent relevance judgments for saved research rankings."""
import json
from dataclasses import replace

import pytest

from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.cli import run_cli
from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.comparison import compare_research
from acquire_research_papers.research.review import ResearchReviewWorkflow
from acquire_research_papers.research.state import research_candidate_id, write_json
from acquire_research_papers.research.workflow import ResearchDiscoverer, ResearchWorkflow


BRIEF = {"schema_version": 1, "mode": "research", "question_type": "related-work",
         "research_question": "Roads", "analysis": {"graph_seed_limit": 0}}
LABELS = {"schema_version": 1, "question_type": "related-work", "research_question": "Roads",
          "labels": [{"doi": "10.1000/NEW", "relevant": True},
                     {"doi": "10.1000/hidden", "relevant": True},
                     {"doi": "10.1000/old", "relevant": False}]}


def paper(name, doi=True):
    return CandidateMetadata(name, "Same title", 2025, "Journal", .8, True,
                             ("title", "abstract"), doi="10.1000/" + name if doi else None,
                             official_url="https://example.org/" + name, abstract="Text")


@pytest.fixture
def runs(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    earlier = [paper("old"), paper("other", False)]
    flow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: earlier if q == "Roads" else [paper("new")]]))
    flow.run(BRIEF, a)
    flow.run({**BRIEF, "synonyms": ["Travel"]}, b, extend=a)
    path = tmp_path / "labels.json"
    write_json(path, LABELS)
    return [a, b], path


def test_labels_measure_only_judged_results_and_count_never_found_positives(runs, capsys):
    roots, path = runs
    output = path.with_name("out.json")
    assert run_cli(["compare", "research", "--run", str(roots[0]), "--run", str(roots[1]),
                    "--labels", str(path), "--result-file", str(output)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report == json.loads(output.read_bytes())
    assert "hidden" not in json.dumps(report) and str(path) not in json.dumps(report)
    assert "review_trends" not in report
    result = report["evaluation"]
    assert result["labels_sha256"] == sha256_file(path)
    assert result["relevant_total"] == 2
    first, second = result["runs"]
    assert first["precision"] == first["recall"] == 0
    assert first["unjudged"] == 1 and first["missed"] == 2
    assert second["judged_fraction"] == pytest.approx(2/3)
    assert second["precision"] == second["recall"] == 0.5
    assert second["missed"] == 1 and second["missing_abstract_rate"] == 0
    assert "selection" not in second
    change = report["steps"][0]["evaluation"]
    assert change["relevant_added"] == 1 and change["relevant_removed"] == 0
    assert change["relevant_first_seen"] == 1 and change["scope_changed"] is False
    direct, synonym = report["query_trends"]["queries"]
    assert direct["rounds"][0]["evaluation"] == {"relevant": 0, "irrelevant": 1, "unjudged": 1}
    assert direct["rounds"][1]["evaluation"] is None
    assert synonym["rounds"][0]["evaluation"]["relevant"] == 1
    assert "review" not in synonym["rounds"][0]
    plain = compare_research(roots)
    assert "evaluation" not in plain and "evaluation" not in plain["steps"][0]
    assert "evaluation" not in plain["query_trends"]["queries"][0]["rounds"][0]


def test_explicit_candidate_id_supports_doi_less_records(runs):
    roots, path = runs
    key = research_candidate_id(paper("other", False))
    write_json(path, {**LABELS, "labels": [{"candidate_id": key, "relevant": True}]})
    first, second = compare_research(roots, labels_path=path)["evaluation"]["runs"]
    assert first["relevant"] == second["relevant"] == 1
    assert second["unjudged"] == 2 and second["recall"] == 1


@pytest.mark.parametrize("extra", [
    {"schema_version": True}, {"schema_version": 1.0}, {"question_type": "similar-work"},
    {"research_question": "PRIVATE"}, {"labels": []}, {"labels": ["PRIVATE"]},
    {"labels": [{"doi": "PRIVATE", "relevant": True}]},
    {"labels": [{"doi": "10.1000/old", "relevant": 1}]},
    {"labels": [{"candidate_id": "PRIVATE", "relevant": True}]},
    {"labels": [{"doi": "10.1000/old", "candidate_id": "e"*24, "relevant": False}]},
    {"labels": [*LABELS["labels"], {"doi": "10.1000/new", "relevant": False}]},
    {"labels": [*LABELS["labels"], {"candidate_id": research_candidate_id(paper("old")),
                                    "relevant": False}]},
    {"labels": [{"doi": "10.1000/old", "relevant": True, "notes": "PRIVATE"}]},
])
def test_invalid_or_mismatched_labels_are_rejected_without_echoing_values(runs, extra):
    roots, path = runs
    write_json(path, {**LABELS, **extra})
    with pytest.raises(ValueError) as error:
        compare_research(roots, labels_path=path)
    assert "PRIVATE" not in str(error.value)


def test_result_file_never_overwrites_labels_even_on_error(runs, capsys):
    roots, path = runs
    path.write_bytes(b"PRIVATE invalid label")
    args = ["compare", "research", "--run", str(roots[0]), "--run", str(roots[1]),
            "--labels", str(path)]
    assert run_cli([*args, "--result-file", str(path)]) == 64
    assert "--result-file" in json.loads(capsys.readouterr().out)["message"]
    assert path.read_bytes() == b"PRIVATE invalid label"
    assert run_cli(args) == 64
    assert "PRIVATE" not in capsys.readouterr().out


def test_do_not_count_reviews_as_labels_or_unfinished_selections_as_final(runs):
    roots, path = runs
    for i, root in enumerate(roots):
        rows = [json.loads(line) for line in (root / "research-candidates.jsonl").read_bytes().splitlines()]
        decisions = path.with_name("decisions.jsonl")
        decisions.write_text("".join(json.dumps({
            "candidate_id": r["candidate_id"], "candidate_sha256": r["candidate_sha256"],
            "decision": "include" if r["candidate"]["key"] == "old" else "exclude",
            "reason": "PRIVATE", "claims": ["research-question"], "reviewer": "codex",
        }) + "\n" for r in (rows if i else rows[:1])))
        ResearchReviewWorkflow().run(root, decisions)
    report = compare_research(roots, labels_path=path, include_review=True)
    first, second = report["evaluation"]["runs"]
    assert first["selection"] is None
    assert second["selection"]["precision"] == second["selection"]["recall"] == 0
    assert second["review_comparison"] == {"judged_decisions": 2, "disagreements": 2,
                                            "disagreement_rate": 1.0}
    assert second["relevant"] == 1 and "PRIVATE" not in json.dumps(report)
    (roots[0] / "reviewed-research.jsonl").write_bytes(b"broken")
    assert "review_trends" not in compare_research(roots, labels_path=path)
    with pytest.raises(ValueError):
        compare_research(roots, labels_path=path, include_review=True)


def test_empty_result_and_missing_denominators_are_explicit(tmp_path):
    path = tmp_path / "labels.json"
    write_json(path, {**LABELS, "labels": [{"doi": "10.1000/absent", "relevant": False}]})
    a, b = tmp_path / "a", tmp_path / "b"
    flow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [] if q == "Roads" else [paper("new")]]))
    flow.run(BRIEF, a)
    flow.run({**BRIEF, "queries": ["Other"]}, b, extend=a)
    first, second = compare_research([a, b], labels_path=path)["evaluation"]["runs"]
    assert first["judged_fraction"] is first["missing_abstract_rate"] is None
    assert first["precision"] is first["recall"] is None
    assert second["judged_fraction"] == 0 and second["unjudged"] == 1
    assert second["precision"] is second["recall"] is None


def test_merged_sources_overlap_without_inflating_the_ranking(tmp_path):
    common = paper("new")
    one = replace(common, provenance={"source": "openalex"})
    two = replace(common, provenance={"source": "crossref"})
    old = replace(paper("old"), provenance={"source": "openalex"}, abstract=" ")
    flow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [one, old], lambda q, n: [two, paper("unknown")]]))
    a, b, path = tmp_path / "a", tmp_path / "b", tmp_path / "labels.json"
    flow.run(BRIEF, a)
    flow.run(BRIEF, b, extend=a)
    write_json(path, LABELS)
    runs = compare_research([a, b], labels_path=path)["evaluation"]["runs"]
    for run in runs:
        assert run["candidates"] == 3 and run["relevant"] == 1
        assert run["missing_abstract_rate"] == pytest.approx(1/3)
        sources = {row["source"]: row for row in run["sources"]}
        assert set(sources) == {"crossref", "openalex", None}
        assert sources["crossref"]["precision"] == 1
        assert sources["openalex"]["precision"] == 0.5
        assert sources["openalex"]["missing_abstract_rate"] == 0.5
        assert sources["crossref"]["recall"] == sources["openalex"]["recall"] == 0.5
        assert sources[None]["unjudged"] == 1 and sources[None]["precision"] is None


def test_blank_source_fields_do_not_create_extra_groups_or_source_changes(tmp_path):
    missing = replace(paper("new"), provenance={"source": "  "},
                      field_provenance={"title": ("", " ")})
    known = replace(paper("old"), provenance={"source": "crossref"},
                    source_records=({"source": " crossref "},),
                    field_provenance={"title": ("crossref", "")})
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [missing, known] if q == "Roads" else [
            replace(paper("new"), source_records=({"source": "\t"},))]]))
    a, b, path = tmp_path / "a", tmp_path / "b", tmp_path / "labels.json"
    workflow.run(BRIEF, a)
    workflow.run({**BRIEF, "synonyms": ["Road network"]}, b, extend=a)
    write_json(path, LABELS)
    result = compare_research([a, b], labels_path=path)
    for run in result["evaluation"]["runs"]:
        assert [(s["source"], s["candidates"]) for s in run["sources"]] == [
            (None, 1), ("crossref", 1)]
    assert result["steps"][0]["counts"]["sources_changed"] == 0


def test_a_return_after_a_scope_change_is_not_a_first_discovery(tmp_path):
    flow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("new")]]))
    a, b, c = (tmp_path / name for name in "abc")
    flow.run(BRIEF, a)
    flow.run({**BRIEF, "scope": {"years": [2024]}}, b, extend=a)
    flow.run(BRIEF, c, extend=b)
    path = tmp_path / "labels.json"
    write_json(path, LABELS)
    result = compare_research([a, b, c], labels_path=path)
    removed, added = [step["evaluation"] for step in result["steps"]]
    assert removed["scope_changed"] and added["scope_changed"]
    assert removed["relevant_removed"] == added["relevant_added"] == 1
    assert added["relevant_first_seen"] == 0
    assert result["evaluation"]["relevant_seen"] == 1
    assert result["evaluation"]["never_seen"] == 1


def test_older_snapshots_still_have_metrics_but_no_query_attribution(runs):
    roots, path = runs
    b = roots[-1]
    record = b / "search-saturation.json"
    data = json.loads(record.read_bytes())
    for query in data["query_activity"]:
        del query["ranked_new_ids"]
    write_json(record, data)
    manifest = b / "research-run.json"
    write_json(manifest, {**json.loads(manifest.read_bytes()),
                          "search_saturation_sha256": sha256_file(record)})
    report = compare_research(roots, labels_path=path)
    assert report["evaluation"]["unattributed_runs"] == [2]
    assert report["evaluation"]["runs"][1]["relevant"] == 1
    assert report["query_trends"]["queries"][1]["rounds"][0]["evaluation"] is None


def test_label_file_rejects_duplicate_fields_and_accidental_trailing_whitespace(runs):
    roots, path = runs
    path.write_text(json.dumps(LABELS).replace('"relevant": true', '"relevant": false, "relevant": true'))
    with pytest.raises(ValueError, match="duplicate"):
        compare_research(roots, labels_path=path)
    for entry in [{"candidate_id": "a"*24 + "\n"}, {"doi": "10.1000/new\n"}]:
        write_json(path, {**LABELS, "labels": [{**entry, "relevant": True}]})
        with pytest.raises(ValueError):
            compare_research(roots, labels_path=path)


def test_graph_only_paper_is_counted_in_run_even_when_query_fails(tmp_path):
    def failed(q, n):
        raise TimeoutError

    flow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [failed], graph_expanders=[lambda seed, d, n: [paper("new")] if d == "related" else []]))
    brief = {**BRIEF, "analysis": {"graph_seed_limit": 1}, "seed_papers": ["10.1000/seed"]}
    a, b, path = tmp_path / "a", tmp_path / "b", tmp_path / "labels.json"
    flow.run(brief, a)
    flow.run(brief, b, extend=a)
    write_json(path, LABELS)
    report = compare_research([a, b], labels_path=path)
    assert all(row["relevant"] == 1 for row in report["evaluation"]["runs"])
    assert all(row["evaluation"] is None for row in report["query_trends"]["queries"][0]["rounds"])
