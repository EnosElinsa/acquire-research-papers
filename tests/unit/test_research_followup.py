import json
from pathlib import Path

import pytest

from acquire_research_papers.cli import Application, run_cli
from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.research.state import read_run_manifest
from acquire_research_papers.research.workflow import ResearchDiscoverer, ResearchWorkflow, ScopedSearcher


BRIEF = {"schema_version": 1, "mode": "research", "question_type": "related-work",
         "research_question": "Planning", "analysis": {"graph_seed_limit": 0}}


def paper(key, year=2024, score=0.5):
    return CandidateMetadata(key, f"Paper {key}", year, "Venue", score, True, ("title",),
                             doi=f"10.1000/{key}")


def records(root):
    return [json.loads(line)["candidate"] for line in
            (root / "research-candidates.jsonl").read_text(encoding="utf8").splitlines()]


def test_followup_reuses_successes_retries_failures_and_leaves_original_unchanged(tmp_path, capsys):
    calls = []

    def search(query, rows, request):
        calls.append(query)
        if query == "routes" and calls.count("routes") == 1:
            raise RuntimeError("unavailable")
        return [paper(query)]

    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([ScopedSearcher("a", search)]))
    app = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo",
                               research_workflow=workflow)
    brief = tmp_path / "brief.json"
    root = tmp_path / "run"
    command = ["discover", "research", "--brief", str(brief)]
    brief.write_text(json.dumps({**BRIEF, "queries": ["routes"]}))
    assert run_cli([*command, "--output", str(root)], application=app) == 0
    capsys.readouterr()
    before = {p: p.read_bytes() for p in root.iterdir() if p.is_file()}
    brief.write_text(json.dumps({**BRIEF, "queries": ["routes", "maps"]}))
    assert run_cli([*command, "--extend", str(root)], application=app) == 0
    result = json.loads(capsys.readouterr().out)
    child = Path(result["run_manifest"]).parent
    assert child.parent == root / "follow-ups"
    assert calls == ["Planning", "routes", "routes", "maps"]
    assert all(p.read_bytes() == data for p, data in before.items())
    assert {r["key"] for r in records(child)} == {"Planning", "routes", "maps"}
    progress = read_run_manifest(child)["follow_up"]
    assert progress == result["follow_up"]
    assert progress["reused_requests"] == 1 and progress["added_candidates"] == 2
    assert progress["parent_candidates_sha256"] == read_run_manifest(root)["candidates_sha256"]
    assert "provider_failures" not in result["saturation_signals"]
    workflow.run({**BRIEF, "queries": ["routes", "maps"]}, tmp_path / "third", extend=child)
    assert len(calls) == 4


def test_changed_scope_rechecks_requests_and_excludes_prior_out_of_scope_papers(tmp_path):
    calls = []

    def search(query, rows):
        calls.append(rows)
        return [paper("old", 2018), paper("new")]

    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([search]))
    workflow.run(BRIEF, tmp_path / "first")
    workflow.run({**BRIEF, "scope": {"years": [2024]}}, tmp_path / "next",
                 extend=tmp_path / "first")
    assert calls == [25, 25]
    assert [r["key"] for r in records(tmp_path / "next")] == ["new"]


def test_wider_graph_reuses_prior_edges_and_runs_only_new_seeds(tmp_path):
    calls = []

    def expand(seed, direction, limit):
        calls.append((seed, direction, limit))
        return [paper(seed[-1])] if direction == "references" else []

    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([], graph_expanders=[expand]))
    brief = {**BRIEF, "seed_papers": ["10.1000/a", "10.1000/b"]}
    for count in [1, 2]:
        workflow.run({**brief, "analysis": {"graph_seed_limit": count}}, tmp_path / str(count),
                     extend=tmp_path / "1" if count == 2 else None)
    assert len(calls) == 6
    graph = json.loads((tmp_path / "2" / "citation-graph.json").read_text())
    assert [edge["seed"] for edge in graph["edges"]] == brief["seed_papers"]
    assert read_run_manifest(tmp_path / "2")["follow_up"]["reused_requests"] == 3


