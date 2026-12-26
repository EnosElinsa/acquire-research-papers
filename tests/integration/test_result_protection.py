import json

import pytest

from acquire_research_papers import jobs
from acquire_research_papers.cli import Application, _research_context, run_cli


@pytest.mark.parametrize("option", ["--result-file", "--background"])
@pytest.mark.parametrize("relative", [
    "source/original.bib", "library/next.pdf", "library/.arp-backups/journal.json",
    "plans/.arp-staging/derived.bib", "plans/plan.json",
])
def test_plan_preview_keeps_reports_and_jobs_out_of_inputs(
    tmp_path, monkeypatch, capsys, option, relative,
):
    from acquire_research_papers.library.plans import save_plan

    monkeypatch.setattr(jobs, "start", lambda *a, **kw: pytest.fail("unexpected job"))
    plan = tmp_path / "plans/plan.json"
    source = tmp_path / "source"
    source.mkdir()
    (source / "original.bib").write_bytes(b"original")
    save_plan([], source_root=source, target_root=tmp_path / "library", output=plan, mode="import")
    original = plan.read_bytes()
    path = tmp_path / relative
    for flags in ([str(plan)], ["--plan", str(plan), "--rollback"]):
        assert run_cli([option, str(path), "library", "apply", "--preview", *flags]) == 64
        error = json.loads(capsys.readouterr().out)
        assert option in error["message"]
    assert (source / "original.bib").read_bytes() == b"original" and plan.read_bytes() == original
    assert not (tmp_path / "library").exists()
    assert not (plan.parent / ".arp-staging").exists()


def test_plan_preview_can_save_a_separate_report_only_for_one_plan(tmp_path, capsys):
    from acquire_research_papers.library.plans import save_plan

    plan = tmp_path / "plan.json"
    target = tmp_path / "library"
    report = tmp_path / "reports/result.json"
    save_plan([], source_root=tmp_path / "source", target_root=target, output=plan, mode="import")
    cmd = ["library", "apply", str(plan), "--preview", "--result-file", str(report)]
    assert run_cli([*cmd, "--plan", str(tmp_path / "different.json")]) == 64
    assert "one plan" in json.loads(capsys.readouterr().out)["message"]
    assert not report.exists()
    assert run_cli(cmd) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ready"] and result == json.loads(report.read_bytes())
    assert not target.exists()


@pytest.mark.parametrize(("argv", "path"), [
    (["fetch", "--input-file", "papers", "--output", "out"], "papers"),
    (["fetch", "--input-file", "papers", "--output", "out"], "out/fetch-ledger.jsonl"),
    (["manual-fetch", "--pdf", "p.pdf", "--output", "out"], "p.pdf"),
    (["discover", "corpus", "--spec", "spec", "--output", "out"], "spec"),
    (["discover", "corpus", "--spec", "spec", "--output", "out"], "out/candidates.jsonl"),
    (["review", "corpus", "--run", "out", "--decisions", "decisions"], "decisions"),
    (["review", "corpus", "--run", "out", "--decisions", "decisions"], "out/review-manifest.json"),
    (["acquire", "corpus", "--selection", "selected", "--output", "out"], "selected"),
    (["acquire", "corpus", "--selection", "selected", "--output", "out"], "out/selection-binding.json"),
    (["job", "status", "--job", "job"], "job/job.json"),
    (["--version", "--env-file", "local.env"], "local.env"),
    (["metadata", "enrich", "--input", "in.json", "--output", "other"], "in.json"),
    (["metadata", "resolve", "--input", "in.json", "--output", "other"], "in.json"),
    (["export", "--input", "in.json", "--format", "csv", "--output", "out"], "in.json"),
    (["collection", "merge", "--left", "a", "--right", "b", "--output", "out"], "b"),
    (["run", "status", "--run", "run"], "run/run-context.json"),
    (["selection", "freeze", "--records", "a", "--decisions", "b", "--run", "run"],
     "run/selection-manifest.json"),
    (["acquire", "selection", "--selection", "selected", "--output", "out"],
     "out/selection-binding.json"),
])
def test_command_never_replaces_inputs_or_managed_files(argv, path, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / path
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(b"original")
    app = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo")
    try:
        assert run_cli([*argv, "--result-file", path], application=app) == 64
        error = json.loads(capsys.readouterr().out)
        assert error["error_code"] == "invalid_input" and "--result-file" in error["message"]
        assert target.read_bytes() == b"original"
    finally:
        app.registry.close()


def test_background_rejects_reserved_paths_before_spawn(tmp_path, capsys, monkeypatch):
    def spawn(*args, **kwargs):
        return {"status": "started"}
    monkeypatch.setattr(jobs, "start", spawn)
    root = tmp_path / "job"
    for name in (jobs.JOB_FILE, jobs.EXIT_FILE, jobs.STOP_FILE, jobs.PROGRESS_FILE,
                 jobs.OUTPUT_FILE, "result.json"):
        args = ["--background", str(root), "fetch", "--input", "10.1000/paper",
                "--output", str(tmp_path / "out"), "--result-file", str(root / name)]
        assert run_cli(args) == (0 if name == "result.json" else 64)
        assert not root.exists()
    assert "started" in capsys.readouterr().out


def test_corpus_review_and_discovery_share_writer_lock(tmp_path, capsys):
    root = tmp_path / "output"
    app = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo",
                               corpus_discovery=object())
    try:
        with _research_context(app.paths, root).lock():
            for command in [
                ["discover", "corpus", "--spec", "missing", "--output", str(root)],
                ["review", "corpus", "--run", str(root), "--decisions", "unused"],
                ["review", "template", "--run", str(root), "--output", str(tmp_path / "tmp"),
                 "--reviewer", "user", "--rule-version", "1"],
            ]:
                assert run_cli(command, application=app) == 64
                assert "in use" in json.loads(capsys.readouterr().out)["message"]
                assert not root.exists()
    finally:
        app.registry.close()


