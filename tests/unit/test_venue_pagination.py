"""A cursor ending only proves coverage if all promised source records arrived."""

from dataclasses import replace

import pytest

from acquire_research_papers.discovery.contracts import CandidatePage, DiscoveryRequest
from acquire_research_papers.discovery.corpus import CorpusDiscoveryWorkflow
from acquire_research_papers.discovery.providers import (
    CrossrefVenueDiscoveryProvider,
    OpenAlexVenueDiscoveryProvider,
)
from test_openalex_venue import work


def venue_spec(*, multiple=False):
    return {
        "name": "venue pagination",
        "target": {"minimum": 1, "maximum": 5},
        "scope": {
            "venues": [{
                "name": "Proceedings",
                "collection_doi": ["10.1234/a", "10.1234/b"] if multiple else ["10.1234/a"],
                "openalex_source": ["S1", "S2"] if multiple else ["S1"],
            }],
            "years": {"include": [2024]},
        },
    }


@pytest.fixture(params=[CrossrefVenueDiscoveryProvider, OpenAlexVenueDiscoveryProvider])
def discover(request):
    def run(*pages, multiple=False):
        replies = iter(pages)
        provider = request.param(lambda *args, **kwargs: next(replies))
        batch = provider.discover(DiscoveryRequest.from_spec(venue_spec(multiple=multiple)))
        assert next(replies, None) is None, "stopped before fetching the remaining works"
        return batch

    return run


@pytest.mark.parametrize(("pages", "unique"), [
    ((CandidatePage((), None, 3),), 0),
    ((CandidatePage((work(1),), None, 3),), 1),
    ((CandidatePage((work(1),), "next", 3), CandidatePage((), "more", 3)), 1),
    ((CandidatePage((work(1),), "next", 3), CandidatePage((work(2),), None, 2)), 2),
    ((CandidatePage((work(1),), "next", 3), CandidatePage((work(2),))), 2),
    ((CandidatePage((work(1),), "next", 2), CandidatePage((work(2),), None, 3)), 2),
    ((CandidatePage((work(1), work(1)), None, 2),), 1),
    ((CandidatePage((work(1), work(2)), "next", 4),
      CandidatePage((work(2), work(3)), None, 4)), 3),
])
def test_exhausted_cursor_with_missing_works_is_retryable(discover, pages, unique):
    batch = discover(*pages)
    (coverage,) = batch.coverage
    assert coverage.state in {"partial", "failed"}
    assert not batch.complete_slice_labels
    assert coverage.pages_fetched == len(pages)
    assert coverage.records_recognized == coverage.records_fetched == unique
    assert [item.key for item in batch.candidates] == [f"W{i + 1}" for i in range(unique)]
    (diagnostic,) = batch.diagnostics
    assert diagnostic.error_code == coverage.diagnostic_code == "incomplete_pagination"
    assert diagnostic.retryable


def test_reordered_page_with_new_titles_but_no_new_work_is_retryable(discover):
    batch = discover(
        CandidatePage((work(1), work(2)), "*", 4),
        CandidatePage((work(2), replace(work(1), title="Updated")), "*", 4),
    )
    (coverage,) = batch.coverage
    assert (coverage.state, coverage.records_fetched) == ("partial", 2)
    assert coverage.diagnostic_code == "repeated_page"
    assert batch.diagnostics[0].retryable


def test_overlap_still_advances_on_a_reused_cursor_until_all_records_arrive(discover):
    batch = discover(
        CandidatePage((work(1), work(2)), "*", 4),
        CandidatePage((work(2), work(3)), "*", 4),
        CandidatePage((work(4),), "*"),
    )
    (coverage,) = batch.coverage
    assert (coverage.state, coverage.pages_fetched, coverage.records_fetched) == ("complete", 3, 4)
    assert [item.key for item in batch.candidates] == ["W1", "W2", "W3", "W4"]
    assert not batch.diagnostics


def test_overlapping_page_can_add_metadata_without_counting_a_work_twice(discover):
    batch = discover(CandidatePage((replace(work(1), abstract=""),), "next", 2),
                     CandidatePage((work(1), work(2)), None, 2))
    assert batch.coverage[0].records_fetched == 2
    assert [item.abstract for item in batch.candidates] == ["An abstract", "An abstract"]