def test_truncated_search_must_be_repeated_when_raising_maximum(tmp_path):
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [paper("a"), paper("b")]]))
    workflow.run({**BRIEF, "analysis": {"max_candidates": 1}}, tmp_path / "first")
    workflow.run(BRIEF, tmp_path / "next", extend=tmp_path / "first")
    assert len(records(tmp_path / "next")) == 2


def test_invalid_parent_and_output_are_rejected_before_network(tmp_path):
    calls = []
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: calls.append(q) or [paper("a")]]))
    workflow.run(BRIEF, tmp_path / "first")
    with pytest.raises(ValueError, match="immutable"):
        workflow.run(BRIEF, tmp_path / "first")
    with pytest.raises(ValueError, match="question"):
        workflow.run({**BRIEF, "research_question": "Different"}, tmp_path / "new",
                     extend=tmp_path / "first")
    (tmp_path / "first" / "research-candidates.jsonl").write_bytes(b"")
    with pytest.raises(ValueError, match="SHA-256"):
        workflow.run(BRIEF, tmp_path / "new", extend=tmp_path / "first")
    assert calls == ["Planning"]


@pytest.mark.parametrize("name", ["citation-graph.json", "research-plan.json", "search-saturation.json"])
def test_discovery_sidecars_are_verified_before_reuse(tmp_path, name):
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("a")]]))
    workflow.run(BRIEF, tmp_path)
    (tmp_path / name).write_text("{}")
    with pytest.raises(ValueError, match="SHA-256"):
        read_run_manifest(tmp_path)


def test_empty_search_does_not_signal_stability(tmp_path):
    result = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: []])).run(BRIEF, tmp_path)
    assert "no_candidates" in result.saturation_signals
    assert "stable_within_bounds" not in result.saturation_signals


def test_unicode_line_separators_survive_follow_up(tmp_path):
    from dataclasses import replace
    candidate = replace(paper("a"), abstract="One\u2028two\u2029three")
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [candidate]]))
    workflow.run(BRIEF, tmp_path / "first")
    workflow.run(BRIEF, tmp_path / "second", extend=tmp_path / "first")
    packet = json.loads((tmp_path / "second" / "research-candidates.jsonl").read_text(encoding="utf8"))
    assert packet["candidate"]["abstract"] == candidate.abstract


def test_an_unchanged_followup_preserves_the_last_search_signals(tmp_path):
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [paper("a"), paper("b"), paper("c")]]))
    first = workflow.run(BRIEF, tmp_path / "first")
    second = workflow.run(BRIEF, tmp_path / "second", extend=tmp_path / "first")
    assert "search_still_growing" in first.saturation_signals
    assert second.saturation_signals == first.saturation_signals


def test_two_different_synonym_queries_are_two_routes(tmp_path):
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [paper("a")] if q != "Planning" else []]))
    workflow.run({**BRIEF, "synonyms": ["route", "path"]}, tmp_path)
    record = json.loads((tmp_path / "search-saturation.json").read_text())
    assert record["boundary_papers"]["single_route"] == 0


def test_graph_only_followup_keeps_search_growth_without_counting_old_steps(tmp_path):
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [paper("a"), paper("b"), paper("c")]],
        graph_expanders=[lambda seed, direction, limit: [paper("a")]]))
    workflow.run(BRIEF, tmp_path / "first")
    result = workflow.run({**BRIEF, "analysis": {"graph_seed_limit": 3}},
                          tmp_path / "second", extend=tmp_path / "first")
    assert result.follow_up["attempted_requests"] == 9
    assert "search_still_growing" in result.saturation_signals
    assert "stable_within_bounds" not in result.saturation_signals
    assert any(item["action"] == "broaden_queries" for item in result.next_actions)
    data = json.loads((tmp_path / "second" / "search-saturation.json").read_text())
    assert not data["query_passes"]["steps"]


