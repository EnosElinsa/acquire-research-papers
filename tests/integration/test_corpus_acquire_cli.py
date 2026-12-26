from __future__ import annotations

import csv
import json
import os
from pathlib import Path

import pytest
from pypdf import PdfWriter

from acquire_research_papers.acquisition.corpus import CorpusAcquisitionWorkflow
from acquire_research_papers.acquisition.base import AcquiredPair, SourceAdapter, SourceDocument
from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.cli import Application, run_cli
from acquire_research_papers.discovery.contracts import CandidateMetadata, VenueScope
from acquire_research_papers.models import PaperMetadata
from acquire_research_papers.selection import SelectionStore, build_selection_records


def make_selection(
    root: Path,
    *,
    publisher_host: str = "publisher.example",
) -> SelectionStore:
    candidates = (
        CandidateMetadata(
            "blocked",
            "Blocked Paper",
            2026,
            "Invented Venue",
            0.95,
            True,
            ("title", "abstract"),
            doi="10.1000/blocked",
            official_url=f"https://{publisher_host}/blocked",
            abstract="Relevant abstract",
        ),
        CandidateMetadata(
            "available",
            "Available Paper",
            2026,
            "Invented Venue",
            0.94,
            True,
            ("title", "abstract"),
            doi="10.1000/available",
            official_url=f"https://{publisher_host}/available",
            abstract="Relevant abstract",
        ),
    )
    records = build_selection_records(
        candidates,
        venues=(
            VenueScope(
                "Invented Venue",
                short_name="IV",
                publisher="Invented Society",
            ),
        ),
        delivery={
            "profile": "numbered",
            "naming_template": "Invented Society IV/{number}.{ext}",
        },
    )
    return SelectionStore.write(
        root,
        {
            "mode": "corpus",
            "name": "acquisition test",
            "target": {"minimum": 1, "preferred": 2, "maximum": 2},
        },
        records,
    )


