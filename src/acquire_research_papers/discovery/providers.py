from __future__ import annotations

import html
import re
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace

from acquire_research_papers.discovery.contracts import (
    CandidateMetadata,
    CandidatePage,
    CoverageSlice,
    DiscoveryBatch,
    DiscoveryCapabilities,
    DiscoveryDiagnostic,
    DiscoveryRequest,
    QueryFilters,
    VenueScope,
)
from acquire_research_papers.discovery.coordinator import CandidateConflict, merge_candidates
from acquire_research_papers.http import HttpStatusError, NetworkTransient, RateLimited
from acquire_research_papers.models import normalize_doi

# A malformed nested record may fail in the source client's deserializer
# before the provider can inspect the batch. Report only the failing request.
_RESPONSE_ERRORS = (HttpStatusError, RuntimeError, ValueError, TypeError, AttributeError,
                    LookupError, OverflowError)


def crossref_scope(venue: VenueScope) -> dict:
    """Describe the same identifier gate used by live venue enumeration."""
    available = not ("conference" in venue.kind.casefold() and not venue.collection_doi and not venue.issn)
    return {
        "available": available,
        "identifier": "issn" if venue.issn else "collection_doi" if venue.collection_doi else "container_title",
        "diagnostic": None if available else "exact_identifier_required",
    }


@dataclass
class _VenuePages:
    """Track one collection or source. A cursor may stay the same as results advance."""

    venue: str
    identity: Callable[[CandidateMetadata], str | None]
    positions: dict[str, int] = field(default_factory=dict)
    expected: int | None = None

    def collect(self, page: CandidatePage, candidates: list[CandidateMetadata]) -> str:
        # A later page can omit or lower the advertised count. Neither proves coverage.
        if page.total_results is not None:
            self.expected = max(self.expected or 0, page.total_results)
        before = len(self.positions)
        error = ""
        for candidate in page.candidates:
            identifier = self.identity(candidate)
            record = replace(candidate, venue=self.venue, provenance={
                **candidate.provenance, "reported_venue": candidate.venue,
            })
            if not identifier:
                error = error or "missing_source_id"
                candidates.append(record)
            elif identifier in self.positions:
                # An overlapping page can supply an abstract missing from the first one.
                index = self.positions[identifier]
                try:
                    candidates[index] = merge_candidates(candidates[index], record)
                except CandidateConflict:
                    error = error or "identity_conflict"
            else:
                self.positions[identifier] = len(candidates)
                candidates.append(record)
        if error:
            return error
        if page.candidates and len(self.positions) == before:
            return "repeated_page"
        if self.expected is not None and len(self.positions) >= self.expected:
            return "complete"
        if not page.candidates or not page.next_cursor:
            return "complete" if self.expected is None else "incomplete_pagination"
        return "continue"

    def message(self, code: str) -> str:
        if code == "identity_conflict":
            return "returned conflicting metadata for one source identifier"
        if code == "missing_source_id":
            return "returned records without a source identifier"
        if code == "repeated_page":
            return "returned a repeated result page"
        return f"returned {len(self.positions)} distinct records of {self.expected} expected"


