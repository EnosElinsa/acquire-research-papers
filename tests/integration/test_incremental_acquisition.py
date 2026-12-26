"""Reuse from a finished delivery must preserve the old and new frozen selections."""
import io
import json
from dataclasses import replace
from pathlib import Path

import pytest
from pypdf import PdfWriter

from acquire_research_papers.acquisition.base import AcquiredPair
from acquire_research_papers.acquisition.corpus import CorpusAcquisitionWorkflow
from acquire_research_papers.acquisition.manual_handoff import document_from_selection
from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.cli import Application, run_cli
from acquire_research_papers.delivery import GenericDelivery
from acquire_research_papers.discovery.contracts import CandidateMetadata
from acquire_research_papers.selection import SelectionStore, build_selection_records


def freeze(root, *keys):
    candidates = [
        CandidateMetadata(key, f"A Study of {key}", 2025, "Synthetic Journal", .8, True,
                          ("title",), doi=f"10.1000/{key}", authors=("Ada Lovelace",),
                          official_url=f"https://publisher.example/{key}")
        for key in keys
    ]
    layout = {"profile": "numbered", "naming_template": "papers/{number}.{ext}"}
    records = build_selection_records(candidates, venues=(), delivery=layout)
    return SelectionStore.write(root, {"mode": "corpus", "delivery": layout}, records)


def deliver(record, output):
    pdf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_metadata({"/Title": f"{record.title} {record.doi}"})
    writer.write(pdf)
    citation = (
        f"@article{{{record.key},title={{{record.title}}},author={{Lovelace, Ada}},\r\n"
        f"year={{{record.year}}},journal={{{record.venue}}},doi={{{record.doi}}}}}\r\n"
    )
    document = replace(document_from_selection(record), pdf_url=record.official_url + ".pdf",
                       bibtex_url=record.official_url + ".bib")
    result = GenericDelivery(output).deliver(
        pair=AcquiredPair(document, pdf.getvalue(), citation, citation.encode("utf-8")),
        paper_id=record.selection_id, provenance_extra={"selection_id": record.selection_id},
        relative_paths=(Path(record.relative_pdf), Path(record.relative_bibtex),
                        Path(record.relative_provenance)),
    )
    paths = {"pdf": result.pdf, "bibtex": result.bibtex, "provenance": result.provenance}
    return {"status": "delivered", **{k: str(path) for k, path in paths.items()},
            **{k + "_sha256": sha256_file(path) for k, path in paths.items()}}


@pytest.fixture
def client(tmp_path, capsys):
    calls = []

    def acquire(record, destination):
        calls.append(record.key)
        return deliver(record, destination)

    app = Application.for_test(
        app_root=tmp_path / "app", repository_root=tmp_path / "repo",
        corpus_acquisition=CorpusAcquisitionWorkflow(acquirer=acquire),
    )

    def invoke(mode, selection, *extra, expected=0, prefix=()):
        command = [*prefix, "acquire", mode, "--selection", str(selection.manifest_path),
                   "--output", str(tmp_path / "new"), *extra]
        assert run_cli(command, application=app) == expected
        return json.loads(capsys.readouterr().out)

    try:
        yield invoke, calls
    finally:
        app.registry.close()


def reuse(old, delivery):
    return ["--reuse-from", str(delivery), "--reuse-selection", str(old.manifest_path)]


def ledger(root):
    return [json.loads(row) for row in (root / "acquisition-manifest.jsonl").read_bytes().splitlines()]


