"""Retry-After survives restarting either batch workflow in the same output."""
import csv
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from acquire_research_papers.acquisition.corpus import CorpusAcquisitionWorkflow
from acquire_research_papers.acquisition.fetch_list import LEDGER_FILE, FetchListWorkflow
from acquire_research_papers.cli import Application, run_cli
from acquire_research_papers.http import RateLimited
from acquire_research_papers.resolver import DoiRedirectResolver
from acquire_research_papers.selection import SelectionStore
from test_acquisition_preview import _state
from test_corpus_acquire_cli import _mixed_hosts
from test_incremental_acquisition import client as client
from test_incremental_acquisition import deliver, freeze, ledger, reuse

START = datetime(2026, 1, 1, 23, 55, tzinfo=UTC)
DEADLINE = (START + timedelta(minutes=10)).isoformat()
SCHEDULE = Path(".arp-acquisition") / "retry-after.json"


@pytest.fixture
def clock(monkeypatch):
    from acquire_research_papers.acquisition import retry

    def set_time(seconds):
        monkeypatch.setattr(retry, "utc_now", lambda: START + timedelta(seconds=seconds))

    set_time(0)
    return set_time


def limited(*args):
    raise RateLimited(429, "https://publisher.example/pdf?token=private", retry_after_seconds=600)


@pytest.mark.parametrize("mode", ["corpus", "selection"])
def test_preview_and_tracked_rerun_honor_full_deadline_until_exact_expiry(
    tmp_path, client, clock, mode,
):
    execute, calls = client
    selection = freeze(tmp_path / "selection", "one", "two")
    output = tmp_path / "new"
    first = CorpusAcquisitionWorkflow(acquirer=limited).run(selection.manifest_path, output)
    assert first.retryable == 2 and first.next_retry_at == DEADLINE
    rows = ledger(output)
    assert [row["error_code"] for row in rows] == ["rate_limited", "host_paused"]
    assert {row["retry_at"] for row in rows} == {DEADLINE}
    with first.retryable_path.open(encoding="utf-8-sig", newline="") as queue:
        assert [row["retry_at"] for row in csv.DictReader(queue)] == [DEADLINE, DEADLINE]
    state = (output / SCHEDULE).read_bytes()
    assert json.loads(state) == {"schema_version": 1, "hosts": {"publisher.example": DEADLINE}}
    assert b"private" not in first.acquisition_path.read_bytes()

    clock(599)
    before = _state(output)
    preview = execute(mode, selection, "--preview", "--retry-manual")
    assert _state(output) == before
    assert preview["counts"]["wait"] == 2 and preview["next_retry_at"] == DEADLINE
    assert {(i["action"], i["reason"], i["retry_at"]) for i in preview["items"]} == {
        ("wait", "retry_after", DEADLINE)}
    args = ["--run", str(tmp_path / "tracked")] if mode == "selection" else []
    waiting = execute(mode, selection, "--retry-manual", *args)
    assert waiting["next_retry_at"] == DEADLINE and not calls
    if mode == "selection":
        assert {item["retry_at"] for item in waiting["items"].values()} == {DEADLINE}
        assert {action["retry_at"] for action in waiting["next_actions"]} == {DEADLINE}
    assert {row["error_code"] for row in ledger(output)} == {"host_paused"}
    assert (output / SCHEDULE).read_bytes() == state

    clock(600)
    assert execute(mode, selection, "--preview")["counts"]["acquire"] == 2
    done = execute(mode, selection, "--retry-manual", *args)
    assert calls == ["one", "two"] and not done.get("next_retry_at")
    assert not first.retryable_path.exists()
    assert all(row["state"] == "delivered" and not row.get("retry_at") for row in ledger(output))


