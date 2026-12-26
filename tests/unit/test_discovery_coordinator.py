from __future__ import annotations

from dataclasses import dataclass

from acquire_research_papers.discovery.contracts import (
    CandidateMetadata,
    CoverageSlice,
    DiscoveryBatch,
    DiscoveryCapabilities,
    DiscoveryRequest,
)
from acquire_research_papers.discovery.coordinator import (
    DiscoveryCoordinator,
    merge_candidates,
)
from acquire_research_papers.discovery.providers import (
    DoiBatchEnrichmentProvider,
    QueryApiProvider,
)
from acquire_research_papers.http import NetworkTransient, RateLimited


@dataclass
class FakeProvider:
    provider_id: str
    batch: DiscoveryBatch
    venue_aliases: frozenset[str] = frozenset()
    supported_years: frozenset[int] = frozenset()
    source_class: str = "official_index"
    received: DiscoveryRequest | None = None

    def capabilities(self) -> DiscoveryCapabilities:
        return DiscoveryCapabilities(
            provider_id=self.provider_id,
            source_class=self.source_class,
            venue_aliases=self.venue_aliases,
            supported_years=self.supported_years,
        )

    def discover(self, request: DiscoveryRequest) -> DiscoveryBatch:
        self.received = request
        return self.batch


def request() -> DiscoveryRequest:
    return DiscoveryRequest.from_spec(
        {
            "name": "test corpus",
            "target": {"minimum": 1, "preferred": 1, "maximum": 5},
            "scope": {
                "venues": [
                    {"name": "Venue A", "aliases": ["VA"]},
                    {"name": "Venue B", "aliases": ["VB"]},
                ],
                "years": {"include": [2026, 2025], "priority": [2026, 2025]},
                "topics": {"include": ["evolution"]},
            },
        }
    )


def test_coordinator_merges_official_abstract_into_api_identity() -> None:
    api = CandidateMetadata(
        "api",
        "Same Paper",
        2026,
        "Venue A",
        0.8,
        True,
        ("title",),
        doi="10.1000/same",
        provenance={"source": "crossref"},
    )
    official = CandidateMetadata(
        "official",
        "Same Paper",
        2026,
        "Venue A",
        0.9,
        True,
        ("title", "abstract"),
        doi="10.1000/same",
        abstract="Official abstract",
        official_url="https://venue.example/paper",
        provenance={"source": "official-index"},
    )
    coordinator = DiscoveryCoordinator(
        [
            FakeProvider("api", DiscoveryBatch((api,))),
            FakeProvider("official", DiscoveryBatch((official,))),
        ]
    )

    batch = coordinator.discover(request())

    assert len(batch.candidates) == 1
    candidate = batch.candidates[0]
    assert candidate.abstract == "Official abstract"
    assert candidate.official_url == "https://venue.example/paper"
    assert set(candidate.evidence_fields) == {"title", "abstract"}
    assert {record["source"] for record in candidate.source_records} == {
        "crossref",
        "official-index",
    }


def test_keyword_search_runs_only_while_an_official_listing_is_incomplete() -> None:
    def official(slices) -> FakeProvider:
        return FakeProvider(
            "official",
            DiscoveryBatch(coverage=tuple(
                CoverageSlice("official", venue, year, "complete") for venue, year in slices)),
            venue_aliases=frozenset({"Venue A", "Venue B"}),
        )

    every_slice = [(venue, year) for venue in ("Venue A", "Venue B") for year in (2026, 2025)]
    keyword = FakeProvider("keyword", DiscoveryBatch(), source_class="metadata_api")
    events: list[tuple[str, dict]] = []
    DiscoveryCoordinator(
        [keyword, official(every_slice)],
        progress=lambda event, details: events.append((event, dict(details))),
    ).discover(request())
    assert keyword.received is None
    assert ("provider_skipped", {"provider": "keyword"}) in events

    keyword = FakeProvider("keyword", DiscoveryBatch(), source_class="metadata_api")
    DiscoveryCoordinator([keyword, official(every_slice[:-1])]).discover(request())
    assert keyword.received is not None


def test_candidate_merge_deduplicates_identical_source_records() -> None:
    item = CandidateMetadata(
        "same",
        "Same Paper",
        2026,
        "Venue A",
        0.8,
        True,
        ("title", "abstract"),
        doi="10.1000/same",
        abstract="Evidence",
        provenance={"source": "crossref", "record_id": "same"},
        source_records=({"source": "crossref", "record_id": "same"},),
    )

    merged = merge_candidates(item, item)

    assert merged.source_records == ({"source": "crossref", "record_id": "same"},)