@dataclass(frozen=True)
class CrossrefVenueDiscoveryProvider:
    searcher: Callable[..., CandidatePage]
    provider_id: str = "crossref"
    page_size: int = 1000

    def capabilities(self) -> DiscoveryCapabilities:
        return DiscoveryCapabilities(
            provider_id=self.provider_id,
            source_class="venue_enumerator",
            evidence_fields=frozenset(
                {
                    "title",
                    "abstract",
                    "authors",
                    "keywords",
                    "venue",
                    "publication_type",
                    "publication_date",
                }
            ),
        )

    def _diagnostic(
        self,
        *,
        error_code: str,
        message: str,
        venue: str,
        year: int,
        retryable: bool = False,
    ) -> DiscoveryDiagnostic:
        return DiscoveryDiagnostic(
            provider_id=self.provider_id,
            phase="venue-enumeration",
            error_code=error_code,
            message=message,
            venue=venue,
            year=year,
            retryable=retryable,
        )

    def discover(self, request: DiscoveryRequest) -> DiscoveryBatch:
        candidates: list[CandidateMetadata] = []
        diagnostics: list[DiscoveryDiagnostic] = []
        coverage: list[CoverageSlice] = []
        page_size = max(1, min(self.page_size, 1000))
        for venue in request.venues:
            for year in request.years:
                if not venue.supports_year(year):
                    continue
                slice_label = f"{self.provider_id}:{venue.name}:{year}"
                if slice_label in request.completed_slices:
                    continue
                if not crossref_scope(venue)["available"]:
                    if venue.openalex_source:
                        # The declared OpenAlex source enumerates this venue instead.
                        continue
                    diagnostics.append(
                        self._diagnostic(
                            error_code="exact_identifier_required",
                            message=(
                                "Crossref conference enumeration requires an exact "
                                "collection DOI"
                            ),
                            venue=venue.name,
                            year=year,
                        )
                    )
                    coverage.append(
                        CoverageSlice(
                            provider_id=self.provider_id,
                            venue=venue.name,
                            year=year,
                            state="failed",
                            diagnostic_code="exact_identifier_required",
                        )
                    )
                    continue
                collection_dois: tuple[str | None, ...] = venue.collection_doi or (None,)
                completed_enumerations = 0
                pages_fetched = 0
                records_fetched = 0
                first_error = ""
                resume_cursor: str | None = None
                for collection_doi in collection_dois:
                    filters: dict[str, str | tuple[str, ...]] = {
                        "from-pub-date": f"{year:04d}-01-01",
                        "until-pub-date": f"{year:04d}-12-31",
                    }
                    query = venue.name
                    if venue.issn:
                        # All ISSNs in one request: Crossref ORs them, so print and online
                        # ISSNs, or the ISSNs before and after a rename, yield each work once.
                        filters["issn"] = tuple(venue.issn)
                        query = ""
                    elif collection_doi:
                        filters["alternative-id"] = collection_doi
                        query = ""
                    else:
                        filters["container-title"] = venue.name
                        query = ""
                    cursor = "*"
                    enumeration = _VenuePages(venue.name, lambda item: normalize_doi(item.doi))
                    while True:
                        try:
                            page = self.searcher(
                                query,
                                rows=page_size,
                                cursor=cursor,
                                filters=filters,
                                query_field="container-title",
                            )
                        except (RateLimited, NetworkTransient):
                            first_error = first_error or "network_transient"
                            resume_cursor = resume_cursor or cursor
                            diagnostics.append(
                                self._diagnostic(
                                    error_code="network_transient",
                                    message=(
                                        "Crossref venue enumeration is temporarily "
                                        "unavailable"
                                    ),
                                    venue=venue.name,
                                    year=year,
                                    retryable=True,
                                )
                            )
                            break
                        except _RESPONSE_ERRORS:
                            first_error = first_error or "provider_error"
                            resume_cursor = resume_cursor or cursor
                            diagnostics.append(
                                self._diagnostic(
                                    error_code="provider_error",
                                    message="Crossref venue enumeration failed",
                                    venue=venue.name,
                                    year=year,
                                )
                            )
                            break

                        pages_fetched += 1
                        outcome = enumeration.collect(page, candidates)
                        if outcome == "complete":
                            completed_enumerations += 1
                            break
                        if outcome != "continue":
                            first_error = first_error or outcome
                            resume_cursor = resume_cursor or page.next_cursor
                            diagnostics.append(
                                self._diagnostic(
                                    error_code=outcome,
                                    message=f"Crossref {enumeration.message(outcome)}",
                                    venue=venue.name,
                                    year=year,
                                    retryable=True,
                                )
                            )
                            break
                        assert page.next_cursor
                        cursor = page.next_cursor
                    records_fetched += len(enumeration.positions)
                if completed_enumerations == len(collection_dois):
                    state = "complete"
                elif pages_fetched or records_fetched or completed_enumerations:
                    state = "partial"
                else:
                    state = "failed"
                coverage.append(
                    CoverageSlice(
                        provider_id=self.provider_id,
                        venue=venue.name,
                        year=year,
                        state=state,
                        pages_fetched=pages_fetched,
                        records_fetched=records_fetched,
                        next_cursor=resume_cursor,
                        diagnostic_code=first_error,
                        records_recognized=records_fetched,
                    )
                )
        return DiscoveryBatch(
            candidates=tuple(candidates),
            diagnostics=tuple(diagnostics),
            coverage=tuple(coverage),
        )