def test_verified_local_and_prior_pairs_remain_usable_during_wait(tmp_path, client, clock):
    execute, calls = client
    prior = freeze(tmp_path / "prior", "copy")
    new = freeze(tmp_path / "current", "ready", "copy", "missing")
    old, output = tmp_path / "old", tmp_path / "new"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)

    def partial(record, destination):
        return deliver(record, destination) if record.key == "ready" else limited()

    CorpusAcquisitionWorkflow(acquirer=partial).run(new.manifest_path, output)
    args = reuse(prior, old)
    preview = execute("corpus", new, "--preview", *args)
    assert [item["action"] for item in preview["items"]] == ["keep", "copy", "wait"]
    result = execute("corpus", new, *args)
    assert (result["delivered"], result["reused_from_prior"], result["retryable"]) == (2, 1, 1)
    assert not calls and result["next_retry_at"] == DEADLINE
    deferred = execute("corpus", new, "--preview", "--defer-host", "publisher.example")
    assert deferred["items"][-1]["action"] == "defer" and not deferred.get("next_retry_at")


def test_parallel_publishers_resume_on_independent_deadlines(tmp_path, client, clock):
    execute, calls = client
    selection = _mixed_hosts(tmp_path / "selection", [
        ("slow.example", "slow"), ("fast.example", "fast"), ("another.example", "other")])
    barrier = threading.Barrier(2, timeout=10)

    def partial(record, output):
        if record.key == "other":
            return deliver(record, output)
        barrier.wait()
        seconds = 600 if record.key == "slow" else 60
        return {"error_code": "rate_limited", "retry_after_seconds": seconds}

    first = CorpusAcquisitionWorkflow(acquirer=partial, max_parallel_hosts=3).run(
        selection.manifest_path, tmp_path / "new")
    assert first.next_retry_at == (START + timedelta(minutes=1)).isoformat()
    assert first.delivered == 1 and first.retryable == 2
    summary = execute("corpus", selection)
    assert summary["retry_deadlines"] == [first.next_retry_at, DEADLINE]
    assert not calls
    clock(60)
    preview = execute("selection", selection, "--preview")
    assert [item["action"] for item in preview["items"]] == ["wait", "acquire", "keep"]
    assert execute("selection", selection)["next_retry_at"] == DEADLINE
    assert calls == ["fast"]
    clock(601)
    assert execute("selection", selection)["completed"] == 3
    assert calls == ["fast", "slow"]


def test_interrupted_list_keeps_pause_across_reordering_and_cross_workflow(tmp_path, client, clock):
    output = tmp_path / "new"
    first, second = "https://publisher.example/first", "https://PUBLISHER.example./second"

    def stop_after_checkpoint(event):
        if event["event"] == "paper_finished":
            raise KeyboardInterrupt

    workflow = FetchListWorkflow(fetch=limited, progress=stop_after_checkpoint)
    result = workflow.run([first, second], output)
    assert result["interrupted"] and result["not_attempted"] == 1
    assert result["items"][0]["retry_at"] == result["next_retry_at"] == DEADLINE

    execute, calls = client
    selection = freeze(tmp_path / "selection", "new")
    assert execute("corpus", selection)["next_retry_at"] == DEADLINE and not calls
    cached = {kind: tmp_path / kind for kind in ("pdf", "bibtex", "provenance")}
    for path in cached.values():
        path.write_bytes(b"verified")

    def fetch(value, root):
        calls.append(value)
        return limited()

    def rerun(directory):
        return FetchListWorkflow(
            fetch=fetch, cached=lambda value, root: cached if value == first else None,
            sleeper=lambda _: pytest.fail("a paused host must never sleep"),
        ).run([second, first], directory)

    clock(30)
    result = rerun(output)
    assert not calls and result["next_retry_at"] == DEADLINE
    assert result["next_actions"][-1]["next_retry_at"] == DEADLINE
    assert [item["error_code"] for item in result["items"]] == ["host_paused", ""]
    assert result["items"][0]["retry_at"] == DEADLINE
    ledger_rows = [json.loads(line) for line in (output / LEDGER_FILE).read_bytes().splitlines()]
    assert ledger_rows[0]["retry_at"] == DEADLINE and not ledger_rows[1].get("retry_at")
    rerun(tmp_path / "independent")
    assert calls == [second]
    clock(600)
    rerun(output)
    assert calls == [second, second]


