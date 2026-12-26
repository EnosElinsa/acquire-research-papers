import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.models import ErrorCode, PaperStatus
from acquire_research_papers.registry import Registry, StateTransitionError


def test_registry_deduplicates_normalized_doi(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.sqlite")
    first = registry.upsert_paper(title="Paper", doi="https://doi.org/10.1109/TEST.1")
    second = registry.upsert_paper(title="Different casing", doi="10.1109/test.1")
    assert first == second


def test_different_dois_remain_distinct_when_metadata_matches(tmp_path):
    registry = Registry(tmp_path / "papers.db")
    first = registry.upsert_paper(title="Editorial", year=2026, doi="10.1000/first")
    second = registry.upsert_paper(title="Editorial", year=2026, doi="10.1000/second")
    assert first != second
    assert registry.upsert_paper(title="Editorial", doi="10.1000/SECOND") == second


def test_registry_deduplicates_identity_when_doi_is_missing(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.sqlite")
    first = registry.upsert_paper(
        title="  A Paper: With Punctuation! ",
        year=2026,
        first_author="Ada Lovelace",
        venue="IEEE Test",
    )
    second = registry.upsert_paper(
        title="a paper with punctuation",
        year=2026,
        first_author="Ada Lovelace",
        venue="IEEE Test",
    )
    assert first == second


def test_illegal_transition_is_rejected(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.sqlite")
    paper_id = registry.upsert_paper(title="Paper", doi="10.1109/test.2")
    with pytest.raises(StateTransitionError):
        registry.transition(paper_id, PaperStatus.DELIVERED)


def test_registry_prefers_doi_then_exact_canonical_official_url(tmp_path):
    registry = Registry(tmp_path / "registry.sqlite")
    a = "http://ieeexplore.ieee.org/document/1/?id=Ab"
    b = "https://IEEEXPLORE.IEEE.ORG/document/1?id=Ab#section"
    c = a.replace("Ab", "ab")
    try:
        first = registry.upsert_paper(title="One", landing_url=a)
        assert first == registry.upsert_paper(title="Retitled", landing_url=b)
        assert first != registry.upsert_paper(title="One", landing_url=c)
        by_doi = registry.upsert_paper(title="One", doi="10.1000/a", landing_url=a)
        assert by_doi != first
        assert by_doi == registry.upsert_paper(title="One", doi="10.1000/A", landing_url=c)
    finally:
        registry.close()


@pytest.mark.parametrize("with_hashes", [True, False])
def test_legacy_papers_sharing_one_id_never_reuse_the_wrong_delivery(tmp_path, with_hashes):
    path = tmp_path / "registry.sqlite"
    registry = Registry(path)
    output = tmp_path / "out"
    output.mkdir()
    paths = {kind: output / kind for kind in ("pdf", "bibtex", "provenance")}
    urls = ("http://IEEEXPLORE.IEEE.ORG/document/1/", "https://ieeexplore.ieee.org/document/2")
    try:
        paper = registry.upsert_paper(title="Editorial")
        for status in (PaperStatus.AUTO_ACCEPTED, PaperStatus.RESOLVING, PaperStatus.DOWNLOADED,
                       PaperStatus.PAIR_VERIFIED, PaperStatus.DELIVERED):
            registry.transition(paper, status)
        for source in urls:
            for kind, artifact in paths.items():
                artifact.write_text(json.dumps({"official_landing_url": source}))
                registry.record_artifact(paper, kind=kind, path=artifact, sha256=sha256_file(artifact),
                                         source_url=source)
            payload = {kind: str(artifact) for kind, artifact in paths.items()}
            if with_hashes:
                payload["delivery_sha256"] = {k: sha256_file(p) for k, p in paths.items()}
            # Simulate pre-upgrade rows with the same paths overwritten by the second URL.
            registry._connection.execute(
                "INSERT INTO provenance (paper_id, source, source_url, payload_json, created_at) "
                "VALUES (?, 'publisher', ?, ?, '')", (paper, source, json.dumps(payload)))
    finally:
        registry.close()
    reopened = Registry(path)
    try:
        assert reopened.verified_delivery(urls[0], output) is None
        assert reopened.verified_delivery(urls[1] + "#abstract", output) == paths
        assert reopened.verified_delivery("http://ieeexplore.ieee.org/document/2", output) == paths
        paths["pdf"].write_bytes(b"changed")
        assert reopened.verified_delivery(urls[1], output) is None
    finally:
        reopened.close()


def test_registry_indexes_an_existing_table_and_preserves_deliveries_at_both_ids(tmp_path):
    path = tmp_path / "registry.sqlite"
    original = "http://IEEEXPLORE.IEEE.ORG/document/1/#summary"
    canonical = "https://ieeexplore.ieee.org/document/1"
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TABLE provenance (
            provenance_id INTEGER PRIMARY KEY AUTOINCREMENT, paper_id TEXT NOT NULL,
            source TEXT NOT NULL, source_url TEXT, payload_json TEXT, created_at TEXT NOT NULL
        )""")
        db.execute("INSERT INTO provenance VALUES (1, 'unused', 'example', ?, '{}', '')",
                   (original,))
        db.execute("INSERT INTO provenance VALUES (2, 'unused', 'example', 'https://[', '{}', '')")
        db.commit()
    with closing(Registry(path)) as registry:
        row = registry._connection.execute(
            "SELECT source_url, url_key FROM provenance WHERE provenance_id = 1").fetchone()
        assert tuple(row) == (original, canonical)
        for name, url in (("old", None), ("new", canonical)):
            paper = registry.upsert_paper(title="Editorial", landing_url=url)
            for status in (PaperStatus.AUTO_ACCEPTED, PaperStatus.RESOLVING, PaperStatus.DOWNLOADED,
                           PaperStatus.PAIR_VERIFIED, PaperStatus.DELIVERED):
                registry.transition(paper, status)
            output = tmp_path / name
            output.mkdir()
            paths = {kind: output / kind for kind in ("pdf", "bibtex", "provenance")}
            for artifact in paths.values():
                artifact.write_text(name)
            registry.record_provenance(
                paper, source="publisher", source_url=original,
                payload={**{kind: str(p) for kind, p in paths.items()},
                         "delivery_sha256": {kind: sha256_file(p) for kind, p in paths.items()}})
        for name in ("old", "new"):
            assert registry.verified_delivery(canonical, tmp_path / name)["pdf"] == tmp_path / name / "pdf"


def test_error_event_preserves_last_successful_state(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.sqlite")
    paper_id = registry.upsert_paper(title="Paper", doi="10.1109/test.3")
    registry.transition(paper_id, PaperStatus.AUTO_ACCEPTED)
    registry.record_error(paper_id, ErrorCode.NETWORK_TRANSIENT, "connection reset")
    assert registry.status(paper_id) is PaperStatus.AUTO_ACCEPTED
    assert registry.events(paper_id)[-1]["error_code"] == ErrorCode.NETWORK_TRANSIENT.value


def test_number_allocation_is_stable_and_gap_free(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.sqlite")
    one = registry.create_verified_paper("One", "10.1109/one")
    two = registry.create_verified_paper("Two", "10.1109/two")
    assert registry.allocate_number("task", "IEEE TEVC", one) == 1
    assert registry.allocate_number("task", "IEEE TEVC", one) == 1
    assert registry.allocate_number("task", "IEEE TEVC", two) == 2


def test_registry_state_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "registry.sqlite"
    first = Registry(path)
    paper_id = first.upsert_paper(title="Persistent", doi="10.1109/persistent")
    first.transition(paper_id, PaperStatus.AUTO_ACCEPTED)
    first.close()

    reopened = Registry(path)
    assert reopened.status(paper_id) is PaperStatus.AUTO_ACCEPTED
    assert reopened.journal_mode() == "wal"


def test_verified_delivery_reuse_rejects_tampered_artifacts(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.sqlite")
    paper_id = registry.create_verified_paper("Cached", "10.1000/cached")
    registry.transition(paper_id, PaperStatus.DELIVERED)
    output = tmp_path / "out"
    output.mkdir()
    paths = {
        "pdf": output / "paper.pdf",
        "bibtex": output / "citation.bib",
        "provenance": output / "provenance.json",
    }
    paths["pdf"].write_bytes(b"%PDF-1.7\n%%EOF\n")
    paths["bibtex"].write_text("@article{k}\n", encoding="utf-8")
    paths["provenance"].write_text("{}\n", encoding="utf-8")
    for kind, path in paths.items():
        registry.record_artifact(
            paper_id,
            kind=kind,
            path=path,
            sha256=sha256_file(path),
            source_url=f"https://publisher.example/{kind}",
        )
    registry.record_provenance(
        paper_id,
        source="publisher",
        source_url="https://publisher.example/paper",
        payload={},
    )
    assert registry.verified_delivery("10.1000/cached", output) == paths
    assert registry.verified_delivery("doi:10.1000/CACHED", output) == paths
    assert registry.verified_delivery("https://www.doi.org/10.1000%2FCached?x=1", output) == paths

    paths["pdf"].write_bytes(b"tampered")
    assert registry.verified_delivery("10.1000/cached", output) is None


def test_registry_releases_abandoned_connection_and_close_is_idempotent(tmp_path):
    import gc
    import sqlite3

    registry = Registry(tmp_path / "registry.sqlite")
    registry.close()
    registry.close()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        registry.journal_mode()

    registry = Registry(tmp_path / "registry.sqlite")
    connection = registry._connection
    cycle = [registry]
    cycle.append(cycle)
    del cycle, registry
    gc.collect()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")
