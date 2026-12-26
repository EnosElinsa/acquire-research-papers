from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from acquire_research_papers import jobs
from acquire_research_papers.cli import run_cli

SOURCE = Path(__file__).resolve().parents[2] / "src"


def test_a_background_command_runs_in_its_own_process_and_reports_its_result(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path / "config"))
    monkeypatch.setenv("ARP_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        filter(None, (str(SOURCE), os.environ.get("PYTHONPATH")))))
    job = tmp_path / "job"
    argv = ["fetch", "--input", "not a reference", "--output", str(tmp_path / "out")]

    started = jobs.start(job, "fetch", argv)
    report = jobs.status(job, wait_seconds=90)

    assert started["status"] == "started"
    assert report["status"] == "finished", report
    assert report["exit_code"] == 64
    assert report["result"]["error_code"] == "invalid_input"
    assert json.loads((job / jobs.JOB_FILE).read_text())["command"] == argv


def test_stop_ends_the_command_like_ctrl_c_and_is_reported(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / jobs.JOB_FILE).write_text(json.dumps(
        {"schema_version": 1, "command": ["manual-fetch"], "pid": os.getpid(), "started_at": "x"}))

    def runner(argv):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            time.sleep(0.05)
        pytest.fail("the stop request did not interrupt the command")

    threading.Timer(0.3, lambda: jobs.stop(job, alive=lambda pid: True)).start()
    code = jobs.run(job, ["manual-fetch"], runner=runner)

    assert code == 130
    report = jobs.status(job, alive=lambda pid: False)
    assert (report["status"], report["exit_code"]) == ("stopped", 130)


def test_a_vanished_process_without_an_exit_record_is_reported_as_crashed(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / jobs.JOB_FILE).write_text(json.dumps(
        {"schema_version": 1, "command": ["acquire", "corpus"], "pid": 12345, "started_at": "x"}))
    (job / jobs.PROGRESS_FILE).write_text("first\n\nsecond\n", encoding="utf-8")

    running = jobs.status(job, alive=lambda pid: True)
    crashed = jobs.status(job, alive=lambda pid: False)

    assert running["status"] == "running"
    assert running["progress"] == ["first", "second"]
    assert crashed["status"] == "crashed"


def test_waiting_returns_as_soon_as_the_job_ends(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / jobs.JOB_FILE).write_text(json.dumps(
        {"schema_version": 1, "command": ["discover"], "pid": 1, "started_at": "x"}))
    clock = {"now": 0.0}

    def sleeper(seconds):
        clock["now"] += seconds
        if clock["now"] >= 3:
            (job / jobs.OUTPUT_FILE).write_text('{"status": "review_required"}\n')
            (job / jobs.EXIT_FILE).write_text('{"exit_code": 0, "stop_requested": false}')

    report = jobs.status(job, wait_seconds=60, alive=lambda pid: True, sleeper=sleeper,
                         monotonic=lambda: clock["now"])
    assert report["status"] == "finished"
    assert report["result"] == {"status": "review_required"}
    assert clock["now"] == 3


def test_the_child_is_detached_from_the_calling_shell(tmp_path):
    calls = []

    class Process:
        pid = 4321

    def popen(command, **options):
        calls.append((command, options))
        return Process()

    started = jobs.start(tmp_path / "job", "acquire", ["acquire", "corpus"], popen=popen,
                         executable="python")

    command, options = calls[-1]
    assert command[:7] == ["python", "-m", "acquire_research_papers", "job", "run", "--job",
                           str((tmp_path / "job").resolve())]
    assert command[7:] == ["--", "acquire", "corpus"]
    assert options["stdin"] == subprocess.DEVNULL
    assert options["env"]["PYTHONIOENCODING"] == "utf-8"
    if os.name == "nt":
        assert options["creationflags"] & subprocess.DETACHED_PROCESS
    else:
        assert options["start_new_session"] is True
    assert started["pid"] == 4321


def test_background_rejects_interactive_commands_and_reused_directories(tmp_path, capsys):
    used = tmp_path / "used"
    used.mkdir()
    (used / "file").write_text("x")

    assert run_cli(["--background", str(tmp_path / "job"), "config", "status"]) == 64
    assert "--background runs only" in json.loads(capsys.readouterr().out)["message"]
    assert run_cli(["--background", str(used), "discover", "corpus", "--spec", "s.yaml",
                    "--output", str(tmp_path / "out")]) == 64
    assert "new or empty" in json.loads(capsys.readouterr().out)["message"]


def test_job_list_reports_indexed_jobs_newest_first_and_skips_removed_ones(tmp_path):
    index = tmp_path / "data" / jobs.INDEX_FILE

    class Process:
        pid = 777

    for name in ("old", "removed", "new"):
        jobs.start(tmp_path / name, "acquire", ["acquire", "corpus"], index=index,
                   popen=lambda command, **options: Process(), executable="python")
    (tmp_path / "old" / jobs.EXIT_FILE).write_text('{"exit_code": 0, "stop_requested": false}')
    (tmp_path / "old" / jobs.OUTPUT_FILE).write_text('{"status": "delivered"}\n')
    for path in (tmp_path / "removed").iterdir():
        path.unlink()
    (tmp_path / "removed").rmdir()

    listed = jobs.list_jobs(index, alive=lambda pid: True)

    assert [Path(job["job"]).name for job in listed["jobs"]] == ["new", "old"]
    assert [job["status"] for job in listed["jobs"]] == ["running", "finished"]
    assert listed["jobs"][1]["result_status"] == "delivered"
    assert listed["running"] == 1


def test_the_background_option_is_removed_from_the_child_command():
    assert jobs.strip_background_option(
        ["--background", "j", "acquire", "corpus", "--output", "o"]) == [
        "acquire", "corpus", "--output", "o"]
    assert jobs.strip_background_option(["--background=j", "fetch", "--input", "x"]) == [
        "fetch", "--input", "x"]


def test_force_stop_kills_the_process_and_records_the_request(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / jobs.JOB_FILE).write_text(json.dumps(
        {"schema_version": 1, "command": ["fetch"], "pid": 999999, "started_at": "x"}))
    killed = []
    result = jobs.stop(job, force=True, alive=lambda pid: True, kill=killed.append)
    assert result["status"] == "killed"
    assert killed == [999999]
    assert (job / jobs.STOP_FILE).exists()


def test_the_result_is_on_disk_when_the_exit_record_appears(tmp_path, monkeypatch):
    # stdout of a background job is a block-buffered file; before the fix the result line
    # stayed in the buffer until the process exited, so job status reported result null.
    job = tmp_path / "job"
    job.mkdir()
    (job / jobs.JOB_FILE).write_text(json.dumps(
        {"schema_version": 1, "command": ["fetch"], "pid": os.getpid(), "started_at": "x"}))
    with (job / jobs.OUTPUT_FILE).open("w", encoding="utf-8", buffering=1 << 16) as stdout:
        monkeypatch.setattr("sys.stdout", stdout)

        def runner(argv):
            print(json.dumps({"status": "error", "error_code": "network_transient",
                              "message": "IEEE PDF request timed out"}))
            return 75

        jobs.run(job, ["fetch"], runner=runner)
        report = jobs.status(job, alive=lambda pid: False)

    assert report["result"]["error_code"] == "network_transient"
    assert (report["result_status"], report["error_code"], report["message"]) == (
        "error", "network_transient", "IEEE PDF request timed out")


def test_a_stopped_job_without_a_result_says_so(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / jobs.JOB_FILE).write_text(json.dumps(
        {"schema_version": 1, "command": ["discover"], "pid": 1, "started_at": "x"}))
    (job / jobs.EXIT_FILE).write_text(json.dumps(
        {"exit_code": 130, "finished_at": "y", "stop_requested": True}))

    report = jobs.status(job, alive=lambda pid: False)

    assert (report["status"], report["result"], report["result_status"]) == (
        "stopped", None, None)
    assert "rerun it with the same output" in report["message"]


def test_status_and_list_preserve_unicode_in_large_json_lines(tmp_path):
    job = tmp_path / "research jobs"
    index = tmp_path / "index"
    args = ["--env-file", "papers.env", "discover", "candidates"]
    started = jobs.start(job, "discover", args, index=index,
                         popen=lambda *a, **kw: type("Child", (), {"pid": 123})())
    result = {"status": "complete", "abstract": "a\u2028b\u0085c\u2029" * 20000}
    (job / jobs.OUTPUT_FILE).write_bytes((
        '{"status":"older"}\n' + json.dumps(result, ensure_ascii=False) + "\r\ntruncated"
    ).encode("utf-8"))
    (job / jobs.EXIT_FILE).write_text('{"exit_code":0}')
    report = jobs.status(job)
    assert report["result"] == result
    assert report["command"] == "discover"
    assert jobs.list_jobs(index)["jobs"][0]["result_status"] == "complete"
    assert f'"{job.resolve()}"' in started["next_actions"][0]["command"]


def test_poll_reads_only_the_final_progress_tail_and_list_skips_progress(tmp_path, monkeypatch):
    job = tmp_path / "job"
    index = tmp_path / "index"
    jobs.start(job, "fetch", ["fetch"], index=index,
               popen=lambda *a, **kw: type("Child", (), {"pid": 123})())
    lines = [f"line {i} \u2028" + "a" * 5000 for i in range(600)]
    (job / jobs.PROGRESS_FILE).write_bytes("\r\n\r\n".join(lines).encode("utf-8"))
    opened = []
    original = Path.open

    def track(path, *args, **kwargs):
        if path.name == jobs.PROGRESS_FILE:
            opened.append(args[0] if args else "r")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track)
    now = [0.0]
    report = jobs.status(job, wait_seconds=4, alive=lambda pid: True,
                         sleeper=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0])
    assert report["progress"] == lines[-jobs.PROGRESS_LINES:]
    jobs.list_jobs(index, alive=lambda pid: True)
    assert opened == ["rb"]