def test_duplicate_background_never_starts_a_job(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(jobs, "start", lambda *a, **k: pytest.fail("unexpected spawn"))
    path = str(tmp_path / "one")
    assert run_cli(["--background", path, "--background=" + path, "fetch",
                    "--input", "paper", "--output", str(tmp_path / "out")]) == 64
    assert "exactly once" in json.loads(capsys.readouterr().out)["message"]
    with pytest.raises(SystemExit):
        run_cli(["--back", path, "fetch", "--input", "paper", "--output", path])


def test_job_wait_must_be_finite(tmp_path, capsys):
    assert run_cli(["job", "status", "--job", str(tmp_path), "--wait", "nan"]) == 64
    assert "finite" in json.loads(capsys.readouterr().out)["message"]


def test_result_cannot_replace_environment_selected_config(tmp_path, monkeypatch, capsys):
    target = tmp_path / "private.env"
    target.write_bytes(b"unchanged")
    monkeypatch.setenv("ARP_ENV_FILE", str(target))
    assert run_cli(["--version", "--result-file", str(target)]) == 64
    assert "environment file" in json.loads(capsys.readouterr().out)["message"]
    assert target.read_bytes() == b"unchanged"


@pytest.mark.parametrize("target", ["paper.pdf", "paper.md", "selected-papers.jsonl",
                                    "cache", "registry"])
def test_result_file_protects_indirect_inputs_before_even_error_output(
    tmp_path, monkeypatch, target, capsys,
):
    from acquire_research_papers.selection import SelectionStore

    monkeypatch.chdir(tmp_path)
    app = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo")
    try:
        if target == "selected-papers.jsonl":
            selection = SelectionStore.write(tmp_path / "selection", {}, ())
            path = selection.selected_path
            command = ["acquire", "selection", "--selection", str(selection.manifest_path)]
        elif target in {"cache", "registry"}:
            command = ["parse", "--pdf", "missing.pdf"]
            path = app.paths.registry if target == "registry" else app.paths.cache / "paper.md"
            if target == "cache":
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"original")
        else:
            path = tmp_path / target
            path.write_bytes(b"original")
            source = tmp_path / "parse.json"
            source.write_text(json.dumps({"pdf": "paper.pdf", "markdown": "paper.md"}))
            command = ["evidence", "validate", "--parse-result", str(source),
                       "--records", "missing.json"]
        before = path.read_bytes()
        assert run_cli([*command, "--output", "out", "--result-file", str(path)],
                       application=app) == 64
        assert "--result-file" in json.loads(capsys.readouterr().out)["message"]
        assert before == path.read_bytes()
        assert not (tmp_path / "out").exists()
    finally:
        app.registry.close()


@pytest.mark.parametrize("command", [["acquire", "corpus"], ["manual-fetch"]])
def test_nested_selection_is_protected_before_background_launch(tmp_path, command, monkeypatch, capsys):
    monkeypatch.setattr(jobs, "start", lambda *a, **k: pytest.fail("unexpected spawn"))
    manifest = tmp_path / "selection-manifest.json"
    manifest.write_text(json.dumps({"selected_file": r"nested\kept.jsonl"}))
    target = tmp_path / "nested" / "kept.jsonl"
    target.parent.mkdir()
    target.write_bytes(b"unchanged")
    assert run_cli(["--background", str(tmp_path / "job"), *command, "--selection", str(manifest),
                    "--output", str(tmp_path / "out"), "--result-file", str(target)]) == 64
    assert "--result-file" in json.loads(capsys.readouterr().out)["message"]
    assert target.read_bytes() == b"unchanged"


@pytest.mark.parametrize("command", [
    ["evidence", "validate", "--parse-result", "bad.json", "--records", "records"],
    ["acquire", "selection", "--selection", "bad.json"],
])
def test_invalid_indirect_input_still_writes_separate_error(tmp_path, command, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bad.json").write_bytes(b"not json")
    result = tmp_path / "error.json"
    assert run_cli([*command, "--output", "out", "--result-file", str(result)]) == 64
    assert json.loads(result.read_bytes()) == json.loads(capsys.readouterr().out)
    assert (tmp_path / "bad.json").read_bytes() == b"not json"


@pytest.mark.parametrize("source", ["legacy", "input", "output"])
def test_status_cannot_overwrite_an_artifact_it_just_checked(tmp_path, source, capsys):
    from acquire_research_papers.run_context import RunContext

    run = tmp_path / "run"
    run.mkdir()
    if source == "legacy":
        target = run / "discovery-manifest.json"
        target.write_text(json.dumps({"schema_version": 1, "status": "review_required"}))
    else:
        original = tmp_path / "original.json"
        report = tmp_path / "report.json"
        original.write_bytes(b"original")
        report.write_bytes(b"report")
        RunContext(run).execute("test", inputs=[original], parameters={},
                                operation=lambda: {"status": "complete", "outputs": [str(report)]})
        target = original if source == "input" else report
    before = target.read_bytes()
    assert run_cli(["run", "status", "--run", str(run), "--result-file", str(target)]) == 64
    assert "--result-file" in json.loads(capsys.readouterr().out)["message"]
    assert target.read_bytes() == before
