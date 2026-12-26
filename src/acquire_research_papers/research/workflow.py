from __future__ import annotations

import html
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

from acquire_research_papers.discovery.contracts import DiscoveryRequest
from acquire_research_papers.discovery.corpus import CandidateMetadata
from acquire_research_papers.discovery.coordinator import (
    CandidateConflict,
    candidate_identity,
    merge_candidates,
)
from acquire_research_papers.discovery.providers import matches_query_filters, query_filters
from acquire_research_papers.discovery.venue_presets import find_preset, name_for_issn
from acquire_research_papers.mineru import MineruCache, MineruResult
from acquire_research_papers.research.delivery import ResearchDelivery, ResearchDeliveryResult
from acquire_research_papers.research.evidence import EvidenceRecord
from acquire_research_papers.research.followup import PriorDiscovery, request_id
from acquire_research_papers.research.planner import ResearchPlan, ResearchPlanner
from acquire_research_papers.research.saturation import StepYield, assess
from acquire_research_papers.research.state import research_candidate_id, research_identity_id


_ISSN = re.compile(r"\d{4}-\d{3}[\dXx]")


def _provider_rows(rows: Iterable[CandidateMetadata]) -> tuple[CandidateMetadata, ...]:
    """An empty object or text response must never become an empty success."""
    if isinstance(rows, (Mapping, str, bytes, bytearray)):
        raise ValueError("invalid research provider response")
    return tuple(rows)