def test_failed_spawn_can_retry_the_same_job_directory(tmp_path):
    def fail(*args, **kwargs):
        raise OSError("spawn failed")

    job = tmp_path / "job"
    with pytest.raises(OSError, match="spawn failed"):
        jobs.start(job, "fetch", ["fetch"], popen=fail)
    assert not list(job.iterdir())


def test_lost_index_does_not_claim_a_running_job_failed_to_start(tmp_path):
    index = tmp_path / "unavailable"
    index.mkdir()
    result = jobs.start(tmp_path / "job", "fetch", ["fetch"], index=index,
                        popen=lambda *a, **kw: type("Child", (), {"pid": 123})())
    assert result["status"] == "started"
    assert result["indexed"] is False
    assert jobs.status(Path(result["job"]), alive=lambda pid: True)["status"] == "running"


def test_lost_metadata_preserves_started_job_and_logs_without_indexing(tmp_path, monkeypatch):
    job, index = tmp_path / "job", tmp_path / "index"
    launches = []

    def popen(command, **options):
        launches.append(command)
        options["stdout"].write(b"output")
        options["stderr"].write(b"progress")
        return type("Child", (), {"pid": 123})()

    def fail(path, value):
        assert path == job.resolve() / jobs.JOB_FILE
        raise OSError("private error details")

    monkeypatch.setattr(jobs, "_write_json", fail)
    result = jobs.start(job, "fetch", ["fetch"], index=index, popen=popen)
    assert len(launches) == 1
    assert (result["status"], result["job"], result["pid"]) == ("started", str(job.resolve()), 123)
    assert result["metadata_written"] is False and result["indexed"] is False
    assert result["next_actions"] == [] and not index.exists()
    assert jobs.OUTPUT_FILE in result["message"] and "do not" in result["message"]
    assert "private" not in result["message"]
    assert (job / jobs.OUTPUT_FILE).read_bytes() == b"output"
    assert (job / jobs.PROGRESS_FILE).read_bytes() == b"progress"


