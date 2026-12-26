"""An offline update estimate must never start an acquisition or mutate a library."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from acquire_research_papers.cli import Application, run_cli
from acquire_research_papers.library import update_library
from acquire_research_papers.library.metadata import OfficialMetadataClient, digest


def paper(root, name, key, *, pdf=True, bib=True, pdf_key=None):
    doi = f"10.1000/{key}"
    if pdf:
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.add_metadata({"/Title": f"Test 10.1000/{pdf_key or key}"})
        with (root / f"{name}.pdf").open("wb") as stream:
            writer.write(stream)
    if bib:
        (root / f"{name}.bib").write_text(
            "@article{k,title={Test},year={2025},volume={1},issue_date={2025-01},"
            f"pages={{1--4}},doi={{{doi}}}}}", encoding="utf-8")
    return doi.casefold()


@pytest.fixture
def preview(tmp_path, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail("preview must not initialize application services or fetch metadata")

    monkeypatch.setattr(Application, "default", unexpected)
    monkeypatch.setattr(OfficialMetadataClient, "lookup", unexpected)
    root = tmp_path / "library"
    root.mkdir()

    def invoke(*args, code=0):
        before = [(path, path.read_bytes() if path.is_file() else None)
                  for path in sorted(root.rglob("*"))]
        assert run_cli(["library", "update", str(root), "--preview", *map(str, args)]) == code
        assert before == [(path, path.read_bytes() if path.is_file() else None)
                          for path in sorted(root.rglob("*"))]
        return json.loads(capsys.readouterr().out)

    return root, invoke


def test_preview_without_metadata_keeps_unknown_separate_from_identity_review(preview):
    root, invoke = preview
    paper(root, "pair", "complete")
    paper(root, "conflict", "conflict", pdf_key="different")
    paper(root, "incomplete", "incomplete", pdf=False)
    paper(root, "corrupt", "corrupt", pdf=False)
    (root / "corrupt.pdf").write_bytes(b"not a PDF")
    paper(root, "isolated", "isolated", bib=False)
    (root / "unidentified.bib").write_text("@article{k,title={Work}}")
    report = invoke()
    assert report["status"] == "preview" and report["metadata_source"] == "none"
    assert report["summary"] == dict(total=6, fetch_dois=3, fetch_copies=3, review=2,
                                     unknown=1, verified=0)
    by_name = {Path(item["bib"] or item["pdf"]).stem: item for item in report["items"]}
    assert by_name["pair"]["action"] == "unknown"
    assert by_name["conflict"]["action"] == by_name["unidentified"]["action"] == "review"
    assert {item["reason"] for item in report["items"] if item["action"] == "fetch"} == {
        "missing_pdf", "invalid_pdf", "missing_bib"}
    assert "plan" not in report and "manual_queue" not in report


def test_preview_groups_requests_like_real_update_but_counts_every_copy(tmp_path, preview):
    root, invoke = preview
    paper(root, "copy", "COPY")
    same = paper(root, "second", "copy")
    registry = paper(root, "registry", "registry")
    current = paper(root, "verified", "verified")
    uncertain = paper(root, "citation_only", "unverified")
    final = {"issue_date": "2025-01", "volume": "1", "pages": "1-4",
             "evidence_kind": "publisher_metadata"}
    metadata = {same: {**final, "volume": "2"},
                registry: {**final, "volume": "2", "evidence_kind": "discovery_registry"},
                current: {**final, "pdf_sha256": digest(root / "verified.pdf")},
                uncertain: final}
    source = tmp_path / "evidence.json"
    source.write_text(json.dumps(metadata))
    result = tmp_path / "report.json"
    report = invoke("--metadata", source, "--result-file", result)
    assert json.loads(result.read_bytes()) == report and report["metadata_source"] == "provided"
    assert report["summary"] == dict(total=5, fetch_dois=2, fetch_copies=3,
                                     review=0, unknown=1, verified=1)
    assert report["requests"] == [{"doi": same, "copies": 2}, {"doi": registry, "copies": 1}]
    by_doi = {item["doi"]: item for item in report["items"]}
    assert by_doi[same]["reason"] == "outdated"
    assert by_doi[registry]["reason"] == "possible_update"
    assert by_doi[uncertain]["action"] == "unknown"
    assert by_doi[current]["action"] == "verified"
    calls = []

    def fetch(doi, output):
        calls.append(doi)
        raise OSError("simulated offline")

    staged = update_library(root, output=tmp_path / "staged", metadata=metadata,
                            application=SimpleNamespace(fetch=fetch))
    assert calls == [request["doi"] for request in report["requests"]]
    assert [item["doi"] for item in staged["items"]] == [
        item["doi"] for item in report["items"] if item["action"] == "fetch"]


def test_empty_preview_creates_only_requested_result_file(tmp_path, preview):
    root, invoke = preview
    result = tmp_path / "result.json"
    report = invoke("--result-file", result)
    assert report["items"] == report["requests"] == []
    assert not any(report["summary"].values())
    assert set(tmp_path.iterdir()) == {root, result}


@pytest.mark.parametrize("args", [("--verify-only",), ("--watch", "."), ("--timeout", "0")])
def test_preview_rejects_options_that_imply_a_different_workflow(preview, args):
    _, invoke = preview
    result = invoke(*args, code=64)
    assert result["error_code"] == "invalid_input" and "--preview" in result["message"]


@pytest.mark.parametrize("options", [[], ["--preview", "--output", "out"]])
def test_update_requires_exactly_one_of_preview_or_output(preview, options):
    root, _ = preview
    with pytest.raises(SystemExit) as raised:
        run_cli(["library", "update", str(root), *options])
    assert raised.value.code == 2


@pytest.mark.parametrize("value", [None, [], {"10.1000/test": "bad"}])
def test_preview_rejects_malformed_evidence(tmp_path, preview, value):
    root, invoke = preview
    paper(root, "paper", "test")
    source = tmp_path / "evidence.json"
    source.write_text(json.dumps(value))
    assert invoke("--metadata", source, code=64)["error_code"] == "invalid_input"


def test_preview_reports_conflicting_evidence_without_echoing_source_data(tmp_path, preview):
    root, invoke = preview
    doi = paper(root, "paper", "test")
    source = tmp_path / "evidence.json"
    source.write_text(json.dumps({doi: {"doi": "10.1000/wrong", "title": "private text"}}))
    report = invoke("--metadata", source)
    assert report["items"][0]["reason"] == "metadata_error"
    assert report["summary"]["unknown"] == 1 and not report["requests"]
    assert "private text" not in json.dumps(report)


@pytest.mark.parametrize("target", ["library_pdf", "library_report", "metadata"])
def test_preview_rejects_conflicting_result_file(tmp_path, preview, target):
    root, invoke = preview
    paper(root, "paper", "test")
    source = tmp_path / "metadata.json"
    source.write_text("{}")
    path = {"library_pdf": root / "paper.pdf", "library_report": root / "report.json",
            "metadata": source}[target]
    result = invoke("--metadata", source, "--result-file", path, code=64)
    assert "--result-file" in result["message"] and source.read_text() == "{}"


def test_background_preview_keeps_job_files_out_of_library(preview, monkeypatch, capsys):
    from acquire_research_papers import jobs

    root, _ = preview
    monkeypatch.setattr(jobs, "start", lambda *a, **kw: pytest.fail("unexpected job launch"))
    assert run_cli(["--background", str(root / "job"), "library", "update", str(root),
                    "--preview"]) == 64
    assert json.loads(capsys.readouterr().out)["error_code"] == "invalid_input"
    assert not list(root.iterdir())


def test_malformed_doi_is_reviewed_without_scheduling_a_fetch(tmp_path, preview):
    root, invoke = preview
    (root / "bad.bib").write_text("@article{k,title={Test},year={2025},doi={unknown}}")
    report = invoke()
    assert report["summary"]["review"] == 1 and not report["requests"]
    assert report["items"][0]["reason"] == "invalid_doi"
    result = update_library(root, output=tmp_path / "staging", metadata={},
                            application=SimpleNamespace(fetch=lambda *_: pytest.fail("unexpected fetch")))
    assert not result["items"]


@pytest.mark.parametrize("kind", [None, "discovery_registry", "local"])
def test_unattributed_or_registry_hash_cannot_certify_a_pdf(tmp_path, preview, kind):
    root, invoke = preview
    doi = paper(root, "paper", "one")
    record = {"issue_date": "2025-01", "volume": "1", "pages": "1-4",
              "pdf_sha256": digest(root / "paper.pdf")}
    if kind:
        record["evidence_kind"] = kind
    source = tmp_path / "metadata.json"
    source.write_text(json.dumps({doi: record}))
    result = invoke("--metadata", source)
    assert result["summary"]["unknown"] == 1 and not result["requests"]
    assert result["items"][0]["pdf_version"] != "publisher_bytes_match"