def test_ledger_interruption_preserves_doi_pause_before_the_first_checkpoint(
    tmp_path, monkeypatch, clock,
):
    from acquire_research_papers.acquisition import fetch_list

    def stop(*args):
        raise KeyboardInterrupt

    # Even an older ledger left untouched by an interrupted first item must not reset the pause.
    (tmp_path / LEDGER_FILE).write_bytes(b"")
    with monkeypatch.context() as patch:
        patch.setattr(fetch_list, "atomic_write_bytes", stop)
        result = FetchListWorkflow(fetch=limited).run(["10.1109/paper"], tmp_path)
    assert result["interrupted"] and not result["items"]
    assert not (tmp_path / LEDGER_FILE).read_bytes()
    retry = FetchListWorkflow(fetch=lambda *_: pytest.fail("premature publisher contact"))
    rows = retry.run(["https://ieeexplore.ieee.org/document/2",
                      "https://doi.org/10.1109/item"], tmp_path)["items"]
    assert [row["retry_at"] for row in rows] == [DEADLINE, DEADLINE]


@pytest.mark.parametrize("seconds", [None, 0])
def test_missing_or_zero_delay_pauses_only_the_current_batch(tmp_path, clock, seconds):
    calls = []

    def fetch(value, root):
        calls.append(value)
        raise RateLimited(429, value, retry_after_seconds=seconds)

    for _ in range(2):
        result = FetchListWorkflow(fetch=fetch).run(["10.1109/one", "10.1109/two"], tmp_path)
        assert [item["error_code"] for item in result["items"]] == ["rate_limited", "host_paused"]
        assert not result.get("next_retry_at")
    assert calls == ["10.1109/one"] * 2 and not (tmp_path / SCHEDULE).exists()


@pytest.mark.parametrize("mode", ["fetch", "corpus", "selection"])
def test_unreadable_state_and_conflicting_report_stop_before_dispatch(tmp_path, capsys, mode):
    def forbidden(*args, **kwargs):
        pytest.fail("no contact allowed")

    output = tmp_path / "output"
    state = output / SCHEDULE
    state.parent.mkdir(parents=True)
    damaged = b'{"schema_version":1,"hosts":{"publisher.example":"private"}}'
    state.write_bytes(damaged)
    if mode == "fetch":
        listing = tmp_path / "inputs.txt"
        listing.write_text("https://publisher.example/a")
        args = ["fetch", "--input-file", str(listing)]
    else:
        selection = freeze(tmp_path / "selection", "a")
        args = ["acquire", mode, "--selection", str(selection.manifest_path)]
    app = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo",
                               corpus_acquisition=CorpusAcquisitionWorkflow(acquirer=forbidden))
    app._fetch_uncached = forbidden
    options_list = [["--result-file", str(state)], []]
    if mode != "fetch":
        options_list.append(["--preview"])
    try:
        for options in options_list:
            assert run_cli([*args, "--output", str(output), *options], application=app) == 64
            error = json.loads(capsys.readouterr().out)
            assert error["error_code"] == "invalid_input" and "private" not in error["message"]
            if options and options[0] == "--result-file":
                assert "--result-file" in error["message"]
            assert state.read_bytes() == damaged
            assert not (output / LEDGER_FILE).exists()
            assert not (output / "selection-binding.json").exists()
    finally:
        app.registry.close()


@pytest.mark.parametrize("option", ["--background", "--run"])
def test_job_and_run_cannot_write_inside_acquisition_state(tmp_path, client, monkeypatch, option):
    from acquire_research_papers import jobs

    monkeypatch.setattr(jobs, "start", lambda *a, **kw: pytest.fail("unexpected spawn"))
    execute, calls = client
    selection = freeze(tmp_path / "selection", "paper")
    writer = tmp_path / "new" / SCHEDULE.parent / "job"
    if option == "--background":
        result = execute("selection", selection, prefix=[option, str(writer)], expected=64)
    else:
        result = execute("selection", selection, option, str(writer), expected=64)
    assert result["error_code"] == "invalid_input" and not calls and not writer.exists()