def delivered_outcome(record, output: Path) -> dict[str, str]:
    paths = {
        "pdf": (output / record.relative_pdf).resolve(),
        "bibtex": (output / record.relative_bibtex).resolve(),
        "provenance": (output / record.relative_provenance).resolve(),
    }
    paths["pdf"].parent.mkdir(parents=True, exist_ok=True)
    paths["pdf"].write_bytes(b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n")
    paths["bibtex"].write_text("@article{k}\n", encoding="utf-8")
    paths["provenance"].write_text("{}\n", encoding="utf-8")
    return {
        "status": "delivered",
        **{name: str(path) for name, path in paths.items()},
        **{f"{name}_sha256": sha256_file(path) for name, path in paths.items()},
    }


def test_selected_acquisition_prefers_the_frozen_official_url(tmp_path: Path) -> None:
    selection = make_selection(tmp_path / "selection")

    class RecordingAdapter(SourceAdapter):
        name = "recording"
        production_hosts = frozenset({"publisher.example"})

        def __init__(self) -> None:
            self.references: list[str] = []

        def resolve(self, value: str) -> SourceDocument:
            self.references.append(value)
            return SourceDocument(
                metadata=PaperMetadata(
                    title="Blocked Paper",
                    authors=("Ada Lovelace",),
                    year=2026,
                    venue="Invented Venue",
                    doi="10.1000/blocked",
                    publisher="Invented Society",
                    landing_url=value,
                ),
                pdf_url="https://publisher.example/blocked.pdf",
                bibtex_url="https://publisher.example/blocked.bib",
                allowed_hosts=frozenset({"publisher.example"}),
            )

        def acquire(self, document: SourceDocument) -> AcquiredPair:
            return AcquiredPair(
                document=document,
                pdf_bytes=b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n",
                bibtex_text=(
                    "@article{k,title={Blocked Paper},author={Lovelace, Ada},"
                    "year={2026},journal={Invented Venue},doi={10.1000/blocked}}"
                ),
            )

    adapter = RecordingAdapter()
    application = Application.for_test(
        app_root=tmp_path / "app",
        repository_root=tmp_path / "repository",
        adapter=adapter,
    )

    result = application.acquire_selected(selection.records[0], tmp_path / "delivery")

    assert result["status"] == "delivered"
    assert adapter.references == [selection.records[0].official_url]


def test_acquire_corpus_separates_delivered_and_manual_states(
    tmp_path: Path,
    capsys,
) -> None:
    selection = make_selection(tmp_path / "selection")
    selected_before = selection.selected_path.read_bytes()
    calls: list[str] = []

    def acquirer(record, output: Path):
        calls.append(record.key)
        if record.key == "blocked":
            return {
                "status": "manual_required",
                "error_code": "access_required",
                "message": "institutional login is incomplete",
            }
        return delivered_outcome(record, output)

    workflow = CorpusAcquisitionWorkflow(acquirer=acquirer)
    application = Application.for_test(
        app_root=tmp_path / "app",
        repository_root=tmp_path / "repository",
        corpus_acquisition=workflow,
    )
    output = tmp_path / "delivery"

    exit_code = run_cli(
        [
            "acquire",
            "corpus",
            "--selection",
            str(selection.manifest_path),
            "--output",
            str(output),
        ],
        application=application,
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert calls == ["blocked", "available"]
    assert payload["status"] == "partial"
    assert payload["delivered"] == 1
    assert payload["manual_required"] == 1
    assert payload["retryable"] == 0
    assert payload["paper_manifest"] == str(output / "paper-manifest.csv")
    ledger = [
        json.loads(line)
        for line in Path(payload["acquisition_manifest"])
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [row["state"] for row in ledger] == ["manual_required", "delivered"]
    with Path(payload["manual_download"]).open(encoding="utf-8-sig", newline="") as handle:
        manual = list(csv.DictReader(handle))
    assert manual[0]["selection_id"] == selection.records[0].selection_id
    assert manual[0]["target_pdf"] == "Invented Society IV/1.pdf"
    assert payload["retryable_downloads"] is None
    assert not (output / "retryable-downloads.csv").exists()
    with (output / "paper-manifest.csv").open(
        encoding="utf-8-sig", newline=""
    ) as handle:
        paper_manifest = list(csv.DictReader(handle))
    assert paper_manifest[0] == {
        "folder": "Invented Society IV",
        "number": "1",
        "title": "Blocked Paper",
        "year": "2026",
        "venue": "Invented Venue",
        "doi": "10.1000/blocked",
        "official_landing_url": "https://publisher.example/blocked",
        "official_pdf_url": "",
        "official_bibtex_url": "",
        "keywords": "",
        "state": "manual_required",
        "pdf": "Invented Society IV/1.pdf",
        "bibtex": "Invented Society IV/1.bib",
    }
    assert paper_manifest[1]["state"] == "delivered"
    assert paper_manifest[1]["pdf"] == "Invented Society IV/2.pdf"
    assert selection.selected_path.read_bytes() == selected_before

    # A paper refused with access_required is not requested again by a plain rerun.
    rerun_calls = []
    kept = CorpusAcquisitionWorkflow(
        acquirer=lambda record, destination: rerun_calls.append(record.key) or {}
    ).run(selection.manifest_path, output)
    assert rerun_calls == []
    assert (kept.not_retried, kept.manual_required) == (1, 1)
    assert json.loads(kept.manifest_path.read_text())["not_retried"] == 1

    resumed = CorpusAcquisitionWorkflow(acquirer=delivered_outcome).run(
        selection.manifest_path, output, retry_manual=True)
    assert resumed.complete
    assert resumed.manual_download_path is None
    assert resumed.retryable_path is None
    assert not (output / "manual-download.csv").exists()
    assert json.loads(resumed.manifest_path.read_text())["manual_download"] is None


def test_acquire_corpus_defers_exact_hosts_without_calling_acquirer(
    tmp_path: Path,
    capsys,
) -> None:
    selection = make_selection(tmp_path / "selection")
    calls: list[str] = []

    def acquirer(record, output: Path):
        calls.append(record.key)
        return delivered_outcome(record, output)

    application = Application.for_test(
        app_root=tmp_path / "app",
        repository_root=tmp_path / "repository",
        corpus_acquisition=CorpusAcquisitionWorkflow(acquirer=acquirer),
    )
    output = tmp_path / "delivery"

    exit_code = run_cli(
        [
            "acquire",
            "corpus",
            "--selection",
            str(selection.manifest_path),
            "--output",
            str(output),
            "--defer-host",
            "PUBLISHER.EXAMPLE",
        ],
        application=application,
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert calls == []
    assert payload["manual_required"] == 2
    assert payload["delivered"] == 0
    ledger = [
        json.loads(line)
        for line in Path(payload["acquisition_manifest"])
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert {row["error_code"] for row in ledger} == {"access_required"}
    assert {row["message"] for row in ledger} == {
        "publisher host deferred for this run: publisher.example"
    }


def test_acquire_corpus_rejects_non_hostname_defer_values(
    tmp_path: Path,
    capsys,
) -> None:
    selection = make_selection(tmp_path / "selection")
    application = Application.for_test(
        app_root=tmp_path / "app",
        repository_root=tmp_path / "repository",
        corpus_acquisition=CorpusAcquisitionWorkflow(acquirer=lambda *_: {}),
    )

    exit_code = run_cli(
        [
            "acquire",
            "corpus",
            "--selection",
            str(selection.manifest_path),
            "--output",
            str(tmp_path / "delivery"),
            "--defer-host",
            "https://publisher.example/path?Signature=synthetic-secret",
        ],
        application=application,
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 64
    assert payload["error_code"] == "invalid_input"
    assert "exact hostname" in payload["message"]
    assert "Signature" not in payload["message"]
    assert "synthetic-secret" not in payload["message"]


def test_defer_host_does_not_match_a_subdomain(
    tmp_path: Path,
    capsys,
) -> None:
    selection = make_selection(
        tmp_path / "selection",
        publisher_host="papers.example.com",
    )
    calls: list[str] = []

    def acquirer(record, output: Path):
        calls.append(record.key)
        return delivered_outcome(record, output)

    application = Application.for_test(
        app_root=tmp_path / "app",
        repository_root=tmp_path / "repository",
        corpus_acquisition=CorpusAcquisitionWorkflow(acquirer=acquirer),
    )

    exit_code = run_cli(
        [
            "acquire",
            "corpus",
            "--selection",
            str(selection.manifest_path),
            "--output",
            str(tmp_path / "delivery"),
            "--defer-host",
            "example.com",
        ],
        application=application,
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert calls == ["blocked", "available"]
    assert payload["delivered"] == 2
    assert payload["manual_required"] == 0


def test_acquire_corpus_reuses_only_hash_verified_delivery(
    tmp_path: Path,
    capsys,
) -> None:
    selection = make_selection(tmp_path / "selection")
    calls: list[str] = []

    def acquirer(record, output: Path):
        calls.append(record.key)
        if record.key == "blocked":
            return {"error_code": "network_transient", "message": "try later"}
        return delivered_outcome(record, output)

    workflow = CorpusAcquisitionWorkflow(acquirer=acquirer)
    application = Application.for_test(
        app_root=tmp_path / "app",
        repository_root=tmp_path / "repository",
        corpus_acquisition=workflow,
    )
    output = tmp_path / "delivery"
    args = [
        "acquire",
        "corpus",
        "--selection",
        str(selection.manifest_path),
        "--output",
        str(output),
    ]

    assert run_cli(args, application=application) == 0
    capsys.readouterr()
    assert calls == ["blocked", "available"]
    calls.clear()

    assert run_cli(args, application=application) == 0
    payload = json.loads(capsys.readouterr().out)

    assert calls == ["blocked"]
    assert payload["delivered"] == 1
    assert payload["retryable"] == 1


def test_acquire_corpus_rejects_output_bound_to_a_different_selection(
    tmp_path: Path,
) -> None:
    first = make_selection(tmp_path / "selection-first")
    second = make_selection(
        tmp_path / "selection-second",
        publisher_host="other.example",
    )
    calls: list[str] = []

    def acquirer(record, output: Path):
        calls.append(record.key)
        return delivered_outcome(record, output)

    workflow = CorpusAcquisitionWorkflow(acquirer=acquirer)
    output = tmp_path / "delivery"
    workflow.run(first.manifest_path, output)
    original_pdf = (output / first.records[0].relative_pdf).read_bytes()
    calls.clear()

    with pytest.raises(ValueError, match="different frozen selection"):
        workflow.run(second.manifest_path, output)

    assert calls == []
    assert (output / first.records[0].relative_pdf).read_bytes() == original_pdf


def test_acquire_corpus_binds_output_before_the_first_acquirer_call(
    tmp_path: Path,
) -> None:
    first = make_selection(tmp_path / "selection-first")
    second = make_selection(
        tmp_path / "selection-second",
        publisher_host="other.example",
    )
    output = tmp_path / "delivery"

    def interrupted(record, destination: Path):
        paths = {
            "pdf": destination / record.relative_pdf,
            "bibtex": destination / record.relative_bibtex,
            "provenance": destination / record.relative_provenance,
        }
        paths["pdf"].parent.mkdir(parents=True, exist_ok=True)
        paths["pdf"].write_bytes(b"partial")
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        CorpusAcquisitionWorkflow(acquirer=interrupted).run(first.manifest_path, output)

    binding = json.loads((output / "selection-binding.json").read_text(encoding="utf-8"))
    assert binding["selection_sha256"] == first.manifest["selected_sha256"]
    with pytest.raises(ValueError, match="different frozen selection"):
        CorpusAcquisitionWorkflow(acquirer=lambda *_: {}).run(
            second.manifest_path, output
        )


def test_acquire_corpus_rejects_unbound_reserved_artifacts(tmp_path: Path) -> None:
    selection = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"
    reserved = output / selection.records[0].relative_pdf
    reserved.parent.mkdir(parents=True)
    reserved.write_bytes(b"unverified")
    calls: list[str] = []

    with pytest.raises(ValueError, match="unbound managed artifacts"):
        CorpusAcquisitionWorkflow(
            acquirer=lambda record, _: calls.append(record.key) or {}
        ).run(selection.manifest_path, output)

    assert calls == []


def test_acquire_corpus_rejects_disjoint_unbound_delivery_artifacts(
    tmp_path: Path,
) -> None:
    selection = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"
    unrelated = output / "old-selection" / "paper.pdf"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_bytes(b"unverified")

    with pytest.raises(ValueError, match="unbound managed artifacts"):
        CorpusAcquisitionWorkflow(acquirer=lambda *_: {}).run(
            selection.manifest_path, output
        )


def test_acquire_corpus_rejects_a_corrupt_existing_ledger(tmp_path: Path) -> None:
    selection = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"
    workflow = CorpusAcquisitionWorkflow(acquirer=delivered_outcome)
    workflow.run(selection.manifest_path, output)
    (output / "acquisition-manifest.jsonl").write_text("not-json\n", encoding="utf-8")

    with pytest.raises(ValueError, match="unreadable acquisition manifest"):
        workflow.run(selection.manifest_path, output)


def test_acquire_corpus_reads_unicode_line_separator_in_existing_ledger(
    tmp_path: Path,
) -> None:
    selection = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"
    workflow = CorpusAcquisitionWorkflow(acquirer=delivered_outcome)
    workflow.run(selection.manifest_path, output)
    ledger = output / "acquisition-manifest.jsonl"
    records = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").split("\n")
        if line
    ]
    records[0]["message"] = "verified\u2028from existing ledger"
    ledger.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )

    result = workflow.run(selection.manifest_path, output)

    assert result.delivered == len(selection.records)


def test_acquire_corpus_refuses_unverified_reserved_paths(tmp_path: Path) -> None:
    selection = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"
    workflow = CorpusAcquisitionWorkflow(
        acquirer=lambda *_: {
            "error_code": "access_required",
            "message": "manual",
        }
    )
    workflow.run(selection.manifest_path, output)
    reserved = output / selection.records[0].relative_pdf
    reserved.parent.mkdir(parents=True, exist_ok=True)
    reserved.write_bytes(b"unverified")

    with pytest.raises(ValueError, match="unverified reserved artifact"):
        workflow.run(selection.manifest_path, output)


def test_acquire_corpus_stops_if_a_failed_acquirer_leaves_a_reserved_file(
    tmp_path: Path,
) -> None:
    selection = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"

    def unsafe_failure(record, destination: Path):
        reserved = destination / record.relative_pdf
        reserved.parent.mkdir(parents=True, exist_ok=True)
        reserved.write_bytes(b"unverified")
        raise RuntimeError("failed after writing")

    with pytest.raises(ValueError, match="unverified reserved artifact"):
        CorpusAcquisitionWorkflow(acquirer=unsafe_failure).run(
            selection.manifest_path, output
        )


def test_acquire_corpus_rejects_invalid_binding_contract(tmp_path: Path) -> None:
    selection = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"
    output.mkdir()
    (output / "selection-binding.json").write_text(
        json.dumps(
            {
                "schema_version": 99,
                "phase": "not-a-binding",
                "selection_sha256": selection.manifest["selected_sha256"],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="unreadable selection binding"):
        CorpusAcquisitionWorkflow(acquirer=lambda *_: {}).run(
            selection.manifest_path, output
        )


def test_acquire_corpus_rejects_modified_frozen_selection(
    tmp_path: Path,
    capsys,
) -> None:
    selection = make_selection(tmp_path / "selection")
    selection.selected_path.write_text("{}\n", encoding="utf-8")
    application = Application.for_test(
        app_root=tmp_path / "app",
        repository_root=tmp_path / "repository",
        corpus_acquisition=CorpusAcquisitionWorkflow(acquirer=lambda *_: {}),
    )

    exit_code = run_cli(
        [
            "acquire",
            "corpus",
            "--selection",
            str(selection.manifest_path),
            "--output",
            str(tmp_path / "delivery"),
        ],
        application=application,
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 64
    assert payload["error_code"] == "invalid_input"
    assert "SHA-256" in payload["message"]


def test_acquire_corpus_reconciles_verified_manual_pair_on_resume(tmp_path: Path) -> None:
    selection = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"

    def first_pass(record, destination: Path):
        if record.key == "blocked":
            return {"error_code": "access_required", "message": "manual"}
        return delivered_outcome(record, destination)

    workflow = CorpusAcquisitionWorkflow(acquirer=first_pass)
    first = workflow.run(selection.manifest_path, output)
    assert first.manual_required == 1
    record = selection.records[0]
    pdf = (output / record.relative_pdf).resolve()
    bibtex = (output / record.relative_bibtex).resolve()
    provenance = (output / record.relative_provenance).resolve()
    pdf.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_metadata({"/Title": f"{record.title} {record.doi}"})
    with pdf.open("wb") as handle:
        writer.write(handle)
    bibtex.write_text(
        "@article{k,title={Blocked Paper},year={2026},"
        "journal={Invented Venue},doi={10.1000/blocked}}\n",
        encoding="utf-8",
    )
    provenance.write_text(
        json.dumps(
            {
                "selection_id": record.selection_id,
                "acquisition_method": "manual_publisher_download",
                "metadata": {
                    "title": record.title,
                    "year": record.year,
                    "venue": record.venue,
                    "doi": record.doi,
                },
                "pdf_sha256": sha256_file(pdf),
                "bibtex_sha256": sha256_file(bibtex),
            }
        ),
        encoding="utf-8",
    )

    result = workflow.run(selection.manifest_path, output)

    assert result.complete
    assert result.delivered == 2
    rows = [
        json.loads(line)
        for line in result.acquisition_path.read_text(encoding="utf-8").splitlines()
    ]
    imported = next(row for row in rows if row["selection_id"] == record.selection_id)
    assert imported["state"] == "delivered"
    assert imported["provenance_sha256"] == sha256_file(provenance)


def test_acquire_corpus_resumes_after_an_interrupted_paper(tmp_path: Path) -> None:
    from acquire_research_papers.legacy_runs import status as run_status

    selection = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"
    blocked, available = selection.records

    def interrupted(record, destination: Path):
        if record.key == "blocked":
            return delivered_outcome(record, destination)
        partial = destination / record.relative_pdf
        partial.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(b"%PDF-partial")
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        CorpusAcquisitionWorkflow(acquirer=interrupted).run(selection.manifest_path, output)

    ledger = [
        json.loads(line)
        for line in (output / "acquisition-manifest.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [(row["selection_id"], row["state"]) for row in ledger] == [
        (blocked.selection_id, "delivered"),
        (available.selection_id, "in_progress"),
    ]
    assert json.loads((output / "delivery-manifest.json").read_text())["status"] == "in_progress"
    assert run_status(output)["steps"]["acquisition"]["next_actions"][0]["action"] == "resume"

    calls: list[str] = []

    def resume(record, destination: Path):
        calls.append(record.key)
        return delivered_outcome(record, destination)

    result = CorpusAcquisitionWorkflow(acquirer=resume).run(selection.manifest_path, output)

    assert result.complete
    assert calls == ["available"]
    quarantined = list((output / ".arp-interrupted" / available.selection_id).rglob("*"))
    assert [path.read_bytes() for path in quarantined if path.is_file()] == [b"%PDF-partial"]
    assert json.loads(result.manifest_path.read_text())["status"] == "delivered"


def test_acquire_corpus_adopts_a_verified_delivery_missing_from_the_ledger(
    tmp_path: Path,
) -> None:
    selection = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"
    titles = {record.official_url: record for record in selection.records}

    class PublisherAdapter(SourceAdapter):
        name = "publisher"
        production_hosts = frozenset({"publisher.example"})

        def resolve(self, value: str) -> SourceDocument:
            record = titles[value]
            return SourceDocument(
                metadata=PaperMetadata(
                    title=record.title,
                    authors=("Ada Lovelace",),
                    year=record.year,
                    venue=record.venue,
                    doi=record.doi,
                    publisher="Invented Society",
                    landing_url=value,
                ),
                pdf_url=value + ".pdf",
                bibtex_url=value + ".bib",
                allowed_hosts=frozenset({"publisher.example"}),
            )

        def acquire(self, document: SourceDocument) -> AcquiredPair:
            metadata = document.metadata
            return AcquiredPair(
                document=document,
                pdf_bytes=b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n",
                bibtex_text=(
                    f"@article{{k,title={{{metadata.title}}},author={{Lovelace, Ada}},"
                    f"year={{{metadata.year}}},journal={{{metadata.venue}}},doi={{{metadata.doi}}}}}"
                ),
            )

    application = Application.for_test(
        app_root=tmp_path / "app",
        repository_root=tmp_path / "repository",
        adapter=PublisherAdapter(),
    )
    first = CorpusAcquisitionWorkflow(acquirer=application.acquire_selected).run(
        selection.manifest_path, output
    )
    assert first.complete
    # Simulate an older release that crashed before writing its end-of-run ledger.
    (output / "acquisition-manifest.jsonl").unlink()

    calls: list[str] = []
    resumed = CorpusAcquisitionWorkflow(
        acquirer=lambda record, _: calls.append(record.key) or {}
    ).run(selection.manifest_path, output)

    assert resumed.complete
    assert calls == []


def test_acquire_corpus_names_the_blocking_reserved_artifact(tmp_path: Path) -> None:
    selection = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"
    CorpusAcquisitionWorkflow(
        acquirer=lambda *_: {"error_code": "access_required", "message": "manual"}
    ).run(selection.manifest_path, output)
    reserved = output / selection.records[0].relative_pdf
    reserved.parent.mkdir(parents=True, exist_ok=True)
    reserved.write_bytes(b"unverified")

    with pytest.raises(ValueError, match=r"Invented Society IV/1\.pdf"):
        CorpusAcquisitionWorkflow(acquirer=lambda *_: {}).run(selection.manifest_path, output)


def _single_outcome(tmp_path: Path, publisher_host: str, resolver=None) -> dict:
    selection = make_selection(tmp_path / "selection", publisher_host=publisher_host)
    application = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo")
    if resolver is not None:
        application.resolver = resolver
    result = CorpusAcquisitionWorkflow(acquirer=application.acquire_selected).run(
        selection.manifest_path, tmp_path / "delivery"
    )
    first = json.loads(result.acquisition_path.read_text(encoding="utf-8").splitlines()[0])
    return {"state": first["state"], "error_code": first["error_code"],
            "message": first["message"], "manual": result.manual_download_path is not None,
            "retryable": result.retryable_path is not None}


def test_unsupported_publisher_enters_the_manual_queue(tmp_path: Path) -> None:
    outcome = _single_outcome(tmp_path, "link.springer.com")
    assert outcome["state"] == "manual_required"
    assert outcome["error_code"] == "unsupported_adapter"
    assert "link.springer.com" in outcome["message"]
    assert outcome["manual"] is True


def test_publisher_server_error_is_retryable_and_keeps_its_status(tmp_path: Path) -> None:
    from acquire_research_papers.acquisition.router import AdapterRouter
    from acquire_research_papers.http import HttpStatusError
    from acquire_research_papers.resolver import Resolver

    class Unavailable(SourceAdapter):
        name = "unavailable"

        def resolve(self, value: str) -> SourceDocument:
            raise HttpStatusError(503, value + "?token=secret")

        def acquire(self, document: SourceDocument) -> AcquiredPair:
            raise AssertionError("unreachable")

    resolver = Resolver(AdapterRouter({"publisher.example": "unavailable"}, [Unavailable()]))
    outcome = _single_outcome(tmp_path, "publisher.example", resolver)
    assert outcome["state"] == "retryable"
    assert outcome["message"] == (
        "HTTP 503 from publisher.example; the publisher's server failed, so rerun later")
    assert outcome["retryable"] is True


def test_doi_resolver_timeout_is_retryable(tmp_path: Path) -> None:
    import httpx

    from acquire_research_papers.acquisition.router import AdapterRouter
    from acquire_research_papers.resolver import Resolver

    class TimedOutDoi:
        def resolve(self, doi: str) -> str:
            raise httpx.ConnectTimeout("doi.org timed out")

    resolver = Resolver(AdapterRouter(), doi_resolver=TimedOutDoi())
    outcome = _single_outcome(tmp_path, "doi.org", resolver)
    assert outcome["state"] == "retryable"
    assert outcome["error_code"] == "network_transient"


def test_defer_host_matches_doi_only_records_by_registrant_prefix(tmp_path: Path) -> None:
    candidate = CandidateMetadata(
        "ieee", "An IEEE Paper", 2026, "Invented Venue", 0.9, True, ("title", "abstract"),
        doi="10.1109/example.2026.1", official_url=None, abstract="Relevant abstract",
    )
    records = build_selection_records(
        (candidate,),
        venues=(VenueScope("Invented Venue", short_name="IV", publisher="IEEE"),),
        delivery={"profile": "numbered", "naming_template": "IEEE IV/{number}.{ext}"},
    )
    selection = SelectionStore.write(
        tmp_path / "selection",
        {"mode": "corpus", "name": "doi only", "target": {"minimum": 1, "preferred": 1, "maximum": 1}},
        records,
    )
    calls: list[str] = []
    result = CorpusAcquisitionWorkflow(
        acquirer=lambda record, _: calls.append(record.key) or {}
    ).run(selection.manifest_path, tmp_path / "delivery", deferred_hosts=["ieeexplore.ieee.org"])
    assert calls == []
    assert result.manual_required == 1
    # A deferral is not a refusal, so the next run without --defer-host requests the paper.
    assert json.loads(result.acquisition_path.read_text(encoding="utf-8"))["access_refused"] is False


def make_many(root: Path, count: int, publisher_host: str = "publisher.example") -> SelectionStore:
    candidates = tuple(
        CandidateMetadata(
            f"paper-{index}", f"Paper {index}", 2026, "Invented Venue", 0.9, True,
            ("title", "abstract"), doi=f"10.1000/paper-{index}",
            official_url=f"https://{publisher_host}/paper-{index}", abstract="Relevant abstract",
        )
        for index in range(1, count + 1)
    )
    records = build_selection_records(
        candidates,
        venues=(VenueScope("Invented Venue", short_name="IV", publisher="Invented Society"),),
        delivery={"profile": "numbered", "naming_template": "Invented Society IV/{number}.{ext}"},
    )
    return SelectionStore.write(
        root,
        {"mode": "corpus", "name": "guard test",
         "target": {"minimum": 1, "preferred": count, "maximum": count}},
        records,
    )


def _ledger(result) -> list[dict]:
    return [json.loads(line) for line in result.acquisition_path.read_text(encoding="utf-8").splitlines()]


def test_rate_limited_host_is_paused_for_the_rest_of_the_run(tmp_path: Path) -> None:
    selection = make_many(tmp_path / "selection", 3)
    calls: list[str] = []

    def acquirer(record, destination):
        calls.append(record.key)
        return {"error_code": "rate_limited", "message": "HTTP 429 from publisher.example"}

    result = CorpusAcquisitionWorkflow(acquirer=acquirer).run(
        selection.manifest_path, tmp_path / "delivery"
    )
    rows = _ledger(result)
    assert calls == ["paper-1"]
    assert [row["error_code"] for row in rows] == ["rate_limited", "host_paused", "host_paused"]
    assert {row["state"] for row in rows} == {"retryable"}
    assert "publisher.example paused" in rows[1]["message"]


def test_institution_login_failure_pauses_the_host_into_the_manual_queue(tmp_path: Path) -> None:
    from acquire_research_papers.acquisition.adapters.ieee import IeeeBridgeError

    selection = make_many(tmp_path / "selection", 3, publisher_host="ieeexplore.ieee.org")
    calls: list[str] = []

    def acquirer(record, destination):
        calls.append(record.key)
        raise IeeeBridgeError("authentication-not-complete", "CAPTCHA or OTP required")

    result = CorpusAcquisitionWorkflow(acquirer=acquirer).run(
        selection.manifest_path, tmp_path / "delivery"
    )
    rows = _ledger(result)
    assert calls == ["paper-1"]
    assert {row["state"] for row in rows} == {"manual_required"}
    assert all("pause_host" not in row for row in rows)
    assert "institution login failure" in rows[2]["message"]


def test_entitlement_gaps_do_not_pause_the_host(tmp_path: Path) -> None:
    from acquire_research_papers.acquisition.adapters.ieee import IeeeBridgeError

    selection = make_many(tmp_path / "selection", 3, publisher_host="ieeexplore.ieee.org")
    calls: list[str] = []

    def acquirer(record, destination):
        calls.append(record.key)
        raise IeeeBridgeError("download-after-auth", "entitlement does not cover the item")

    CorpusAcquisitionWorkflow(acquirer=acquirer).run(selection.manifest_path, tmp_path / "delivery")
    assert calls == ["paper-1", "paper-2", "paper-3"]


def test_rerun_skips_only_papers_whose_access_was_refused(tmp_path: Path) -> None:
    from acquire_research_papers.acquisition.adapters.ieee import IeeeBridgeError

    selection = make_many(tmp_path / "selection", 3, publisher_host="ieeexplore.ieee.org")
    delivery = tmp_path / "delivery"

    def first(record, destination):
        if record.key == "paper-1":
            raise IeeeBridgeError("download-after-auth", "entitlement does not cover the item")
        raise IeeeBridgeError("authentication-not-complete", "CAPTCHA or OTP required")

    rows = _ledger(CorpusAcquisitionWorkflow(acquirer=first).run(selection.manifest_path, delivery))
    # paper-2's login failure pauses the host, so paper-3 is not attempted at all.
    assert [row["access_refused"] for row in rows] == [True, False, False]

    calls: list[str] = []

    def second(record, destination):
        calls.append(record.key)
        return delivered_outcome(record, destination)

    result = CorpusAcquisitionWorkflow(acquirer=second).run(selection.manifest_path, delivery)
    assert calls == ["paper-2", "paper-3"]
    assert (result.delivered, result.manual_required, result.not_retried) == (2, 1, 1)
    assert _ledger(result)[0]["message"] == (
        "entitlement does not cover the item (IEEE phase: download-after-auth)")

    calls.clear()
    result = CorpusAcquisitionWorkflow(acquirer=second).run(
        selection.manifest_path, delivery, retry_manual=True)
    assert calls == ["paper-1"]
    assert result.complete


def _mixed_hosts(root: Path, layout: list[tuple[str, str]]) -> SelectionStore:
    candidates = tuple(
        CandidateMetadata(
            key, title, 2026, "Invented Venue", 0.9, True, ("title", "abstract"),
            doi=f"10.1000/{key}", official_url=f"https://{host}/{key}", abstract="Relevant abstract",
        )
        for index, (host, key) in enumerate(layout, start=1)
        for title in [f"Paper {index} <script>alert(1)</script>"]
    )
    records = build_selection_records(
        candidates,
        venues=(VenueScope("Invented Venue", short_name="IV", publisher="Invented Society"),),
        delivery={"profile": "numbered", "naming_template": "Invented Society IV/{number}.{ext}"},
    )
    return SelectionStore.write(
        root,
        {"mode": "corpus", "name": "parallel test",
         "target": {"minimum": 1, "preferred": len(layout), "maximum": len(layout)}},
        records,
    )


def test_parallel_hosts_overlap_while_each_host_gets_one_paper_at_a_time(tmp_path: Path) -> None:
    import threading

    selection = _mixed_hosts(tmp_path / "selection", [
        ("slow.example", "slow-1"), ("fast.example", "fast-1"),
        ("slow.example", "slow-2"), ("fast.example", "fast-2")])
    fast_started = threading.Event()
    lock = threading.Lock()
    active: dict[str, int] = {}
    overlap: list[str] = []

    def acquirer(record, destination):
        host = record.official_url.split("/")[2]
        with lock:
            active[host] = active.get(host, 0) + 1
            assert active[host] == 1, "a host was contacted twice at once"
        try:
            if host == "fast.example":
                fast_started.set()
            elif record.key == "slow-1" and fast_started.wait(10):
                # The slow host's first paper is still running when the fast host starts.
                overlap.append(record.key)
            return delivered_outcome(record, destination)
        finally:
            with lock:
                active[host] -= 1

    result = CorpusAcquisitionWorkflow(acquirer=acquirer, max_parallel_hosts=2).run(
        selection.manifest_path, tmp_path / "delivery")

    assert overlap == ["slow-1"]
    assert result.complete
    assert [row["key"] for row in _ledger(result)] == ["slow-1", "fast-1", "slow-2", "fast-2"]


@pytest.mark.skipif(os.name != "nt", reason="extended-length paths are Windows-only")
def test_an_extended_length_spelling_of_the_reserved_path_is_accepted(tmp_path: Path) -> None:
    # Path.resolve() can return \\?\C:\... when another host's worker creates the shared
    # venue folder mid-call; the delivered paper must still verify.
    selection = _mixed_hosts(tmp_path / "selection", [("one.example", "one-1")])

    def acquirer(record, destination):
        outcome = delivered_outcome(record, destination)
        for kind in ("pdf", "bibtex", "provenance"):
            outcome[kind] = "\\\\?\\" + outcome[kind]
        return outcome

    result = CorpusAcquisitionWorkflow(acquirer=acquirer).run(
        selection.manifest_path, tmp_path / "delivery")

    assert result.complete
    row = _ledger(result)[0]
    assert row["state"] == "delivered"
    assert not row["pdf"].startswith("\\\\?\\")


def test_the_manual_queue_has_an_escaped_checklist_page_until_it_is_empty(tmp_path: Path) -> None:
    selection = _mixed_hosts(tmp_path / "selection", [("blocked.example", "blocked-1")])
    delivery = tmp_path / "delivery"

    queued = CorpusAcquisitionWorkflow(acquirer=lambda record, destination: {
        "error_code": "unsupported_adapter", "message": "no adapter for blocked.example"}
    ).run(selection.manifest_path, delivery)

    page = queued.manual_page_path.read_text(encoding="utf-8")
    assert queued.manual_page_path.name == "manual-download.html"
    assert '<a href="https://blocked.example/blocked-1"' in page
    assert "&lt;script&gt;" in page and "<script>" not in page
    assert "--queue" in page
    assert "--open-all" in page
    assert json.loads(queued.manifest_path.read_text())["manual_download_page"] == (
        "manual-download.html")

    done = CorpusAcquisitionWorkflow(acquirer=delivered_outcome).run(selection.manifest_path, delivery)
    assert done.manual_page_path is None
    assert not (delivery / "manual-download.html").exists()


def test_consecutive_transient_failures_pause_and_success_resets_the_streak(tmp_path: Path) -> None:
    selection = make_many(tmp_path / "selection", 5)
    calls: list[str] = []
    outcomes = iter(["transient", "ok", "transient", "transient"])

    def acquirer(record, destination):
        calls.append(record.key)
        if next(outcomes) == "ok":
            return delivered_outcome(record, destination)
        return {"error_code": "network_transient", "message": "temporary"}

    result = CorpusAcquisitionWorkflow(acquirer=acquirer, transient_failure_limit=2).run(
        selection.manifest_path, tmp_path / "delivery"
    )
    assert calls == ["paper-1", "paper-2", "paper-3", "paper-4"]
    assert _ledger(result)[4]["error_code"] == "host_paused"


def test_requests_to_one_host_are_spaced(tmp_path: Path) -> None:
    selection = make_many(tmp_path / "selection", 3)
    now = [100.0]
    pauses: list[float] = []

    def sleep(seconds: float) -> None:
        pauses.append(round(seconds, 3))
        now[0] += seconds

    def acquirer(record, destination):
        now[0] += 0.5  # the paper itself takes half a second
        return delivered_outcome(record, destination)

    CorpusAcquisitionWorkflow(
        acquirer=acquirer, min_host_interval_seconds=2.0, sleeper=sleep, monotonic=lambda: now[0]
    ).run(selection.manifest_path, tmp_path / "delivery")
    assert pauses == [2.0, 2.0]


def test_a_host_that_asks_for_a_crawl_delay_gets_its_own_spacing(tmp_path: Path) -> None:
    selection = _mixed_hosts(tmp_path / "selection", [
        ("slow.example", "slow-1"), ("slow.example", "slow-2"),
        ("fast.example", "fast-1"), ("fast.example", "fast-2")])
    now = [100.0]
    pauses: list[float] = []

    def sleep(seconds: float) -> None:
        pauses.append(round(seconds, 3))
        now[0] += seconds

    workflow = CorpusAcquisitionWorkflow(
        acquirer=delivered_outcome, min_host_interval_seconds=2.0,
        host_intervals={"Slow.Example": 10.0}, sleeper=sleep, monotonic=lambda: now[0])
    result = workflow.run(selection.manifest_path, tmp_path / "delivery")

    assert result.complete
    # Before each host's second paper: 10 s for the host with a crawl delay, 2 s otherwise.
    assert sorted(pauses) == [2.0, 10.0]


def test_doi_resolver_urls_without_a_doi_field_use_the_publisher_guard(tmp_path):
    from dataclasses import replace

    store = make_selection(tmp_path / "source")
    selection = SelectionStore.write(
        tmp_path / "selection", store.manifest["spec"],
        [replace(record, doi=None, official_url=f"https://doi.org/10.1109/{record.key}")
         for record in store.records])
    calls = []
    result = CorpusAcquisitionWorkflow(
        acquirer=lambda record, _: calls.append(record.key) or {}
    ).run(selection.manifest_path, tmp_path / "out", deferred_hosts=["ieeexplore.ieee.org"])
    assert calls == []
    assert result.manual_required == len(store.records)


def test_parallel_failure_does_not_leave_background_writers(tmp_path):
    import threading
    from acquire_research_papers.acquisition.corpus import _attempt_by_host

    store = _mixed_hosts(tmp_path / "selection", [
        ("slow.example", "slow-1"), ("failed.example", "failed-1"),
        ("slow.example", "slow-2")])
    both_started = threading.Barrier(2, timeout=10)
    finished = threading.Event()
    calls = []

    def attempt(record):
        calls.append(record.key)
        if record.key == "slow-1":
            both_started.wait()
            finished.wait(0.2)
            finished.set()
        elif record.key == "failed-1":
            both_started.wait()
            raise ValueError("publisher failure")

    with pytest.raises(ValueError, match="publisher failure"):
        _attempt_by_host(list(store.records), attempt, 2)
    assert finished.is_set()
    assert "slow-2" not in calls


def test_a_changed_selection_cannot_publish_a_complete_delivery_manifest(tmp_path):
    store = make_selection(tmp_path / "selection")
    output = tmp_path / "out"

    def acquire(record, root):
        store.selected_path.write_bytes(b"changed")
        return delivered_outcome(record, root)

    with pytest.raises(ValueError, match="frozen selection changed"):
        CorpusAcquisitionWorkflow(acquirer=acquire).run(store.manifest_path, output)
    assert json.loads((output / "delivery-manifest.json").read_text())["status"] == "in_progress"
    assert not (output / "paper-manifest.csv").exists()


@pytest.mark.parametrize("kind", ["pdf", "bibtex", "provenance"])
def test_manual_reconciliation_refuses_a_changed_prior_delivery(tmp_path, kind):
    from acquire_research_papers.acquisition.corpus import reconcile_manual_imports

    store = make_selection(tmp_path / "selection")
    output = tmp_path / "out"
    result = CorpusAcquisitionWorkflow(acquirer=delivered_outcome).run(store.manifest_path, output)
    original_ledger = result.acquisition_path.read_bytes()
    Path(_ledger(result)[0][kind]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="no longer verifies"):
        reconcile_manual_imports(store.manifest_path, output)
    assert result.acquisition_path.read_bytes() == original_ledger


@pytest.mark.parametrize("change", [
    {"state": "other"}, {"access_refused": True}, {"key": "a different paper"},
    {"title": "A different title"}, {"official_url": "https://other.example/paper"},
    {"state": "manual_required", "access_refused": True, "error_code": "access_required",
     "message": None},
])
def test_invalid_ledger_rows_fail_before_any_new_attempt(tmp_path, change):
    store = make_selection(tmp_path / "selection")
    output = tmp_path / "out"
    result = CorpusAcquisitionWorkflow(acquirer=lambda *_: {
        "error_code": "network_transient",
    }).run(store.manifest_path, output)
    rows = _ledger(result)
    rows[0].update(change)
    ledger = "".join(json.dumps(row) + "\n" for row in rows).encode()
    result.acquisition_path.write_bytes(ledger)
    original = result.manifest_path.read_bytes()
    with pytest.raises(ValueError, match="unreadable acquisition manifest"):
        CorpusAcquisitionWorkflow(acquirer=delivered_outcome).run(store.manifest_path, output)
    assert result.acquisition_path.read_bytes() == ledger
    assert result.manifest_path.read_bytes() == original


def test_checkpoint_serialization_scales_with_the_number_of_papers(tmp_path, monkeypatch):
    import acquire_research_papers.acquisition.corpus as corpus

    store = make_many(tmp_path / "selection", 20)
    original = corpus.json.dumps
    serialized = []

    def dumps(value, *args, **kwargs):
        if isinstance(value, dict) and "selection_id" in value and "state" in value:
            serialized.append(value["selection_id"])
        return original(value, *args, **kwargs)

    monkeypatch.setattr(corpus.json, "dumps", dumps)
    result = CorpusAcquisitionWorkflow(acquirer=delivered_outcome).run(
        store.manifest_path, tmp_path / "out")
    assert result.complete
    assert len(serialized) <= 3 * len(store.records)


def test_another_batch_cannot_race_the_same_output_even_before_delivery(tmp_path):
    from acquire_research_papers.acquisition.fetch_list import FetchListWorkflow

    store = make_selection(tmp_path / "selection")
    output = tmp_path / "delivery"
    blocked = []

    def acquire(record, root):
        if record.key == "blocked":
            with pytest.raises(ValueError, match="in use"):
                CorpusAcquisitionWorkflow(acquirer=delivered_outcome).run(
                    store.manifest_path, output)
            with pytest.raises(ValueError, match="in use"):
                FetchListWorkflow(fetch=lambda *_: pytest.fail("unexpected fetch")).run(
                    ["10.1109/x"], output)
            blocked.append(record.key)
        return delivered_outcome(record, root)

    batch = CorpusAcquisitionWorkflow(acquirer=acquire)
    assert batch.run(store.manifest_path, output).complete
    assert blocked == ["blocked"]
    assert batch.run(store.manifest_path, output).complete


def test_overlapping_reservations_are_rejected_before_publisher_contact(tmp_path):
    from dataclasses import replace

    original = make_selection(tmp_path / "source")
    first, second = original.records
    store = SelectionStore.write(
        tmp_path / "selection", original.manifest["spec"],
        [first, replace(second, relative_pdf=first.relative_pdf)])
    calls = []
    workflow = CorpusAcquisitionWorkflow(acquirer=lambda record, _: calls.append(record.key) or {})
    with pytest.raises(ValueError, match="path collision"):
        workflow.run(store.manifest_path, tmp_path / "delivery")
    assert not calls


def test_selected_paper_falls_back_to_frozen_doi_and_checks_returned_identifier(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    record = make_selection(tmp_path / "selection", publisher_host="doi.org").records[0]
    app = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo")
    calls = []

    def acquire(reference):
        calls.append(reference)
        return None, SimpleNamespace(document=SimpleNamespace(metadata=SimpleNamespace(doi="10.1000/other")))

    monkeypatch.setattr(app.resolver, "acquire_exclusive", acquire)
    delivery = tmp_path / "delivery"
    result = app.acquire_selected(record, delivery)
    assert result["error_code"] == "contract_error" and "publisher DOI" in result["message"]
    assert calls == [record.doi] and not delivery.exists()
    conflicting = replace(record, official_url="https://doi.org/10.1000/different")
    result = app.acquire_selected(conflicting, delivery)
    assert result["error_code"] == "contract_error" and "DOI URL" in result["message"]
    assert calls == [record.doi] and not delivery.exists()
