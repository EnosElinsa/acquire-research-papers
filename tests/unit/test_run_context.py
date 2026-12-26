import json

import pytest

from acquire_research_papers.run_context import RunContext, RunLocked


def test_relative_output_is_resolved_in_each_calling_directory(tmp_path, monkeypatch, capsys):
    from acquire_research_papers.cli import Application, run_cli

    app = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo")
    for name in ("one", "two"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.chdir(folder)
        assert run_cli(["metadata", "resolve", "--input", "10.1000/answer",
                        "--output", "out.json", "--run", str(tmp_path / "run")],
                       application=app) == 0
        assert (folder / "out.json").is_file()
        assert not json.loads(capsys.readouterr().out).get("reused")


def test_resume_reuses_only_matching_inputs_and_unchanged_outputs(tmp_path):
    source = tmp_path / 'source.txt'
    source.write_text('first')
    output = tmp_path / 'output.txt'
    calls = []

    def work():
        calls.append(1)
        output.write_text(source.read_text())
        return {'status': 'complete', 'outputs': [str(output)], 'completed': 1}

    context = RunContext(tmp_path / 'run')
    context.execute('copy', inputs=[source], parameters={}, operation=work)
    assert context.execute('copy', inputs=[source], parameters={}, operation=work)['reused']
    output.write_text('tampered')
    context.execute('copy', inputs=[source], parameters={}, operation=work)
    source.write_text('second')
    context.execute('copy', inputs=[source], parameters={}, operation=work)
    assert len(calls) == 3
    assert output.read_text() == 'second'


def test_lock_is_exclusive_and_released_after_error(tmp_path):
    context = RunContext(tmp_path)
    with context.lock():
        with pytest.raises(RunLocked):
            with RunContext(tmp_path).lock():
                pass
    with pytest.raises(ZeroDivisionError):
        context.execute('bad', inputs=[], parameters={}, operation=lambda: 1 / 0)
    with context.lock():
        pass
    state = context.status()
    assert state['steps']['bad']['status'] == 'failed'
    assert state['next_actions']


def test_pending_items_are_distinct_and_retryable(tmp_path):
    context = RunContext(tmp_path)
    result = context.execute('fetch', inputs=[], parameters={}, operation=lambda: {
        'status': 'user_download', 'completed': 1,
        'items': {'a': {'status': 'complete'}, 'b': {'status': 'user_download'}},
        'next_actions': [{'action': 'manual-fetch', 'item': 'b'}],
    })
    assert result['completed'] == 1
    assert context.status()['next_actions'] == [{'action': 'manual-fetch', 'item': 'b'}]
    manifest = json.loads((tmp_path / 'run-context.json').read_text())
    assert manifest['steps']['fetch']['items']['b']['status'] == 'user_download'


def test_status_detects_output_changes_without_mutating_record(tmp_path):
    output = tmp_path / 'result.txt'
    output.write_text('ok')
    context = RunContext(tmp_path / 'run')
    context.execute('result', inputs=[], parameters={}, operation=lambda: {
        'status': 'complete', 'outputs': [str(output)]})
    output.unlink()
    assert context.status()['steps']['result']['status'] == 'stale'


@pytest.mark.parametrize('change', ['modify', 'delete'])
def test_status_detects_changed_or_missing_inputs_without_rewriting_audit(tmp_path, change):
    source = tmp_path / 'source.txt'
    source.write_text('original')
    output = tmp_path / 'result.txt'
    output.write_text('complete output')
    context = RunContext(tmp_path / 'run')
    context.execute('copy', inputs=[source], parameters={}, operation=lambda: {
        'status': 'complete', 'outputs': [str(output)]})
    recorded = context.path.read_bytes()
    if change == 'modify':
        source.write_text('changed')
    else:
        source.unlink()

    status = context.status()

    assert status['steps']['copy']['status'] == 'stale'
    assert status['next_actions'] == [{'action': 'rerun', 'step': 'copy', 'reason': 'input_changed'}]
    assert context.path.read_bytes() == recorded


@pytest.mark.parametrize('change', ['modify', 'delete'])
def test_execute_does_not_complete_when_input_changes_during_operation(tmp_path, change):
    source = tmp_path / 'source.txt'
    source.write_text('before')
    output = tmp_path / 'result.txt'
    context = RunContext(tmp_path / 'run')
    def operation():
        output.write_text(source.read_text())
        if change == 'modify':
            source.write_text('after')
        else:
            source.unlink()
        return {'status': 'complete', 'outputs': [str(output)]}

    result = context.execute('copy', inputs=[source], parameters={}, operation=operation)

    assert result['status'] == 'stale'
    assert result['next_actions'] == [{'action': 'rerun', 'step': 'copy', 'reason': 'input_changed'}]
    recorded = json.loads(context.path.read_text(encoding='utf-8'))
    assert recorded['steps']['copy']['status'] == 'stale'
    assert recorded['steps']['copy']['result']['status'] == 'stale'


def test_status_reports_both_input_and_output_changes(tmp_path):
    source = tmp_path / 'source.txt'
    source.write_text('original')
    output = tmp_path / 'result.txt'
    output.write_text('output')
    context = RunContext(tmp_path / 'run')
    context.execute('copy', inputs=[source], parameters={}, operation=lambda: {
        'status': 'complete', 'outputs': [str(output)]})
    source.write_text('changed')
    output.unlink()

    status = context.status()

    assert status['steps']['copy']['status'] == 'stale'
    assert status['next_actions'] == [
        {'action': 'rerun', 'step': 'copy', 'reason': 'input_changed'},
        {'action': 'rerun', 'step': 'copy', 'reason': 'output_changed'},
    ]


def test_the_lock_names_its_process_and_a_dead_owner_does_not_block_a_rerun(tmp_path):
    import os
    import subprocess
    import sys

    from acquire_research_papers.run_context import LOCK_FILE, lock_state

    def owner_bytes():
        with (tmp_path / 'run' / LOCK_FILE).open('rb') as handle:
            handle.seek(1)  # byte 0 is the locked one
            return handle.read()

    context = RunContext(tmp_path / 'run')
    with context.lock():
        assert owner_bytes() == str(os.getpid()).encode()
        with pytest.raises(RunLocked, match=f'by process {os.getpid()}'):
            with RunContext(tmp_path / 'run').lock():
                pass
    assert (tmp_path / 'run' / LOCK_FILE).read_bytes() == b'0'
    assert lock_state(tmp_path / 'run') == {'state': 'free'}

    # A killed command leaves its PID behind; the operating system has released its lock.
    holder = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    try:
        (tmp_path / 'run' / LOCK_FILE).write_bytes(b'0' + str(holder.pid).encode())
        assert lock_state(tmp_path / 'run') == {'state': 'held', 'pid': holder.pid}
    finally:
        holder.kill()
        holder.wait()
    state = lock_state(tmp_path / 'run')
    assert (state['state'], state['ended_pid']) == ('free', holder.pid)
    with context.lock():
        pass


def test_running_step_in_this_process_reports_wait_instead_of_resume(tmp_path):
    context = RunContext(tmp_path)

    def work():
        report = context.status()
        assert report["lock"]["state"] == "held"
        assert report["next_actions"] == [
            {"action": "wait", "step": "query", "reason": "running"}]
        return {"status": "complete"}

    context.execute("query", inputs=[], parameters={}, operation=work)


@pytest.mark.parametrize("missing", ["artifacts", "result"])
def test_incomplete_cache_cannot_mask_an_unverified_output(tmp_path, missing):
    context = RunContext(tmp_path)
    output = tmp_path / "output"
    calls = []

    def work():
        calls.append(1)
        output.write_text("checked")
        return {"status": "complete", "outputs": [str(output)]}

    context.execute("query", inputs=[], parameters={}, operation=work)
    state = json.loads(context.path.read_text(encoding="utf-8"))
    step = state["steps"]["query"]
    if missing == "artifacts":
        step["artifacts"] = []
    else:
        step.pop("result")
    context.path.write_text(json.dumps(state), encoding="utf-8")
    assert context.status()["steps"]["query"]["status"] == "stale"
    result = context.execute("query", inputs=[], parameters={}, operation=work)
    assert not result.get("reused")
    assert len(calls) == 2


def test_invalid_result_records_failure_without_leaving_running_step(tmp_path):
    context = RunContext(tmp_path)
    with pytest.raises(ValueError, match="items"):
        context.execute("query", inputs=[], parameters={}, operation=lambda: {
            "status": "complete", "items": ["invalid"]})
    report = context.status()
    assert report["steps"]["query"]["status"] == "failed"
    assert "result" not in report["steps"]["query"]
    assert report["next_actions"] == [{"action": "resume", "step": "query"}]


def test_bypass_reuse_refreshes_cache_even_with_identical_arguments(tmp_path):
    context = RunContext(tmp_path)
    calls = []

    def work():
        calls.append(1)
        return {"status": "complete", "iteration": len(calls)}

    for reuse in (True, False, True):
        result = context.execute("query", inputs=[], parameters={}, operation=work, reuse=reuse)
    assert result["iteration"] == 2 and result["reused"]


def test_status_hashes_shared_artifacts_once_per_report(tmp_path, monkeypatch):
    from acquire_research_papers import run_context

    context = RunContext(tmp_path)
    output = tmp_path / "paper.pdf"
    output.write_bytes(b"original")
    context.execute("download", inputs=[], parameters={}, operation=lambda: {
        "status": "complete", "outputs": [str(output)]})
    context.execute("parse", inputs=[output], parameters={}, operation=lambda: {
        "status": "complete"})
    hashed = []
    original = run_context.sha256_file

    def tracking(path):
        hashed.append(path)
        return original(path)

    monkeypatch.setattr(run_context, "sha256_file", tracking)
    assert context.status()["next_actions"] == []
    assert hashed == [output.resolve()]
    output.write_bytes(b"changed")
    assert {step["status"] for step in context.status()["steps"].values()} == {"stale"}
    assert hashed == [output.resolve(), output.resolve()]
