from __future__ import annotations

import argparse
import json
import math
import os
import sys
import unicodedata
import uuid
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import urlsplit

import httpx

from acquire_research_papers import __version__
from acquire_research_papers.acquisition.adapters.acm import AcmDigitalLibraryAdapter
from acquire_research_papers.acquisition.adapters.acl import AclAnthologyAdapter
from acquire_research_papers.acquisition.adapters.ieee import (
    IeeeBridge,
    IeeeBridgeError,
    IeeeXploreAdapter,
    reuse_browser_enabled,
)
from acquire_research_papers.acquisition.adapters.ijcai import IJCAI_HOSTS, IjcaiProceedingsAdapter
from acquire_research_papers.acquisition.adapters.open_access import OPEN_ACCESS_ADAPTERS
from acquire_research_papers.acquisition.adapters.elsevier_api import (
    ELSEVIER_API_HOST,
    ElsevierApiError,
    ElsevierSearchClient,
)
from acquire_research_papers.acquisition.adapters.sciencedirect import ScienceDirectAdapter
from acquire_research_papers.acquisition.adapters.springer import SpringerLinkAdapter
from acquire_research_papers.acquisition.base import AccessRequired, PageContractChanged, SourceAdapter
from acquire_research_papers.acquisition.corpus import (
    CorpusAcquisitionWorkflow,
    load_manual_queue,
    reconcile_manual_imports,
)
from acquire_research_papers.acquisition.outcomes import (
    EXIT_CODES,
    IEEE_ACCESS_PHASES,
    failure_outcome,
    is_ieee_access_phase,
    public_outcome,
)
from acquire_research_papers.acquisition.manual_handoff import (
    ManualBrowserOpenError,
    ManualDownloadAmbiguous,
    ManualDownloadTimeout,
    ManualHandoffSelection,
    ManualHandoffWorkflow,
    ManualSelectionWorkflow,
    ManualSourceChanged,
    PdfIdentityMismatch,
)
from acquire_research_papers.acquisition.manual_queue import ManualQueueSession
from acquire_research_papers.acquisition.retry import WORK_DIRECTORY
from acquire_research_papers.acquisition.router import AdapterRouter
from acquire_research_papers.artifacts import InvalidPdfError, atomic_write_bytes, sha256_bytes, sha256_file
from acquire_research_papers.bibliography import BibMissing, MetadataMismatch
from acquire_research_papers.delivery import DeliveryResult, GenericDelivery
from acquire_research_papers.discovery.contracts import (
    CandidateMetadata,
    DiscoveryEnricher,
    DiscoveryProvider,
)
from acquire_research_papers.discovery.coordinator import DiscoveryCoordinator
from acquire_research_papers.discovery.corpus import CorpusDiscoveryResult, CorpusDiscoveryWorkflow
from acquire_research_papers.discovery.review import CorpusReviewWorkflow, write_review_template
from acquire_research_papers.discovery.crossref import CrossrefClient
from acquire_research_papers.discovery.openalex import OpenAlexClient
from acquire_research_papers.discovery.official import (
    ARCHIVE_INDEX_PROVIDERS,
    AclAnthologyDiscoveryProvider,
    IjcaiDiscoveryProvider,
)
from acquire_research_papers.discovery.providers import (
    CrossrefVenueDiscoveryProvider,
    DoiBatchEnrichmentProvider,
    FilteredQueryProvider,
    OpenAlexVenueDiscoveryProvider,
    QueryApiProvider,
)
from acquire_research_papers.discovery.semantic_scholar import (
    SemanticScholarClient,
    SemanticScholarRequestPacer,
)
from acquire_research_papers.credentials import (
    API_PROVIDER_HOSTS,
    ApiKeyLoadError,
    CredentialStatusError,
    DpapiApiKeyProvider,
)
from acquire_research_papers.http import HttpStatusError, NetworkTransient, RateLimited, SafeHttpClient
from acquire_research_papers.file_credentials import API_KEYS
from acquire_research_papers.mineru import (
    MineruCache,
    MineruCliRunner,
    MineruExtractionError,
    MineruRateLimited,
    MineruResult,
)
from acquire_research_papers.models import DOI_HOSTS, PaperStatus, doi_reference, normalize_doi
from acquire_research_papers.network import NetworkConfigurationError, network_session
from acquire_research_papers.paths import AppPaths, ensure_outside_repository, inside_directories
from acquire_research_papers.registry import Registry
from acquire_research_papers.research.evidence_workflow import ResearchEvidenceWorkflow
from acquire_research_papers.research.fulltext import ResearchFullTextWorkflow
from acquire_research_papers.research.review import ResearchReviewWorkflow
from acquire_research_papers.research.workflow import (
    ResearchDiscoverer,
    ResearchWorkflow,
    ScopedSearcher,
)
from acquire_research_papers.resolver import AmbiguousInput, Resolver, UnsupportedPublisher
from acquire_research_papers.run_context import LOCK_FILE, RunContext
from acquire_research_papers.selection import SelectionRecord, SelectionStore
from acquire_research_papers.specs import (
    SpecValidationError,
    load_corpus_spec,
    load_research_brief,
)


def _check_result_file(
    args: argparse.Namespace, target: Path, application: Application | None = None,
) -> None:
    """Check even error-output paths before starting a job or touching its inputs."""
    from acquire_research_papers import jobs
    from acquire_research_papers.acquisition.fetch_list import LEDGER_FILE

    def protect(path: Path, label: str) -> None:
        if path.resolve() == target or (path.is_file() and target.is_file() and path.samefile(target)):
            raise ValueError(f"--result-file must not replace {label}")

    for name in ("env_file", "input_file", "pdf", "bibtex", "selection", "reuse_selection",
                 "spec", "brief", "library_plan",
                 "decisions", "records", "metadata", "chapters", "plan", "plan_option", "output",
                 "left", "right", "expected", "parse_result", "input", "contract", "labels"):
        value = getattr(args, name, None)
        if isinstance(value, Path):
            protect(value, "--" + name.removesuffix("_option").replace("_", "-"))
    if args.command == "metadata" and (
        args.metadata_mode == "enrich" or not args.input.startswith(("http://", "https://", "10."))
    ):
        protect(Path(args.input), "--input")
    run = getattr(args, "run", None)
    if isinstance(run, Path):
        context = RunContext(run)
        protect(context.path, "run-context.json")
        protect(run / LOCK_FILE, "the run lock")
        if args.command == "run":
            if context.path.exists():
                for tracked in context.tracked_paths():
                    protect(tracked, "a tracked run file")
            elif inside_directories(target, [run]):
                raise ValueError("--result-file must stay outside the legacy run directory")
        if args.command == "selection":
            for name in ("selection-manifest.json", "selected-papers.jsonl"):
                protect(run / name, "the frozen selection")
    paths = application.paths if application is not None else AppPaths.default()
    if args.command == "parse":
        cache = getattr(getattr(application, "mineru_cache", None), "root", paths.cache)
        if inside_directories(target, [cache]):
            raise ValueError("--result-file must stay outside the parser cache")
    if args.command == "evidence" and args.evidence_mode == "validate":
        from acquire_research_papers.capability_cli import evidence_inputs

        try:
            documents = evidence_inputs(args.parse_result)
        except (OSError, ValueError):
            # Leave input diagnostics to dispatch so a separate error report still works.
            documents = ()
        for document in documents:
            protect(document, "a parsed document")
    for selection in (getattr(args, "selection", None), getattr(args, "reuse_selection", None)):
        if not isinstance(selection, Path):
            continue
        parent = selection.resolve().parent
        protect(parent / "selected-papers.jsonl", "the frozen selection")
        try:
            manifest = json.loads(selection.read_bytes())
        except (OSError, ValueError):
            manifest = None
        selected = manifest.get("selected_file") if isinstance(manifest, dict) else None
        if isinstance(selected, str) and selected:
            protect(parent / selected.replace("\\", "/"), "the frozen selection")
    protect(paths.config_paths.settings, "config.toml")
    protect(paths.config_paths.env_file, "the API environment file")
    env_file = args.env_file or os.environ.get("ARP_ENV_FILE")
    if env_file:
        protect(Path(env_file).expanduser(), "the API environment file")
    protect(paths.registry, "the registry")
    protect(paths.runs.parent / jobs.INDEX_FILE, "the job index")
    for directory in (args.background, getattr(args, "job", None)):
        if directory is not None:
            for file in (jobs.JOB_FILE, jobs.OUTPUT_FILE, jobs.PROGRESS_FILE,
                         jobs.EXIT_FILE, jobs.STOP_FILE):
                protect(directory / file, "a job file")

    mode = getattr(args, f"{args.command}_mode", None)
    roots: list[Path] = []
    if getattr(args, "reuse_from", None) is not None:
        roots = [args.reuse_from]
    if getattr(args, "preview", False) or getattr(args, "library_plan", None) is not None:
        from acquire_research_papers.acquisition.preview import check_preview_writer
        check_preview_writer(args, target, "--result-file")
    if args.command == "compare":
        roots = args.runs
    elif mode == "research":
        roots = ([root for root in (args.output, args.extend) if root is not None]
                 if args.command == "discover" else [args.run])
    elif args.command == "discover" and mode == "corpus":
        roots = [args.output]
    elif args.command == "review" and mode in {"corpus", "template"}:
        roots = [args.run]
    elif args.command in {"fetch", "manual-fetch"} or (
            args.command == "acquire" and mode in {"corpus", "selection"}):
        if inside_directories(target, [args.output / WORK_DIRECTORY]):
            raise ValueError("--result-file must stay outside the acquisition working directory")
        for file in (LEDGER_FILE, "selection-binding.json", "delivery-manifest.json",
                     "acquisition-manifest.jsonl", "manual-download.csv", "manual-download.html",
                     "retryable-downloads.csv", "paper-manifest.csv"):
            protect(args.output / file, "a download record")
        if inside_directories(target, [args.output]):
            if (target.name.casefold() == "provenance.json"
                    or target.name.casefold().endswith((".pdf", ".bib", ".provenance.json"))):
                raise ValueError("--result-file must not replace a delivered paper or provenance")
            # Numbered templates can put {ext} anywhere in a filename.
            if getattr(args, "selection", None) is not None:
                try:
                    records = SelectionStore.load(args.selection).records
                except (OSError, ValueError):
                    records = ()
                for record in records:
                    for path in (record.relative_pdf, record.relative_bibtex, record.relative_provenance):
                        protect(args.output / path, "a reserved delivery path")
    if roots and inside_directories(target, roots):
        raise ValueError("--result-file must stay outside input and output run directories")