def test_graph_only_neighbors_do_not_turn_replay_into_another_hop(tmp_path):
    calls = []

    def expand(seed, direction, limit):
        calls.append(seed)
        return [paper(key, score=1) for key in ("x", "y", "z")] if direction == "citations" else []

    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: [paper("a")]], graph_expanders=[expand]))
    brief = {**BRIEF, "analysis": {"graph_seed_limit": 3}}
    workflow.run(brief, tmp_path / "first")
    result = workflow.run({**brief, "synonyms": ["maps"]},
                          tmp_path / "second", extend=tmp_path / "first")
    assert calls == ["10.1000/a"] * 3
    assert "citation_frontier_growing" in result.saturation_signals
    assert "stable_within_bounds" not in result.saturation_signals


def test_missing_graph_provider_never_claims_expansion(tmp_path):
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([lambda q, n: [paper("a")]]))
    result = workflow.run({**BRIEF, "analysis": {"graph_seed_limit": 2}}, tmp_path)
    graph = json.loads((tmp_path / "citation-graph.json").read_text())
    assert graph["bounds"]["expanded_seeds"] == []
    assert graph["bounds"]["skipped_seeds"] == ["10.1000/a"]
    assert "graph_unavailable" in result.saturation_signals


def test_new_high_ranked_paper_discloses_parent_candidate_cut_by_limit(tmp_path):
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer([
        lambda q, n: [paper(q, score=0.1 if q == "Planning" else 1)]]))
    workflow.run(BRIEF, tmp_path / "first")
    result = workflow.run({**BRIEF, "analysis": {"max_candidates": 1}, "queries": ["maps"]},
                          tmp_path / "next", extend=tmp_path / "first")
    assert result.follow_up["dropped_by_limit"] == 1
    assert result.follow_up["retained_candidates"] == 0
    assert result.follow_up["added_candidates"] == 1
    assert "candidate_limit_reached" in result.saturation_signals


def test_seed_doi_aliases_share_one_expansion_without_changing_other_ids(tmp_path):
    calls = []
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [], graph_expanders=[lambda seed, direction, n: calls.append(seed) or []]))
    workflow.run({**BRIEF, "seed_papers": ["doi:10.1000/A", "https://doi.org/10.1000/a",
                                         "arXiv:AbC"], "analysis": {"graph_seed_limit": 2}},
                 tmp_path)
    assert calls == ["10.1000/a"] * 3 + ["arXiv:AbC"] * 3


def test_blank_question_is_rejected_before_any_request(tmp_path):
    calls = []
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: calls.append(q) or []]))
    with pytest.raises(ValueError, match="research_question"):
        workflow.run({**BRIEF, "research_question": "  ", "queries": ["example"]}, tmp_path)
    assert not calls


def test_cli_research_phases_share_a_writer_lock(tmp_path, capsys):
    from acquire_research_papers.cli import _research_context

    calls = []
    workflow = ResearchWorkflow(discoverer=ResearchDiscoverer(
        [lambda q, n: calls.append(q) or [paper("a")]]))
    app = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo",
                               research_workflow=workflow)
    root = tmp_path / "run"
    brief = tmp_path / "brief.json"
    brief.write_text(json.dumps(BRIEF))
    command = ["discover", "research", "--brief", str(brief), "--output", str(root)]
    with _research_context(app.paths, root).lock():
        for args in [command, ["review", "research", "--run", str(root), "--decisions", str(brief)],
                     ["evidence", "research", "--run", str(root), "--records", str(brief)]]:
            assert run_cli(args, application=app) == 64
            assert "run is in use" in json.loads(capsys.readouterr().out)["message"]
        assert not calls and not root.exists()
    assert run_cli(command, application=app) == 0
    assert calls == ["Planning"]


def test_mac_research_lock_covers_path_variants_before_creation(tmp_path, monkeypatch):
    from acquire_research_papers import cli
    from acquire_research_papers.paths import AppPaths

    paths = AppPaths.for_root(tmp_path / "data")
    with monkeypatch.context() as patch:
        patch.setattr(cli.sys, "platform", "darwin")
        first = cli._research_context(paths, tmp_path / "Café")
        other = cli._research_context(paths, tmp_path / "CAFE\u0301")
    assert first.root == other.root
    assert not (tmp_path / "Café").exists()