def test_preview_detects_a_new_limit_even_when_the_ledger_is_unchanged(
    tmp_path, client, clock, monkeypatch,
):
    from acquire_research_papers.acquisition import preview

    execute, calls = client
    selection = freeze(tmp_path / "selection", "paper")
    decide = preview.acquisition_decisions

    def concurrent_change(*args, **kwargs):
        result = decide(*args, **kwargs)
        state = tmp_path / "new" / SCHEDULE
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"schema_version": 1, "hosts": {"publisher.example": DEADLINE}}))
        return result

    monkeypatch.setattr(preview, "acquisition_decisions", concurrent_change)
    result = execute("selection", selection, "--preview", expected=64)
    assert result["error_code"] == "invalid_input" and not calls


def test_failed_pause_checkpoint_stops_before_the_next_publisher(tmp_path, monkeypatch, clock):
    from acquire_research_papers.acquisition import retry

    def full_disk(*args, **kwargs):
        raise OSError("private")

    calls = []

    def fetch(value, root):
        calls.append(value)
        return limited()

    monkeypatch.setattr(retry, "atomic_write_bytes", full_disk)
    with pytest.raises(ValueError, match="retry-after"):
        FetchListWorkflow(fetch=fetch).run(["10.1109/one", "10.1145/two"], tmp_path)
    assert calls == ["10.1109/one"] and not (tmp_path / SCHEDULE).exists()


def test_doi_resolver_429_applies_to_all_prefixes_but_not_direct_links(
    tmp_path, client, clock, monkeypatch,
):
    requests = []

    def send(self, request, **kwargs):
        requests.append(request.url.host)
        return httpx.Response(429, headers={"Retry-After": "600"}, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)
    resolver = DoiRedirectResolver()
    output = tmp_path / "new"
    fetch = FetchListWorkflow(fetch=lambda value, _: resolver.resolve(value))
    result = fetch.run(["10.1109/one", "10.1145/two"], output)
    assert [item["error_code"] for item in result["items"]] == ["rate_limited", "host_paused"]
    assert json.loads((output / SCHEDULE).read_bytes())["hosts"] == {"doi.org": DEADLINE}
    assert fetch.run(["10.1007/three"], output)["items"][0]["error_code"] == "host_paused"
    assert requests == ["doi.org"]

    original = freeze(tmp_path / "selection", "first", "second", "third")
    a, b, c = original.records
    selection = SelectionStore.write(tmp_path / "current", original.manifest["spec"], [
        replace(a, official_url=None, doi="10.1109/first"),
        replace(b, official_url="https://dx.doi.org/10.1145/second", doi=None),
        replace(c, official_url="https://ieeexplore.ieee.org/document/3"),
    ])
    execute, calls = client
    preview = execute("corpus", selection, "--preview")
    assert [item["action"] for item in preview["items"]] == ["wait", "wait", "acquire"]
    assert execute("corpus", selection)["retryable"] == 2
    assert calls == ["third"]
    clock(600)
    assert fetch.run(["10.1007/three"], output)["items"][0]["error_code"] == "rate_limited"
    assert requests == ["doi.org", "doi.org"]


@pytest.mark.parametrize("publisher, resolver", [(120, 300), (600, 90)])
def test_doi_must_wait_until_both_limits_expire(tmp_path, clock, publisher, resolver):
    def after(seconds):
        return (START + timedelta(seconds=seconds)).isoformat()

    (tmp_path / SCHEDULE.parent).mkdir()
    (tmp_path / SCHEDULE).write_text(json.dumps({
        "schema_version": 1,
        "hosts": {"doi.org": after(resolver), "dl.acm.org": after(publisher)},
    }))
    workflow = FetchListWorkflow(fetch=lambda *_: pytest.fail("premature fetch"))
    items = workflow.run(["10.1145/a", "https://dl.acm.org/b"], tmp_path)["items"]
    assert items[0]["retry_at"] == after(max(publisher, resolver))
    assert items[1]["retry_at"] == after(publisher)