def _research_context(paths: AppPaths, destination: Path) -> RunContext:
    # All CLI phases share a lock, even before the new snapshot directory exists.
    name = os.path.normcase(destination.resolve())
    if sys.platform == "darwin":
        # A missing output has no inode yet. Use the same key before and after
        # creation for case and normalization aliases on default macOS volumes.
        name = unicodedata.normalize("NFD", name.casefold())
    key = sha256_bytes(os.fsencode(name))
    return RunContext(paths.runs / "research-locks" / key)


_RUNTIME_SCRIPT_NAMES = frozenset(
    {
        "ieee-playwright.mjs",
        "install-playwright.ps1",
        "read-browser-credential.ps1",
        "read-institution-profile.ps1",
        "read-mineru-token.ps1",
        "read-elsevier-api-key.ps1",
        "read-discovery-api-key.ps1",
        "credential-status.ps1",
        "secret-store.ps1",
    }
)

_IEEE_ACCESS_PHASES = IEEE_ACCESS_PHASES
class _RetryOptions(TypedDict):
    retries: int
    backoff_seconds: float


_PUBLISHER_RETRY: _RetryOptions = {"retries": 3, "backoff_seconds": 1.0}
# Minimum spacing between two papers from the same publisher host in a batch.
_PUBLISHER_INTERVAL_SECONDS = 2.0
# Hosts whose robots.txt asks for a longer crawl delay.
_HOST_INTERVAL_SECONDS = {"www.usenix.org": 10.0}
# Publisher hosts contacted at the same time in a batch; each host still gets one paper at a time.
_PARALLEL_HOSTS = 4
_RETRY_MANUAL_HELP = (
    "request again papers whose publisher or institution refused access in an earlier run"
)
_PARALLEL_HELP = (
    f"publisher hosts contacted at the same time (default {_PARALLEL_HOSTS}; 1 is one paper at "
    "a time); each host still gets one paper at a time"
)


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _is_ieee_access_phase(phase: str) -> bool:
    return is_ieee_access_phase(phase)


def _resolve_script_root(repository_root: Path, package_root: Path) -> Path:
    for candidate in (repository_root / "scripts", package_root / "_scripts"):
        if all((candidate / name).is_file() for name in _RUNTIME_SCRIPT_NAMES):
            return candidate.resolve()
    raise RuntimeError("acquire-research-papers runtime scripts are missing")


def _production_discovery_providers(
    *,
    crossref: CrossrefClient,
    acl_client: SafeHttpClient,
    ijcai_client: SafeHttpClient,
    environment: Mapping[str, str] | None = None,
    api_keys: Mapping[str, str] | None = None,
    semantic_request_pacer: SemanticScholarRequestPacer | None = None,
) -> list[DiscoveryProvider]:
    providers: list[DiscoveryProvider] = [
        CrossrefVenueDiscoveryProvider(crossref.search),
        AclAnthologyDiscoveryProvider(client=acl_client),
        IjcaiDiscoveryProvider(client=ijcai_client),
    ]
    venue_key = (
        (os.environ if environment is None else environment).get("OPENALEX_API_KEY", "").strip()
        or (api_keys or {}).get("openalex", "").strip()
    )
    # Present even without a key, so an openalex_source venue reports what it needs.
    venue_client = OpenAlexClient(
        client=SafeHttpClient(allowed_hosts={"api.openalex.org"}, **_PUBLISHER_RETRY),
        api_key=venue_key or None)
    providers.append(OpenAlexVenueDiscoveryProvider(
        venue_client.source_works,
        configured=bool(venue_key),
        counter=venue_client.source_count,
    ))
    # Official archive indexes; their year listings can take a minute to serve.
    providers.extend(
        provider(SafeHttpClient(allowed_hosts=provider(None).production_hosts, timeout=120.0,
                                **_PUBLISHER_RETRY))
        for provider in ARCHIVE_INDEX_PROVIDERS
    )
    configured = os.environ if environment is None else environment
    stored = api_keys or {}
    openalex_key = (
        configured.get("OPENALEX_API_KEY", "").strip()
        or stored.get("openalex", "").strip()
    )
    if openalex_key:
        openalex = OpenAlexClient(
            client=SafeHttpClient(allowed_hosts={"api.openalex.org"}),
            api_key=openalex_key,
        )
        providers.append(QueryApiProvider("openalex", openalex.corpus_searcher))
    semantic_key = (
        configured.get("SEMANTIC_SCHOLAR_API_KEY", "").strip()
        or stored.get("semantic_scholar", "").strip()
    )
    if semantic_key:
        semantic = SemanticScholarClient(
            client=SafeHttpClient(allowed_hosts={"api.semanticscholar.org"}),
            api_key=semantic_key,
            request_pacer=semantic_request_pacer,
        )
        providers.append(
            QueryApiProvider("semantic-scholar-search", semantic.corpus_searcher)
        )
    return providers


def _candidate_discovery_providers(
    corpus_providers: Sequence[DiscoveryProvider],
    *,
    crossref: CrossrefClient,
    environment: Mapping[str, str] | None = None,
    api_keys: Mapping[str, str] | None = None,
    semantic_request_pacer: SemanticScholarRequestPacer | None = None,
) -> list[DiscoveryProvider]:
    """Providers of discover candidates: the venue listings plus filtered keyword search.

    Crossref and Semantic Scholar search work without a key; OpenAlex search needs one. The
    two Semantic Scholar searches share one request pacer, so they take turns.
    """
    configured = os.environ if environment is None else environment
    stored = api_keys or {}
    providers = [provider for provider in corpus_providers
                 if provider.capabilities().source_class != "metadata_api"]
    providers.append(FilteredQueryProvider("crossref-search", crossref.filtered_search))
    openalex_key = (configured.get("OPENALEX_API_KEY", "").strip()
                    or stored.get("openalex", "").strip())
    if openalex_key:
        openalex = OpenAlexClient(client=SafeHttpClient(allowed_hosts={"api.openalex.org"}),
                                  api_key=openalex_key)
        providers.append(FilteredQueryProvider("openalex-search", openalex.filtered_search))
    semantic_key = (configured.get("SEMANTIC_SCHOLAR_API_KEY", "").strip()
                    or stored.get("semantic_scholar", "").strip())
    semantic = SemanticScholarClient(
        client=SafeHttpClient(allowed_hosts={"api.semanticscholar.org"}),
        api_key=semantic_key or None, request_pacer=semantic_request_pacer)
    # Relevance search ranks loosely related papers too; bulk search returns every paper
    # whose title or abstract holds all query terms. Both filter journals by name.
    providers.append(FilteredQueryProvider("semantic-scholar-search", semantic.filtered_search,
                                           issn_filter=False, name_filter=True))
    providers.append(FilteredQueryProvider("semantic-scholar-bulk", semantic.bulk_search,
                                           issn_filter=False, name_filter=True))
    return providers


def _production_discovery_enrichers(
    *,
    environment: Mapping[str, str] | None = None,
    api_keys: Mapping[str, str] | None = None,
    semantic_request_pacer: SemanticScholarRequestPacer | None = None,
) -> list[DiscoveryEnricher]:
    configured = os.environ if environment is None else environment
    stored = api_keys or {}
    semantic_key = (
        configured.get("SEMANTIC_SCHOLAR_API_KEY", "").strip()
        or stored.get("semantic_scholar", "").strip()
    )
    openalex_key = (
        configured.get("OPENALEX_API_KEY", "").strip()
        or stored.get("openalex", "").strip()
    )
    semantic = SemanticScholarClient(
        client=SafeHttpClient(allowed_hosts={"api.semanticscholar.org"}),
        api_key=semantic_key or None,
        request_pacer=semantic_request_pacer,
    )
    enrichers: list[DiscoveryEnricher] = [
        DoiBatchEnrichmentProvider(
            "semantic-scholar",
            semantic.lookup_dois,
            pause_seconds=1.0,
        )
    ]
    if openalex_key:
        openalex = OpenAlexClient(
            client=SafeHttpClient(allowed_hosts={"api.openalex.org"}),
            api_key=openalex_key,
        )
        enrichers.append(
            DoiBatchEnrichmentProvider(
                "openalex",
                openalex.lookup_dois,
                batch_size=100,
                pause_seconds=0.1,
            )
        )
    return enrichers


_MISSING_KEY_REASONS = {
    "semantic_scholar": "Semantic Scholar looked up abstracts without a key, at the shared "
                        "anonymous rate limit; a free key makes the lookup faster and more reliable",
    "openalex": "OpenAlex abstract lookup is off without a key; a free key enables it",
}


def _corpus_discovery_next_actions(
    result: CorpusDiscoveryResult, missing_keys: Sequence[str],
) -> list[dict[str, object]]:
    actions: list[dict[str, object]] = []
    if result.needs_query_source:
        actions.extend(
            {"action": "config setup", "provider": provider,
             "command": f"arp config setup {provider}",
             "reason": "Configure one search provider for a corpus without named venues."}
            for provider in missing_keys
        )
        actions.append({"action": "rerun", "reason": "After configuring a search provider, "
                        "rerun the same command with the same output directory."})
    elif result.pending_metadata and missing_keys:
        actions.extend(
            {"action": "config setup", "provider": provider,
             "command": f"arp config setup {provider}", "reason": _MISSING_KEY_REASONS[provider]}
            for provider in missing_keys
        )
        actions.append({
            "action": "rerun",
            "reason": ("1 candidate still lacks" if result.pending_metadata == 1 else
                       f"{result.pending_metadata} candidates still lack")
                      + " an abstract; after adding a key, rerun the same command with the same "
                        "output: finished venue slices are kept and the missing abstracts are "
                        "looked up again",
        })
    actions.extend(
        {"action": "check_coverage", "venue": warning.venue, "year": warning.year,
         "reason": warning.error_code,
         "message": f"{warning.message}. Compare with the edition's proceedings; rerunning the "
                    "same command with the same output later reads this slice again, adds the "
                    "works indexed since, and drops the warning once the count recovers."}
        for warning in result.coverage_warnings
    )
    return actions


def _supports_dpapi() -> bool:
    return os.name == "nt"