@dataclass(frozen=True)
class OpenAlexVenueDiscoveryProvider:
    """Enumerate a venue/year through the exact OpenAlex source IDs declared on the venue.

    Used where Crossref has no exact identifier, notably IEEE conference series such as INFOCOM,
    ICC, and GLOBECOM, whose OpenAlex records carry DOIs and abstracts. "complete" means the
    OpenAlex enumeration finished; OpenAlex can lag behind a recent edition. With a ``counter``,
    a finished slice holding under ``lag_ratio`` of the previous year's works (when that year
    has at least ``lag_minimum``) also gets a non-retryable ``possible_upstream_lag`` warning.
    """

    searcher: Callable[..., CandidatePage]
    configured: bool = True
    provider_id: str = "openalex-venue"
    page_size: int = 200
    max_pages: int = 100
    counter: Callable[[str, int], int] | None = None
    lag_ratio: float = 0.5
    lag_minimum: int = 50

    def capabilities(self) -> DiscoveryCapabilities:
        return DiscoveryCapabilities(
            provider_id=self.provider_id,
            source_class="venue_enumerator",
            evidence_fields=frozenset({"title", "abstract", "authors", "venue",
                                       "publication_type", "publication_date"}),
            requires_credentials=not self.configured,
        )

    def _diagnostic(self, error_code: str, message: str, venue: str, year: int,
                    *, retryable: bool = False) -> DiscoveryDiagnostic:
        return DiscoveryDiagnostic(provider_id=self.provider_id, phase="venue-enumeration",
                                   error_code=error_code, message=message, venue=venue,
                                   year=year, retryable=retryable)

    def discover(self, request: DiscoveryRequest) -> DiscoveryBatch:
        candidates: list[CandidateMetadata] = []
        diagnostics: list[DiscoveryDiagnostic] = []
        coverage: list[CoverageSlice] = []
        for venue in request.venues:
            if not venue.openalex_source:
                continue
            for year in request.years:
                if not venue.supports_year(year):
                    continue
                if f"{self.provider_id}:{venue.name}:{year}" in request.completed_slices:
                    continue
                if not self.configured:
                    diagnostics.append(self._diagnostic(
                        "configuration_required",
                        "openalex_source venues need an OpenAlex API key (arp config setup openalex)",
                        venue.name, year))
                    coverage.append(CoverageSlice(self.provider_id, venue.name, year, "failed",
                                                  diagnostic_code="configuration_required"))
                    continue
                pages = records = finished = 0
                error = ""
                for source_id in venue.openalex_source:
                    cursor: str | None = "*"
                    enumeration = _VenuePages(venue.name, lambda item: item.key.strip().upper())
                    for _ in range(self.max_pages):
                        try:
                            page = self.searcher(source_id, year, cursor=cursor,
                                                 per_page=self.page_size)
                        except (RateLimited, NetworkTransient):
                            error = error or "network_transient"
                            diagnostics.append(self._diagnostic(
                                "network_transient", "OpenAlex venue enumeration is temporarily "
                                "unavailable", venue.name, year, retryable=True))
                            break
                        except _RESPONSE_ERRORS:
                            error = error or "provider_error"
                            diagnostics.append(self._diagnostic(
                                "provider_error", "OpenAlex venue enumeration failed",
                                venue.name, year))
                            break
                        pages += 1
                        outcome = enumeration.collect(page, candidates)
                        if outcome == "complete":
                            finished += 1
                            break
                        if outcome != "continue":
                            error = error or outcome
                            diagnostics.append(self._diagnostic(
                                outcome, f"OpenAlex {enumeration.message(outcome)}",
                                venue.name, year, retryable=True))
                            break
                        cursor = page.next_cursor
                    else:
                        error = error or "page_limit"
                        diagnostics.append(self._diagnostic(
                            "page_limit", "OpenAlex venue enumeration reached its page limit",
                            venue.name, year, retryable=True))
                    records += len(enumeration.positions)
                state = ("complete" if finished == len(venue.openalex_source)
                         else "partial" if pages else "failed")
                coverage.append(CoverageSlice(self.provider_id, venue.name, year, state,
                                              pages_fetched=pages, records_fetched=records,
                                              diagnostic_code=error, records_recognized=records))
                if state == "complete" and (warning := self._lag_warning(venue, year, records)):
                    diagnostics.append(warning)
        return DiscoveryBatch(candidates=tuple(candidates), diagnostics=tuple(diagnostics),
                              coverage=tuple(coverage))

    def _lag_warning(self, venue: VenueScope, year: int, count: int) -> DiscoveryDiagnostic | None:
        """Flag an edition that is much smaller than the one before; the slice stays complete."""
        if self.counter is None:
            return None
        try:
            previous = sum(self.counter(source_id, year - 1) for source_id in venue.openalex_source)
        except _RESPONSE_ERRORS:
            return None  # best effort: without the previous count there is nothing to compare
        if previous < self.lag_minimum or count >= previous * self.lag_ratio:
            return None
        return self._diagnostic(
            "possible_upstream_lag",
            f"OpenAlex lists {count} works for {venue.name} {year} against {previous} for "
            f"{year - 1}; OpenAlex may not have indexed the {year} edition fully yet",
            venue.name, year)


