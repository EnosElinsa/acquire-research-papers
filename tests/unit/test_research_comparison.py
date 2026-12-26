"""Compare real, offline research runs through the CLI."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from acquire_research_papers.cli import run_cli
from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.workflow import ResearchDiscoverer, ResearchWorkflow

BRIEF = {"schema_version": 1, "mode": "research", "question_type": "related-work",
         "research_question": "Planning", "analysis": {"graph_seed_limit": 0}}


def paper(key, score=0.5, year=2024, **fields):
    return CandidateMetadata(key, f"Paper {key}", year, "Journal", score, True, ("title",),
                             doi=f"10.1000/{key}", **fields)


def compare(capsys, *roots, result=None, expected=0):
    args = ["compare", "research"]
    for root in roots:
        args.extend(["--run", str(root)])
    if result:
        args.extend(["--result-file", str(result)])
    assert run_cli(args) == expected
    payload = json.loads(capsys.readouterr().out)
    if expected:
        assert payload["error_code"] == "invalid_input"
    else:
        assert payload["status"] == "compared"
    return payload


def files(root: Path):
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_comparison_separates_metadata_rank_and_route_changes(tmp_path, capsys):
    first, second, third = (tmp_path / name for name in ("first", "second", "third"))

    def search(query, n):
        if query == "Planning":
            return [paper("a", 0.7), paper("b"), paper("c", 0.2)]
        return [paper("a", abstract="New abstract"), paper("d", 0.9)]

    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([search]))
    workflow.run(BRIEF, first)
    expanded = {**BRIEF, "synonyms": ["routes"], "analysis": {
        "max_candidates": 3, "graph_seed_limit": 0}}
    workflow.run(expanded, second, extend=first)
    workflow.run(expanded, third, extend=second)
    before = files(tmp_path)
    result = tmp_path / "report.json"
    report = compare(capsys, first, second, third, result=result)
    assert json.loads(result.read_text(encoding="utf8")) == report
    assert all(path.read_bytes() == data for path, data in before.items())
    assert report == compare(capsys, first, second, third)
    step, replay = report["steps"]
    assert [item["title"] for item in step["added"]] == ["Paper d"]
    assert [item["title"] for item in step["removed"]] == ["Paper c"]
    assert step["removed"][0]["reason"] == "dropped_by_limit"
    assert step["counts"]["reranked"] == 2
    assert step["counts"]["routes_changed"] == 1
    a, b = step["changed"]
    assert (a["before_rank"], a["after_rank"]) == (1, 2)
    assert "abstract" in a["changed_fields"]
    assert a["routes_added"][0]["query"] == "routes"
    assert b["routes_added"] == [] and b["changed_fields"] == []
    assert replay["counts"]["unchanged"] == 3
    assert not any(replay[key] for key in ("added", "removed", "changed"))


def test_graph_routes_and_scope_losses_are_distinct(tmp_path, capsys):
    first, second = tmp_path / "first", tmp_path / "second"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [paper("early", year=2017), paper("recent")]],
        graph_expanders=[lambda seed, d, n: [paper("recent")] if d == "related" else []]))
    workflow.run(BRIEF, first)
    workflow.run({**BRIEF, "scope": {"years": [2024]}, "seed_papers": ["10.1000/seed"],
                  "analysis": {"graph_seed_limit": 1}}, second, extend=first)
    step = compare(capsys, first, second)["steps"][0]
    assert step["removed"][0]["reason"] == "outside_scope"
    assert step["changed"][0]["routes_added"] == [
        {"kind": "graph", "seed": "10.1000/seed", "direction": "related",
         "provider": "graph-provider"}]
    assert step["changed"][0]["routes_removed"] == []


def test_comparison_rejects_wrong_order_or_unrelated_runs(tmp_path, capsys):
    first, second, other = (tmp_path / name for name in ("first", "second", "other"))
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper(q)]]))
    workflow.run(BRIEF, first)
    workflow.run({**BRIEF, "queries": ["extra"]}, second, extend=first)
    workflow.run({**BRIEF, "queries": ["other"]}, other, extend=first)
    for roots in [(first,), (first, first), (second, first), (second, other), (other, second)]:
        compare(capsys, *roots, expected=64)
    workflow.run({**BRIEF, "research_question": "Different"}, tmp_path / "different")
    error = compare(capsys, first, tmp_path / "different", expected=64)
    assert "question" in error["message"]


@pytest.mark.parametrize("name", ["research-plan.json", "research-candidates.jsonl",
                                  "search-saturation.json", "citation-graph.json"])
def test_comparison_rejects_tampering_and_never_writes_inside_runs(tmp_path, capsys, name):
    first, second = tmp_path / "first", tmp_path / "second"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("a")]]))
    workflow.run(BRIEF, first)
    workflow.run(BRIEF, second, extend=first)
    before = files(tmp_path)
    for root in (first, second):
        compare(capsys, first, second, result=root / name, expected=64)
        compare(capsys, first, second, result=root / "new" / "file.json", expected=64)
    assert files(tmp_path) == before
    (second / name).write_bytes(b"{}")
    assert "SHA-256" in compare(capsys, first, second, expected=64)["message"]


def test_identical_replay_and_empty_search(tmp_path, capsys):
    first, second = tmp_path / "first", tmp_path / "second"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: []]))
    workflow.run(BRIEF, first)
    workflow.run(BRIEF, second, extend=first)
    step = compare(capsys, first, second)["steps"][0]
    assert all(not value for value in step["counts"].values())
    assert "no_candidates" in step["signals_after"]
    assert step["signals_before"] == step["signals_after"]


def test_older_parent_pass_names_survive_without_guessing_query_text(tmp_path, capsys):
    from acquire_research_papers.artifacts import sha256_bytes
    from acquire_research_papers.research.state import candidate_packet, write_json

    first, second = tmp_path / "first", tmp_path / "second"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("a")]]))
    workflow.run(BRIEF, first)
    old = paper("a", provenance={"query_passes": ["direct"]})
    snapshot = json.dumps(candidate_packet(old)).encode("utf8") + b"\n"
    (first / "research-candidates.jsonl").write_bytes(snapshot)
    manifest = json.loads((first / "research-run.json").read_text())
    for field in ("research_plan", "citation_graph", "search_saturation"):
        del manifest[field + "_sha256"]
        (first / manifest[field]).unlink()
    write_json(first / "research-run.json", {**manifest, "candidates_sha256": sha256_bytes(snapshot)})
    workflow.run(BRIEF, second, extend=first)
    step = compare(capsys, first, second)["steps"][0]
    assert step["signals_before"] is None
    assert step["changed"][0]["routes_removed"] == []
    assert step["changed"][0]["routes_added"][0]["query"] == "Planning"
    assert step["limited_route_detail"] is True


def test_unverified_lineage_and_inconsistent_counts_are_rejected(tmp_path, capsys):
    from acquire_research_papers.research.state import write_json

    first, second = tmp_path / "first", tmp_path / "second"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("a")]]))
    workflow.run(BRIEF, first)
    workflow.run(BRIEF, second, extend=first)
    path = second / "research-run.json"
    manifest = json.loads(path.read_text())
    for changes in ({"candidate_count": 0}, {"candidate_count": True}, {"follow_up": None},
                    {"follow_up": {**manifest["follow_up"], "parent_candidates_sha256": "0"*64}},
                    {"follow_up": {**manifest["follow_up"], "added_candidates": 2}}):
        write_json(path, {**manifest, **changes})
        compare(capsys, first, second, expected=64)


def test_same_title_different_dois_and_two_synonym_routes(tmp_path, capsys):
    from dataclasses import replace

    first, second = tmp_path / "first", tmp_path / "second"

    def search(q, n):
        a = replace(paper("a"), title="Shared title")
        b = replace(paper("b"), title="Shared title")
        return [a] if q != "maps" else [a, b]

    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([search]))
    workflow.run({**BRIEF, "synonyms": ["routes"]}, first)
    workflow.run({**BRIEF, "synonyms": ["routes", "maps"]}, second, extend=first)
    step = compare(capsys, first, second)["steps"][0]
    assert step["added"][0]["doi"] == "10.1000/b"
    assert step["changed"][0]["doi"] == "10.1000/a"
    assert [r["query"] for r in step["changed"][0]["routes_added"]] == ["maps"]
    assert step["counts"]["reranked"] == 0


def test_old_record_out_of_scope_can_reenter_with_new_metadata(tmp_path, capsys):
    first, second = tmp_path / "first", tmp_path / "second"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [paper("a", 0.9, 2019), paper("b", 0.7, 2024)]]))
    workflow.run(BRIEF, first)
    updated = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [paper("a", 0.9, 2024), paper("c", 0.6, 2024)]]))
    updated.run({**BRIEF, "scope": {"years": [2024]}}, second, extend=first)
    step = compare(capsys, first, second)["steps"][0]
    assert step["counts"]["retained"] == 2
    assert step["counts"]["added"] == 1
    assert step["counts"]["removed"] == 0
    assert "year" in step["changed"][0]["changed_fields"]
    assert step["changed"][0]["doi"] == "10.1000/a"


def test_identical_papers_do_not_allow_reverse_or_skipped_snapshots(tmp_path, capsys):
    a, b, c = (tmp_path / name for name in ("a", "b", "c"))
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("a")]]))
    workflow.run(BRIEF, a)
    workflow.run(BRIEF, b, extend=a)
    workflow.run(BRIEF, c, extend=b)
    assert all(step["lineage"] == "discovery_hashes"
               for step in compare(capsys, a, b, c)["steps"])
    for roots in [(c, b), (a, c), (a, b, a)]:
        compare(capsys, *roots, expected=64)

    def failed(q, n):
        raise RuntimeError("unavailable")

    other = tmp_path / "partial"
    ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [paper("a")], failed])).run(BRIEF, other)
    compare(capsys, other, b, expected=64)


def test_new_source_for_same_query_is_visible_without_raw_records(tmp_path, capsys):
    from acquire_research_papers.research.workflow import ScopedSearcher

    def provider(name):
        return ScopedSearcher(name, lambda q, n, req: [
            paper("a", provenance={"source": name, "internal": "private-record"})])

    a, b = tmp_path / "a", tmp_path / "b"
    search = provider("openalex")
    ResearchWorkflow(discoverer=ResearchDiscoverer([search])).run(BRIEF, a)
    ResearchWorkflow(discoverer=ResearchDiscoverer(
        [search, provider("crossref")])).run(BRIEF, b, extend=a)
    step = compare(capsys, a, b)["steps"][0]
    assert step["counts"]["routes_changed"] == 0
    assert step["counts"]["unchanged"] == 0
    assert step["changed"][0]["sources_added"] == ["crossref"]
    assert not step["changed"][0]["sources_removed"]
    assert "private-record" not in json.dumps(step)


def test_018_child_discloses_weaker_linkage(tmp_path, capsys):
    from acquire_research_papers.artifacts import sha256_file
    from acquire_research_papers.research.state import write_json

    a, b = tmp_path / "a", tmp_path / "b"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("a")]]))
    workflow.run(BRIEF, a)
    workflow.run(BRIEF, b, extend=a)
    path = b / "search-saturation.json"
    record = json.loads(path.read_text())
    del record["follow_up"]["parent_discovery_sha256"]
    write_json(path, record)
    manifest = json.loads((b / "research-run.json").read_text())
    write_json(b / "research-run.json", {**manifest, "follow_up": record["follow_up"],
                                        "search_saturation_sha256": sha256_file(path)})
    assert compare(capsys, a, b)["steps"][0]["lineage"] == "brief_and_candidates_only"


def test_result_file_cannot_follow_an_alias_into_snapshot(tmp_path, capsys):
    a, b = tmp_path / "First", tmp_path / "second"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("a")]]))
    workflow.run(BRIEF, a)
    workflow.run(BRIEF, b, extend=a)
    alias = tmp_path / "first"
    if not alias.exists():
        alias.symlink_to(a, target_is_directory=True)
    before = files(a)
    compare(capsys, a, b, result=alias / "research-run.json", expected=64)
    compare(capsys, a, b, result=alias / "new" / "file.json", expected=64)
    assert files(a) == before


def test_review_does_not_change_discovery_identity(tmp_path, capsys):
    from acquire_research_papers.research.state import update_run_manifest

    a, b = tmp_path / "a", tmp_path / "b"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("a")]]))
    workflow.run(BRIEF, a)
    workflow.run(BRIEF, b, extend=a)
    report = compare(capsys, a, b)
    update_run_manifest(a, phase="review", status="acquisition_required")
    assert compare(capsys, a, b) == report


def test_compare_does_not_require_runtime_state(tmp_path, monkeypatch, capsys):
    from acquire_research_papers.cli import Application

    def unexpected(*args, **kwargs):
        pytest.fail("comparison should not initialize provider clients")

    monkeypatch.setattr(Application, "default", unexpected)
    a, b = tmp_path / "a", tmp_path / "b"
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("a")]]))
    workflow.run(BRIEF, a)
    workflow.run(BRIEF, b, extend=a)
    before = files(tmp_path)
    compare(capsys, a, b)
    assert files(tmp_path) == before