def _load_optional_discovery_api_keys(
    *,
    script_root: Path,
    secret_path: Path,
    environment: Mapping[str, str] | None = None,
) -> dict[str, str]:
    if not _supports_dpapi():
        return {}
    configured = os.environ if environment is None else environment
    overrides = {
        "semantic_scholar": "SEMANTIC_SCHOLAR_API_KEY",
        "openalex": "OPENALEX_API_KEY",
    }
    keys: dict[str, str] = {}
    for provider, variable in overrides.items():
        if configured.get(variable, "").strip():
            continue
        value = DpapiApiKeyProvider(
            provider=provider,
            expected_host=API_PROVIDER_HOSTS[provider],
            script=script_root / "read-discovery-api-key.ps1",
            secret_path=secret_path,
        ).optional()
        if value:
            keys[provider] = value
    return keys


def _default_credential_status(*, env_file: Path | None = None) -> dict[str, bool]:
    from acquire_research_papers import configuration_commands as config
    paths = config.runtime_paths()
    return config.credential_manager(paths, env_file=env_file).status()


def _stderr_discovery_progress(event: str, details: Mapping[str, object]) -> None:
    print(
        json.dumps({"event": event, **details}, ensure_ascii=False, sort_keys=True),
        file=sys.stderr,
        flush=True,
    )


