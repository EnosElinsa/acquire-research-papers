import json

import pytest

from acquire_research_papers import jobs
from acquire_research_papers.cli import Application, _research_context, run_cli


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