def test_list_skips_bad_index_and_metadata_rows_without_losing_other_jobs(tmp_path):
    index = tmp_path / "index"
    for folder in ("good", "broken"):
        jobs.start(tmp_path / folder, "fetch", ["fetch"], index=index,
                   popen=lambda *a, **kw: type("Child", (), {"pid": 123})())
    with index.open("ab") as stream:
        stream.write(b"\xff\n{}\n")
    (tmp_path / "broken" / jobs.JOB_FILE).write_text(
        '{"command":{"bad":false},"schema_version":1,"pid":1}')
    listed = jobs.list_jobs(index, alive=lambda pid: True)
    assert [row["job"] for row in listed["jobs"]] == [str((tmp_path / "good").resolve())]


@pytest.mark.parametrize("pid", [-1, 0, True, 2**65])
def test_invalid_job_pid_is_rejected_before_process_operations(tmp_path, pid):
    (tmp_path / jobs.JOB_FILE).write_text(json.dumps(
        {"schema_version": 1, "command": ["fetch"], "pid": pid}))
    with pytest.raises(ValueError, match="not a background job"):
        jobs.stop(tmp_path, force=True, alive=lambda p: pytest.fail("invalid pid"))


def test_corrupt_exit_record_never_claims_a_finished_job(tmp_path):
    (tmp_path / jobs.JOB_FILE).write_text(json.dumps(
        {"schema_version": 1, "command": ["fetch"], "pid": 123}))
    (tmp_path / jobs.EXIT_FILE).write_text('{"stop_requested":false}')
    assert jobs.status(tmp_path, alive=lambda p: False)["status"] == "crashed"


def test_force_stop_reports_result_if_the_job_ended_during_stop(tmp_path):
    (tmp_path / jobs.JOB_FILE).write_text(json.dumps(
        {"schema_version": 1, "command": ["fetch"], "pid": 123}))

    def finished(pid):
        (tmp_path / jobs.EXIT_FILE).write_text('{"exit_code":0,"stop_requested":false}')
        raise ProcessLookupError(pid)

    report = jobs.stop(tmp_path, force=True, alive=lambda p: True, kill=finished)
    assert report["status"] == "finished" and report["exit_code"] == 0


@pytest.mark.parametrize("wait", [float("inf"), float("nan")])
def test_wait_requires_a_finite_duration(tmp_path, wait):
    with pytest.raises(ValueError, match="--wait"):
        jobs.status(tmp_path, wait_seconds=wait)


def test_racing_launch_does_not_overwrite_another_jobs_logs(tmp_path, monkeypatch):
    job = tmp_path / "job"
    job.mkdir()
    original = Path.mkdir

    def racing_mkdir(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path == job.resolve():
            (path / jobs.OUTPUT_FILE).write_bytes(b"retained")
        return result

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)
    with pytest.raises(FileExistsError):
        jobs.start(job, "fetch", ["fetch"], popen=lambda *a, **kw: pytest.fail("duplicate"))
    assert (job / jobs.OUTPUT_FILE).read_bytes() == b"retained"