def test_coordinator_records_one_provider_failure_and_continues() -> None:
    class BrokenProvider(FakeProvider):
        def discover(self, request: DiscoveryRequest) -> DiscoveryBatch:
            raise RuntimeError("page body with secret must not be copied")

    good = CandidateMetadata("good", "Good", 2026, "Venue A", 0.9, True, ("title",))
    coordinator = DiscoveryCoordinator(
        [
            BrokenProvider("broken", DiscoveryBatch()),
            FakeProvider("good", DiscoveryBatch((good,))),
        ]
    )

    batch = coordinator.discover(request())

    assert [item.key for item in batch.candidates] == ["good"]
    assert batch.diagnostics[0].provider_id == "broken"
    assert batch.diagnostics[0].message == "provider failed during discovery"
    assert "secret" not in batch.diagnostics[0].message


def test_coordinator_slices_provider_by_capability() -> None:
    provider = FakeProvider(
        "venue-b",
        DiscoveryBatch(covered_slices=("venue-b:2025",)),
        venue_aliases=frozenset({"VB"}),
        supported_years=frozenset({2025}),
    )

    batch = DiscoveryCoordinator([provider]).discover(request())

    assert batch.covered_slices == ("venue-b:2025",)
    assert provider.received is not None
    assert [venue.name for venue in provider.received.venues] == ["Venue B"]
    assert provider.received.years == (2025,)
    assert provider.received.year_priority == (2025,)


def test_coordinator_routes_official_venue_years_away_from_generic_enumerator() -> None:
    official = FakeProvider(
        "official-a",
        DiscoveryBatch(
            coverage=(CoverageSlice("official-a", "Venue A", 2026, "complete"),)
        ),
        venue_aliases=frozenset({"VA"}),
        supported_years=frozenset({2026}),
    )
    generic = FakeProvider(
        "generic",
        DiscoveryBatch(),
        source_class="venue_enumerator",
    )

    DiscoveryCoordinator([generic, official]).discover(request())

    assert official.received is not None
    assert [venue.name for venue in official.received.venues] == ["Venue A"]
    assert official.received.years == (2026,)
    assert generic.received is not None
    assert [(venue.name, venue.years) for venue in generic.received.venues] == [
        ("Venue A", (2025,)),
        ("Venue B", (2026, 2025)),
    ]


def test_coordinator_preserves_official_routing_from_seed_coverage() -> None:
    official = FakeProvider(
        "official-a",
        DiscoveryBatch(),
        venue_aliases=frozenset({"VA"}),
        supported_years=frozenset({2026}),
    )
    generic = FakeProvider(
        "generic",
        DiscoveryBatch(),
        source_class="venue_enumerator",
    )
    resumed = request().with_seed_coverage(
        (CoverageSlice("official-a", "Venue A", 2026, "complete"),)
    )

    DiscoveryCoordinator([generic, official]).discover(resumed)

    assert generic.received is not None
    assert [(venue.name, venue.years) for venue in generic.received.venues] == [
        ("Venue A", (2025,)),
        ("Venue B", (2026, 2025)),
    ]


def test_coordinator_falls_back_to_generic_when_official_slice_failed() -> None:
    official = FakeProvider(
        "official-a",
        DiscoveryBatch(
            coverage=(CoverageSlice("official-a", "Venue A", 2026, "failed"),)
        ),
        venue_aliases=frozenset({"VA"}),
        supported_years=frozenset({2026}),
    )
    generic = FakeProvider(
        "generic",
        DiscoveryBatch(),
        source_class="venue_enumerator",
    )

    DiscoveryCoordinator([generic, official]).discover(request())

    assert generic.received is not None
    assert [(venue.name, venue.years) for venue in generic.received.venues] == [
        ("Venue A", (2026, 2025)),
        ("Venue B", (2026, 2025)),
    ]


def test_coordinator_records_failed_coverage_for_provider_wide_exception() -> None:
    class BrokenOfficial(FakeProvider):
        def discover(self, request: DiscoveryRequest) -> DiscoveryBatch:
            raise RuntimeError("broken")

    provider = BrokenOfficial(
        "official-a",
        DiscoveryBatch(),
        venue_aliases=frozenset({"VA"}),
        supported_years=frozenset({2026}),
    )

    batch = DiscoveryCoordinator([provider]).discover(request())

    assert batch.coverage == (
        CoverageSlice(
            "official-a",
            "Venue A",
            2026,
            "failed",
            diagnostic_code="provider_error",
        ),
    )


