"""Capability reports must not overwrite their dependencies or reuse changed records."""

import json
from pathlib import Path

import pytest

from acquire_research_papers.acquisition.corpus import CorpusAcquisitionWorkflow
from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.cli import Application, run_cli
from acquire_research_papers.discovery.contracts import (
    CandidateMetadata, DiscoveryBatch, DiscoveryDiagnostic,
)
from acquire_research_papers.run_context import RunContext
from acquire_research_papers.selection import SelectionStore


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    application = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo")
    try:
        yield application
    finally:
        application.registry.close()


@pytest.mark.parametrize(("command", "destination"), [
    (["metadata", "resolve", "--input", "record.json"], "record.json"),
    (["export", "--format", "csv", "--input", "rows.json"], "rows.json"),
    (["collection", "merge", "--left", "rows.json", "--right", "other.json"], "other.json"),
    (["metadata", "resolve", "--input", "10.1234/x", "--run", "run"], "run/run-context.json"),
    (["metadata", "resolve", "--input", "10.1234/x", "--run", "run"], "run/.arp-run.lock"),
    (["metadata", "resolve", "--input", "10.1234/x", "--env-file", "test.env"], "test.env"),
    (["metadata", "resolve", "--input", "10.1234/x"], "app/paper-acquisition/registry.sqlite"),
    (["parse", "--pdf", "source.pdf"], "app/cache/acquire-research-papers/entry/paper.md"),
])
def test_ordinary_output_cannot_replace_inputs_or_internal_files(app, capsys, command, destination):
    Path("record.json").write_text('{"doi":"10.1234/a"}')
    Path("rows.json").write_text('[{"doi":"10.1234/a"}]')
    Path("other.json").write_text("[]")
    Path("test.env").write_text("fixture")
    target = Path(destination)
    before = target.read_bytes() if target.is_file() else None
    assert run_cli([*command, "--output", destination], application=app) == 64
    assert "--output" in json.loads(capsys.readouterr().out)["message"]
    assert (target.read_bytes() if target.is_file() else None) == before
    assert not Path("run").exists()


@pytest.mark.parametrize("filename", ["paper.pdf", "paper.md"])
@pytest.mark.parametrize("with_run", [False, True])
def test_evidence_cannot_replace_its_indirect_input(app, capsys, filename, with_run):
    pdf, markdown = Path("paper.pdf"), Path("paper.md")
    pdf.write_bytes(b"pdf")
    markdown.write_bytes(b"markdown")
    Path("parse.json").write_text(json.dumps({
        "pdf": str(pdf), "markdown": str(markdown), "full_text_sha256": sha256_file(pdf),
        "markdown_sha256": sha256_file(markdown),
    }))
    Path("records.json").write_text("[]")
    command = ["evidence", "validate", "--parse-result", "parse.json", "--records", "records.json",
               "--output", filename]
    if with_run:
        command.extend(["--run", "run"])
    assert run_cli(command, application=app) == 64
    assert "--output" in json.loads(capsys.readouterr().out)["message"]
    assert pdf.read_bytes() == b"pdf" and markdown.read_bytes() == b"markdown"
    assert not Path("run").exists()


def test_acquisition_binding_is_checked_before_reuse(app, capsys):
    selection = SelectionStore.write(Path("selection"), {}, ())
    app.corpus_acquisition = CorpusAcquisitionWorkflow(acquirer=lambda *a: None)
    command = ["acquire", "selection", "--selection", str(selection.manifest_path),
               "--output", "delivery", "--run", "run"]
    assert run_cli(command, application=app) == 0
    capsys.readouterr()
    binding = Path("delivery/selection-binding.json")
    binding.write_text("{}")
    assert RunContext(Path("run")).status()["next_actions"][0]["reason"] == "output_changed"
    assert run_cli(command, application=app) == 64
    assert "binding" in json.loads(capsys.readouterr().out)["message"]
    assert binding.read_text() == "{}"


@pytest.mark.parametrize("partial", [True, False])
def test_changed_candidate_output_does_not_seed_a_run_cache_miss(app, capsys, partial):
    requests = []

    class Coordinator:
        def discover(self, request, **options):
            requests.append(request)
            paper = CandidateMetadata("ok", "Planning", 2025, "Journal", 1, True, ("title",),
                                      doi="10.1234/current")
            errors = (DiscoveryDiagnostic("other", "query", "offline", "failed"),) if (
                partial and len(requests) == 1) else ()
            return DiscoveryBatch((paper,), diagnostics=errors, covered_slices=("search",))

    app.candidate_coordinator = Coordinator()
    command = ["discover", "candidates", "--query", "planning", "--output", "out.json",
               "--run", "run"]
    assert run_cli(command, application=app) == 0
    capsys.readouterr()
    target = Path("out.json")
    data = json.loads(target.read_bytes())
    data["records"][0].update(key="changed", doi="10.1234/changed")
    target.write_text(json.dumps(data))
    assert RunContext(Path("run")).status()["next_actions"][0]["reason"] == "output_changed"
    assert run_cli(command, application=app) == 0
    result = json.loads(capsys.readouterr().out)
    assert not requests[-1].seed_candidates and not requests[-1].completed_slices
    assert [r["key"] for r in result["records"]] == ["ok"]
    assert not result["resumed"]


def test_verified_partial_candidate_output_still_resumes(app, capsys):
    requests = []

    class Coordinator:
        def discover(self, request, **options):
            requests.append(request)
            return DiscoveryBatch(covered_slices=("done",), diagnostics=(
                DiscoveryDiagnostic("other", "query", "offline", "failed"),))

    app.candidate_coordinator = Coordinator()
    command = ["discover", "candidates", "--query", "planning", "--output", "out.json",
               "--run", "run"]
    for _ in range(2):
        assert run_cli(command, application=app) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "partial"
    assert requests[-1].completed_slices == frozenset({"done"})


def test_output_report_missing_from_both_step_lists_forces_a_refresh(app, capsys):
    command = ["metadata", "resolve", "--input", "10.1234/a", "--output", "identity.json",
               "--run", "run"]
    assert run_cli(command, application=app) == 0
    capsys.readouterr()
    context = RunContext(Path("run"))
    state = json.loads(context.path.read_bytes())
    step, = state["steps"].values()
    step["artifacts"] = []
    step["result"]["outputs"] = []
    context.path.write_text(json.dumps(state), encoding="utf8")
    Path("identity.json").write_text("changed")
    assert run_cli(command, application=app) == 0
    assert not json.loads(capsys.readouterr().out).get("reused")
    assert json.loads(Path("identity.json").read_bytes())["identity"] == "doi:10.1234/a"


def test_reusing_a_run_with_lock_as_input_does_not_truncate_it(app, capsys):
    root = Path("run")
    root.mkdir()
    source = root / ".arp-run.lock"
    source.write_text('[{"title": "must survive"}]')
    before = source.read_bytes()
    assert run_cli(["export", "--input", str(source), "--format", "csv", "--output", "output.csv",
                    "--run", str(root)], application=app) == 64
    assert "--run" in json.loads(capsys.readouterr().out)["message"]
    assert source.read_bytes() == before
    assert not (root / "run-context.json").exists()
