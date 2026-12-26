"""Discovery can resume only a verified, unreviewed corpus."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from acquire_research_papers.discovery import corpus
from acquire_research_papers.discovery.contracts import (
    CandidatePage,
    DiscoveryBatch,
    DiscoveryRequest,
)
from acquire_research_papers.discovery.coordinator import DiscoveryCoordinator
from acquire_research_papers.discovery.corpus import CorpusDiscoveryWorkflow
from acquire_research_papers.discovery.providers import (
    CrossrefVenueDiscoveryProvider,
    DoiBatchEnrichmentProvider,
    QueryApiProvider,
)
from acquire_research_papers.discovery.review import CorpusReviewWorkflow
from acquire_research_papers.http import NetworkTransient
from test_corpus_review import (
    candidate,
    corpus_spec,
    create_run,
    decision,
    packets,
    write_decisions,
)


def contents(root):
    return {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}


def never_discover(request):
    pytest.fail("invalid checkpoint must fail before calling providers")


@pytest.mark.parametrize(
    "name",
    [
        "candidates.jsonl",
        "coverage.jsonl",
        "evidence-packets.jsonl",
        "discovery-errors.jsonl",
        "discovery-manifest.json",
        "request-spec.json",
        "pending-metadata.csv",
    ],
)
@pytest.mark.parametrize("missing", [False, True])
def test_invalid_checkpoint_does_not_rewrite_discovery(tmp_path, name, missing):
    spec = corpus_spec()
    create_run(tmp_path, (candidate("a", "Journal", abstract=""),), spec)
    target = tmp_path / name
    if missing:
        target.unlink()
    elif name in ("discovery-manifest.json", "request-spec.json"):
        target.write_bytes(b"{}")
    else:
        target.write_bytes(target.read_bytes() + b" ")
    before = contents(tmp_path)
    with pytest.raises(ValueError):
        CorpusDiscoveryWorkflow(discoverer=never_discover).run(spec, tmp_path)
    assert contents(tmp_path) == before


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("request_sha256", "0" * 64),
        ("evidence_packets", "../tampered.jsonl"),
        ("candidate_count", 0),
        ("discovery_errors", True),
        ("schema_version", 1),
        ("status", "metadata_pending"),
        ("status", None),
        ("coverage_incomplete", 1),
    ],
)
def test_reject_inconsistent_manifest_even_when_coverage_complete(tmp_path, key, value):
    spec = corpus_spec()
    create_run(tmp_path, (candidate("a", "Journal"),), spec)
    path = tmp_path / "discovery-manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest[key] = value
    path.write_text(json.dumps(manifest))
    before = contents(tmp_path)
    with pytest.raises(ValueError):
        CorpusDiscoveryWorkflow(discoverer=never_discover).run(spec, tmp_path)
    assert contents(tmp_path) == before


def test_missing_artifact_in_partial_run_stops_before_resuming(tmp_path):
    spec = corpus_spec()
    first = CorpusDiscoveryWorkflow(discoverer=lambda request: DiscoveryBatch()).run(spec, tmp_path)
    assert first.status == "coverage_incomplete"
    first.coverage_path.unlink()
    before = contents(tmp_path)
    with pytest.raises(ValueError):
        CorpusDiscoveryWorkflow(discoverer=never_discover).run(spec, tmp_path)
    assert contents(tmp_path) == before


def test_selection_alone_protects_discovery_from_refresh(tmp_path):
    spec = corpus_spec()
    create_run(tmp_path, (candidate("a", "Journal", abstract=""),), spec)
    (tmp_path / "selection-manifest.json").write_bytes(b"{}")
    before = contents(tmp_path)
    with pytest.raises(ValueError, match="frozen"):
        CorpusDiscoveryWorkflow(discoverer=never_discover).run(spec, tmp_path)
    assert contents(tmp_path) == before


def test_legacy_diagnostic_count_checked_without_upgrading_a_completed_run(tmp_path):
    spec = corpus_spec()
    create_run(tmp_path, (candidate("a", "Journal"),), spec)
    path = tmp_path / "discovery-manifest.json"
    manifest = json.loads(path.read_bytes())
    del manifest["discovery_errors_sha256"]
    path.write_text(json.dumps(manifest))
    before = contents(tmp_path)
    workflow = CorpusDiscoveryWorkflow(discoverer=never_discover)
    assert workflow.run(spec, tmp_path).reviewable == 1
    assert contents(tmp_path) == before
    extra = {"provider_id": "test", "phase": "discover", "error_code": "old", "message": "fixture"}
    (tmp_path / "discovery-errors.jsonl").write_text(json.dumps(extra))
    with pytest.raises(ValueError):
        workflow.run(spec, tmp_path)


def test_frozen_corpus_is_not_refreshed_even_when_metadata_pending(tmp_path):
    spec = corpus_spec()
    root = create_run(
        tmp_path / "run",
        (
            candidate("a", "Journal"),
            candidate("b", "Conference"),
            candidate("c", "Conference", abstract=""),
        ),
        spec,
    )
    reviewed = [decision(item) for item in packets(root).values() if item["abstract"]]
    decisions = write_decisions(tmp_path / "decisions.jsonl", reviewed)
    review = CorpusReviewWorkflow()
    assert review.run(root, decisions).status == "frozen"
    before = contents(root)
    with pytest.raises(ValueError, match="frozen"):
        CorpusDiscoveryWorkflow(discoverer=never_discover).run(spec, root)
    assert contents(root) == before
    assert review.run(root, decisions).status == "frozen"


@pytest.mark.parametrize("existing", [False, True])
def test_failed_writes_keep_last_checkpoint_ready_for_retry(tmp_path, monkeypatch, existing):
    spec = corpus_spec()
    if existing:
        create_run(tmp_path, (candidate("a", "Journal", abstract=""),), spec)
    else:
        (tmp_path / "request-spec.json").write_text(json.dumps(spec))
    before = contents(tmp_path)
    workflow = CorpusDiscoveryWorkflow(
        discoverer=lambda request: DiscoveryBatch(candidates=(candidate("a", "Journal"),))
    )
    original_write = corpus.atomic_write_bytes

    def interrupt(path, data):
        if path.name == "discovery-manifest.json":
            raise OSError("write interrupted")
        original_write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(corpus, "atomic_write_bytes", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            workflow.run(spec, tmp_path)
    assert contents(tmp_path) == before
    assert workflow.run(spec, tmp_path).reviewable == 1


def test_locked_file_during_rollback_keeps_its_backup(tmp_path, monkeypatch):
    spec = corpus_spec()
    create_run(tmp_path, (candidate("a", "Journal", abstract=""),), spec)
    before = contents(tmp_path)
    workflow = CorpusDiscoveryWorkflow(
        discoverer=lambda request: DiscoveryBatch(candidates=(candidate("a", "Journal"),))
    )
    original_replace = Path.replace

    def interrupt(*args):
        raise OSError("manifest write interrupted")

    def locked(path, target):
        if path.name == "candidates.jsonl":
            raise PermissionError("locked")
        return original_replace(path, target)

    monkeypatch.setattr(workflow, "_write_json", interrupt)
    monkeypatch.setattr(Path, "replace", locked)
    with pytest.raises(OSError, match="rollback incomplete"):
        workflow.run(spec, tmp_path)
    (backup,) = tmp_path.glob(".arp-checkpoint-*")
    assert contents(backup) == {"candidates.jsonl": before["candidates.jsonl"]}
    assert {**contents(tmp_path), **contents(backup)} == before


def test_doi_enrichment_cannot_inject_another_chunk_or_unidentified_rows():
    a, b = (candidate(key, "Journal", abstract="") for key in "ab")
    valid = replace(a, doi="https://doi.org/10.1000/A", abstract="valid")

    def lookup(dois):
        if dois == [a.doi]:
            return [
                valid,
                valid,
                candidate("b", "Journal"),
                candidate("private-sentinel", "Journal"),
                replace(a, doi=None),
            ]
        return []

    provider = DoiBatchEnrichmentProvider("test", lookup, batch_size=1)
    batch = provider.enrich((a, b), DiscoveryRequest.from_spec(corpus_spec()))
    assert batch.candidates == (valid,)
    assert not batch.covered_slices
    (diagnostic,) = batch.diagnostics
    assert diagnostic.error_code == "unexpected_doi" and diagnostic.retryable
    assert "private-sentinel" not in diagnostic.message


def test_recovered_enumeration_enriches_new_dois_in_the_same_run(tmp_path):
    spec = corpus_spec()
    spec["scope"].update(
        venues=[{"name": "Journal", "issn": ["1552-3098"]}], years={"include": [2025]}
    )
    calls = []

    def search(*args, **kwargs):
        calls.append("search")
        if len(calls) == 1:
            raise NetworkTransient("offline")
        return CandidatePage((candidate("a", "Journal", abstract=""),), total_results=1)

    def enrich(dois):
        calls.append(dois)
        return [candidate("a", "Journal")]

    coordinator = DiscoveryCoordinator(
        [CrossrefVenueDiscoveryProvider(search)],
        enrichers=[DoiBatchEnrichmentProvider("test", enrich)],
    )
    workflow = CorpusDiscoveryWorkflow(discoverer=coordinator.discover)
    assert workflow.run(spec, tmp_path).status == "coverage_incomplete"
    assert workflow.run(spec, tmp_path).status == "review_required"
    assert workflow.run(spec, tmp_path).reviewable == 1
    assert calls == ["search", "search", ["10.1000/a"]]


@pytest.mark.parametrize("exception", [ValueError, NetworkTransient])
def test_query_checkpoint_retains_only_successful_requests(tmp_path, exception):
    spec = {"name": "papers", "target": {"minimum": 1, "maximum": 3},
            "scope": {"topics": {"include": ["first", "second"]}}}
    calls = []

    def search(query, maximum):
        calls.append(query)
        if query == "second" and calls.count(query) < 3:
            raise exception("private.invalid")
        return [candidate(query, "Journal")]

    workflow = CorpusDiscoveryWorkflow(discoverer=DiscoveryCoordinator(
        [QueryApiProvider("api", search)]).discover)
    for _ in range(2):
        result = workflow.run(spec, tmp_path)
        assert result.status == "coverage_incomplete"
        manifest = json.loads(result.manifest_path.read_bytes())
        assert manifest["provider_coverage"] == ["api:query:0"]
        assert result.reviewable == 1 and manifest["discovery_errors"] == 1
    result = workflow.run(spec, tmp_path)
    assert result.status == "review_required" and result.reviewable == 2
    assert json.loads(result.manifest_path.read_bytes())["provider_coverage"] == ["api"]
    assert not result.diagnostics_path.read_bytes()
    workflow.run(spec, tmp_path)
    assert calls == ["first", "second", "second", "second"]


def test_topic_only_without_a_search_source_can_recover_after_configuration(tmp_path):
    spec = {"name": "papers", "target": {"minimum": 1, "maximum": 3}}
    empty = CorpusDiscoveryWorkflow(discoverer=DiscoveryCoordinator([]).discover)
    for _ in range(2):
        result = empty.run(spec, tmp_path)
        assert result.status == "coverage_incomplete"
        assert json.loads(result.diagnostics_path.read_bytes())["error_code"] == "no_query_source"
    calls = []
    provider = QueryApiProvider("api", lambda q, n: calls.append(q) or ())
    configured = CorpusDiscoveryWorkflow(discoverer=DiscoveryCoordinator([provider]).discover)
    for _ in range(2):
        result = configured.run(spec, tmp_path)
        assert result.status == "review_required" and not result.diagnostics_path.read_bytes()
    assert calls == ["papers"]
