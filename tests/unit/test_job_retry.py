"""Countdowns come from recorded job output, never from mutable delivery paths."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from acquire_research_papers import jobs
from acquire_research_papers.acquisition import retry
from acquire_research_papers.cli import run_cli
from acquire_research_papers.paths import AppPaths

NOW = datetime(2026, 12, 31, 23, 59, 58, 500000, tzinfo=UTC)
FIRST = "2027-01-01T00:00:00+00:00"
SECOND = "2027-01-01T00:01:00+00:00"
TIMING = {"next_retry_at", "retry_due", "retry_in_seconds"}


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("ARP_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path / "config"))
    monkeypatch.setattr(retry, "utc_now", lambda: NOW)
    root = tmp_path / "private" / "job"
    index = AppPaths.default().runs.parent / jobs.INDEX_FILE
    jobs.start(root, "fetch", ["fetch", "--input-file", "private-input.txt"], index=index,
               popen=lambda *a, **kw: type("Child", (), {"pid": os.getpid()})())
    return root, index


def finish(root, result):
    (root / jobs.OUTPUT_FILE).write_text(json.dumps(result) + "\n", encoding="utf8")
    (root / jobs.EXIT_FILE).write_text('{"exit_code": 0}', encoding="utf8")


def timing(row):
    return {key: row[key] for key in TIMING if key in row}


def assert_summary_omits_inputs(summary, root):
    # macOS resolves temporary directories under /private/var.
    assert summary["job"] == str(root.resolve())
    assert "private" not in json.dumps({k: v for k, v in summary.items() if k != "job"})


def test_commands_recalculate_countdown_read_only_and_keep_original_result(
    tmp_path, job, capsys, monkeypatch,
):
    root, _ = job
    result = {"status": "partial", "next_retry_at": FIRST, "message": "private message",
              "items": [{"input": "private path", "state": "retryable", "retry_at": FIRST},
                        {"state": "retryable", "retry_at": SECOND}]}
    finish(root, result)

    def snapshot():
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in tmp_path.rglob("*")}

    before = snapshot()
    for elapsed, expected, seconds, due in [
        (0, FIRST, 2, False), (1.499999, FIRST, 1, False),
        (1.5, SECOND, 60, True), (50, SECOND, 12, True),
        (61.5, SECOND, 0, True), (100, SECOND, 0, True),
    ]:
        monkeypatch.setattr(retry, "utc_now", lambda: NOW + timedelta(seconds=elapsed))
        assert run_cli(["job", "status", "--job", str(root)]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["result"] == result
        assert run_cli(["job", "list"]) == 0
        summary, = json.loads(capsys.readouterr().out)["jobs"]
        assert_summary_omits_inputs(summary, root)
        assert timing(report) == timing(summary) == {
            "next_retry_at": expected, "retry_in_seconds": seconds, "retry_due": due,
        }
    assert snapshot() == before


@pytest.mark.parametrize("result", [
    {"status": "partial", "next_retry_at": FIRST},
    {"status": "pending", "items": {"a": {"status": "rate_limited", "retry_at": SECOND},
                                    "b": {"status": "retryable", "retry_at": FIRST}}},
    {"status": "preview", "items": [{"action": "wait", "retry_at": FIRST}]},
    {"status": "partial", "next_retry_at": "invalid",
     "items": [None, False, {"retry_at": FIRST.replace("+00:00", "Z")}]},
])
def test_result_summary_handles_each_acquisition_shape(job, result):
    root, index = job
    finish(root, result)
    report = jobs.status(root)
    row, = jobs.list_jobs(index)["jobs"]
    assert timing(row) == timing(report) == {
        "next_retry_at": FIRST, "retry_in_seconds": 2, "retry_due": False,
    }


@pytest.mark.parametrize("invalid", [
    None, False, [], 1, {}, "private", "2027-02-30T00:00:00Z",
    "2027-01-01T00:00:00", "2027-01-01T00:00:00+00:00 private",
])
def test_invalid_or_missing_time_does_not_break_or_pollute_job_list(job, invalid):
    root, index = job
    result = {"status": "partial", "items": {"a": {"retry_at": invalid}, "b": 123},
              "next_retry_at": invalid, "retry_after_seconds": 120}
    finish(root, result)
    report = jobs.status(root)
    row, = jobs.list_jobs(index)["jobs"]
    assert not timing(row) and not timing(report)
    assert report["result"] == result
    assert_summary_omits_inputs(row, root)


def test_corpus_summary_keeps_later_limits_without_reading_a_ledger(job, monkeypatch):
    root, index = job
    finish(root, {"status": "partial", "next_retry_at": FIRST,
                  "retry_deadlines": [SECOND, None, "bad time", FIRST]})
    monkeypatch.setattr(retry, "utc_now", lambda: NOW + timedelta(seconds=1.5))
    expected = {"next_retry_at": SECOND, "retry_due": True, "retry_in_seconds": 60}
    assert timing(jobs.status(root)) == timing(jobs.list_jobs(index)["jobs"][0]) == expected


def test_running_status_uses_only_recent_finished_papers_until_result_available(job):
    root, index = job
    event = {"event": "paper_finished", "state": "retryable", "retry_at": FIRST}
    lines = [json.dumps({**event, "retry_at": "2001-01-01T00:00:00Z"})]
    lines.extend(["noise"] * jobs.PROGRESS_LINES)
    lines.extend([json.dumps(event), json.dumps({**event, "retry_at": SECOND}),
                  json.dumps({**event, "state": "delivered", "retry_at": "2001-01-01T00:00:00Z"}),
                  json.dumps({**event, "event": "paper_started", "retry_at": "2001-01-01T00:00:00Z"}),
                  '{"retry_at":"2001-01-01T00:00:00Z"}', "[]", "{malformed"])
    (root / jobs.PROGRESS_FILE).write_text("\n".join(lines), encoding="utf8")
    for alive, status in [(True, "running"), (False, "crashed")]:
        report = jobs.status(root, alive=lambda _: alive)
        assert report["status"] == status
        assert report["progress"] == lines[-jobs.PROGRESS_LINES:]
        assert timing(report) == {"next_retry_at": FIRST, "retry_in_seconds": 2,
                                  "retry_due": False}
        assert timing(jobs.list_jobs(index, alive=lambda _: alive)["jobs"][0]) == {}
    finish(root, {"status": "partial", "next_retry_at": SECOND})
    assert jobs.status(root)["next_retry_at"] == SECOND
    finish(root, {"status": "delivered"})
    assert not timing(jobs.status(root))