def test_coordinator_preserves_structured_coverage() -> None:
    coverage = CoverageSlice(
        provider_id="venue-b",
        venue="Venue B",
        year=2025,
        state="partial",
        pages_fetched=2,
        records_fetched=10,
        next_cursor="next",
    )
    provider = FakeProvider(
        "venue-b",
        DiscoveryBatch(coverage=(coverage,)),
        venue_aliases=frozenset({"VB"}),
        supported_years=frozenset({2025}),
    )

    batch = DiscoveryCoordinator([provider]).discover(request())

    assert batch.coverage == (coverage,)


def test_coordinator_reports_identity_conflict_without_overwriting() -> None:
    first = CandidateMetadata(
        "one",
        "Paper",
        2026,
        "Venue A",
        0.9,
        True,
        ("title",),
        official_url="https://venue.example/paper",
    )
    conflict = CandidateMetadata(
        "two",
        "Paper",
        2025,
        "Venue A",
        0.95,
        True,
        ("title",),
        official_url="https://venue.example/paper",
    )

    batch = DiscoveryCoordinator(
        [
            FakeProvider("first", DiscoveryBatch((first,))),
            FakeProvider("second", DiscoveryBatch((conflict,))),
        ]
    ).discover(request())

    assert len(batch.candidates) == 1
    assert batch.candidates[0].year == 2026
    assert [item.error_code for item in batch.diagnostics] == ["identity_conflict"]


def test_coordinator_keeps_primary_year_when_same_doi_metadata_differs() -> None:
    crossref = CandidateMetadata(
        "crossref",
        "Same DOI Paper",
        2025,
        "Venue A",
        0.8,
        True,
        ("title", "venue"),
        doi="10.1000/same-doi",
        provenance={"source": "crossref"},
    )
    semantic = CandidateMetadata(
        "semantic",
        "Same DOI Paper",
        2024,
        "Venue A",
        0.5,
        True,
        ("title", "abstract", "venue"),
        doi="10.1000/same-doi",
        abstract="Useful abstract evidence",
        provenance={"source": "semantic-scholar"},
    )

    batch = DiscoveryCoordinator(
        [
            FakeProvider("crossref", DiscoveryBatch((crossref,))),
            FakeProvider("semantic", DiscoveryBatch((semantic,))),
        ]
    ).discover(request())

    assert len(batch.candidates) == 1
    assert batch.candidates[0].year == 2025
    assert batch.candidates[0].abstract == "Useful abstract evidence"
    assert batch.diagnostics == ()


def test_query_api_provider_runs_each_query_with_the_requested_limit() -> None:
    calls: list[tuple[str, int]] = []

    def searcher(query: str, rows: int):
        calls.append((query, rows))
        return ()

    provider = QueryApiProvider("api", searcher)

    batch = provider.discover(request())

    assert calls == [("evolution", 5)]
    assert batch.covered_slices == ("api",)


def test_query_api_provider_preserves_successful_queries_after_rate_limit() -> None:
    found = CandidateMetadata(
        "found",
        "Found Paper",
        2026,
        "Venue A",
        0.9,
        True,
        ("title", "abstract"),
    )

    def searcher(query: str, rows: int):
        if query == "second":
            raise RateLimited(429, "https://metadata.example/search")
        return (found,)

    provider_request = DiscoveryRequest.from_spec(
        {
            "name": "partial metadata",
            "target": {"minimum": 1, "maximum": 5},
            "scope": {"topics": {"include": ["first", "second"]}},
        }
    )

    batch = QueryApiProvider("api", searcher).discover(provider_request)

    assert batch.candidates == (found,)
    assert batch.covered_slices == ("api:query:0",)
    assert len(batch.diagnostics) == 1
    assert batch.diagnostics[0].error_code == "network_transient"
    assert batch.diagnostics[0].retryable


