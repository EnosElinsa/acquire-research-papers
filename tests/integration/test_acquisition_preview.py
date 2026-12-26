"""The offline acquisition preview must predict the same work as a normal run."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from acquire_research_papers.acquisition.corpus import CorpusAcquisitionWorkflow
from acquire_research_papers.cli import Application, run_cli
from acquire_research_papers.http import SafeHttpClient
from acquire_research_papers.library import import_library, update_library
from test_incremental_acquisition import client as client
from test_incremental_acquisition import deliver, freeze, ledger, reuse, snapshot


def _state(root):
    # Byte comparisons alone would miss a lock created or rewritten during preview.
    return snapshot(root), {p: p.stat().st_mtime_ns for p in root.rglob("*")}


@pytest.fixture
def preview(tmp_path, capsys, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("preview must neither initialize the application nor contact a publisher")

    monkeypatch.setattr(Application, "default", forbidden)
    monkeypatch.setattr(SafeHttpClient, "request", forbidden)

    def invoke(mode, selection, *extra, expected=0):
        args = ["acquire", mode, "--selection", str(selection.manifest_path),
                "--output", str(tmp_path / "new"), "--preview", *extra]
        before = _state(tmp_path)
        assert run_cli(args) == expected
        assert _state(tmp_path) == before
        result = json.loads(capsys.readouterr().out)
        if expected:
            assert result["error_code"] == "invalid_input"
        else:
            assert result["status"] == "preview"
            assert result["total"] == len(selection.records) == sum(result["counts"].values())
            items = result["items"]
            for item, record in zip(items, selection.records, strict=True):
                assert (item["selection_id"], item["key"]) == (record.selection_id, record.key)
                assert item["target_pdf"] == record.relative_pdf
                assert item["target_bibtex"] == record.relative_bibtex
                assert item["reason"] and item["publisher"] == "publisher.example"
        return result

    return invoke


@pytest.mark.parametrize("mode", ["corpus", "selection"])
@pytest.mark.parametrize("deferred", [False, True])
def test_preview_matches_execution_after_partial_delivery_and_renumbering(
    tmp_path, preview, client, mode, deferred,
):
    execute, calls = client
    prior = freeze(tmp_path / "before", "removed", "ready", "manual", "temporary")
    current = freeze(tmp_path / "after", "ready", "manual", "added", "temporary")
    old, new = tmp_path / "old", tmp_path / "new"

    def partial(record, output):
        if record.key in {"manual", "temporary"}:
            return {"error_code": "access_required" if record.key == "manual" else "network_transient"}
        return deliver(record, output)

    CorpusAcquisitionWorkflow(acquirer=partial).run(prior.manifest_path, old)
    args = reuse(prior, old)
    if deferred:
        args.extend(["--defer-host", "PUBLISHER.example"])
    report = preview(mode, current, *args)
    assert not new.exists()
    assert report["counts"] == {"keep": 0, "adopt": 0, "copy": 1, "not_retried": 0,
                                "acquire": 0 if deferred else 3, "defer": 3 if deferred else 0}
    assert [i["action"] for i in report["items"]] == ["copy"] + ["defer" if deferred else "acquire"] * 3
    assert [(i["selection_id"], i["key"]) for i in report["removed"]] == [
        (prior.records[0].selection_id, "removed")]

    actual = execute(mode, current, *args)
    assert actual["reused_from_prior"] == report["counts"]["copy"]
    assert calls == [i["key"] for i in report["items"] if i["action"] == "acquire"]
    for row, item in zip(ledger(new), report["items"], strict=True):
        assert row["selection_id"] == item["selection_id"]
        assert row["state"] == ("manual_required" if item["action"] == "defer" else "delivered")
    again = preview(mode, current, *args)
    assert again["counts"]["keep"] == (1 if deferred else 4)
    assert again["counts"]["copy"] == 0


def test_local_refusal_precedes_deferral_but_verified_copy_precedes_refusal(tmp_path, preview):
    current = freeze(tmp_path / "after", "refused", "temporary")
    old, new = tmp_path / "old", tmp_path / "new"

    def failed(record, output):
        return {"error_code": "access_required" if record.key == "refused" else "network_transient"}

    CorpusAcquisitionWorkflow(acquirer=failed).run(current.manifest_path, new)
    deferred = ["--defer-host", "publisher.example"]
    for args, expected in [
        ([], ["not_retried", "acquire"]),
        (["--retry-manual"], ["acquire", "acquire"]),
        (deferred, ["not_retried", "defer"]),
        (["--retry-manual", *deferred], ["defer", "defer"]),
    ]:
        result = preview("selection", current, *args)
        assert [item["action"] for item in result["items"]] == expected
    prior = freeze(tmp_path / "before", "refused")
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    result = preview("selection", current, *reuse(prior, old), *deferred)
    assert [item["action"] for item in result["items"]] == ["copy", "defer"]


@pytest.mark.parametrize("complete", [True, False])
def test_preview_neither_adopts_nor_quarantines_interrupted_files(tmp_path, preview, complete):
    current = freeze(tmp_path / "after", "ready")
    new = tmp_path / "new"

    def interrupted(record, output):
        outcome = deliver(record, output)
        if not complete:
            Path(outcome["provenance"]).unlink()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        CorpusAcquisitionWorkflow(acquirer=interrupted).run(current.manifest_path, new)
    report = preview("corpus", current)
    assert report["items"][0]["action"] == ("adopt" if complete else "acquire")
    assert report["items"][0]["quarantine"] is (not complete)
    assert ledger(new)[0]["state"] == "in_progress"
    assert not (new / ".arp-interrupted").exists()


@pytest.mark.parametrize("damage", ["pdf", "ledger", "binding"])
def test_preview_rejects_corrupt_source_instead_of_predicting_a_download(tmp_path, preview, damage):
    prior = freeze(tmp_path / "before", "ready")
    current = freeze(tmp_path / "after", "added", "ready")
    old = tmp_path / "old"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    path = {"pdf": Path(ledger(old)[0]["pdf"]), "ledger": old / "acquisition-manifest.jsonl",
            "binding": old / "selection-binding.json"}[damage]
    path.write_bytes(b"changed")
    preview("selection", current, *reuse(prior, old), expected=64)


@pytest.mark.parametrize("damage", ["other_selection", "unverified_file", "unbound"])
def test_preview_refuses_conflicting_destination(tmp_path, preview, damage):
    current = freeze(tmp_path / "after", "ready")
    new = tmp_path / "new"
    if damage == "unbound":
        deliver(current.records[0], new)
    else:
        bound = freeze(tmp_path / "before", "other") if damage == "other_selection" else current
        CorpusAcquisitionWorkflow(acquirer=deliver).run(bound.manifest_path, new)
        if damage == "unverified_file":
            Path(ledger(new)[0]["pdf"]).write_bytes(b"changed")
    preview("corpus", current, expected=64)


def test_library_plan_match_is_a_hint_and_does_not_certify_delivery(tmp_path, preview, client):
    execute, calls = client
    incoming, plan_path = tmp_path / "incoming", tmp_path / "plan.json"
    library = freeze(tmp_path / "library", "planned", "unrelated")
    for record in library.records:
        deliver(record, incoming)
    plan = import_library(incoming, tmp_path / "destination", output=plan_path)
    current = freeze(tmp_path / "after", "new", "planned")
    args = ["--library-plan", str(plan_path)]
    report = preview("selection", current, *args)
    summary = report["library_plan"]
    assert summary["mode"] == plan["mode"] == "import"
    assert summary["sha256"] == plan["sha256"]
    assert (summary["matched_papers"], summary["matched_actions"]) == (1, 3)
    assert [i["library_actions"] for i in report["items"]] == [0, 3]
    assert report["counts"]["acquire"] == 2
    assert not (tmp_path / "destination").exists()

    assert execute("selection", current, *args, expected=64)["error_code"] == "invalid_input"
    assert not calls and not (tmp_path / "new").exists()
    plan["actions"][0]["doi"] = "10.1000/new"
    plan_path.write_text(json.dumps(plan))
    preview("corpus", current, *args, expected=64)


def test_preview_cannot_start_or_update_a_tracked_run(tmp_path, preview):
    current = freeze(tmp_path / "after", "ready")
    preview("selection", current, "--run", str(tmp_path / "tracked"), expected=64)


def test_busy_destination_is_not_reported_as_ready(tmp_path, client):
    from acquire_research_papers.run_context import RunContext

    invoke, calls = client
    current = freeze(tmp_path / "after", "ready")
    lock = RunContext(tmp_path / "new" / ".arp-acquisition")
    with lock.lock():
        result = invoke("corpus", current, "--preview", expected=64)
        assert result["error_code"] == "invalid_input"
    assert invoke("corpus", current, "--preview")["counts"]["acquire"] == 1
    assert not calls


def test_late_conflict_blocks_earlier_copy_in_preview_and_execution(tmp_path, preview, client):
    execute, calls = client
    prior = freeze(tmp_path / "before", "ready")
    current = freeze(tmp_path / "after", "ready", "conflict")
    old, new = tmp_path / "old", tmp_path / "new"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    CorpusAcquisitionWorkflow(acquirer=deliver).run(
        current.manifest_path, new, deferred_hosts=["publisher.example"])
    target = new / current.records[1].relative_pdf
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(b"unverified")
    args = reuse(prior, old)
    before = snapshot(new)
    preview("corpus", current, *args, expected=64)
    execute("corpus", current, *args, expected=64)
    assert not calls and snapshot(new) == before


def test_empty_selection_reports_removed_papers_without_creating_destination(tmp_path, preview):
    prior = freeze(tmp_path / "before", "first", "second")
    current = freeze(tmp_path / "after")
    old = tmp_path / "old"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    report = preview("corpus", current, *reuse(prior, old))
    assert report["total"] == 0 and report["items"] == []
    assert [item["key"] for item in report["removed"]] == ["first", "second"]
    assert not (tmp_path / "new").exists()


def test_update_plan_for_multiple_library_copies_counts_one_selected_paper(tmp_path, preview):
    prior = freeze(tmp_path / "before", "ready")
    current = freeze(tmp_path / "after", "added", "ready")
    old, library = tmp_path / "old", tmp_path / "library"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    library.mkdir()
    for name in ("a.bib", "b.bib"):
        (library / name).write_bytes((old / prior.records[0].relative_bibtex).read_bytes())

    def fetch(doi, output):
        assert doi == prior.records[0].doi
        return SimpleNamespace(**deliver(prior.records[0], output))

    staged = update_library(library, output=tmp_path / "staging", metadata={},
                            application=SimpleNamespace(fetch=fetch))
    assert staged["status"] == "staged"
    result = preview("corpus", current, "--library-plan", staged["plan"], *reuse(prior, old))
    summary = result["library_plan"]
    assert summary["mode"] == "update"
    assert (summary["matched_papers"], summary["matched_actions"]) == (1, 6)
    assert [(i["action"], i["library_actions"]) for i in result["items"]] == [
        ("acquire", 0), ("copy", 6)]


@pytest.mark.parametrize("option", ["--result-file", "--background"])
@pytest.mark.parametrize("directory", ["prior", "output", "source", "target"])
def test_preview_writer_cannot_change_inputs_or_create_output(
    tmp_path, monkeypatch, capsys, directory, option,
):
    from acquire_research_papers import jobs

    monkeypatch.setattr(jobs, "start", lambda *a, **kw: pytest.fail("unexpected spawn"))
    old = freeze(tmp_path / "before", "one")
    new = freeze(tmp_path / "after", "one", "two")
    CorpusAcquisitionWorkflow(acquirer=deliver).run(old.manifest_path, tmp_path / "prior")
    deliver(old.records[0], tmp_path / "source")
    plan = tmp_path / "plan.json"
    import_library(tmp_path / "source", tmp_path / "target", output=plan)
    before = _state(tmp_path)
    writer = tmp_path / directory / "report"
    args = [option, str(writer), "acquire", "selection", "--preview",
            "--selection", str(new.manifest_path), "--output", str(tmp_path / "output"),
            *reuse(old, tmp_path / "prior"), "--library-plan", str(plan)]
    assert run_cli(args) == 64
    assert option in json.loads(capsys.readouterr().out)["message"]
    assert _state(tmp_path) == before


def test_preview_saves_only_requested_report_and_keeps_plan_unchanged(tmp_path, capsys):
    current = freeze(tmp_path / "selection", "one")
    deliver(current.records[0], tmp_path / "source")
    plan = tmp_path / "plan.json"
    import_library(tmp_path / "source", tmp_path / "target", output=plan)
    before = snapshot(tmp_path)
    args = ["acquire", "corpus", "--preview", "--selection", str(current.manifest_path),
            "--output", str(tmp_path / "output"), "--library-plan", str(plan), "--result-file"]
    assert run_cli([*args, str(plan)]) == 64
    assert "--library-plan" in json.loads(capsys.readouterr().out)["message"]
    assert snapshot(tmp_path) == before
    report = tmp_path / "report.json"
    assert run_cli([*args, str(report)]) == 0
    assert json.loads(report.read_bytes()) == json.loads(capsys.readouterr().out)
    assert snapshot(tmp_path) == {**before, report: report.read_bytes()}
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("bad_path", ["papers", "selection-binding.json", "delivery-manifest.json",
                                       "acquisition-manifest.jsonl", ".arp-acquisition"])
def test_preview_refuses_file_directory_conflicts(tmp_path, preview, bad_path):
    current = freeze(tmp_path / "selection", "one")
    destination = tmp_path / "new"
    destination.mkdir()
    path = destination / bad_path
    if bad_path.endswith((".json", ".jsonl")):
        path.mkdir()
    else:
        path.write_bytes(b"existing")
    preview("corpus", current, expected=64)


def test_preview_refuses_when_one_paper_would_be_anothers_directory(tmp_path, preview):
    from dataclasses import replace

    from acquire_research_papers.selection import SelectionStore

    selection = freeze(tmp_path / "existing", "one", "two")
    first, second = selection.records
    new = SelectionStore.write(tmp_path / "selection", selection.manifest["spec"],
                               [first, replace(second, relative_pdf=first.relative_pdf + "/file.pdf")])
    preview("corpus", new, expected=64)


def test_preview_detects_concurrent_ledger_update(tmp_path, monkeypatch, capsys):
    from acquire_research_papers.acquisition import preview as module

    current = freeze(tmp_path / "selection", "paper")
    output = tmp_path / "new"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(current.manifest_path, output)
    decide = module.acquisition_decisions

    def concurrent_change(*args):
        decisions = decide(*args)
        with (output / "acquisition-manifest.jsonl").open("ab") as ledger_file:
            ledger_file.write(b"\n")
        return decisions

    monkeypatch.setattr(module, "acquisition_decisions", concurrent_change)
    assert run_cli(["acquire", "selection", "--selection", str(current.manifest_path),
                    "--output", str(output), "--preview"]) == 64
    assert "changed during preview" in json.loads(capsys.readouterr().out)["message"]


def test_preview_resolves_each_papers_targets_once_per_layout(tmp_path, preview, monkeypatch):
    from acquire_research_papers.acquisition import corpus

    old = freeze(tmp_path / "before", "retained", "removed")
    new = freeze(tmp_path / "after", "retained", *(f"paper-{i}" for i in range(50)))
    prior = tmp_path / "prior"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(old.manifest_path, prior)
    expected = corpus._expected_paths
    resolutions = []

    def track(record, root):
        resolutions.append((root, record.selection_id))
        return expected(record, root)

    monkeypatch.setattr(corpus, "_expected_paths", track)
    counts = preview("corpus", new, *reuse(old, prior))["counts"]
    assert counts["copy"] == 1 and counts["acquire"] == 50
    assert len(resolutions) == len(set(resolutions)) == len(old.records) + len(new.records)
