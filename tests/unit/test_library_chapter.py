from __future__ import annotations

import hashlib
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from acquire_research_papers.library import (
    apply_plan,
    import_library,
    scan_library,
    update_library,
)
from test_springer_adapter import (
    CHAPTER_BIBTEX,
    CHAPTER_DOI,
    Springer,
    adapter_for,
    chapter_page,
    fetch,
)


def pdf_bytes(title: str = "") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.add_metadata({"/Title": title})
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


def test_springer_delivery_imports_by_hash_even_without_doi_in_pdf(tmp_path, capsys):
    site = Springer({f"/chapter/{CHAPTER_DOI}": chapter_page()}, pdf=pdf_bytes())
    code, payload = fetch(
        tmp_path, adapter_for(site), f"https://link.springer.com/chapter/{CHAPTER_DOI}", capsys
    )
    assert code == 0, payload
    bundle = Path(payload["bibtex"]).parent
    (item,) = scan_library(bundle)["items"]
    assert item["status"] == "paired"
    assert item["doi"] == item["local"]["doi"] == CHAPTER_DOI
    assert item["pairing_evidence"] == "hash_bound_provenance"
    assert item["identity_confidence"] == "hash_bound_provenance"
    assert item["citation_source"] == "publisher_download"

    plan = tmp_path / "import.json"
    library = tmp_path / "library"
    import_library(bundle, library, output=plan)
    assert apply_plan(plan)["status"] == "applied"
    (imported,) = scan_library(library)["items"]
    assert imported["status"] == "paired"
    assert Path(imported["bib"]).read_bytes() == CHAPTER_BIBTEX
    assert Path(imported["provenance"]).read_bytes() == Path(payload["provenance"]).read_bytes()


@pytest.mark.parametrize("book_title", ["", CHAPTER_DOI])
def test_explicit_chapter_identity_accepts_doi_key_and_preserves_native_bytes(tmp_path, book_title):
    source = tmp_path / "book"
    source.mkdir()
    (source / "book.pdf").write_bytes(pdf_bytes(book_title))
    raw = b"\xef\xbb\xbf" + CHAPTER_BIBTEX.replace(b"\n", b"\r\n")
    (source / "chapter.bib").write_bytes(raw)
    chapter = {
        "source": "book.pdf",
        "bib_file": "chapter.bib",
        "doi": CHAPTER_DOI,
        "title": "Learning Depth from Focus",
        "year": 2026,
        "start_page": 1,
        "end_page": 1,
    }
    library = tmp_path / "library"
    plan = tmp_path / "extract.json"
    with pytest.raises(ValueError, match="chapter citation DOI"):
        import_library(source, library, output=plan, chapters=[{**chapter, "doi": "10.1007/other"}])
    result = import_library(source, library, output=plan, chapters=[chapter])
    assert len(result["actions"]) == 3
    assert apply_plan(plan)["status"] == "applied"
    (item,) = scan_library(library)["items"]
    assert item["status"] == "paired"
    assert item["doi"] == CHAPTER_DOI
    assert Path(item["bib"]).read_bytes() == raw


def test_entry_key_pairs_by_unique_pdf_doi_without_filename_or_provenance(tmp_path):
    (tmp_path / "citation.bib").write_bytes(CHAPTER_BIBTEX)
    (citation,) = scan_library(tmp_path)["items"]
    assert citation["status"] == "missing_pdf"
    assert citation["doi"] is None
    (tmp_path / "paper.pdf").write_bytes(pdf_bytes(CHAPTER_DOI))
    (item,) = scan_library(tmp_path)["items"]
    assert item["status"] == "paired"
    assert item["doi"] == CHAPTER_DOI
    assert item["pairing_evidence"] == "exact_pdf_doi"


@pytest.mark.parametrize(
    ("entry_key", "title"),
    [
        ("Lovelace2026", CHAPTER_DOI),
        (CHAPTER_DOI, "Learning Depth from Focus"),
        (CHAPTER_DOI, "10.1007/other"),
        (CHAPTER_DOI, f"{CHAPTER_DOI} 10.1007/other"),
    ],
)
def test_filename_alone_or_conflicting_evidence_cannot_confirm_entry_key(
    tmp_path,
    entry_key,
    title,
):
    (tmp_path / "paper.bib").write_bytes(
        CHAPTER_BIBTEX.replace(CHAPTER_DOI.encode(), entry_key.encode())
    )
    (tmp_path / "paper.pdf").write_bytes(pdf_bytes(title))
    (item,) = scan_library(tmp_path)["items"]
    assert item["status"] == "ambiguous"
    assert item["doi"] is None


def test_doi_field_takes_precedence_over_a_matching_entry_key(tmp_path):
    raw = CHAPTER_BIBTEX.replace(b"year=", b'doi="10.1007/other",\nyear=')
    (tmp_path / "paper.bib").write_bytes(raw)
    (tmp_path / "paper.pdf").write_bytes(pdf_bytes(CHAPTER_DOI))
    (item,) = scan_library(tmp_path)["items"]
    assert item["status"] == "ambiguous"
    assert item["doi"] == "10.1007/other"


@pytest.mark.parametrize("conflict", ["doi", "pdf_sha256", "bibtex_sha256"])
def test_conflicting_or_stale_proof_does_not_confirm_entry_key(tmp_path, conflict):
    pdf = pdf_bytes(CHAPTER_DOI if conflict == "doi" else "Learning Depth from Focus")
    (tmp_path / "paper.pdf").write_bytes(pdf)
    (tmp_path / "paper.bib").write_bytes(CHAPTER_BIBTEX)
    proof = {
        "metadata": {"doi": "10.1007/other" if conflict == "doi" else CHAPTER_DOI},
        "pdf_sha256": hashlib.sha256(pdf).hexdigest(),
        "bibtex_sha256": hashlib.sha256(CHAPTER_BIBTEX).hexdigest(),
    }
    if conflict != "doi":
        proof[conflict] = "0" * 64
    (tmp_path / "provenance.json").write_text(json.dumps(proof), encoding="utf-8")
    (citation,) = scan_library(tmp_path)["items"]
    assert citation["status"] == "ambiguous"
    assert citation["doi"] is None


def test_update_validates_entry_key_against_the_requested_doi(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    (library / "paper.pdf").write_bytes(pdf_bytes(CHAPTER_DOI))

    class App:
        def fetch(self, doi, output):
            output.mkdir(parents=True)
            pdf, bib = output / "paper.pdf", output / "citation.bib"
            pdf.write_bytes(pdf_bytes(doi))
            bib.write_bytes(CHAPTER_BIBTEX)
            return SimpleNamespace(pdf=pdf, bibtex=bib)

    result = update_library(library, output=tmp_path / "update", application=App(), metadata={})
    assert result["status"] == "staged"
    assert apply_plan(result["plan"])["status"] == "applied"
    assert (library / "paper.bib").read_bytes() == CHAPTER_BIBTEX