def snapshot(*roots):
    return {p: p.read_bytes() for root in roots for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(("mode", "tracked"), [
    ("corpus", False), ("selection", False), ("selection", True),
])
def test_reuse_follows_identity_across_renumbering_and_resumes(tmp_path, client, mode, tracked):
    invoke, calls = client
    prior = freeze(tmp_path / "before", "first", "second", "removed")
    current = freeze(tmp_path / "after", "second", "added", "first")
    old, new = tmp_path / "old", tmp_path / "new"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    before = snapshot(old, prior.manifest_path.parent, current.manifest_path.parent)
    args = ["--run", str(tmp_path / "tracked")] if tracked else []
    result = invoke(mode, current, *reuse(prior, old), *args)
    assert result["status"] == ("delivered" if mode == "corpus" else "complete")
    assert result["reused_from_prior"] == 2
    assert calls == ["added"]
    rows = ledger(new)
    assert [r["key"] for r in rows] == ["second", "added", "first"]
    assert not rows[1].get("reused_from_selection_sha256")
    sources = {r["key"]: r for r in ledger(old)}
    for row in (rows[0], rows[2]):
        source = sources[row["key"]]
        assert row["reused_from_selection_sha256"] == prior.manifest["selected_sha256"]
        for field, suffix in (("pdf", "pdf"), ("bibtex", "bib"), ("provenance", "provenance.json")):
            path = Path(row[field])
            assert path == new.resolve() / "papers" / f"{row['ordinal']}.{suffix}"
            assert not path.samefile(source[field])
            assert path.read_bytes() == Path(source[field]).read_bytes()
            assert sha256_file(path) == row[field + "_sha256"] == source[field + "_sha256"]
        provenance = Path(row["provenance"])
        assert json.loads(provenance.read_bytes())["selection_id"] == row["selection_id"]
    assert json.loads((new / "selection-binding.json").read_bytes())["selection_sha256"] == (
        current.manifest["selected_sha256"])
    invoke(mode, current, *args)
    assert calls == ["added"]
    assert ledger(new) == rows
    assert snapshot(old, prior.manifest_path.parent, current.manifest_path.parent) == before


def test_prior_refusal_and_retryable_rows_are_not_imported(tmp_path, client):
    invoke, calls = client
    prior = freeze(tmp_path / "before", "ready", "manual", "temporary")
    current = freeze(tmp_path / "after", "temporary", "ready", "manual")
    old = tmp_path / "old"

    def partial(record, output):
        if record.key == "ready":
            return deliver(record, output)
        return {"error_code": "access_required" if record.key == "manual" else "network_transient"}

    first = CorpusAcquisitionWorkflow(acquirer=partial).run(prior.manifest_path, old)
    assert (first.delivered, first.manual_required, first.retryable) == (1, 1, 1)
    before = snapshot(old)
    result = invoke("corpus", current, *reuse(prior, old))
    assert result["reused_from_prior"] == 1 and result["delivered"] == 3
    assert calls == ["temporary", "manual"]
    assert snapshot(old) == before


def test_deferred_host_only_blocks_new_requests(tmp_path, client):
    invoke, calls = client
    prior = freeze(tmp_path / "before", "ready")
    current = freeze(tmp_path / "after", "new", "ready")
    old = tmp_path / "old"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    result = invoke("corpus", current, *reuse(prior, old), "--defer-host", "publisher.example")
    assert not calls and result["reused_from_prior"] == 1
    assert (result["delivered"], result["manual_required"]) == (1, 1)
    assert [r["state"] for r in ledger(tmp_path / "new")] == ["manual_required", "delivered"]


def test_tracked_reuse_detects_source_changes_and_leaves_copies_usable(tmp_path, client):
    from acquire_research_papers.run_context import RunContext

    invoke, calls = client
    prior = freeze(tmp_path / "before", "first", "second")
    current = freeze(tmp_path / "after", "second")
    old, run = tmp_path / "old", tmp_path / "tracked"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    args = [*reuse(prior, old), "--run", str(run)]
    assert invoke("selection", current, *args)["reused_from_prior"] == 1
    assert invoke("selection", current, *args)["reused"] is True
    found = snapshot(tmp_path / "new")
    Path(ledger(old)[1]["pdf"]).write_bytes(b"changed")
    assert RunContext(run).status()["next_actions"][0]["reason"] == "input_changed"
    assert invoke("selection", current, *args, expected=64)["error_code"] == "invalid_input"
    assert invoke("selection", current)["completed"] == 1
    assert not calls and snapshot(tmp_path / "new") == found


@pytest.mark.parametrize("changed", ["pdf", "bibtex", "provenance", "ledger"])
def test_corrupt_reuse_aborts_before_publisher_contact(tmp_path, client, changed):
    invoke, calls = client
    prior = freeze(tmp_path / "before", "retained")
    current = freeze(tmp_path / "after", "added", "retained")
    old = tmp_path / "old"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    if changed == "ledger":
        (old / "acquisition-manifest.jsonl").write_bytes(b"")
    else:
        Path(ledger(old)[0][changed]).write_bytes(b"changed")
    before = snapshot(old)
    result = invoke("corpus", current, *reuse(prior, old), expected=64)
    assert result["error_code"] == "invalid_input" and not calls
    assert snapshot(old) == before


@pytest.mark.parametrize("conflict", [
    "from-only", "manifest-only", "same", "child", "parent", "run", "job",
    "report", "report-manifest", "report-papers",
])
def test_reuse_requires_independent_output_and_both_inputs(tmp_path, client, conflict):
    invoke, calls = client
    prior = freeze(tmp_path / "before", "ready")
    current = freeze(tmp_path / "after", "ready")
    old = {"same": tmp_path / "new", "parent": tmp_path / "new" / "old"}.get(
        conflict, tmp_path / "old")
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    args = reuse(prior, old)
    before = snapshot(old, prior.manifest_path.parent)
    prefix = []
    if conflict == "from-only":
        args = args[:2]
    elif conflict == "manifest-only":
        args = args[2:]
    elif conflict == "child":
        args.extend(["--output", str(old / "new")])
    elif conflict == "run":
        args.extend(["--run", str(old / "context")])
    elif conflict == "job":
        prefix = ["--background", str(old / "job")]
    elif conflict.startswith("report"):
        path = {"report-manifest": prior.manifest_path, "report-papers": prior.selected_path}.get(
            conflict, old / "report.json")
        args.extend(["--result-file", str(path)])
    result = invoke("selection", current, *args, expected=64, prefix=prefix)
    assert result["error_code"] == "invalid_input" and not calls
    assert snapshot(old, prior.manifest_path.parent) == before


def test_incomplete_flags_allow_a_separate_error_report(tmp_path, client):
    invoke, calls = client
    current = freeze(tmp_path / "after", "ready")
    report = tmp_path / "report.json"
    result = invoke("corpus", current, "--reuse-from", str(tmp_path / "old"),
                    "--result-file", str(report), expected=64)
    assert json.loads(report.read_bytes()) == result and not calls


@pytest.mark.parametrize("change", [
    "count", "state", "interrupted", "binding", "reuse-hash", "title", "authors", "doi",
    "pdf", "bibtex", "metadata", "collision", "reserved",
])
def test_inconsistent_prior_or_new_identity_stops_before_writes(tmp_path, client, change):
    invoke, calls = client
    prior = freeze(tmp_path / "before", "ready", "unrelated")
    current = freeze(tmp_path / "after", "added", "ready")
    old = tmp_path / "old"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    if change in ("count", "state", "interrupted"):
        file = old / "delivery-manifest.json"
        values = {"count": {"delivered": 1}, "state": {"status": "partial"},
                  "interrupted": {"status": "in_progress"}}
        file.write_text(json.dumps({**json.loads(file.read_bytes()), **values[change]}))
    elif change == "binding":
        prior = freeze(tmp_path / "different", "ready")
    elif change in ("title", "authors", "doi", "collision", "reserved"):
        first, last = current.records
        changed = {"title": {"title": "Completely different work"},
                   "authors": {"authors": ("Other Person",)}, "doi": {"doi": "10.1000/other"},
                   "reserved": {"relative_pdf": "delivery-manifest.json"},
                   "collision": {"relative_pdf": first.relative_bibtex}}
        current = SelectionStore.write(tmp_path / "changed", current.manifest["spec"],
                                       [first, replace(last, **changed[change])])
    else:
        rows = ledger(old)
        row = rows[0]
        file = Path(row["provenance"])
        proof = json.loads(file.read_bytes())
        if change == "metadata":
            proof["metadata"]["authors"] = ""
        elif change == "reuse-hash":
            row["reused_from_selection_sha256"] = "invalid"
        else:
            # Even consistent hashes do not establish that this is the right paper.
            path = Path(row[change])
            path.write_bytes(Path(rows[1][change]).read_bytes())
            row[change + "_sha256"] = proof[change + "_sha256"] = sha256_file(path)
        file.write_text(json.dumps(proof))
        row["provenance_sha256"] = sha256_file(file)
        (old / "acquisition-manifest.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    before = snapshot(old)
    error = invoke("corpus", current, *reuse(prior, old), expected=64)
    assert error["error_code"] == "invalid_input" and not calls
    assert not (tmp_path / "new" / "selection-binding.json").exists()
    assert snapshot(old) == before


@pytest.mark.parametrize("last_written", ["pdf", "provenance"])
def test_interrupted_copy_is_recoverable_without_contact(tmp_path, client, monkeypatch, last_written):
    from acquire_research_papers.acquisition import reuse as module

    invoke, calls = client
    prior = freeze(tmp_path / "before", "ready", "removed")
    current = freeze(tmp_path / "after", "ready")
    old, new = tmp_path / "old", tmp_path / "new"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    before = snapshot(old)
    write = module.atomic_write_bytes

    def interrupt(path, data):
        write(path, data)
        if path.name.endswith(".pdf" if last_written == "pdf" else ".provenance.json"):
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(module, "atomic_write_bytes", interrupt)
        with pytest.raises(KeyboardInterrupt):
            CorpusAcquisitionWorkflow(acquirer=deliver).run(
                current.manifest_path, new, reuse_from=old, reuse_selection=prior.manifest_path)
    assert ledger(new)[0]["state"] == "in_progress"
    result = invoke("corpus", current, *reuse(prior, old))
    assert not calls and result["delivered"] == result["reused_from_prior"] == 1
    assert ledger(new)[0]["reused_from_selection_sha256"] == prior.manifest["selected_sha256"]
    assert (new / ".arp-interrupted").exists() == (last_written == "pdf")
    assert snapshot(old) == before


@pytest.mark.parametrize("name", ["pdf", "bibtex"])
def test_custom_template_reserves_paths_even_without_standard_suffix(tmp_path, client, name):
    invoke, calls = client
    prior = freeze(tmp_path / "before", "ready")
    current = freeze(tmp_path / "after", "ready")
    layout = {"profile": "numbered", "naming_template": "papers/{ext}-{number}.original"}
    candidate = CandidateMetadata("ready", "A Study of ready", 2025, "Synthetic Journal", .8,
                                  True, ("title",), doi="10.1000/ready")
    current = SelectionStore.write(current.manifest_path.parent, {"delivery": layout},
                                   build_selection_records([candidate], venues=(), delivery=layout))
    old = tmp_path / "old"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    report = tmp_path / "new" / getattr(current.records[0], f"relative_{name}")
    result = invoke("corpus", current, *reuse(prior, old), "--result-file", str(report), expected=64)
    assert "--result-file" in result["message"] and not report.exists() and not calls


@pytest.mark.parametrize("shown,expected", [
    ("10.1000/test2", False), ("10.1000/test-other", False), ("10.1000/test.1", False),
    ("110.1000/test", False), ("https://doi.org/10.1000/TEST. Next line", True),
    ("doi: 10.1000/\ntest\nAbstract", True),
])
def test_manual_and_reused_pdfs_require_a_complete_doi(tmp_path, shown, expected):
    from acquire_research_papers.acquisition.manual_handoff import PdfIdentityText, pdf_identity_matches

    record = freeze(tmp_path / "selection", "test").records[0]
    text = PdfIdentityText(record.title, shown)
    assert pdf_identity_matches(text, document_from_selection(record)) is expected


@pytest.mark.parametrize("reuse_count", [None, 1])
def test_old_manifest_without_count_is_valid_but_inconsistent_count_is_rejected(
    tmp_path, client, reuse_count,
):
    invoke, calls = client
    prior = freeze(tmp_path / "before", "ready")
    current = freeze(tmp_path / "after", "ready")
    old = tmp_path / "old"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    file = old / "delivery-manifest.json"
    manifest = json.loads(file.read_bytes())
    if reuse_count is None:
        manifest.pop("reused_from_prior")
    else:
        manifest["reused_from_prior"] = reuse_count
    file.write_text(json.dumps(manifest))
    result = invoke("corpus", current, *reuse(prior, old), expected=64 if reuse_count else 0)
    assert result["status"] == ("error" if reuse_count else "delivered") and not calls


def test_busy_source_is_read_only_and_cannot_be_reused(tmp_path, client):
    from acquire_research_papers.run_context import RunContext

    invoke, calls = client
    prior = freeze(tmp_path / "before", "ready")
    old = tmp_path / "old"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    with RunContext(old / ".arp-acquisition").lock():
        result = invoke("corpus", prior, *reuse(prior, old), expected=64)
        assert "still running" in result["message"] and not calls
    assert invoke("corpus", prior, *reuse(prior, old))["reused_from_prior"] == 1


def test_run_fingerprints_files_without_reparsing_verified_pdf(tmp_path, client, monkeypatch):
    from acquire_research_papers.acquisition import reuse as module

    prior = freeze(tmp_path / "before", "ready")
    current = freeze(tmp_path / "after", "ready")
    old = tmp_path / "old"
    CorpusAcquisitionWorkflow(acquirer=deliver).run(prior.manifest_path, old)
    checks = []
    verify = module.validate_pdf_identity

    def count(path, document):
        checks.append(path)
        verify(path, document)

    monkeypatch.setattr(module, "validate_pdf_identity", count)
    invoke, calls = client
    args = [*reuse(prior, old), "--run", str(tmp_path / "tracked")]
    assert invoke("selection", current, *args)["reused_from_prior"] == 1
    assert invoke("selection", current, *args)["reused"] is True
    assert checks == [old / prior.records[0].relative_pdf] and not calls