def test_coordinator_enriches_in_scope_dois_after_provider_discovery() -> None:
    seeds = (
        CandidateMetadata(
            "crossref-a",
            "In Scope",
            2026,
            "Venue A",
            0.8,
            True,
            ("title", "venue"),
            doi="10.1000/in-scope",
            provenance={"source": "crossref"},
        ),
        CandidateMetadata(
            "crossref-b",
            "Out of Scope",
            2026,
            "Other Venue",
            0.8,
            True,
            ("title", "venue"),
            doi="10.1000/out-of-scope",
            provenance={"source": "crossref"},
        ),
    )
    looked_up: list[str] = []

    def lookup(dois: list[str]):
        looked_up.extend(dois)
        return (
            CandidateMetadata(
                "s2-a",
                "In Scope",
                2026,
                "Venue A",
                0.5,
                True,
                ("title", "abstract", "venue"),
                doi="10.1000/in-scope",
                abstract="Enriched abstract",
                provenance={"source": "semantic-scholar"},
            ),
        )

    batch = DiscoveryCoordinator(
        [FakeProvider("crossref", DiscoveryBatch(seeds))],
        enrichers=[DoiBatchEnrichmentProvider("semantic-scholar", lookup)],
    ).discover(request())

    assert looked_up == ["10.1000/in-scope"]
    enriched = next(item for item in batch.candidates if item.doi == "10.1000/in-scope")
    assert enriched.abstract == "Enriched abstract"
    assert enriched.official_url is None
    assert batch.covered_slices == ("semantic-scholar:doi-batch",)


def test_coordinator_enriches_seed_candidates_when_enumeration_is_checkpointed() -> None:
    seed = CandidateMetadata(
        "seed",
        "In Scope",
        2026,
        "Venue A",
        0.8,
        True,
        ("title", "venue"),
        doi="10.1000/seed",
        provenance={"source": "crossref"},
    )
    looked_up: list[str] = []

    def lookup(dois: list[str]):
        looked_up.extend(dois)
        return (
            CandidateMetadata(
                "enriched",
                "In Scope",
                2026,
                "Venue A",
                0.5,
                True,
                ("title", "abstract", "venue"),
                doi="10.1000/seed",
                abstract="Recovered abstract",
                provenance={"source": "semantic-scholar"},
            ),
        )

    seeded_request = request().with_seed_candidates((seed,))
    batch = DiscoveryCoordinator(
        [FakeProvider("crossref", DiscoveryBatch())],
        enrichers=[DoiBatchEnrichmentProvider("semantic-scholar", lookup)],
    ).discover(seeded_request)

    assert looked_up == ["10.1000/seed"]
    assert batch.candidates[0].abstract == "Recovered abstract"


def test_coordinator_does_not_return_an_unchanged_seed_candidate() -> None:
    seed = CandidateMetadata(
        "seed",
        "Already Known",
        2026,
        "Venue A",
        0.8,
        True,
        ("title", "abstract", "venue"),
        doi="10.1000/seed",
        abstract="Complete abstract",
        provenance={"source": "crossref"},
        source_records=({"source": "crossref", "record_id": "seed"},),
    )

    batch = DiscoveryCoordinator(
        [FakeProvider("crossref", DiscoveryBatch())]
    ).discover(request().with_seed_candidates((seed,)))

    assert batch.candidates == ()


def test_doi_enricher_does_not_checkpoint_a_partially_failed_batch() -> None:
    seeds = (
        CandidateMetadata(
            "a",
            "Paper A",
            2026,
            "Venue A",
            0.0,
            True,
            ("title", "venue"),
            doi="10.1000/a",
        ),
        CandidateMetadata(
            "b",
            "Paper B",
            2026,
            "Venue A",
            0.0,
            True,
            ("title", "venue"),
            doi="10.1000/b",
        ),
    )

    def lookup(dois: list[str]):
        if dois == ["10.1000/b"]:
            raise NetworkTransient("temporary")
        return (seeds[0],)

    batch = DoiBatchEnrichmentProvider(
        "semantic-scholar", lookup, batch_size=1, sleeper=lambda _: None
    ).enrich(seeds, request())

    assert [candidate.doi for candidate in batch.candidates] == ["10.1000/a"]
    assert batch.covered_slices == ()
    assert len(batch.diagnostics) == 1
    assert batch.diagnostics[0].retryable