def test_equivalent_idna_host_is_paused(tmp_path, clock):
    FetchListWorkflow(fetch=limited).run(["https://bücher.example/one"], tmp_path)
    retry = FetchListWorkflow(fetch=lambda *_: pytest.fail("premature fetch"))
    item, = retry.run(["https://XN--BCHER-KVA.example./two"], tmp_path)["items"]
    assert item["retry_at"] == DEADLINE


def test_unrepresentable_retry_delay_only_pauses_this_run(tmp_path, clock):
    def overflow(*args):
        raise RateLimited(429, "https://publisher.example/", retry_after_seconds=1e100)

    result = FetchListWorkflow(fetch=overflow).run(["10.1109/one", "10.1109/two"], tmp_path)
    assert [row["error_code"] for row in result["items"]] == ["rate_limited", "host_paused"]
    assert "next_retry_at" not in result and not (tmp_path / SCHEDULE).exists()


@pytest.mark.parametrize("link", ["state", "directory"])
def test_redirected_state_is_refused_without_writes(tmp_path, link):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    output = tmp_path / "delivery"
    output.mkdir()
    try:
        if link == "directory":
            (output / SCHEDULE.parent).symlink_to(outside, target_is_directory=True)
        else:
            (output / SCHEDULE.parent).mkdir()
            (output / SCHEDULE).symlink_to(outside / "missing")
    except OSError:
        pytest.skip("symbolic links are unavailable")
    with pytest.raises(ValueError, match="acquisition"):
        FetchListWorkflow(fetch=lambda *_: pytest.fail("unexpected fetch")).run(["10.1109/a"], output)
    assert not list(outside.iterdir())


def test_overlapping_resolver_replies_report_the_longest_wait(tmp_path, client, clock, monkeypatch):
    from acquire_research_papers.acquisition import retry

    def persist(path, data):
        write(path, data)
        first_done.set()

    write = retry.atomic_write_bytes
    monkeypatch.setattr(retry, "atomic_write_bytes", persist)
    original = freeze(tmp_path / "selection", "first", "second")
    selection = SelectionStore.write(tmp_path / "current", original.manifest["spec"], [
        replace(record, official_url=None, doi=f"10.{prefix}/{record.key}")
        for record, prefix in zip(original.records, ["1109", "1145"], strict=True)
    ])
    barrier = threading.Barrier(2, timeout=10)
    first_done = threading.Event()

    def overlap(record, destination):
        barrier.wait()
        if record.key == "second":
            assert first_done.wait(10)
        delay = 60 if record.key == "first" else 600
        raise RateLimited(429, "https://doi.org/", retry_after_seconds=delay)

    output = tmp_path / "new"
    result = CorpusAcquisitionWorkflow(acquirer=overlap, max_parallel_hosts=2).run(
        selection.manifest_path, output)
    assert result.next_retry_at == DEADLINE
    assert {item["retry_at"] for item in ledger(output)} == {DEADLINE}
    execute, calls = client
    assert execute("corpus", selection, "--preview")["next_retry_at"] == DEADLINE
    assert not calls


@pytest.mark.parametrize("interrupt", [False, True])
def test_list_updates_an_earlier_doi_when_the_resolver_later_pauses(tmp_path, clock, monkeypatch, interrupt):
    from acquire_research_papers.acquisition import fetch_list

    def persist(path, data):
        write(path, data)
        if interrupt and data.count(DEADLINE.encode()) == 2:
            raise KeyboardInterrupt

    write = fetch_list.atomic_write_bytes
    monkeypatch.setattr(fetch_list, "atomic_write_bytes", persist)

    def fetch(value, root):
        host, delay = ("dl.acm.org", 60) if value.startswith("10.1145") else ("doi.org", 600)
        raise RateLimited(429, f"https://{host}/", retry_after_seconds=delay)

    result = FetchListWorkflow(fetch=fetch).run(["10.1145/one", "10.1109/two"], tmp_path)
    assert result["interrupted"] is interrupt
    assert result["next_retry_at"] == DEADLINE
    assert {row["retry_at"] for row in result["items"]} == {DEADLINE}
    rows = (tmp_path / LEDGER_FILE).read_bytes().splitlines()
    assert {json.loads(row)["retry_at"] for row in rows} == {DEADLINE}