def _check_candidate(row: CandidateMetadata) -> None:
    """Check provider fields used by scope, merging, ranking and saved attribution."""
    if not isinstance(row, CandidateMetadata):
        raise ValueError("unexpected research candidate")
    if (not all(isinstance(value, str) for value in (row.key, row.title, row.abstract, row.venue))
            or any(value is not None and not isinstance(value, str)
                   for value in (row.doi, row.official_url))
            or not (row.title.strip() or row.doi or row.official_url)
            or type(row.year) is not int or type(row.citation_count) is not int
            or type(row.relevance_score) not in (int, float)):
        raise ValueError("invalid research candidate")
    if (not isinstance(row.provenance, dict)
            or not isinstance(row.field_provenance, dict)
            or not isinstance(row.source_records, (tuple, list))
            or not all(isinstance(value, dict) for value in row.source_records)):
        raise ValueError("invalid research provenance")
    for items in (row.evidence_fields, row.authors, row.keywords,
                  row.related_ids, *row.field_provenance.values()):
        if not isinstance(items, (tuple, list)) or not all(isinstance(v, str) for v in items):
            raise ValueError("invalid research metadata")
    # Reject non-finite numbers and unserializable metadata while the responsible
    # request is still known, before merging it into an otherwise valid record.
    json.dumps(vars(row), sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")


def _normalized(value: object) -> str:
    # Crossref writes some venue names with HTML entities ("Surveys &amp; Tutorials").
    return " ".join(re.findall(r"\w+", html.unescape(str(value)).casefold()))


@lru_cache(maxsize=64)
def _venue_scope(venues: tuple[str, ...]) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Venue names, ISSNs and titles usable only in the absence of ISSNs.

    Each scope entry is an ISSN, a venue name, or a built-in preset's ID, short name, name,
    or alias; a preset entry accepts all of the preset's names and ISSNs.
    """
    names: set[str] = set()
    issns: set[str] = set()
    fallback_titles: set[str] = set()
    for venue in venues:
        if _ISSN.fullmatch(venue.strip()):
            issns.add(venue.strip().upper())
            if title := name_for_issn(venue):
                fallback_titles.add(_normalized(title))
            continue
        preset = find_preset(venue)
        accepted_names = fallback_titles if preset and preset.issn else names
        accepted_names.add(_normalized(venue))
        if preset is not None:
            accepted_names.update(_normalized(value) for value in
                                  (preset.name, preset.short_name, *preset.aliases))
            issns.update(value.upper() for value in preset.issn)
    return frozenset(names), frozenset(issns), frozenset(fallback_titles)


@dataclass(frozen=True)
class ScopedSearcher:
    """A keyword search that applies the research scope (years, filters) at its source.

    ``search(query, rows, request)`` receives the scope as a ``DiscoveryRequest``, so the
    source returns in-scope papers instead of the top results of all years. A source without
    an ISSN filter (``issn_filter=False``) searches by the journals' names when
    ``name_filter`` is set and every scope venue is a known journal, and otherwise without
    a journal restriction; the scope check then drops out-of-scope venues.
    """

    provider_id: str
    search: Callable[[str, int, DiscoveryRequest], Iterable[CandidateMetadata]]
    issn_filter: bool = True
    name_filter: bool = False

    def request_for(self, request: DiscoveryRequest) -> DiscoveryRequest:
        filters = request.query_filters
        if filters.issns and not self.issn_filter and not (
                self.name_filter and filters.venue_names):
            return replace(request, query_filters=replace(filters, issns=(), venue_names=()))
        return request


@lru_cache(maxsize=64)
def _filter_request(years: tuple[int, ...], publication_types: tuple[str, ...],
                    doi_prefixes: tuple[str, ...], issns: tuple[str, ...],
                    title_terms: tuple[str, ...], rows: int) -> DiscoveryRequest:
    request = DiscoveryRequest.from_spec({
        "name": "research scope", "target": {"minimum": 0, "maximum": max(1, rows)},
        "scope": {"years": {"include": list(years)}}})
    return replace(request, query_filters=query_filters(
        publication_types=publication_types, doi_prefixes=doi_prefixes, issns=issns,
        title_terms=title_terms))


def _strings(scope: Mapping[str, object], key: str) -> tuple[str, ...]:
    value = scope.get(key)
    return tuple(str(item) for item in value) if isinstance(value, (list, tuple)) else ()


def scope_request(scope: Mapping[str, object], rows: int = 25) -> DiscoveryRequest:
    """The research scope as a search request: years, types, DOI prefixes, title terms, and
    the venues' ISSNs when every scope venue is an ISSN or a known journal."""
    years = scope.get("years")
    year_values = tuple(sorted({int(year) for year in years})) if isinstance(
        years, (list, tuple)) else ()
    venues = _strings(scope, "venues")
    per_venue = [_venue_scope((venue,))[1] for venue in venues]
    issns = tuple(sorted(set().union(*per_venue))) if per_venue and all(per_venue) else ()
    return _filter_request(year_values, _strings(scope, "publication_types"),
                           _strings(scope, "doi_prefixes"), issns,
                           _strings(scope, "title_terms"), rows)


@dataclass(frozen=True)
class ResearchWorkflowResult:
    status: str
    query_passes: int
    delivery: ResearchDeliveryResult
    saturation_signals: tuple[str, ...] = ()
    next_actions: tuple[dict[str, str], ...] = ()
    follow_up: dict[str, Any] | None = None


@dataclass(frozen=True)
class CitationEdge:
    source_id: str
    target_id: str
    direction: str
    provider: str
    seed: str


@dataclass(frozen=True)
class GraphDiagnostic:
    seed: str
    direction: str
    provider: str
    error: str


@dataclass
class _ProviderActivity:
    """Live calls only. Paper provenance can also include inherited metadata."""
    attempted: int = 0
    reused: int = 0
    failed: int = 0
    hits: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class GraphBounds:
    seed_limit: int
    neighbors_per_direction: int
    requested_seeds: tuple[str, ...] = ()
    expanded_seeds: tuple[str, ...] = ()
    skipped_seeds: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResearchDiscovery(Sequence[CandidateMetadata]):
    candidates: tuple[CandidateMetadata, ...]
    edges: tuple[CitationEdge, ...] = ()
    diagnostics: tuple[GraphDiagnostic, ...] = ()
    graph_bounds: GraphBounds = field(
        default_factory=lambda: GraphBounds(0, 0)
    )
    # Search saturation record (see research.saturation); empty for custom discoverers.
    saturation: dict[str, Any] = field(default_factory=dict)
    completed_requests: tuple[str, ...] = ()
    follow_up: dict[str, Any] | None = None

    def __iter__(self) -> Iterator[CandidateMetadata]:
        return iter(self.candidates)

    def __len__(self) -> int:
        return len(self.candidates)

    def __getitem__(self, index):
        return self.candidates[index]


class ResearchDiscoverer:
    def __init__(
        self,
        searchers: Iterable[Callable[[str, int], Iterable[CandidateMetadata]] | ScopedSearcher],
        *,
        graph_expanders: Iterable[
            Callable[[str, str, int], Iterable[CandidateMetadata]]
        ] = (),
        rows_per_query: int = 25,
        maximum: int = 100,
        graph_limit: int = 25,
        graph_seed_limit: int = 3,
    ) -> None:
        self.searchers = tuple(searchers)
        self.graph_expanders = tuple(graph_expanders)
        self.rows_per_query = rows_per_query
        self.maximum = maximum
        self.graph_limit = graph_limit
        self.graph_seed_limit = graph_seed_limit

    @staticmethod
    def _paper_id(candidate: CandidateMetadata) -> str:
        return candidate.doi or candidate.key

    @staticmethod
    def _provider(expander, candidate: CandidateMetadata | None = None) -> str:
        if candidate is not None:
            source = str(candidate.provenance.get("source") or "")
            if source:
                return source
        if isinstance(expander, ScopedSearcher):
            return expander.provider_id
        owner = getattr(expander, "__self__", None)
        return str(getattr(owner, "graph_provider_id", "graph-provider"))

    @classmethod
    def _service(cls, function, index: int) -> str:
        provider = cls._provider(function)
        # Prior versions cached malformed responses as completed searches. Replay
        # built-in requests once on upgrade, without changing route identifiers.
        if provider in {"crossref", "openalex", "semantic-scholar"}:
            return f"{provider}:v2"
        if provider != "graph-provider":
            return provider
        return f"{getattr(function, '__qualname__', type(function).__name__)}:{index}"

    @staticmethod
    def in_scope(
        candidate: CandidateMetadata,
        scope: Mapping[str, object],
    ) -> bool:
        years = scope.get("years")
        if isinstance(years, (list, tuple)) and years and candidate.year not in {
            int(year) for year in years
        }:
            return False

        venues = scope.get("venues")
        if isinstance(venues, (list, tuple)) and venues:
            names, issns, fallback_titles = _venue_scope(tuple(str(venue) for venue in venues))
            candidate_issns = {
                value.strip().upper()
                for record in (candidate.provenance, *candidate.source_records)
                if isinstance(record, Mapping) and isinstance(record.get("issn"), (tuple, list))
                for value in record["issn"]
                if isinstance(value, str) and _ISSN.fullmatch(value.strip())
            }
            name = _normalized(candidate.venue)
            if (name not in names and not (candidate_issns & issns)
                    and (candidate_issns or name not in fallback_titles)):
                return False
        # Publication type, DOI prefix, and title terms, checked as discover candidates does.
        if not matches_query_filters(candidate, scope_request(scope)):
            return False
        haystack = _normalized(
            " ".join(
                (
                    candidate.title,
                    candidate.abstract,
                    candidate.venue,
                    *candidate.keywords,
                )
            )
        )
        include_terms = scope.get("include_terms")
        if isinstance(include_terms, (list, tuple)) and include_terms:
            if not any(_normalized(term) in haystack for term in include_terms):
                return False
        exclude_terms = scope.get("exclude_terms")
        if isinstance(exclude_terms, (list, tuple)) and any(
            _normalized(term) in haystack for term in exclude_terms
        ):
            return False
        return True

    def __call__(
        self,
        plan: ResearchPlan,
        *,
        analysis: Mapping[str, object] | None = None,
        scope: Mapping[str, object] | None = None,
        prior: PriorDiscovery | None = None,
    ) -> ResearchDiscovery:
        settings: Mapping[str, Any] = analysis or {}
        research_scope = scope or {}
        graph_limit = int(settings.get("graph_neighbors_per_direction", self.graph_limit))
        graph_seed_limit = int(settings.get("graph_seed_limit", self.graph_seed_limit))
        rows_per_query = int(settings.get("rows_per_query", self.rows_per_query))
        maximum = int(settings.get("max_candidates", self.maximum))
        discovered: dict[str, CandidateMetadata] = {}
        query_passes: dict[str, list[str]] = {}
        query_routes: dict[str, list[str]] = {}
        graph_paths: dict[str, list[dict[str, str]]] = {}
        edges: dict[CitationEdge, None] = {}
        completed: set[str] = set()
        reused = 0
        attempts = 0
        if prior:
            for candidate in prior.candidates:
                if not self.in_scope(candidate, research_scope):
                    continue
                key = candidate_identity(candidate)
                discovered[key] = candidate
                provenance = candidate.provenance
                if provenance.get("query_passes"):
                    query_passes[key] = list(provenance["query_passes"])
                    query_routes[key] = list(provenance.get("query_routes", query_passes[key]))
                for path in provenance.get("graph_paths", ()):
                    graph_paths.setdefault(key, []).append(path)
                    edge = CitationEdge(path["seed"], self._paper_id(candidate),
                                        path["direction"], path["provider"], path["seed"])
                    edges[edge] = None
        inherited = set(discovered)
        diagnostics: list[GraphDiagnostic] = []
        pass_yields: list[StepYield] = []
        query_activity: list[dict[str, Any]] = []
        search_scope = scope_request(research_scope, rows_per_query)
        providers: dict[tuple[str, str], _ProviderActivity] = {}

        def record_call(kind: str, function, index: int) -> _ProviderActivity:
            provider = self._provider(function)
            # Anonymous custom callables have no stable name across configurations.
            if provider == "graph-provider" or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", provider):
                provider = f"custom-{index + 1}"
            return providers.setdefault((kind, provider), _ProviderActivity())

        def search(searcher, text: str) -> tuple[tuple[CandidateMetadata, ...], Exception | None]:
            try:
                if isinstance(searcher, ScopedSearcher):
                    rows = searcher.search(text, rows_per_query, searcher.request_for(search_scope))
                else:
                    rows = searcher(text, rows_per_query)
                return _provider_rows(rows), None
            except Exception as exc:  # recorded by class name only
                return (), exc

        def merge_results(
            candidates: Iterable[CandidateMetadata], token: str, seed: str,
            direction: str, provider: str,
        ) -> Iterator[tuple[str, CandidateMetadata]]:
            # One bad row invalidates this request's checkpoint, not its other rows.
            # Only successfully merged candidates may add query routes or graph edges.
            errors: set[str] = set()
            for candidate in candidates:
                try:
                    _check_candidate(candidate)
                    if not self.in_scope(candidate, research_scope):
                        continue
                    key = candidate_identity(candidate)
                    discovered[key] = merge_candidates(discovered.get(key), candidate)
                except CandidateConflict:
                    errors.add("CandidateConflict")
                    continue
                except (TypeError, ValueError, AttributeError, OverflowError):
                    errors.add("InvalidCandidate")
                    continue
                yield key, candidate
            for error in sorted(errors):
                diagnostics.append(GraphDiagnostic(seed, direction, provider, error))
            if not errors:
                completed.add(token)

        for query in plan.queries:
            pending = []
            for index, searcher in enumerate(self.searchers):
                stats = record_call("keyword", searcher, index)
                token = request_id("query", self._service(searcher, index), research_scope,
                                   query.query, rows_per_query)
                if prior and token in prior.completed:
                    reused += 1
                    stats.reused += 1
                    completed.add(token)
                else:
                    stats.attempted += 1
                    pending.append((token, searcher, stats))
            route = request_id("route", query.query)
            activity = {"route_id": route, "rows_per_query": rows_per_query,
                        "attempted": len(pending), "reused": len(self.searchers) - len(pending),
                        "failed": 0, "returned": None, "new": None}
            query_activity.append(activity)
            if not pending:
                continue
            attempts += len(pending)
            returned: set[str] = set()
            previous_count = len(discovered)
            failed = 0
            if len(pending) > 1:
                # Each searcher is a different service: ask them at the same time and merge
                # the answers in searcher order, so the result does not depend on timing.
                with ThreadPoolExecutor(max_workers=len(pending),
                                        thread_name_prefix="arp-research-search") as pool:
                    outcomes = list(pool.map(lambda item: search(item[1], query.query), pending))
            else:
                outcomes = [search(pending[0][1], query.query)]
            for (token, searcher, stats), (searched, error) in zip(pending, outcomes, strict=True):
                if error is not None:
                    failed += 1
                    stats.failed += 1
                    diagnostics.append(
                        GraphDiagnostic(
                            seed="",
                            direction=f"search:{query.kind}",
                            provider=self._provider(searcher),
                            error=type(error).__name__,
                        )
                    )
                    continue
                for key, _ in merge_results(
                    searched, token, "", f"search:{query.kind}", self._provider(searcher),
                ):
                    returned.add(key)
                    stats.hits.add(key)
                    passes = query_passes.setdefault(key, [])
                    if query.kind not in passes:
                        passes.append(query.kind)
                    if route not in query_routes.setdefault(key, []):
                        query_routes[key].append(route)
                if token not in completed:
                    failed += 1
                    stats.failed += 1
            added = len(discovered) - previous_count
            activity.update(returned=len(returned), new=added, failed=failed)
            pass_yields.append(StepYield(query.kind, len(returned), added, failed))
        initially_ranked = sorted(
            discovered.items(),
            key=lambda item: (
                -item[1].relevance_score,
                -item[1].citation_count,
                -item[1].year,
                item[0],
            ),
        )
        explicit_requests = tuple(plan.graph_requests)
        if explicit_requests:
            requested_seeds = tuple(request.seed for request in explicit_requests)
            graph_requests = tuple(
                (request.seed, request.directions)
                for request in explicit_requests[:graph_seed_limit]
            )
        else:
            inferred_requests = tuple(
                (self._paper_id(candidate), ("references", "citations", "related"))
                for key, candidate in initially_ranked
                # A graph-only neighbor was never a ranked keyword hit. Replaying a
                # run must not promote these neighbors into a new hop on every call.
                if self._paper_id(candidate)
                and (key in query_passes or not candidate.provenance.get("graph_paths"))
            )
            requested_seeds = tuple(seed for seed, _ in inferred_requests)
            graph_requests = inferred_requests[:graph_seed_limit]
        graph_unavailable = bool(graph_requests) and not self.graph_expanders
        if graph_unavailable:
            graph_requests = ()
        expanded_seeds = tuple(seed for seed, _ in graph_requests)
        graph_bounds = GraphBounds(
            seed_limit=graph_seed_limit,
            neighbors_per_direction=graph_limit,
            requested_seeds=requested_seeds,
            expanded_seeds=expanded_seeds,
            skipped_seeds=requested_seeds[len(expanded_seeds) :],
        )
        frontier_yields: list[StepYield] = []
        for seed, directions in graph_requests:
            for direction in directions:
                previous_count = len(discovered)
                returned = set()
                failed = 0
                attempted = False
                for index, expander in enumerate(self.graph_expanders):
                    stats = record_call("graph", expander, index)
                    token = request_id("graph", self._service(expander, index), research_scope,
                                       seed, direction, graph_limit)
                    if prior and token in prior.completed:
                        reused += 1
                        stats.reused += 1
                        completed.add(token)
                        continue
                    attempted = True
                    attempts += 1
                    stats.attempted += 1
                    try:
                        expanded = _provider_rows(expander(seed, direction, graph_limit))
                    except Exception as exc:
                        failed += 1
                        stats.failed += 1
                        diagnostics.append(
                            GraphDiagnostic(
                                seed=seed,
                                direction=direction,
                                provider=self._provider(expander),
                                error=type(exc).__name__,
                            )
                        )
                        continue
                    for key, candidate in merge_results(
                        expanded, token, seed, direction, self._provider(expander),
                    ):
                        returned.add(key)
                        stats.hits.add(key)
                        provider = self._provider(expander, candidate)
                        path = {
                            "seed": seed,
                            "direction": direction,
                            "provider": provider,
                        }
                        if path not in graph_paths.setdefault(key, []):
                            graph_paths[key].append(path)
                        edge = CitationEdge(
                            source_id=seed,
                            target_id=self._paper_id(candidate),
                            direction=direction,
                            provider=provider,
                            seed=seed,
                        )
                        edges[edge] = None
                    if token not in completed:
                        failed += 1
                        stats.failed += 1
                if attempted:
                    frontier_yields.append(StepYield(f"{seed} {direction}", len(returned),
                                                     len(discovered) - previous_count, failed))
        truncated = len(discovered) > maximum
        ranked = sorted(
            discovered.items(),
            key=lambda item: (
                -item[1].relevance_score,
                -item[1].citation_count,
                -item[1].year,
                item[0],
            ),
        )[:maximum]
        candidates = tuple(
            replace(
                candidate,
                provenance={
                    **candidate.provenance,
                    **(
                        {"query_passes": query_passes[key], "query_routes": query_routes[key]}
                        if key in query_passes
                        else {}
                    ),
                    **(
                        {"graph_paths": graph_paths[key]}
                        if key in graph_paths
                        else {}
                    ),
                },
            )
            for key, candidate in ranked
        )
        included = {candidate_identity(candidate) for candidate in candidates}
        scope_years = research_scope.get("years")
        saturation = assess(
            passes=pass_yields,
            frontier=frontier_yields,
            candidates=candidates,
            routes={key: len(query_routes.get(key, ())) + len(graph_paths.get(key, ()))
                    for key in discovered},
            skipped_seeds=graph_bounds.skipped_seeds,
            maximum=maximum,
            truncated=truncated,
            previous=prior.saturation if prior else None,
            graph_unavailable=graph_unavailable,
            scope_years=[int(year) for year in scope_years]
            if isinstance(scope_years, (list, tuple)) else (),
        )
        # Query results merge in plan order, before graph expansion. Only the
        # first query for a newly discovered paper gets credit, and only saved
        # candidates have IDs that can ever be bound to a review.
        ranked_by_route: dict[str, list[str]] = {row["route_id"]: [] for row in query_activity}
        for candidate in candidates:
            key = candidate_identity(candidate)
            if key not in inherited and query_routes.get(key):
                ranked_by_route[query_routes[key][0]].append(research_candidate_id(candidate))
        for row in query_activity:
            row["ranked_new_ids"] = ranked_by_route[row["route_id"]]
        saturation["query_activity"] = query_activity
        # Save a deduplicated set even for papers below the rank cutoff. Never
        # infer a service's hits from another service's data in merged records.
        saturation["provider_activity"] = [
            {"kind": kind, "provider": provider, "attempted": stats.attempted,
             "reused": stats.reused, "failed": stats.failed,
             "candidate_ids": sorted(map(research_identity_id, stats.hits))}
            for (kind, provider), stats in sorted(providers.items())
        ]
        follow_up = None
        if prior:
            follow_up = {
                "parent_discovery_sha256": prior.discovery_hash,
                "parent_brief_sha256": prior.brief_hash,
                "parent_candidates_sha256": prior.candidates_hash,
                "parent_candidates": len(prior.candidates),
                "outside_scope": len(prior.candidates) - len(inherited),
                "retained_candidates": len(included & inherited),
                "added_candidates": len(included - inherited),
                "dropped_by_limit": len(inherited - included),
                "reused_requests": reused,
                "attempted_requests": attempts,
            }
            saturation["follow_up"] = follow_up
        targets = {self._paper_id(candidate) for candidate in candidates}
        return ResearchDiscovery(
            candidates=candidates,
            edges=tuple(edge for edge in edges if edge.target_id in targets),
            completed_requests=() if truncated or not candidates else tuple(sorted(completed)),
            follow_up=follow_up,
            diagnostics=tuple(diagnostics),
            graph_bounds=graph_bounds,
            saturation=saturation,
        )


class ResearchWorkflow:
    def __init__(
        self,
        *,
        discoverer: Callable[[ResearchPlan], Iterable[CandidateMetadata]],
        evidence_provider: Callable[[list[CandidateMetadata]], Iterable[EvidenceRecord]] | None = None,
        mineru_cache: MineruCache | None = None,
    ) -> None:
        self.discoverer = discoverer
        self.evidence_provider = evidence_provider
        self.mineru_cache = mineru_cache

    def parse_for_internal_analysis(self, pdf: Path) -> MineruResult:
        if self.mineru_cache is None:
            raise RuntimeError("temporary MinerU analysis cache is not configured")
        return self.mineru_cache.parse(pdf)

    def run(self, brief: dict, output: Path, *, extend: Path | None = None) -> ResearchWorkflowResult:
        if (output / "research-run.json").exists():
            raise ValueError("output already contains an immutable research run; use a new directory")
        prior = PriorDiscovery.load(extend, brief) if extend is not None else None
        plan = ResearchPlanner().build(brief)
        if isinstance(self.discoverer, ResearchDiscoverer):
            discovered = self.discoverer(
                plan,
                analysis=brief.get("analysis") or {},
                scope=brief.get("scope") or {},
                prior=prior,
            )
        else:
            if prior:
                raise ValueError("follow-up discovery requires a ResearchDiscoverer")
            discovered = self.discoverer(plan)
        candidates = list(discovered)
        evidence = list(self.evidence_provider(candidates)) if self.evidence_provider else []
        for record in evidence:
            record.validate()
        delivery = ResearchDelivery(output).write(
            brief=brief,
            plan=plan,
            candidates=candidates,
            evidence=evidence,
            graph_edges=list(getattr(discovered, "edges", ())),
            graph_diagnostics=list(getattr(discovered, "diagnostics", ())),
            graph_bounds=getattr(discovered, "graph_bounds", None),
            completed_requests=getattr(discovered, "completed_requests", ()),
            follow_up=getattr(discovered, "follow_up", None),
            saturation=getattr(discovered, "saturation", None) or None,
        )
        saturation = getattr(discovered, "saturation", None) or {}
        return ResearchWorkflowResult(
            status="review_required",
            query_passes=len(plan.queries),
            delivery=delivery,
            saturation_signals=tuple(saturation.get("signals", ())),
            next_actions=tuple(saturation.get("next_actions", ())),
            follow_up=getattr(discovered, "follow_up", None),
        )