def _normalized(value: str) -> str:
    return " ".join(re.findall(r"\w+", value.casefold()))


@dataclass(frozen=True)
class DoiBatchEnrichmentProvider:
    provider_id: str
    lookup: Callable[[list[str]], Iterable[CandidateMetadata]]
    batch_size: int = 500
    pause_seconds: float = 0.0
    sleeper: Callable[[float], None] = time.sleep

    def capabilities(self) -> DiscoveryCapabilities:
        return DiscoveryCapabilities(
            provider_id=self.provider_id,
            source_class="metadata_enricher",
            evidence_fields=frozenset(
                {
                    "title",
                    "abstract",
                    "authors",
                    "venue",
                    "publication_type",
                    "publication_date",
                }
            ),
        )

    def enrich(
        self,
        candidates: tuple[CandidateMetadata, ...],
        request: DiscoveryRequest,
    ) -> DiscoveryBatch:
        coverage_label = f"{self.provider_id}:doi-batch"
        if coverage_label in request.completed_slices:
            return DiscoveryBatch()
        venue_names = {
            _normalized(name)
            for venue in request.venues
            for name in venue.all_names
        }
        years = set(request.years)
        dois = list(
            dict.fromkeys(
                normalize_doi(candidate.doi)
                for candidate in candidates
                if candidate.doi
                and not candidate.abstract.strip()
                and (not years or candidate.year in years)
                and (not venue_names or _normalized(candidate.venue) in venue_names)
            )
        )
        dois = [doi for doi in dois if doi]
        if not dois:
            return DiscoveryBatch(covered_slices=(coverage_label,))
        found: list[CandidateMetadata] = []
        diagnostics: list[DiscoveryDiagnostic] = []
        successful_chunks = 0
        chunk_size = max(1, min(self.batch_size, 500))
        for index in range(0, len(dois), chunk_size):
            chunk = dois[index : index + chunk_size]
            try:
                requested = set(chunk)
                matched: set[str] = set()
                unexpected = False
                for item in _query_results(self.lookup(chunk)):
                    identity = normalize_doi(item.doi)
                    if not identity or identity not in requested:
                        unexpected = True
                    elif identity not in matched:
                        matched.add(identity)
                        found.append(item)
                if unexpected:
                    diagnostics.append(DiscoveryDiagnostic(
                        self.provider_id, "doi-enrichment", "unexpected_doi",
                        "metadata lookup returned an unrequested or missing DOI",
                        retryable=True,
                    ))
            except RateLimited:
                diagnostics.append(
                    DiscoveryDiagnostic(
                        provider_id=self.provider_id,
                        phase="doi-enrichment",
                        error_code="rate_limited",
                        message="DOI metadata enrichment was rate limited",
                        retryable=True,
                    )
                )
                break
            except NetworkTransient:
                diagnostics.append(
                    DiscoveryDiagnostic(
                        provider_id=self.provider_id,
                        phase="doi-enrichment",
                        error_code="network_transient",
                        message="DOI metadata enrichment is temporarily unavailable",
                        retryable=True,
                    )
                )
                continue
            except _RESPONSE_ERRORS:
                diagnostics.append(
                    DiscoveryDiagnostic(
                        provider_id=self.provider_id,
                        phase="doi-enrichment",
                        error_code="provider_error",
                        message="DOI metadata enrichment failed",
                    )
                )
                continue
            successful_chunks += 1
            if index + chunk_size < len(dois) and self.pause_seconds > 0:
                self.sleeper(self.pause_seconds)
        return DiscoveryBatch(
            candidates=tuple(found),
            diagnostics=tuple(diagnostics),
            covered_slices=(
                (f"{self.provider_id}:doi-batch",)
                if successful_chunks and not diagnostics
                else ()
            ),
        )


def _query_results(values: Iterable[CandidateMetadata]) -> tuple[CandidateMetadata, ...]:
    """Validate a whole query before crediting it or appending any of its rows."""
    if isinstance(values, (str, bytes, Mapping)) or not isinstance(values, Iterable):
        raise ValueError("invalid query result")
    rows = tuple(values)
    if not all(isinstance(row, CandidateMetadata) for row in rows):
        raise ValueError("invalid query record")
    return rows