def test_conflicting_dois_for_one_openalex_work_prevent_completion():
    page = CandidatePage((work(1), replace(work(2), key="W1"), work(3)), None, 2)
    provider = OpenAlexVenueDiscoveryProvider(lambda *a, **k: page)
    batch = provider.discover(DiscoveryRequest.from_spec(venue_spec()))
    assert batch.coverage[0].state == "partial"
    assert batch.diagnostics[0].error_code == "identity_conflict"
    assert batch.diagnostics[0].retryable
    assert [item.key for item in batch.candidates] == ["W1", "W3"]


def test_empty_unknown_total_and_explicit_zero_are_valid_ends(discover):
    batch = discover(CandidatePage((work(1),), "*"), CandidatePage(()),
                     CandidatePage((), total_results=0), multiple=True)
    assert batch.coverage[0].state == "complete"
    assert not batch.diagnostics


def test_each_collection_or_source_starts_a_new_count(discover):
    batch = discover(CandidatePage((work(1),), None, 1),
                     CandidatePage((work(1),), None, 2), multiple=True)
    (coverage,) = batch.coverage
    assert (coverage.state, coverage.records_fetched) == ("partial", 2)
    assert coverage.diagnostic_code == "incomplete_pagination"


def test_crossref_identity_uses_normalized_doi_while_openalex_uses_work_id():
    same_doi = replace(work(2), doi="https://doi.org/10.1109/INFOCOM.2024.1")
    page = CandidatePage((work(1), same_doi), None, 2)
    request = DiscoveryRequest.from_spec(venue_spec())
    crossref = CrossrefVenueDiscoveryProvider(lambda *a, **k: page).discover(request)
    openalex = OpenAlexVenueDiscoveryProvider(lambda *a, **k: page).discover(request)
    assert crossref.coverage[0].state == "partial"
    assert openalex.coverage[0].state == "complete"
    assert [item.key for item in openalex.candidates] == ["W1", "W2"]


def test_openalex_page_limit_does_not_trigger_the_lag_check():
    provider = OpenAlexVenueDiscoveryProvider(
        lambda *a, **k: CandidatePage((work(1), work(1)), "next", 2),
        max_pages=1,
        counter=lambda *a: pytest.fail("unfinished slice"),
    )
    batch = provider.discover(DiscoveryRequest.from_spec(venue_spec()))
    assert batch.coverage[0].state == "partial"
    assert batch.coverage[0].diagnostic_code == "page_limit"
    assert batch.diagnostics[0].retryable


def test_record_without_an_identifier_cannot_count_towards_coverage(discover):
    missing = replace(work(2), key="", doi=None)
    batch = discover(CandidatePage((missing, work(1)), None, 2))
    (coverage,) = batch.coverage
    assert (coverage.state, coverage.records_recognized) == ("partial", 1)
    assert coverage.diagnostic_code == "missing_source_id"
    assert batch.diagnostics[0].retryable
    assert [item.title for item in batch.candidates] == [missing.title, work(1).title]


@pytest.mark.parametrize("provider", [CrossrefVenueDiscoveryProvider, OpenAlexVenueDiscoveryProvider])
def test_corpus_retries_a_short_slice_and_clears_the_old_diagnostic(tmp_path, provider):
    calls = []

    def search(*args, **kwargs):
        calls.append(kwargs["cursor"])
        if len(calls) == 1:
            return CandidatePage((work(1),), None, 2)
        return CandidatePage((work(1), work(2)), None, 2)

    workflow = CorpusDiscoveryWorkflow(discoverer=provider(search).discover)
    spec = venue_spec()
    first = workflow.run(spec, tmp_path)
    assert first.status == "coverage_incomplete"
    assert b"incomplete_pagination" in first.diagnostics_path.read_bytes()
    resumed = workflow.run(spec, tmp_path)
    assert resumed.status == "review_required"
    assert len(resumed.candidates_path.read_bytes().splitlines()) == 2
    assert resumed.diagnostics_path.read_bytes() == b""
    assert workflow.run(spec, tmp_path).status == "review_required"
    assert calls == ["*", "*"]