@dataclass
class Application:
    paths: AppPaths
    repository_root: Path
    registry: Registry
    resolver: Resolver
    corpus_discovery: CorpusDiscoveryWorkflow | None = None
    corpus_acquisition: CorpusAcquisitionWorkflow | None = None
    research_workflow: ResearchWorkflow | None = None
    research_fulltext: ResearchFullTextWorkflow | None = None
    mineru_cache: MineruCache | None = None
    manual_handoff: ManualHandoffWorkflow | None = None
    manual_selection: ManualSelectionWorkflow | None = None
    discovery_coordinator: DiscoveryCoordinator | None = None
    # discover candidates: keyword search with filters instead of the corpus query providers.
    candidate_coordinator: DiscoveryCoordinator | None = None
    # Abstract-enrichment providers without an API key ("semantic_scholar", "openalex").
    missing_discovery_keys: tuple[str, ...] = ()

    @classmethod
    def for_test(
        cls,
        *,
        app_root: Path,
        repository_root: Path,
        adapter: SourceAdapter | None = None,
        corpus_discovery: CorpusDiscoveryWorkflow | None = None,
        corpus_acquisition: CorpusAcquisitionWorkflow | None = None,
        research_workflow: ResearchWorkflow | None = None,
        research_fulltext: ResearchFullTextWorkflow | None = None,
        mineru_cache: MineruCache | None = None,
        manual_handoff: ManualHandoffWorkflow | None = None,
        manual_selection: ManualSelectionWorkflow | None = None,
    ) -> Application:
        paths = AppPaths.for_root(app_root)
        paths.create_directories()
        if adapter is None:
            router = AdapterRouter()
        else:
            hosts: frozenset[str] = getattr(adapter, "production_hosts", frozenset())
            router = AdapterRouter({host: adapter.name for host in hosts}, [adapter])
        application = cls(
            paths=paths,
            repository_root=repository_root.resolve(),
            registry=Registry(paths.registry),
            resolver=Resolver(router),
            corpus_discovery=corpus_discovery,
            corpus_acquisition=corpus_acquisition,
            research_workflow=research_workflow,
            research_fulltext=research_fulltext,
            mineru_cache=mineru_cache,
            manual_handoff=manual_handoff,
            manual_selection=manual_selection,
        )
        return application

    @classmethod
    def default(
        cls,
        *,
        accept_ieee_attribute_release: bool = True,
        discovery_progress: Callable[[str, Mapping[str, object]], None] | None = None,
        load_discovery_api_keys: bool = True,
        ieee_profile: str | None = None,
        env_file: Path | None = None,
    ) -> Application:
        paths = AppPaths.default()
        paths.create_directories()
        repository_root = Path(__file__).resolve().parents[2]
        script_root = _resolve_script_root(repository_root, Path(__file__).resolve().parent)
        # Publisher hosts get 1 s, 2 s, 4 s backoff so a brief outage does not fail a paper.
        acl = AclAnthologyAdapter(SafeHttpClient(allowed_hosts={"aclanthology.org"},
                                                 **_PUBLISHER_RETRY))
        ijcai = IjcaiProceedingsAdapter(SafeHttpClient(allowed_hosts=set(IJCAI_HOSTS),
                                                       **_PUBLISHER_RETRY))
        acm = AcmDigitalLibraryAdapter(
            client=SafeHttpClient(allowed_hosts={"dl.acm.org"}, **_PUBLISHER_RETRY)
        )
        open_access = [adapter.for_production(**_PUBLISHER_RETRY)
                       for adapter in OPEN_ACCESS_ADAPTERS]
        sciencedirect = ScienceDirectAdapter.for_production()
        springer = SpringerLinkAdapter.for_production(**_PUBLISHER_RETRY)
        from acquire_research_papers import configuration_commands
        manager = configuration_commands.credential_manager(paths, env_file=env_file)
        store = configuration_commands.store_for(paths, manager=manager)
        configuration_commands.migrate_legacy(store, paths)
        profile = store.get(ieee_profile) if ieee_profile else store.active()
        if profile:
            bridge = configuration_commands.bridge_for(profile, paths, manager=manager)
            bridge.accept_attribute_release = (bridge.accept_attribute_release
                                               and accept_ieee_attribute_release)
        else:
            bridge = IeeeBridge(
                script=script_root / "ieee-playwright.mjs",
                profile_root=paths.profiles / "ieee",
                dependency_root=paths.dependencies,
                work_root=paths.runs,
                secret_path=paths.secrets / "secrets.clixml",
                accept_attribute_release=accept_ieee_attribute_release,
                data_root=paths.registry.parent.parent,
                reuse_browser=reuse_browser_enabled(),
            )
        ieee = IeeeXploreAdapter(bridge)
        crossref = CrossrefClient(
            client=SafeHttpClient(allowed_hosts={"api.crossref.org"}),
            mailto=configuration_commands.contact_email(paths),
        )
        discovery_api_keys = (
            {provider: manager.api_provider(provider, API_PROVIDER_HOSTS[provider]).optional() or ""
             for provider in ("semantic_scholar", "openalex")}
            if load_discovery_api_keys
            else {}
        )
        semantic_request_pacer = SemanticScholarRequestPacer()
        discovery_providers = _production_discovery_providers(
            crossref=crossref,
            acl_client=acl.client,
            ijcai_client=ijcai.client,
            api_keys=discovery_api_keys,
            semantic_request_pacer=semantic_request_pacer,
        )
        discovery_enrichers = _production_discovery_enrichers(
            api_keys=discovery_api_keys,
            semantic_request_pacer=semantic_request_pacer,
        )
        mineru_runner = MineruCliRunner(
            token_provider=manager.api_provider("mineru", "mineru.net")
        )
        mineru_cache = MineruCache(paths.cache, runner=mineru_runner)
        elsevier_key = manager.api_provider("elsevier", ELSEVIER_API_HOST)
        coordinator = DiscoveryCoordinator(discovery_providers, enrichers=discovery_enrichers,
                                           progress=discovery_progress)
        candidate_coordinator = DiscoveryCoordinator(
            _candidate_discovery_providers(
                discovery_providers, crossref=crossref, api_keys=discovery_api_keys,
                semantic_request_pacer=semantic_request_pacer),
            enrichers=discovery_enrichers, progress=discovery_progress)
        manual_handoff = ManualHandoffWorkflow(
            resolver=ElsevierSearchClient(
                client=SafeHttpClient(allowed_hosts={ELSEVIER_API_HOST}),
                key_provider=elsevier_key,
            ),
            opener=webbrowser.open,
        )
        application = cls(
            paths=paths,
            repository_root=repository_root,
            registry=Registry(paths.registry),
            resolver=Resolver(
                AdapterRouter.with_defaults(
                    [acl, ijcai, ieee, acm, sciencedirect, springer, *open_access])
            ),
            corpus_discovery=CorpusDiscoveryWorkflow(
                discoverer=coordinator.discover,
                progress=discovery_progress,
            ),
            corpus_acquisition=None,
            research_workflow=None,
            research_fulltext=None,
            mineru_cache=mineru_cache,
            manual_handoff=manual_handoff,
            manual_selection=ManualSelectionWorkflow(opener=webbrowser.open),
            discovery_coordinator=coordinator,
            candidate_coordinator=candidate_coordinator,
        )
        application.corpus_acquisition = CorpusAcquisitionWorkflow(
            acquirer=application.acquire_selected,
            min_host_interval_seconds=_PUBLISHER_INTERVAL_SECONDS,
            host_intervals=_HOST_INTERVAL_SECONDS,
            max_parallel_hosts=_PARALLEL_HOSTS,
        )
        # Research searches apply the brief's scope (years, types, DOI prefixes, journals)
        # at each source, so every result row can be in scope.
        research_searchers: list[ScopedSearcher] = [
            ScopedSearcher("crossref", crossref.filtered_search)]
        research_graph_expanders = []
        semantic_key = (
            os.environ.get("SEMANTIC_SCHOLAR_API_KEY", "").strip()
            or discovery_api_keys.get("semantic_scholar", "").strip()
        )
        semantic_research = SemanticScholarClient(
            client=SafeHttpClient(allowed_hosts={"api.semanticscholar.org"}),
            api_key=semantic_key or None,
            request_pacer=semantic_request_pacer,
        )
        research_graph_expanders.append(semantic_research.expand)
        if semantic_key:
            research_searchers.append(ScopedSearcher(
                "semantic-scholar", semantic_research.filtered_search, issn_filter=False,
                name_filter=True))
        openalex_key = (
            os.environ.get("OPENALEX_API_KEY", "").strip()
            or discovery_api_keys.get("openalex", "").strip()
        )
        if openalex_key:
            openalex_research = OpenAlexClient(
                client=SafeHttpClient(allowed_hosts={"api.openalex.org"}),
                api_key=openalex_key,
            )
            research_searchers.append(ScopedSearcher("openalex", openalex_research.filtered_search))
            research_graph_expanders.append(openalex_research.expand)
        application.research_workflow = ResearchWorkflow(
            discoverer=ResearchDiscoverer(
                research_searchers,
                graph_expanders=research_graph_expanders,
            ),
            mineru_cache=mineru_cache,
        )
        application.research_fulltext = ResearchFullTextWorkflow(
            acquisition=application.corpus_acquisition,
            mineru_cache=mineru_cache,
        )
        if load_discovery_api_keys:
            application.missing_discovery_keys = tuple(
                provider for provider, key in (("semantic_scholar", semantic_key),
                                               ("openalex", openalex_key)) if not key)
        return application

    def _deliver_pair(
        self,
        *,
        pair,
        destination: Path,
        source: str,
        provenance_extra: dict[str, Any] | None = None,
        registry_payload: dict[str, Any] | None = None,
        relative_paths: tuple[Path, Path, Path] | None = None,
        layout: str = "bundle",
    ) -> DeliveryResult:
        metadata = pair.document.metadata
        paper_id = self.registry.upsert_paper(
            title=metadata.title,
            doi=metadata.doi,
            landing_url=metadata.landing_url,
            year=metadata.year,
            first_author=metadata.authors[0] if metadata.authors else None,
            venue=metadata.venue,
        )
        status = self.registry.status(paper_id)
        if status is PaperStatus.DISCOVERED:
            self.registry.transition(paper_id, PaperStatus.AUTO_ACCEPTED)
            status = PaperStatus.AUTO_ACCEPTED
        if status is PaperStatus.AUTO_ACCEPTED:
            self.registry.transition(paper_id, PaperStatus.RESOLVING)
            status = PaperStatus.RESOLVING

        if status is PaperStatus.RESOLVING:
            self.registry.transition(paper_id, PaperStatus.DOWNLOADED)
            status = PaperStatus.DOWNLOADED
        result = GenericDelivery(destination, layout=layout).deliver(
            pair=pair,
            paper_id=paper_id,
            provenance_extra=provenance_extra,
            relative_paths=relative_paths,
        )
        if status is PaperStatus.DOWNLOADED:
            self.registry.transition(paper_id, PaperStatus.PAIR_VERIFIED)
            status = PaperStatus.PAIR_VERIFIED
        if status is PaperStatus.PAIR_VERIFIED:
            self.registry.transition(paper_id, PaperStatus.DELIVERED)
        paths = {"pdf": result.pdf, "bibtex": result.bibtex, "provenance": result.provenance}
        hashes = {kind: sha256_file(path) for kind, path in paths.items()}
        sources = {"pdf": pair.document.pdf_url, "bibtex": pair.document.bibtex_url,
                   "provenance": pair.document.metadata.landing_url}
        for kind, path in paths.items():
            self.registry.record_artifact(paper_id, kind=kind, path=path,
                                          sha256=hashes[kind], source_url=sources[kind])
        self.registry.record_provenance(
            paper_id,
            source=source,
            source_url=pair.document.metadata.landing_url,
            payload={
                **(registry_payload or {}),
                **{kind: str(path.resolve()) for kind, path in paths.items()},
                "delivery_sha256": hashes,
            },
        )
        return result

    def fetch(self, value: str, output: Path, *, layout: str = "bundle") -> DeliveryResult:
        try:
            destination = ensure_outside_repository(output, self.repository_root)
        except ValueError as exc:
            raise AmbiguousInput(str(exc)) from exc
        cached = self.registry.verified_delivery(value, destination)
        if cached:
            return DeliveryResult(
                pdf=cached["pdf"],
                bibtex=cached["bibtex"],
                provenance=cached["provenance"],
            )
        return self._fetch_uncached(value, destination, layout=layout)

    def _fetch_uncached(self, value: str, destination: Path, *, layout: str) -> DeliveryResult:
        resolved = self.resolver.resolve(value)
        pair = resolved.adapter.acquire(resolved.document)
        return self._deliver_pair(
            pair=pair,
            destination=destination,
            source=resolved.adapter.name,
            layout=layout,
        )

    def fetch_list(self, input_file: Path, output: Path, *, layout: str = "bundle",
                   progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """Fetch every DOI or official URL of a list file into one output directory."""
        from acquire_research_papers.acquisition.fetch_list import (
            FetchListWorkflow,
            read_input_list,
        )
        try:
            destination = ensure_outside_repository(output, self.repository_root)
            inputs = read_input_list(input_file)
        except ValueError as exc:
            raise AmbiguousInput(str(exc)) from exc
        workflow = FetchListWorkflow(
            fetch=lambda value, root: self._fetch_uncached(value, root, layout=layout),
            cached=self.registry.verified_delivery,
            min_host_interval_seconds=_PUBLISHER_INTERVAL_SECONDS,
            host_intervals=_HOST_INTERVAL_SECONDS,
            progress=progress,
        )
        try:
            return workflow.run(inputs, destination)
        except ValueError as exc:
            raise AmbiguousInput(str(exc)) from exc

    def manual_fetch(
        self,
        value: str,
        output: Path,
        *,
        watch: Path | None,
        timeout_seconds: float,
        open_browser: bool,
        pdf: Path | None,
        bibtex: Path | None,
        notifier,
    ) -> DeliveryResult:
        if (pdf is None) != (bibtex is None):
            raise AmbiguousInput("--pdf and --bibtex must be supplied together")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise AmbiguousInput("--timeout must be positive")
        if pdf is not None and bibtex is not None:
            if not pdf.is_file() or not bibtex.is_file():
                raise AmbiguousInput("--pdf and --bibtex must both name existing files")
        else:
            watch_root = (watch or (Path.home() / "Downloads")).resolve()
            if not watch_root.is_dir():
                raise AmbiguousInput("--watch must name an existing directory")
        if self.manual_handoff is None:
            raise AccessRequired("manual publisher handoff is not configured")
        try:
            destination = ensure_outside_repository(output, self.repository_root)
        except ValueError as exc:
            raise AmbiguousInput(str(exc)) from exc
        cached = self.registry.verified_delivery(value, destination)
        if cached:
            return DeliveryResult(
                pdf=cached["pdf"],
                bibtex=cached["bibtex"],
                provenance=cached["provenance"],
            )
        acquired = self.manual_handoff.acquire(
            value,
            watch=watch,
            timeout_seconds=timeout_seconds,
            open_browser=open_browser,
            pdf=pdf,
            bibtex=bibtex,
            notifier=notifier,
        )
        selection = acquired.selection
        provenance = {
            "acquisition_method": "manual_publisher_download",
            "metadata_source_url": acquired.record.metadata_url,
            "metadata_author_scope": acquired.record.author_scope,
            "source_pdf_filename": selection.source_pdf.name,
            "source_bibtex_filename": selection.source_bibtex.name,
        }
        return self._deliver_pair(
            pair=selection.pair,
            destination=destination,
            source="manual_publisher_download",
            provenance_extra=provenance,
            registry_payload=provenance,
        )

    def export_markdown(self, pdf: Path, output: Path) -> tuple[MineruResult, Path, Path]:
        if self.mineru_cache is None:
            raise MineruExtractionError("MinerU cache is not configured")
        destination = ensure_outside_repository(output, self.repository_root)
        result = self.mineru_cache.parse(pdf.resolve())
        exported = self.mineru_cache.export(result, destination)
        markdown = exported / result.markdown.relative_to(result.output_dir)
        return result, exported, markdown

    def manual_fetch_selected(
        self,
        selection_manifest: Path,
        selection_id: str,
        output: Path,
        *,
        watch: Path | None,
        timeout_seconds: float,
        open_browser: bool,
        pdf: Path | None,
        bibtex: Path | None,
        notifier,
    ) -> DeliveryResult:
        try:
            store = SelectionStore.load(selection_manifest)
        except ValueError as exc:
            raise AmbiguousInput(str(exc)) from exc
        matches = [record for record in store.records if record.selection_id == selection_id]
        if len(matches) != 1:
            raise AmbiguousInput("--key must match exactly one frozen selection ID")
        record = matches[0]
        if (pdf is None) != (bibtex is None):
            raise AmbiguousInput("--pdf and --bibtex must be supplied together")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise AmbiguousInput("--timeout must be positive")
        if pdf is not None and bibtex is not None:
            if not pdf.is_file() or not bibtex.is_file():
                raise AmbiguousInput("--pdf and --bibtex must both name existing files")
        else:
            watch_root = (watch or (Path.home() / "Downloads")).resolve()
            if not watch_root.is_dir():
                raise AmbiguousInput("--watch must name an existing directory")
        if self.manual_selection is None:
            raise AccessRequired("selected-paper manual handoff is not configured")
        try:
            destination = ensure_outside_repository(output, self.repository_root)
        except ValueError as exc:
            raise AmbiguousInput(str(exc)) from exc
        selection = self.manual_selection.acquire(
            record,
            watch=watch,
            timeout_seconds=timeout_seconds,
            open_browser=open_browser,
            pdf=pdf,
            bibtex=bibtex,
            notifier=notifier,
        )
        return self._deliver_manual_selection(record, selection, destination)

    def _deliver_manual_selection(
        self,
        record: SelectionRecord,
        selection: ManualHandoffSelection,
        destination: Path,
    ) -> DeliveryResult:
        provenance: dict[str, object] = {
            "selection_id": record.selection_id,
            "acquisition_method": "manual_publisher_download",
            "source_pdf_filename": selection.source_pdf.name,
            "source_bibtex_filename": selection.source_bibtex.name,
        }
        if selection.pair.document.metadata.year != record.year:
            provenance.update(
                {
                    "selection_year": record.year,
                    "selection_publication_date": record.publication_date,
                    "publisher_bibliographic_year": selection.pair.document.metadata.year,
                }
            )
        return self._deliver_pair(
            pair=selection.pair,
            destination=destination,
            source="manual_publisher_download",
            provenance_extra=provenance,
            registry_payload=provenance,
            relative_paths=(
                Path(record.relative_pdf),
                Path(record.relative_bibtex),
                Path(record.relative_provenance),
            ),
        )

    def manual_fetch_queue(
        self,
        selection_manifest: Path,
        output: Path,
        *,
        watch: Path | None,
        from_folder: Path | None,
        timeout_seconds: float,
        open_browser: bool,
        progress: Callable[[str], None],
        open_all: bool = False,
    ) -> dict[str, Any]:
        """Import every manual-download item of a finished acquisition in one session."""
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise AmbiguousInput("--timeout must be positive")
        folder = (from_folder or watch or (Path.home() / "Downloads")).resolve()
        if not folder.is_dir():
            raise AmbiguousInput(
                ("--from" if from_folder else "--watch") + " must name an existing directory"
            )
        if self.manual_selection is None:
            raise AccessRequired("selected-paper manual handoff is not configured")
        try:
            destination = ensure_outside_repository(output, self.repository_root)
            queue = load_manual_queue(selection_manifest, destination)
            session = ManualQueueSession(
                queue.waiting,
                deliver=lambda record, selection: self._deliver_manual_selection(
                    record, selection, destination
                ),
                opener=self.manual_selection.opener,
                progress=progress,
            )
        except ValueError as exc:
            raise AmbiguousInput(str(exc)) from exc
        if not queue.waiting:
            outcomes = []
        elif from_folder is not None:
            outcomes = session.import_folder(folder)
        else:
            outcomes = session.watch(
                folder, timeout_seconds=timeout_seconds, open_browser=open_browser,
                open_all=open_all,
            )
        try:
            ledger = reconcile_manual_imports(selection_manifest, destination)
        except ValueError as exc:
            raise AmbiguousInput(str(exc)) from exc
        items = [
            {"selection_id": record.selection_id, "title": record.title,
             "status": "already_imported", "message": ""}
            for record in queue.already_imported
        ] + [asdict(outcome) for outcome in outcomes]
        return {
            "status": "complete" if ledger.manual_required == 0 else "partial",
            "interrupted": session.interrupted,
            "imported": sum(item["status"] == "imported" for item in items),
            "already_imported": len(queue.already_imported),
            "remaining": ledger.manual_required,
            "items": items,
            "acquisition_manifest": str(ledger.acquisition_path),
            "manual_download": (
                str(ledger.manual_download_path) if ledger.manual_download_path else None
            ),
            "manifest": str(ledger.manifest_path),
            "total": ledger.total,
            "delivered": ledger.delivered,
            "manual_required": ledger.manual_required,
            "retryable": ledger.retryable,
            **({"next_retry_at": ledger.next_retry_at} if ledger.next_retry_at else {}),
            "contract_error": ledger.contract_error,
        }

    def acquire_candidate(self, candidate: CandidateMetadata, output: Path) -> dict[str, Any]:
        reference = candidate.official_url or candidate.doi
        if not reference:
            return {
                "status": "deferred",
                "error_code": "invalid_input",
                "message": "candidate has no DOI or official publisher URL",
            }
        try:
            result = self.fetch(reference, output)
        except Exception as exc:  # one shared classification; see acquisition.outcomes
            return {"status": "deferred", **public_outcome(failure_outcome(exc))}
        return {
            "status": "delivered",
            "pdf": str(result.pdf),
            "bibtex": str(result.bibtex),
            "provenance": str(result.provenance),
        }

    def acquire_selected(self, record: SelectionRecord, output: Path) -> dict[str, Any]:
        reference = record.official_url or record.doi
        if not reference:
            return {
                "error_code": "contract_error",
                "message": "selected paper has no DOI or official publisher URL",
            }
        try:
            expected = normalize_doi(record.doi)
            url_doi = doi_reference(reference)
            if expected and url_doi and expected != url_doi:
                raise MetadataMismatch("DOI URL conflicts with the frozen selection")
            if expected and not url_doi and record.official_url:
                # A resolver URL with no usable DOI can still be resolved from the
                # frozen DOI. A publisher URL remains the preferred source.
                host = urlsplit(reference).hostname or ""
                if host.casefold().rstrip(".") in DOI_HOSTS:
                    reference = expected
            resolved, pair = self.resolver.acquire_exclusive(reference)
            delivered = normalize_doi(pair.document.metadata.doi)
            if delivered and (expected or url_doi) and delivered != (expected or url_doi):
                raise MetadataMismatch("publisher DOI conflicts with the frozen selection")
            result = self._deliver_pair(
                pair=pair,
                destination=output,
                source=resolved.adapter.name,
                relative_paths=(
                    Path(record.relative_pdf),
                    Path(record.relative_bibtex),
                    Path(record.relative_provenance),
                ),
                provenance_extra={"selection_id": record.selection_id},
                registry_payload={"selection_id": record.selection_id},
            )
        except Exception as exc:  # one shared classification; see acquisition.outcomes
            return failure_outcome(exc)
        return {
            "status": "delivered",
            "pdf": str(result.pdf),
            "bibtex": str(result.bibtex),
            "provenance": str(result.provenance),
            "pdf_sha256": sha256_file(result.pdf),
            "bibtex_sha256": sha256_file(result.bibtex),
            "provenance_sha256": sha256_file(result.provenance),
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arp", allow_abbrev=False)
    parser.add_argument("--version", action="store_true")
    parser.add_argument(
        "--background",
        type=Path,
        metavar="JOB_DIR",
        help="run a long fetch, manual-fetch, discover, or acquire command in its own process "
        "and return at once; follow it with job status",
    )
    subparsers = parser.add_subparsers(dest="command")
    job = subparsers.add_parser("job", help="follow or stop a command started with --background")
    job_modes = job.add_subparsers(dest="job_mode", required=True)
    job_status = job_modes.add_parser("status", help="report progress and the final result")
    job_status.add_argument("--job", type=Path, required=True)
    job_status.add_argument("--wait", type=float, default=0.0,
                            help="wait up to this many seconds for the job to end")
    job_modes.add_parser("list", help="list background jobs started on this machine, newest first")
    job_stop = job_modes.add_parser("stop", help="end the job at its next safe point")
    job_stop.add_argument("--job", type=Path, required=True)
    job_stop.add_argument("--force", action="store_true",
                          help="kill the process now; a rerun of the command resumes")
    sources = subparsers.add_parser("sources", help="describe offline source capabilities and venue/year gaps")
    sources.add_argument("--spec", type=Path, help="validate and diagnose a corpus specification")
    sources.add_argument(
        "--find-openalex",
        metavar="NAME",
        help="look up OpenAlex journal/conference source IDs for a venue name (one network request)",
    )
    from acquire_research_papers import configuration_commands, library_cli
    library_cli.register(subparsers)
    schema_command = subparsers.add_parser("schema", help="print a bundled public JSON schema")
    schema_command.add_argument("name")

    for config_command in ("config", "credentials"):
        config = subparsers.add_parser(
            config_command,
            help="show optional capability configuration without revealing secrets",
        )
        config_modes = config.add_subparsers(dest="config_mode", required=True)
        config_status = config_modes.add_parser("status", help="show configured capability booleans")
        config_status.add_argument("--details", action="store_true")
        configuration_commands.register(config_modes)

    fetch = subparsers.add_parser("fetch", help="fetch an official PDF and BibTeX pair")
    fetch_inputs = fetch.add_mutually_exclusive_group(required=True)
    fetch_inputs.add_argument("--input", help="one DOI or official publisher URL")
    fetch_inputs.add_argument(
        "--input-file", type=Path,
        help="a text file with one DOI or official URL per line (# comments allowed); every "
             "paper goes into --output, with one row per paper in fetch-ledger.jsonl")
    fetch.add_argument("--output", type=Path, required=True)
    fetch.add_argument(
        "--layout", choices=("bundle", "flat"), default="bundle",
        help="bundle (default): <output>/<title>--<id>/paper.pdf, citation.bib, "
             "provenance.json; flat: <output>/<short title>--<id>.pdf, .bib, "
             ".provenance.json for shorter paths")
    fetch.add_argument("--ieee-profile", help="use a named institution for this operation")
    fetch.add_argument(
        "--accept-ieee-attribute-release",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="automatically use the configured institutional accept control (enabled by default)",
    )

    manual_fetch = subparsers.add_parser(
        "manual-fetch",
        help="take over after manual publisher PDF and BibTeX downloads",
    )
    manual_fetch.add_argument("--input")
    manual_fetch.add_argument("--selection", type=Path)
    manual_fetch.add_argument("--key")
    manual_fetch.add_argument("--output", type=Path, required=True)
    manual_fetch.add_argument("--watch", type=Path)
    manual_fetch.add_argument("--timeout", type=float, default=900)
    manual_fetch.add_argument("--no-open", action="store_true")
    manual_fetch.add_argument("--pdf", type=Path)
    manual_fetch.add_argument("--bibtex", type=Path)
    manual_fetch.add_argument(
        "--queue",
        action="store_true",
        help="import every manual-download item of the acquisition in --output in one session",
    )
    manual_fetch.add_argument(
        "--from",
        dest="from_folder",
        type=Path,
        help="with --queue, import pairs already in this folder instead of watching for downloads",
    )
    manual_fetch.add_argument(
        "--open-all",
        action="store_true",
        help="with --queue, open the official pages of the first 30 waiting papers at once "
             "instead of one at a time, then import downloads in any order",
    )

    export_md = subparsers.add_parser(
        "export-md", help="explicitly parse a PDF with MinerU and export Markdown"
    )
    export_md.add_argument("--pdf", type=Path, required=True)
    export_md.add_argument("--output", type=Path, required=True)

    status = subparsers.add_parser("status", help="show a durable paper state")
    status.add_argument("--paper-id", required=True)

    resume = subparsers.add_parser("resume", help="resume an interrupted acquisition")
    resume.add_argument("--paper-id", required=True)

    review = subparsers.add_parser("review", help="validate semantic review decisions")
    review_modes = review.add_subparsers(dest="review_mode", required=True)
    review_corpus = review_modes.add_parser(
        "corpus", help="import corpus decisions and freeze a selection"
    )
    review_corpus.add_argument("--run", type=Path, required=True)
    review_corpus.add_argument("--decisions", type=Path, required=True)
    review_template = review_modes.add_parser(
        "template", help="write a pending decisions file for every ready corpus evidence packet"
    )
    review_template.add_argument("--run", type=Path, required=True)
    review_template.add_argument("--output", type=Path, required=True)
    review_template.add_argument("--reviewer", required=True,
                                 help="the executing host, recorded as reviewer and executor.host")
    review_template.add_argument("--rule-version", required=True)
    review_template.add_argument("--model", help="executor model, only when actually known")
    review_research = review_modes.add_parser(
        "research", help="freeze explicitly reviewed closest research papers"
    )
    review_research.add_argument("--run", type=Path, required=True)
    review_research.add_argument("--decisions", type=Path, required=True)

    discover = subparsers.add_parser("discover", help="discover a corpus or research evidence")
    discover_modes = discover.add_subparsers(dest="discover_mode", required=True)
    library_cli.register_author(discover_modes)
    corpus = discover_modes.add_parser("corpus", help="plan a quota-driven paper corpus")
    corpus.add_argument("--spec", type=Path, required=True)
    corpus.add_argument("--output", type=Path, required=True)
    corpus.add_argument(
        "--progress",
        action="store_true",
        help="emit sanitized discovery progress as JSON lines on stderr",
    )
    research = discover_modes.add_parser("research", help="plan evidence-driven literature research")
    research.add_argument("--brief", type=Path, required=True)
    research.add_argument("--output", type=Path,
                          help="new run directory (required unless extending a prior run)")
    research.add_argument("--extend", type=Path, metavar="RUN",
                          help="reuse verified candidates and completed requests from RUN; "
                               "defaults to a new snapshot under RUN/follow-ups")

    acquire = subparsers.add_parser("acquire", help="acquire a frozen corpus selection")
    acquire_modes = acquire.add_subparsers(dest="acquire_mode", required=True)
    acquire_corpus = acquire_modes.add_parser("corpus", help="acquire selected paper pairs")
    from acquire_research_papers import capability_cli
    capability_cli.reuse_options(acquire_corpus)
    acquire_corpus.add_argument("--selection", type=Path, required=True)
    acquire_corpus.add_argument("--output", type=Path, required=True)
    acquire_corpus.add_argument("--ieee-profile")
    acquire_corpus.add_argument(
        "--accept-ieee-attribute-release",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="automatically use the configured institutional accept control (enabled by default)",
    )
    acquire_corpus.add_argument(
        "--defer-host",
        action="append",
        default=[],
        help="defer an exact publisher hostname to the manual-download queue (repeatable)",
    )
    acquire_corpus.add_argument("--retry-manual", action="store_true", help=_RETRY_MANUAL_HELP)
    acquire_corpus.add_argument("--parallel-hosts", type=_positive_int, help=_PARALLEL_HELP)
    acquire_research = acquire_modes.add_parser(
        "research", help="acquire and parse a frozen closest-paper selection"
    )
    acquire_research.add_argument("--run", type=Path, required=True)
    acquire_research.add_argument("--ieee-profile")
    acquire_research.add_argument(
        "--accept-ieee-attribute-release",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="automatically use the configured institutional accept control (enabled by default)",
    )
    acquire_research.add_argument(
        "--defer-host",
        action="append",
        default=[],
        help="defer an exact publisher hostname to the manual-download queue (repeatable)",
    )
    acquire_research.add_argument("--retry-manual", action="store_true", help=_RETRY_MANUAL_HELP)
    acquire_research.add_argument("--parallel-hosts", type=_positive_int, help=_PARALLEL_HELP)

    evidence = subparsers.add_parser(
        "evidence", help="validate claim evidence against hash-bound full text"
    )
    evidence_modes = evidence.add_subparsers(dest="evidence_mode", required=True)
    evidence_research = evidence_modes.add_parser(
        "research", help="import Codex evidence and generate final research reports"
    )
    evidence_research.add_argument("--run", type=Path, required=True)
    evidence_research.add_argument("--records", type=Path, required=True)
    evidence_research.add_argument("--export-csv", action="store_true", help="export papers and claim coverage tables")
    capability_cli.register(subparsers, discover_modes=discover_modes, review_modes=review_modes,
                            evidence_modes=evidence_modes, acquire_modes=acquire_modes)
    from acquire_research_papers import host_support
    host_support.register(subparsers)
    def global_options(command):
        command.add_argument("--env-file", type=Path, default=argparse.SUPPRESS,
                             help="select one API dotenv file; no workspace search")
        command.add_argument("--result-file", type=Path, default=argparse.SUPPRESS,
                             help="also write the final JSON result to this file, for hosts "
                                  "that cannot read stdout")
        for action in command._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child in action.choices.values():
                    global_options(child)
    global_options(parser)
    parser.set_defaults(env_file=None, result_file=None)
    return parser


# Set per command by --result-file; _emit then writes each result there as well.
_RESULT_FILE: ContextVar[Path | None] = ContextVar("arp_result_file", default=None)


def _emit(payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    print(text, flush=True)
    target = _RESULT_FILE.get()
    if target is not None:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(target, (text + "\n").encode("utf-8"))
        except OSError as exc:
            print(json.dumps({"event": "result_file_failed", "path": str(target),
                              "error": type(exc).__name__}), file=sys.stderr, flush=True)


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    application: Application | None = None,
    credential_status: Callable[[], Mapping[str, bool]] | None = None,
) -> int:
    token = _RESULT_FILE.set(None)
    try:
        with network_session():
            return _run_cli(argv, application=application, credential_status=credential_status)
    except NetworkConfigurationError as exc:
        _emit({"status": "error", "error_code": "configuration_error", "message": str(exc)})
        return 78
    finally:
        _RESULT_FILE.reset(token)


def _run_cli(
    argv: Sequence[str] | None,
    *,
    application: Application | None,
    credential_status: Callable[[], Mapping[str, bool]] | None,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv[:3] == ["job", "run", "--job"] and len(raw_argv) >= 5 and raw_argv[4] == "--":
        # Internal: the body of a process started by --background.
        from acquire_research_papers import jobs
        return jobs.run(Path(raw_argv[3]), raw_argv[5:], runner=run_cli)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.background is not None and sum(
        token.split("=", 1)[0] == "--background" for token in raw_argv
    ) != 1:
        _emit({"status": "error", "error_code": "invalid_input",
               "message": "specify --background exactly once"})
        return 64
    if args.result_file is not None:
        # With --background the file receives the final result, written by the job itself.
        if args.result_file.is_dir():
            _emit({"status": "error", "error_code": "invalid_input",
                   "message": "--result-file must name a file, not a directory"})
            return 64
        try:
            target = args.result_file.resolve()
            # Even an error is emitted to this path. Validate before binding it.
            _check_result_file(args, target, application)
        except (OSError, RuntimeError, ValueError) as exc:
            _emit({"status": "error", "error_code": "invalid_input", "message": str(exc)})
            return 64
        if args.background is None:
            _RESULT_FILE.set(target)
    if getattr(args, "preview", False) or getattr(args, "library_plan", None) is not None:
        from acquire_research_papers.acquisition.preview import check_preview_writer
        try:
            if not args.preview:
                raise ValueError("--library-plan requires --preview")
            if getattr(args, "run", None) is not None:
                raise ValueError("--preview cannot write a tracked --run")
            if args.background is not None:
                check_preview_writer(args, args.background, "--background")
        except (OSError, RuntimeError, ValueError) as exc:
            _emit({"status": "error", "error_code": "invalid_input", "message": str(exc)})
            return 64
    if args.command in {"fetch", "manual-fetch", "acquire"}:
        try:
            output = (args.run / "acquisition" if getattr(args, "acquire_mode", None) == "research"
                      else args.output)
            for option in ("run", "background"):
                writer = getattr(args, option, None)
                if writer is not None and inside_directories(writer, [output / WORK_DIRECTORY]):
                    raise ValueError(f"--{option} must stay outside the acquisition working directory")
        except (OSError, RuntimeError, ValueError) as exc:
            _emit({"status": "error", "error_code": "invalid_input", "message": str(exc)})
            return 64
    if hasattr(args, "reuse_from"):
        try:
            from acquire_research_papers.acquisition.reuse import check_reuse_paths
            check_reuse_paths(args.reuse_from, args.reuse_selection, args.output,
                              getattr(args, "run", None), args.background)
        except (OSError, RuntimeError, ValueError) as exc:
            _emit({"status": "error", "error_code": "invalid_input", "message": str(exc)})
            return 64
    if args.version:
        _emit({"name": "acquire-research-papers", "version": __version__})
        return 0
    if args.command == "job" or args.background is not None:
        from acquire_research_papers import jobs
        index = AppPaths.default().runs.parent / jobs.INDEX_FILE
        try:
            if args.command == "job" and args.job_mode == "status":
                result = jobs.status(args.job, wait_seconds=args.wait)
            elif args.command == "job" and args.job_mode == "list":
                result = jobs.list_jobs(index)
            elif args.command == "job":
                result = jobs.stop(args.job, force=args.force)
            else:
                result = jobs.start(args.background, args.command or "",
                                    jobs.strip_background_option(raw_argv), index=index)
        except (ValueError, OSError) as exc:
            _emit({"status": "error", "error_code": "invalid_input", "message": str(exc)})
            return 64
        _emit(result)
        return 0
    from acquire_research_papers import configuration_commands
    from acquire_research_papers import capability_cli
    if args.command == "doctor":
        from acquire_research_papers import host_support
        try:
            result = host_support.dispatch(args)
            _emit(result)
            return 78 if result["status"] == "attention_required" else 0
        except (ValueError, OSError) as exc:
            _emit({"status": "error", "error_code": "configuration_error", "message": str(exc)})
            return 78
    if args.command == "acquire" and getattr(args, "preview", False):
        from acquire_research_papers.acquisition.preview import preview_acquisition
        try:
            repository = application.repository_root if application else Path(__file__).resolve().parents[2]
            destination = ensure_outside_repository(args.output, repository)
            _emit(preview_acquisition(
                args.selection, destination, deferred_hosts=args.defer_host,
                retry_manual=args.retry_manual, reuse_from=args.reuse_from,
                reuse_selection=args.reuse_selection, library_plan=args.library_plan,
            ))
            return 0
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            _emit({"status": "error", "error_code": "invalid_input", "message": str(exc)})
            return 64
    if capability_cli.handles(args):
        try:
            result = capability_cli.dispatch(args, application=application)
            _emit(result)
            return 78 if result.get("status") in {"failed", "configuration_required"} else (
                75 if result.get("status") == "rate_limited" else 0)
        except NetworkConfigurationError:
            raise
        except (ValueError, OSError, KeyError, TypeError) as exc:
            _emit({"status": "error", "error_code": "invalid_input", "message": str(exc)})
            return 64
    if args.command == "sources" and args.find_openalex:
        from acquire_research_papers import configuration_commands
        from acquire_research_papers.discovery.openalex import DiscoveryUnavailable
        try:
            manager = configuration_commands.credential_manager(
                AppPaths.default(), env_file=args.env_file)
            key = (os.environ.get("OPENALEX_API_KEY", "").strip()
                   or manager.api_provider("openalex", API_PROVIDER_HOSTS["openalex"]).optional())
            found = OpenAlexClient(client=SafeHttpClient(allowed_hosts={"api.openalex.org"}),
                                   api_key=key or None).find_sources(args.find_openalex)
        except DiscoveryUnavailable as exc:
            _emit({"status": "configuration_required", "error_code": "configuration_required",
                   "message": f"{exc}; run arp config setup openalex"})
            return 78
        except (RateLimited, NetworkTransient) as exc:
            _emit({"status": "error", "error_code": "network_transient", "message": str(exc)})
            return 75
        except NetworkConfigurationError:
            raise
        except (ValueError, OSError) as exc:
            _emit({"status": "error", "error_code": "invalid_input", "message": str(exc)})
            return 64
        _emit({"status": "complete", "query": args.find_openalex, "sources": found,
               "next_action": "Put the exact source ID of the venue series in the venue's "
                              "openalex_source list; check works counts per year after discovery."})
        return 0
    if args.command == "sources":
        from acquire_research_papers.source_catalog import describe_sources
        try:
            _emit(describe_sources(load_corpus_spec(args.spec) if args.spec else None))
            return 0
        except (ValueError, OSError, SpecValidationError) as exc:
            _emit({"status": "error", "error_code": "invalid_input", "message": str(exc)})
            return 64
    if args.command == "schema":
        from acquire_research_papers.schema_resources import schema
        try:
            _emit(schema(args.name))
            return 0
        except ValueError as exc:
            _emit({"status": "error", "message": str(exc)})
            return 78
    if args.command in {"config", "credentials"} and args.config_mode != "status":
        try:
            payload = configuration_commands.dispatch(args)
            if payload is None:
                raise ValueError(f"unsupported {args.command} command: {args.config_mode}")
            _emit(payload)
            return 0
        except (ValueError, OSError, IeeeBridgeError, NetworkTransient,
                MetadataMismatch, BibMissing, InvalidPdfError) as exc:
            phase = getattr(exc, "phase", "configuration")
            retryable = (isinstance(exc, NetworkTransient) or
                         isinstance(exc, configuration_commands.IeeeDiagnosticError) and exc.retryable)
            code = ("network_transient" if retryable else
                    "access_required" if _is_ieee_access_phase(phase) else "configuration_error")
            payload = {"status": "error", "error_code": code, "phase": phase, "message": str(exc)}
            if isinstance(exc, configuration_commands.IeeeDiagnosticError):
                payload["diagnostics"] = exc.diagnostics
                payload["next_actions"] = exc.next_actions
            _emit(payload)
            return 75 if code == "network_transient" else 69 if code == "access_required" else 78
    if args.command in {"config", "credentials"} and args.config_mode == "status":
        try:
            paths = configuration_commands.runtime_paths()
            manager = configuration_commands.credential_manager(paths, env_file=args.env_file)
            status: dict[str, Any] = dict(
                credential_status() if credential_status else manager.status())
            store = configuration_commands.store_for(paths, manager=manager)
            if store.active():
                status["ieee"] = True
            if args.details:
                status["ieee_details"] = store.details()
                status["configuration"] = {"backend": manager.backend,
                    "env_file": str(manager.env_file), "remote_services_verified": False,
                    "api_sources": {key: "environment" if name in manager.environ else manager.backend
                        for key, name in API_KEYS.items()},
                    # Whether Crossref requests carry the user's own polite-pool address.
                    "crossref_contact_email": bool(configuration_commands.contact_email(paths))}
            _emit(status)
            return 0
        except (CredentialStatusError, ValueError, OSError) as exc:
            _emit(
                {
                    "status": "error",
                    "error_code": "contract_error",
                    "message": str(exc),
                }
            )
            return 78
    if args.command == "library" or (args.command == "discover" and args.discover_mode == "author"):
        from acquire_research_papers import library_cli
        try:
            library_app = application
            if (args.command == "library" and args.library_mode == "update"
                    and not args.preview and not args.verify_only and args.watch is None and library_app is None):
                library_app = Application.default(load_discovery_api_keys=False, env_file=args.env_file)
            result = library_cli.dispatch(args, application=library_app)
            if result is None:
                raise ValueError(f"unsupported {args.command} command")
            _emit(result)
            return 78 if result.get("status") == "failed" else 0
        except NetworkConfigurationError:
            raise
        except (ValueError, OSError, KeyError, TypeError) as exc:
            _emit({"status": "error", "error_code": "invalid_input", "message": str(exc)})
            return 64
        finally:
            if application is None and isinstance(library_app, Application):
                library_app.registry.close()
    discovery_progress = (
        _stderr_discovery_progress if bool(getattr(args, "progress", False)) else None
    )
    try:
        app = application or Application.default(
            accept_ieee_attribute_release=bool(
                getattr(args, "accept_ieee_attribute_release", True)
            ),
            discovery_progress=discovery_progress,
            load_discovery_api_keys=(args.command == "discover"),
            ieee_profile=getattr(args, "ieee_profile", None),
            env_file=args.env_file,
        )
    except (ApiKeyLoadError, ValueError) as exc:
        _emit(
            {
                "status": "error",
                "error_code": "configuration_error",
                "message": str(exc),
            }
        )
        return 78
    try:
        if args.command == "fetch" and args.input_file is not None:
            def fetch_progress(event: dict[str, Any]) -> None:
                print(json.dumps(event, ensure_ascii=False, sort_keys=True), file=sys.stderr,
                      flush=True)

            _emit(app.fetch_list(args.input_file, args.output, layout=args.layout,
                                 progress=fetch_progress))
            return 0
        if args.command == "fetch":
            result = app.fetch(args.input, args.output, layout=args.layout)
            _emit(
                {
                    "status": result.status,
                    "pdf": str(result.pdf),
                    "bibtex": str(result.bibtex),
                    "provenance": str(result.provenance),
                }
            )
            return 0
        if args.command == "manual-fetch" and args.queue:
            if args.selection is None or any(
                value is not None for value in (args.key, args.input, args.pdf, args.bibtex)
            ):
                raise AmbiguousInput(
                    "manual-fetch --queue requires --selection and accepts no --key, --input, "
                    "--pdf, or --bibtex"
                )
            if args.from_folder is not None and args.watch is not None:
                raise AmbiguousInput("--from and --watch cannot be combined")
            if args.open_all and (args.from_folder is not None or args.no_open):
                raise AmbiguousInput("--open-all opens pages while watching; it cannot be "
                                     "combined with --from or --no-open")

            def progress(line: str) -> None:
                print(line, file=sys.stderr, flush=True)

            _emit(
                app.manual_fetch_queue(
                    args.selection,
                    args.output,
                    watch=args.watch,
                    from_folder=args.from_folder,
                    timeout_seconds=args.timeout,
                    open_browser=not args.no_open,
                    progress=progress,
                    open_all=args.open_all,
                )
            )
            return 0
        if args.command == "manual-fetch":
            if args.from_folder is not None:
                raise AmbiguousInput("--from requires --queue")
            if args.open_all:
                raise AmbiguousInput("--open-all requires --queue")
            if (args.selection is None) != (args.key is None):
                raise AmbiguousInput(
                    "manual-fetch requires either --input or both --selection and --key"
                )
            single_mode = bool(args.input)
            selection_mode = bool(args.selection and args.key)
            if single_mode == selection_mode:
                raise AmbiguousInput(
                    "manual-fetch requires either --input or both --selection and --key"
                )
            if (args.pdf is None) != (args.bibtex is None):
                raise AmbiguousInput("--pdf and --bibtex must be supplied together")

            def notify(landing_url: str, watch: Path) -> None:
                print(
                    "Download the official PDF and raw BibTeX from "
                    f"{landing_url} into {watch}",
                    file=sys.stderr,
                    flush=True,
                )

            if selection_mode:
                result = app.manual_fetch_selected(
                    args.selection,
                    args.key,
                    args.output,
                    watch=args.watch,
                    timeout_seconds=args.timeout,
                    open_browser=not args.no_open,
                    pdf=args.pdf,
                    bibtex=args.bibtex,
                    notifier=notify,
                )
            else:
                result = app.manual_fetch(
                    args.input,
                    args.output,
                    watch=args.watch,
                    timeout_seconds=args.timeout,
                    open_browser=not args.no_open,
                    pdf=args.pdf,
                    bibtex=args.bibtex,
                    notifier=notify,
                )
            _emit(
                {
                    "status": result.status,
                    "pdf": str(result.pdf),
                    "bibtex": str(result.bibtex),
                    "provenance": str(result.provenance),
                }
            )
            return 0
        if args.command == "export-md":
            result, output, markdown = app.export_markdown(args.pdf, args.output)
            _emit(
                {
                    "status": "exported",
                    "mode": result.mode,
                    "output": str(output),
                    "markdown": str(markdown),
                }
            )
            return 0
        if args.command == "status":
            _emit({"paper_id": args.paper_id, "status": app.registry.status(args.paper_id).value})
            return 0
        if args.command == "discover" and args.discover_mode == "corpus":
            if app.corpus_discovery is None:
                raise AmbiguousInput("corpus discovery is not configured")
            try:
                destination = ensure_outside_repository(args.output, app.repository_root)
                with _research_context(app.paths, destination).lock():
                    result = app.corpus_discovery.run(load_corpus_spec(args.spec), destination)
            except ValueError as exc:
                raise AmbiguousInput(str(exc)) from exc
            _emit(
                {
                    "status": result.status,
                    "candidates": str(result.candidates_path),
                    "evidence_packets": str(result.evidence_path),
                    "pending_metadata": str(result.pending_metadata_path) if result.pending_metadata_path else None,
                    "coverage": str(result.coverage_path),
                    "request": str(result.request_path),
                    "discovery_errors": str(result.diagnostics_path),
                    "manifest": str(result.manifest_path),
                    "reviewable": result.reviewable,
                    "pending_metadata_count": result.pending_metadata,
                    "hard_gate_failed": result.hard_gate_failed,
                    "coverage_incomplete": result.coverage_incomplete,
                    "coverage_warnings": len(result.coverage_warnings),
                    "next_actions": _corpus_discovery_next_actions(
                        result, app.missing_discovery_keys),
                }
            )
            return 0
        if args.command == "discover" and args.discover_mode == "research":
            if app.research_workflow is None:
                raise AmbiguousInput("research discovery is not configured")
            try:
                parent = (ensure_outside_repository(args.extend, app.repository_root)
                          if args.extend else None)
                output = args.output
                if output is None:
                    if parent is None:
                        raise ValueError("discover research requires --output or --extend")
                    output = parent / "follow-ups" / uuid.uuid4().hex
                    if output.resolve().parent.parent != parent:
                        raise ValueError("follow-ups must stay inside the research run")
                destination = ensure_outside_repository(output, app.repository_root)
                with _research_context(app.paths, destination).lock():
                    result = app.research_workflow.run(
                        load_research_brief(args.brief), destination, extend=parent
                    )
            except ValueError as exc:
                raise AmbiguousInput(str(exc)) from exc
            _emit(
                {
                    "status": result.status,
                    "query_passes": result.query_passes,
                    **({"follow_up": result.follow_up} if result.follow_up else {}),
                    "manifest": str(result.delivery.manifest) if result.delivery.manifest else None,
                    "pending_review": str(result.delivery.pending_review) if result.delivery.pending_review else None,
                    "evidence_map": str(result.delivery.evidence_map) if result.delivery.evidence_map else None,
                    "nearest_work_matrix": str(result.delivery.nearest_work_matrix) if result.delivery.nearest_work_matrix else None,
                    "gap_analysis": str(result.delivery.gap_analysis) if result.delivery.gap_analysis else None,
                    "research_plan": str(result.delivery.research_plan),
                    "candidates": str(result.delivery.candidates_snapshot),
                    "citation_graph": str(result.delivery.citation_graph),
                    "search_saturation": str(result.delivery.search_saturation)
                    if result.delivery.search_saturation else None,
                    "saturation_signals": result.saturation_signals,
                    "next_actions": result.next_actions,
                    "run_manifest": str(result.delivery.run_manifest),
                    "claim_coverage": str(result.delivery.claim_coverage) if result.delivery.claim_coverage else None,
                }
            )
            return 0
        if args.command == "review" and args.review_mode == "template":
            try:
                run_root = ensure_outside_repository(args.run, app.repository_root)
                output = ensure_outside_repository(args.output, app.repository_root)
                with _research_context(app.paths, run_root).lock():
                    _emit(write_review_template(run_root, output, reviewer=args.reviewer,
                                                rule_version=args.rule_version, model=args.model))
            except ValueError as exc:
                raise AmbiguousInput(str(exc)) from exc
            return 0
        if args.command == "review" and args.review_mode == "corpus":
            try:
                run_root = ensure_outside_repository(args.run, app.repository_root)
                with _research_context(app.paths, run_root).lock():
                    result = CorpusReviewWorkflow().run(run_root, args.decisions)
            except ValueError as exc:
                raise AmbiguousInput(str(exc)) from exc
            _emit(
                {
                    "status": result.status,
                    "reviewed_candidates": str(result.reviewed_path),
                    "pending_review": str(result.pending_review_path),
                    "selected_papers": str(result.selected_path),
                    "selection_manifest": str(result.selection_manifest_path),
                    "manifest": str(result.manifest_path),
                    "accepted": result.accepted,
                    "rejected": result.rejected,
                    "pending": result.pending,
                    "ready_unreviewed": result.ready_unreviewed,
                    "review_completion": result.review_completion,
                    "selected": result.selected,
                    "shortfall_classes": list(result.shortfall_classes),
                    "quota_shortfalls": list(result.quota_shortfalls),
                }
            )
            return 0
        if args.command == "review" and args.review_mode == "research":
            try:
                run_root = ensure_outside_repository(args.run, app.repository_root)
                with _research_context(app.paths, run_root).lock():
                    result = ResearchReviewWorkflow().run(run_root, args.decisions)
            except ValueError as exc:
                raise AmbiguousInput(str(exc)) from exc
            _emit(
                {
                    "status": result.status,
                    "manifest": str(result.manifest_path),
                    "reviewed": str(result.reviewed_path),
                    "pending_review": str(result.pending_path) if result.pending_path else None,
                    "selection_manifest": (
                        str(result.selection_manifest_path)
                        if result.selection_manifest_path
                        else None
                    ),
                    "included": result.included,
                    "excluded": result.excluded,
                    "pending": result.pending,
                }
            )
            return 0
        if args.command == "acquire" and args.acquire_mode == "corpus":
            if app.corpus_acquisition is None:
                raise AmbiguousInput("corpus acquisition is not configured")
            destination = ensure_outside_repository(args.output, app.repository_root)
            try:
                result = app.corpus_acquisition.run(
                    args.selection,
                    destination,
                    reuse_from=args.reuse_from,
                    reuse_selection=args.reuse_selection,
                    deferred_hosts=args.defer_host,
                    retry_manual=args.retry_manual,
                    parallel_hosts=args.parallel_hosts,
                )
            except ValueError as exc:
                raise AmbiguousInput(str(exc)) from exc
            _emit(
                {
                    "status": result.status,
                    "acquisition_manifest": str(result.acquisition_path),
                    "manual_download": str(result.manual_download_path) if result.manual_download_path else None,
                    "manual_download_page": str(result.manual_page_path) if result.manual_page_path else None,
                    "retryable_downloads": str(result.retryable_path) if result.retryable_path else None,
                    "paper_manifest": str(result.paper_manifest_path),
                    "manifest": str(result.manifest_path),
                    "total": result.total,
                    "reused_from_prior": result.reused_from_prior,
                    "delivered": result.delivered,
                    "manual_required": result.manual_required,
                    "retryable": result.retryable,
                    **({"next_retry_at": result.next_retry_at} if result.next_retry_at else {}),
                    "contract_error": result.contract_error,
                    "not_retried": result.not_retried,
                    "complete": result.complete,
                }
            )
            return 0
        if args.command == "acquire" and args.acquire_mode == "research":
            if app.research_fulltext is None:
                raise AmbiguousInput("research full-text acquisition is not configured")
            try:
                run_root = ensure_outside_repository(args.run, app.repository_root)
                with _research_context(app.paths, run_root).lock():
                    result = app.research_fulltext.run(
                        run_root,
                        deferred_hosts=args.defer_host,
                        retry_manual=args.retry_manual,
                        parallel_hosts=args.parallel_hosts,
                    )
            except ValueError as exc:
                raise AmbiguousInput(str(exc)) from exc
            _emit(
                {
                    "status": result.status,
                    "full_text_manifest": str(result.full_text_manifest),
                    "manifest": str(result.manifest_path),
                    "acquisition_manifest": str(result.acquisition.manifest_path),
                    "manual_download": str(result.acquisition.manual_download_path) if result.acquisition.manual_download_path else None,
                    "manual_download_page": str(result.acquisition.manual_page_path) if result.acquisition.manual_page_path else None,
                    "parsed": result.parsed,
                    "pending": result.pending,
                    "acquisition_pending": result.acquisition_pending,
                    "parsing_pending": result.parsing_pending,
                    "not_retried": result.acquisition.not_retried,
                    **({"next_retry_at": result.acquisition.next_retry_at}
                       if result.acquisition.next_retry_at else {}),
                }
            )
            return 0
        if args.command == "evidence" and args.evidence_mode == "research":
            try:
                run_root = ensure_outside_repository(args.run, app.repository_root)
                with _research_context(app.paths, run_root).lock():
                    result = ResearchEvidenceWorkflow().run(
                        run_root, args.records, export_csv=args.export_csv
                    )
            except ValueError as exc:
                raise AmbiguousInput(str(exc)) from exc
            _emit(
                {
                    "status": result.status,
                    "manifest": str(result.manifest_path),
                    "validated_reviews": str(result.reviewed_path),
                    "pending_review": str(result.pending_path) if result.pending_path else None,
                    "evidence_map": str(result.evidence_map) if result.evidence_map else None,
                    "nearest_work_matrix": str(result.nearest_work_matrix) if result.nearest_work_matrix else None,
                    "gap_analysis": str(result.gap_analysis) if result.gap_analysis else None,
                    "claim_coverage": str(result.claim_coverage) if result.claim_coverage else None,
                    "reviewed": result.reviewed,
                    "pending": result.pending,
                    "evidence_records": result.evidence_records,
                    "report": str(result.report) if result.report else None,
                    "papers": str(result.papers) if result.papers else None,
                }
            )
            return 0
        if args.command == "resume":
            raise AmbiguousInput(f"{args.command} requires a task produced by discover")
        parser.print_help()
        return 0
    except UnsupportedPublisher as exc:
        _emit({"status": "error", **failure_outcome(exc)})
        return EXIT_CODES["unsupported_adapter"]
    except (AmbiguousInput, SpecValidationError) as exc:
        _emit({"status": "error", "error_code": "invalid_input", "message": str(exc)})
        return 64
    except AccessRequired as exc:
        _emit({"status": "error", "error_code": "access_required", "message": str(exc)})
        return 69
    except ElsevierApiError as exc:
        if exc.phase == "reference":
            error_code, exit_code = "invalid_input", 64
        elif exc.phase in {"api-key", "entitlement"}:
            error_code, exit_code = "access_required", 69
        else:
            error_code, exit_code = "contract_error", 78
        _emit({"status": "error", "error_code": error_code, "message": str(exc)})
        return exit_code
    except (ManualDownloadTimeout, ManualBrowserOpenError) as exc:
        _emit({"status": "error", "error_code": "manual_handoff_required", "message": str(exc)})
        return 69
    except IeeeBridgeError as exc:
        outcome = public_outcome(failure_outcome(exc))
        _emit({"status": "error", **outcome})
        return EXIT_CODES[str(outcome["error_code"])]
    except RateLimited as exc:
        _emit({"status": "error", **public_outcome(failure_outcome(exc))})
        return 75
    except MineruRateLimited as exc:
        _emit({"status": "error", "error_code": "rate_limited", "message": str(exc)})
        return 75
    except NetworkTransient as exc:
        _emit({"status": "error", "error_code": "network_transient", "message": str(exc)})
        return 75
    except (HttpStatusError, httpx.TransportError) as exc:
        outcome = failure_outcome(exc)
        _emit({"status": "error", **outcome})
        return EXIT_CODES[str(outcome["error_code"])]
    except (
        PageContractChanged,
        MetadataMismatch,
        BibMissing,
        InvalidPdfError,
        MineruExtractionError,
        ManualDownloadAmbiguous,
        ManualSourceChanged,
        PdfIdentityMismatch,
        UnicodeError,
        OSError,
    ) as exc:
        _emit({"status": "error", "error_code": "contract_error", "message": str(exc)})
        return 78
    finally:
        if application is None and isinstance(app, Application):
            app.registry.close()


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(argv)