@dataclass(frozen=True)
class QueryApiProvider:
    provider_id: str
    searcher: Callable[[str, int], Iterable[CandidateMetadata]]
    configured: bool = True

    def capabilities(self) -> DiscoveryCapabilities:
        return DiscoveryCapabilities(
            provider_id=self.provider_id,
            source_class="metadata_api",
            requires_credentials=not self.configured,
        )

    def discover(self, request: DiscoveryRequest) -> DiscoveryBatch:
        if not self.configured:
            return DiscoveryBatch()
        if self.provider_id in request.completed_slices:
            return DiscoveryBatch()
        found: list[CandidateMetadata] = []
        diagnostics: list[DiscoveryDiagnostic] = []
        # The corpus fingerprint binds the ordered queries, including synonyms.
        completed: list[str] = []
        for index, query in enumerate(request.queries):
            label = f"{self.provider_id}:query:{index}"
            if label in request.completed_slices:
                completed.append(label)
                continue
            try:
                results = _query_results(self.searcher(query, request.maximum))
            except (RateLimited, NetworkTransient):
                diagnostics.append(
                    DiscoveryDiagnostic(
                        provider_id=self.provider_id,
                        phase="query",
                        error_code="network_transient",
                        message="metadata query is temporarily unavailable",
                        retryable=True,
                    )
                )
                continue
            except _RESPONSE_ERRORS:
                diagnostics.append(
                    DiscoveryDiagnostic(
                        provider_id=self.provider_id,
                        phase="query",
                        error_code="provider_error",
                        message="metadata query failed",
                    )
                )
                continue
            completed.append(label)
            found.extend(results)
        return DiscoveryBatch(
            candidates=tuple(found),
            diagnostics=tuple(diagnostics),
            covered_slices=tuple(completed) if diagnostics else (self.provider_id,),
        )


# Titles that name a review article; used where a source has no review type of its own.
REVIEW_TITLE_TERMS = "survey|review|overview|tutorial|state of the art"
PUBLICATION_TYPE_FILTERS = frozenset({"review"})


def _title_words(value: str) -> str:
    text = unicodedata.normalize("NFKC", html.unescape(value)).casefold()
    return " " + " ".join(re.findall(r"\w+", text)) + " "


def title_term_matches(title: str, term: str) -> bool:
    """Whether one ``a|b`` entry occurs in ``title``, each alternative at a word start."""
    words = _title_words(title)
    return any(
        (" " + " ".join(re.findall(r"\w+", option.casefold()))) in words
        for option in term.split("|")
        if re.findall(r"\w+", option)
    )


def _is_review(candidate: CandidateMetadata) -> bool:
    # Merged records keep each source's provenance in source_records, so a review type
    # reported by any source counts.
    kinds = {str(candidate.publication_type or "").casefold()}
    for record in (candidate.provenance, *candidate.source_records):
        values = record.get("publication_types", ()) if isinstance(record, dict) else ()
        kinds.update(str(value).casefold() for value in values or ())
    return "review" in kinds or title_term_matches(candidate.title, REVIEW_TITLE_TERMS)


def matches_query_filters(candidate: CandidateMetadata, request: DiscoveryRequest) -> bool:
    """The filters every source can check on a record: years, DOI prefix, title, type.

    ISSN restrictions are applied by the sources that support them in the request itself.
    """
    filters = request.query_filters
    if request.years and candidate.year not in request.years:
        return False
    if filters.doi_prefixes:
        doi = (normalize_doi(candidate.doi) or "").casefold()
        if not any(doi.startswith(prefix.casefold().rstrip("/") + "/")
                   for prefix in filters.doi_prefixes):
            return False
    if not all(title_term_matches(candidate.title, term) for term in filters.title_terms):
        return False
    if "review" in filters.publication_types and not _is_review(candidate):
        return False
    return True