def test_doi_enricher_only_queries_missing_abstracts_and_paces_batches() -> None:
    seeds = (
        CandidateMetadata(
            "ready",
            "Ready",
            2026,
            "Venue A",
            0.0,
            True,
            ("title", "abstract", "venue"),
            doi="10.1000/ready",
            abstract="Already complete",
        ),
        CandidateMetadata(
            "missing-a",
            "Missing A",
            2026,
            "Venue A",
            0.0,
            True,
            ("title", "venue"),
            doi="10.1000/missing-a",
        ),
        CandidateMetadata(
            "missing-b",
            "Missing B",
            2026,
            "Venue A",
            0.0,
            True,
            ("title", "venue"),
            doi="10.1000/missing-b",
        ),
    )
    calls: list[list[str]] = []
    pauses: list[float] = []

    def lookup(dois: list[str]):
        calls.append(dois)
        return ()

    batch = DoiBatchEnrichmentProvider(
        "semantic-scholar",
        lookup,
        batch_size=1,
        pause_seconds=1.0,
        sleeper=pauses.append,
    ).enrich(seeds, request())

    assert calls == [["10.1000/missing-a"], ["10.1000/missing-b"]]
    assert pauses == [1.0]
    assert batch.covered_slices == ("semantic-scholar:doi-batch",)


def test_doi_enricher_stops_after_explicit_rate_limit() -> None:
    seeds = tuple(
        CandidateMetadata(
            suffix,
            f"Paper {suffix}",
            2026,
            "Venue A",
            0.0,
            True,
            ("title", "venue"),
            doi=f"10.1000/{suffix}",
        )
        for suffix in ("a", "b", "c")
    )
    calls: list[list[str]] = []

    def lookup(dois: list[str]):
        calls.append(dois)
        if dois == ["10.1000/b"]:
            raise RateLimited(429, "https://api.example/batch")
        return ()

    batch = DoiBatchEnrichmentProvider(
        "semantic-scholar", lookup, batch_size=1, sleeper=lambda _: None
    ).enrich(seeds, request())

    assert calls == [["10.1000/a"], ["10.1000/b"]]
    assert batch.covered_slices == ()
    assert batch.diagnostics[0].error_code == "rate_limited"


def test_coordinator_continues_to_openalex_after_semantic_scholar_rate_limit() -> None:
    seed = CandidateMetadata(
        "seed",
        "Recoverable Paper",
        2026,
        "Venue A",
        0.8,
        True,
        ("title", "venue"),
        doi="10.1000/recoverable",
        provenance={"source": "crossref"},
    )
    calls: list[tuple[str, list[str]]] = []

    def semantic(dois: list[str]):
        calls.append(("semantic-scholar", dois))
        raise RateLimited(429, "https://api.semanticscholar.org/graph/v1/paper/batch")

    def openalex(dois: list[str]):
        calls.append(("openalex", dois))
        return (
            CandidateMetadata(
                "W1",
                "Recoverable Paper",
                2026,
                "Venue A",
                0.5,
                True,
                ("title", "abstract", "venue"),
                doi="10.1000/recoverable",
                abstract="Recovered through OpenAlex",
                provenance={"source": "openalex"},
            ),
        )

    batch = DiscoveryCoordinator(
        [FakeProvider("crossref", DiscoveryBatch((seed,)))],
        enrichers=[
            DoiBatchEnrichmentProvider("semantic-scholar", semantic),
            DoiBatchEnrichmentProvider("openalex", openalex, batch_size=100),
        ],
    ).discover(request())

    assert calls == [
        ("semantic-scholar", ["10.1000/recoverable"]),
        ("openalex", ["10.1000/recoverable"]),
    ]
    assert batch.candidates[0].abstract == "Recovered through OpenAlex"
    assert [diagnostic.provider_id for diagnostic in batch.diagnostics] == [
        "semantic-scholar"
    ]


def test_coordinator_progress_contains_only_safe_slugs_and_integer_counts() -> None:
    events: list[tuple[str, dict[str, object]]] = []
    provider = FakeProvider(
        "https://metadata.example/search?token=TOPSECRET",
        DiscoveryBatch(
            (
                CandidateMetadata(
                    "found",
                    "Found Paper",
                    2026,
                    "Venue A",
                    0.9,
                    True,
                    ("title",),
                ),
            )
        ),
    )
    coordinator = DiscoveryCoordinator(
        [provider],
        progress=lambda event, details: events.append((event, dict(details))),
    )

    coordinator.discover(request())

    assert events[0] == ("provider_started", {"provider": "unrecognized-provider"})
    assert events[-1][0] == "discovery_completed"
    serialized = repr(events)
    assert "TOPSECRET" not in serialized
    assert "https://" not in serialized
    assert "query" not in serialized
    assert all(
        isinstance(value, (str, int)) and not isinstance(value, bool)
        for _, details in events
        for value in details.values()
    )