@dataclass(frozen=True)
class FilteredQueryProvider:
    """Keyword search honoring the request's years and ``QueryFilters`` (discover candidates).

    ``searcher(query, rows, request)`` applies what its source can filter server-side;
    every returned record is then checked with ``matches_query_filters``. A source with
    ``issn_filter=False`` cannot restrict a search by ISSN; with ``name_filter=True`` it
    restricts by the journals' names instead when every ISSN has a known name, and otherwise
    it is skipped with a ``filter_unsupported`` diagnostic. An HTTP 429 is retried once after
    the requested delay (at most ``max_retry_after_seconds``).
    """

    provider_id: str
    searcher: Callable[[str, int, DiscoveryRequest], Iterable[CandidateMetadata]]
    issn_filter: bool = True
    name_filter: bool = False
    max_retry_after_seconds: float = 30.0
    sleeper: Callable[[float], None] = time.sleep

    def capabilities(self) -> DiscoveryCapabilities:
        return DiscoveryCapabilities(provider_id=self.provider_id, source_class="metadata_api")

    def _search(self, query: str, request: DiscoveryRequest) -> tuple[CandidateMetadata, ...]:
        try:
            return _query_results(self.searcher(query, request.maximum, request))
        except RateLimited as exc:
            delay = 5.0 if exc.retry_after_seconds is None else exc.retry_after_seconds
            if delay > self.max_retry_after_seconds:
                raise
            self.sleeper(delay)
            return _query_results(self.searcher(query, request.maximum, request))

    def discover(self, request: DiscoveryRequest) -> DiscoveryBatch:
        if self.provider_id in request.completed_slices:
            return DiscoveryBatch()
        filters = request.query_filters
        if (filters.issns and not self.issn_filter
                and not (self.name_filter and filters.venue_names)):
            return DiscoveryBatch(diagnostics=(DiscoveryDiagnostic(
                provider_id=self.provider_id, phase="query", error_code="filter_unsupported",
                message=f"{self.provider_id} cannot restrict a search to these ISSNs, so it "
                        "was skipped"),))
        found: list[CandidateMetadata] = []
        diagnostics: list[DiscoveryDiagnostic] = []
        # The candidate CLI fingerprints the ordered query list and search filters.
        completed: list[str] = []
        for index, query in enumerate(request.queries):
            label = f"{self.provider_id}:query:{index}"
            if label in request.completed_slices:
                completed.append(label)
                continue
            try:
                results = self._search(query, request)
            except (RateLimited, NetworkTransient):
                diagnostics.append(DiscoveryDiagnostic(
                    provider_id=self.provider_id, phase="query", error_code="network_transient",
                    message="metadata query is temporarily unavailable", retryable=True))
                continue
            except _RESPONSE_ERRORS:
                diagnostics.append(DiscoveryDiagnostic(
                    provider_id=self.provider_id, phase="query", error_code="provider_error",
                    message="metadata query failed"))
                continue
            completed.append(label)
            found.extend(
                replace(candidate, title=html.unescape(candidate.title),
                        venue=html.unescape(candidate.venue))
                for candidate in results
                if matches_query_filters(candidate, request)
            )
        return DiscoveryBatch(
            candidates=tuple(found),
            diagnostics=tuple(diagnostics),
            covered_slices=tuple(completed) if diagnostics else (self.provider_id,),
        )


def query_filters(
    *,
    publication_types: Iterable[str] = (),
    doi_prefixes: Iterable[str] = (),
    issns: Iterable[str] = (),
    title_terms: Iterable[str] = (),
) -> QueryFilters:
    """Validated, normalized ``QueryFilters`` from command-line or brief values.

    ``venue_names`` is filled when every ISSN belongs to a built-in journal preset.
    """
    from acquire_research_papers.discovery.venue_presets import name_for_issn
    types = tuple(dict.fromkeys(value.strip().casefold() for value in publication_types))
    unknown = set(types) - PUBLICATION_TYPE_FILTERS
    if unknown:
        raise ValueError(f"unsupported --type {sorted(unknown)[0]}; supported: review")
    prefixes = tuple(dict.fromkeys(value.strip().rstrip("/") for value in doi_prefixes))
    if any(not re.fullmatch(r"10\.\d{4,9}", prefix) for prefix in prefixes):
        raise ValueError("--doi-prefix must look like 10.1109")
    normalized_issns = tuple(dict.fromkeys(value.strip().upper() for value in issns))
    if any(not re.fullmatch(r"\d{4}-\d{3}[\dX]", issn) for issn in normalized_issns):
        raise ValueError("--issn must look like 1552-3098")
    terms = tuple(dict.fromkeys(value.strip() for value in title_terms))
    if any(not re.findall(r"\w+", term) for term in terms):
        raise ValueError("--title-term needs at least one word")
    titles = [name_for_issn(issn) for issn in normalized_issns]
    names = tuple(dict.fromkeys(title for title in titles if title)) if all(titles) else ()
    return QueryFilters(publication_types=types, doi_prefixes=prefixes,
                        issns=normalized_issns, title_terms=terms, venue_names=names)
