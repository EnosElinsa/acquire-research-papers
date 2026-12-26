"""Thin capability commands. Offline operations do not construct browser services."""
from __future__ import annotations

import csv
from collections.abc import Sequence
from dataclasses import asdict, replace
import io
import json
import math
import os
from pathlib import Path

from acquire_research_papers.artifacts import atomic_write_bytes, sanitize_artifact_value, sha256_file
from acquire_research_papers.capabilities import (
    OperationResult, compare_collections, freeze_selection, merge_collection,
    metadata_snapshots, resolve_identity, validate_reviews, verify_local_pair,
)
from acquire_research_papers.credentials import ApiKeyLoadError
from acquire_research_papers.contracts import validate_contract
from acquire_research_papers.discovery.contracts import (
    CandidateMetadata, CoverageSlice, DiscoveryRequest, QueryFilters,
)
from acquire_research_papers.discovery.coordinator import candidate_identity
from acquire_research_papers.discovery.providers import matches_query_filters, query_filters
from acquire_research_papers.discovery.ranking import rank
from acquire_research_papers.discovery.venue_presets import apply_presets, find_preset
from acquire_research_papers.mineru import (
    MineruCache, MineruCliRunner, MineruExtractionError, MineruRateLimited,
)
from acquire_research_papers.paths import ensure_outside_repository, resolve_path
from acquire_research_papers.run_context import LOCK_FILE, RunContext, content_hash


def _output_options(command):
    command.add_argument("--output", type=Path, required=True)
    command.add_argument("--run", type=Path)


def reuse_options(command) -> None:
    command.add_argument("--preview", action="store_true",
                         help="show the per-paper acquisition decisions offline without changing the output")
    command.add_argument("--library-plan", type=Path, metavar="PLAN",
                         help="with --preview, compare selected DOIs to a library file plan")
    command.add_argument("--reuse-from", type=Path, metavar="DIR",
                         help="copy verified pairs from a finished acquisition into a separate output")
    command.add_argument("--reuse-selection", type=Path, metavar="MANIFEST",
                         help="original frozen selection manifest for --reuse-from")


def register(subparsers, *, discover_modes, review_modes, evidence_modes, acquire_modes):
    metadata = subparsers.add_parser("metadata", help="resolve identities or enrich records independently")
    modes = metadata.add_subparsers(dest="metadata_mode", required=True)
    for mode in ("resolve", "enrich"):
        command = modes.add_parser(mode)
        command.add_argument("--input", required=True)
        _output_options(command)
    collection = subparsers.add_parser("collection", help="exact identity merge and set comparison")
    modes = collection.add_subparsers(dest="collection_mode", required=True)
    for mode in ("merge", "compare"):
        command = modes.add_parser(mode)
        command.add_argument("--left", type=Path, required=True)
        command.add_argument("--right", type=Path, required=True)
        _output_options(command)
    verify = subparsers.add_parser("verify", help="verify existing PDF/BibTeX without fetching")
    verify.add_argument("--pdf", type=Path, required=True)
    verify.add_argument("--bibtex", type=Path, required=True)
    verify.add_argument("--expected", type=Path, required=True)
    _output_options(verify)
    parse = subparsers.add_parser("parse", help="parse a local PDF into the internal cache")
    parse.add_argument("--pdf", type=Path, required=True)
    _output_options(parse)
    selection = subparsers.add_parser("selection", help="freeze an explicitly reviewed set")
    modes = selection.add_subparsers(dest="selection_mode", required=True)
    freeze = modes.add_parser("freeze")
    freeze.add_argument("--records", type=Path, required=True)
    freeze.add_argument("--decisions", type=Path, required=True)
    freeze.add_argument("--policy", choices=["identity", "relevance"], default="relevance")
    freeze.add_argument("--maximum", type=int)
    freeze.add_argument("--run", type=Path, required=True)
    review = review_modes.add_parser("import", help="validate identity or relevance decisions")
    review.add_argument("--records", type=Path, required=True)
    review.add_argument("--decisions", type=Path, required=True)
    review.add_argument("--policy", choices=["identity", "relevance"], required=True)
    _output_options(review)
    discover = discover_modes.add_parser(
        "candidates", help="search for candidate papers by topic without selecting or acquiring")
    discover.add_argument("--query", required=True, action="append",
                          help="keyword search terms (repeatable; each runs as its own search)")
    discover.add_argument("--venue", action="append", default=[],
                          help="limit results to this venue (repeatable, e.g. T-RO). With "
                               "--year also enumerate each requested venue and year")
    discover.add_argument("--year", type=int, action="append", default=[])
    discover.add_argument("--maximum", type=int, default=100,
                          help="results per search and source (Semantic Scholar: at most 100)")
    discover.add_argument("--type", action="append", default=[], choices=["review"],
                          help="keep only reviews: the source classifies the work as a review, "
                               "or its title names a survey, review, overview, tutorial, or "
                               "state of the art")
    discover.add_argument("--doi-prefix", action="append", default=[], metavar="PREFIX",
                          help="keep only DOIs under this prefix, e.g. 10.1109 for IEEE "
                               "(repeatable)")
    discover.add_argument("--issn", action="append", default=[],
                          help="search only these journals (repeatable); Semantic Scholar has "
                               "no ISSN filter, searches preset journals by name, and skips "
                               "other ISSNs")
    discover.add_argument("--preset", action="append", default=[],
                          help="search only this journal preset's ISSNs, e.g. T-RO or ieee-ral "
                               "(repeatable; arp sources lists the presets)")
    discover.add_argument("--title-term", action="append", default=[], metavar="TERM",
                          help="the title must contain this term (repeatable, all required); "
                               "'a|b' accepts either")
    discover.add_argument("--progress", action="store_true",
                          help="emit discovery progress as JSON lines on stderr")
    discover.add_argument("--provider-timeout", type=float, default=180.0, metavar="SECONDS",
                          help="give up on a source after this long and continue with the "
                               "others (default 180)")
    discover.add_argument("--keep-unmatched", action="store_true",
                          help="keep candidates whose title and abstract hold none of the "
                               "query's topic words (dropped by default)")
    discover.add_argument("--fresh", action="store_true",
                          help="search every source again instead of keeping the results of "
                               "an earlier run of the same search in --output")
    _output_options(discover)
    evidence = evidence_modes.add_parser("validate", help="validate excerpts against one exact parse")
    evidence.add_argument("--parse-result", type=Path, required=True)
    evidence.add_argument("--records", type=Path, required=True)
    _output_options(evidence)
    acquire = acquire_modes.add_parser("selection", help="acquire a generic frozen selection")
    reuse_options(acquire)
    acquire.add_argument("--selection", type=Path, required=True)
    acquire.add_argument("--defer-host", action="append", default=[])
    acquire.add_argument("--retry-manual", action="store_true",
                         help="request again papers whose access was refused in an earlier run")
    acquire.add_argument("--parallel-hosts", type=int,
                         help="publisher hosts contacted at the same time (default 4)")
    acquire.add_argument("--ieee-profile")
    _output_options(acquire)
    export = subparsers.add_parser("export", help="export records as JSON, CSV or Markdown")
    export.add_argument("--input", type=Path, required=True)
    export.add_argument("--format", choices=["json", "csv", "markdown"], required=True)
    _output_options(export)
    compare = subparsers.add_parser("compare", help="compare saved research snapshots offline")
    modes = compare.add_subparsers(dest="compare_mode", required=True)
    research = modes.add_parser("research", help="compare consecutive --extend snapshots")
    research.add_argument("--labels", type=Path, metavar="FILE",
                          help="evaluate rankings against independent research labels (JSON)")
    research.add_argument("--include-review", action="store_true",
                          help="verify reviews and compare query contributions to frozen selections")
    research.add_argument("--run", type=Path, dest="runs", action="append", required=True,
                          metavar="RUN", help="repeat for each snapshot, oldest first (at least two)")
    run = subparsers.add_parser("run", help="inspect a lightweight capability run")
    modes = run.add_subparsers(dest="run_mode", required=True)
    status = modes.add_parser("status")
    status.add_argument("--run", type=Path, required=True)


def handles(args) -> bool:
    return (args.command in {"compare", "metadata", "collection", "verify", "parse",
                             "selection", "run", "export"}
        or (args.command == "review" and args.review_mode == "import")
        or (args.command == "discover" and args.discover_mode == "candidates")
        or (args.command == "evidence" and args.evidence_mode == "validate")
        or (args.command == "acquire" and args.acquire_mode == "selection"))


def read_value(path: Path):
    try:
        text = path.read_text(encoding="utf-8-sig")
        if path.suffix.casefold() == ".jsonl":
            return [json.loads(line) for line in text.split("\n") if line.strip()]
        return json.loads(text)
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError(f"invalid JSON records file: {path}") from None


def evidence_inputs(path: Path) -> tuple[Path, ...]:
    """Protect even a partially populated parse report's source files."""
    value = read_value(path)
    if not isinstance(value, dict):
        return ()
    return tuple(Path(value[key]) for key in ("pdf", "markdown")
                 if isinstance(value.get(key), str) and value[key].strip())


def read_records(path: Path) -> list[dict]:
    value = read_value(path)
    if isinstance(value, dict):
        value = value.get("records", value.get("papers"))
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError("records input must contain an array of objects or JSON Lines")
    return value


def _write(path: Path, value) -> None:
    atomic_write_bytes(path, (json.dumps(sanitize_artifact_value(value), ensure_ascii=False, indent=2,
                                        sort_keys=True) + "\n").encode("utf-8"))


def request_for(query: str | Sequence[str], *, venues=(), years=(), maximum=100,
                filters: QueryFilters | None = None) -> DiscoveryRequest:
    values = [query] if isinstance(query, str) else query
    queries = list(dict.fromkeys(value.strip() for value in values if value.strip()))
    if not queries:
        raise ValueError("--query must not be empty")
    if maximum < 1 or any(year < 1000 or year > 9999 for year in years):
        raise ValueError("maximum must be positive and years must have four digits")
    # A venue named by a preset's short name ("T-RO", "TMC") gets the preset's identifiers.
    spec = apply_presets({"name": queries[0], "target": {"minimum": 0, "maximum": maximum},
        "scope": {"venues": [{"name": v} for v in venues], "years": {"include": list(years)},
                  "topics": {"include": queries}}})
    request = DiscoveryRequest.from_spec(spec)
    return replace(request, query_filters=filters) if filters is not None else request


def _previous_candidates(
    output: Path | None, fingerprint: str,
) -> tuple[tuple[CandidateMetadata, ...], frozenset[str], tuple[CoverageSlice, ...]] | None:
    """The records and finished sources of an earlier run of the same search, if any."""
    if output is None or not output.is_file():
        return None
    try:
        payload = json.loads(output.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("search_fingerprint") != fingerprint:
            return None
        if not isinstance(payload["records"], list):
            return None
        records = tuple(CandidateMetadata.from_dict(record) for record in payload["records"])
        labels = payload.get("completed_sources", [])
        if not isinstance(labels, list) or not all(isinstance(s, str) for s in labels):
            return None
        completed = frozenset(labels)
        coverage = tuple(CoverageSlice(**item) for item in payload.get("coverage", ()))
        if any(not isinstance(item.venue, str) or not isinstance(item.provider_id, str)
               or type(item.year) is not int for item in coverage):
            return None
        return records, completed, tuple(item for item in coverage
                                         if item.state == "complete" and item.label in completed)
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, AttributeError):
        return None  # an unreadable earlier output is searched again from scratch


def preset_issns(values: Sequence[str]) -> list[str]:
    """The ISSNs of each named journal preset (ID, short name, name, or alias)."""
    issns: list[str] = []
    for value in values:
        preset = find_preset(value)
        if preset is None:
            raise ValueError(f"unknown --preset {value}; arp sources lists the presets")
        if not preset.issn:
            raise ValueError(f"preset {preset.id} has no ISSN to search within; use --venue "
                             f"{preset.short_name} to list its papers instead")
        issns.extend(preset.issn)
    return issns


def validate_fulltext(parse_result: dict, decisions: list[dict]) -> dict:
    from acquire_research_papers.review_contracts import review_metadata
    from acquire_research_papers.research.evidence import EvidenceRecord
    for kind, key in (("pdf", "full_text_sha256"), ("markdown", "markdown_sha256")):
        if sha256_file(Path(parse_result[kind])) != parse_result[key]:
            raise ValueError("full-text artifact hash mismatch")
    markdown = " ".join(Path(parse_result["markdown"]).read_text(encoding="utf-8").split())
    records = []
    for decision in decisions:
        validate_contract(decision, "capability-evidence-review.schema.json")
        review_metadata(decision)
        if any(decision.get(key) != parse_result[key]
               for key in ("full_text_sha256", "markdown_sha256")):
            raise ValueError("evidence review hash mismatch")
        for item in decision.get("records", []):
            record = EvidenceRecord(**item).validate()
            if record.paper_id != parse_result.get("paper_id", "sha256:" + parse_result["full_text_sha256"]):
                raise ValueError("evidence paper_id does not match the exact parsed document")
            if record.read_scope != "full-text" or not record.excerpt.strip() or " ".join(
                    record.excerpt.split()) not in markdown:
                raise ValueError("evidence excerpt is absent from the exact full text")
            records.append(record.to_dict())
    claims = sorted({r["claim_id"] for r in records})
    coverage = [{"claim_id": claim, "evidence_count": sum(r["claim_id"] == claim for r in records),
                 "paper_id": parse_result.get("paper_id", "sha256:" + parse_result["full_text_sha256"]),
                 "full_text_sha256": parse_result["full_text_sha256"],
                 "read_scope": "full-text"} for claim in claims]
    return {"records": records, "coverage": coverage, "reviews": decisions,
            "completed": len(decisions), "pending": 0,
            "source_trust": parse_result.get("source_trust", "user-supplied")}


def _export(records: list[dict], format: str) -> bytes:
    if format == "json":
        return (json.dumps(records, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    columns = sorted({key for record in records for key in record})
    def cell(value):
        return json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else (
            "" if value is None else str(value))
    if format == "csv":
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows([[cell(row.get(key)) for key in columns] for row in records])
        return stream.getvalue().encode("utf-8-sig")
    def row(values):
        return "| " + " | ".join(cell(v).replace("|", "\\|").replace("\n", "<br>")
                                  for v in values) + " |\n"
    return (row(columns) + row(["---"] * len(columns))
            + "".join(row([r.get(k) for k in columns]) for r in records)).encode("utf-8")


def _check_paths(args, paths, inputs: list[Path], output: Path | None, run: Path | None) -> None:
    """Reject collisions before the first run lock or output write."""
    protected = [*inputs, paths.registry, paths.config_paths.settings, paths.config_paths.env_file]
    env_file = args.env_file or os.environ.get("ARP_ENV_FILE")
    if env_file:
        protected.append(Path(env_file).expanduser())

    def reserve(path: Path, option: str) -> None:
        target = resolve_path(path)
        for source in protected:
            if target == resolve_path(source) or (
                target.is_file() and source.is_file() and target.samefile(source)
            ):
                raise ValueError(f"{option} must not replace an input, configuration or run file")
        protected.append(target)

    if run is not None:
        for name in (LOCK_FILE, "run-context.json"):
            reserve(run / name, "--run")
        if args.command == "selection":
            for name in ("selection-manifest.json", "selected-papers.jsonl"):
                reserve(run / name, "--run")
    if output is None:
        return
    if args.command == "acquire":
        # Acquisition writes several files inside a directory which may itself be --run.
        for name in ("selection-binding.json", "delivery-manifest.json", "acquisition-manifest.jsonl",
                     "manual-download.csv", "manual-download.html", "retryable-downloads.csv",
                     "paper-manifest.csv"):
            reserve(output / name, "--output")
    else:
        if output.is_dir() or output == run:
            raise ValueError("--output must name a file, not a directory")
        reserve(output, "--output")


def dispatch(args, *, application=None) -> dict:
    if args.command == "compare":
        from acquire_research_papers.research.comparison import compare_research
        return compare_research(args.runs, include_review=args.include_review, labels_path=args.labels)

    from acquire_research_papers import configuration_commands as config
    from acquire_research_papers.cli import Application
    paths = application.paths if application else config.runtime_paths()
    repository = application.repository_root if application else Path(__file__).resolve().parents[2]
    if args.command == "run":
        if not (args.run / "run-context.json").exists():
            from acquire_research_papers.legacy_runs import status
            return status(args.run)
        return RunContext(args.run).status()
    output = getattr(args, "output", None)
    if output:
        output = ensure_outside_repository(output, repository)
    run = ensure_outside_repository(args.run, repository) if args.run else None
    inputs = [value for name, value in vars(args).items() if isinstance(value, Path)
              and name not in {"run", "output", "env_file", "result_file", "reuse_from"}]
    if args.command == "metadata" and args.metadata_mode == "enrich":
        inputs.append(Path(args.input))
    identity_path = None
    if (args.command == "metadata" and args.metadata_mode == "resolve"
            and not args.input.startswith(("http://", "https://", "10."))):
        record_path = Path(args.input)
        if record_path.is_file():
            identity_path = record_path
            inputs.append(record_path)
    if args.command == "evidence":
        documents = evidence_inputs(args.parse_result)
        if len(documents) != 2:
            raise ValueError("parse result must identify a PDF and Markdown file")
        inputs.extend(documents)
    if args.command == "parse" and output is not None:
        cache_root = getattr(getattr(application, "mineru_cache", None), "root", paths.cache)
        if resolve_path(output).is_relative_to(resolve_path(cache_root)):
            raise ValueError("--output must stay outside the parser cache")
    if args.command == "acquire":
        from acquire_research_papers.selection import SelectionStore
        # Validate frozen contents even when a prior successful step is reusable.
        selection = SelectionStore.load(args.selection)
        inputs.append(selection.selected_path)
        if args.reuse_from is not None and run is not None:
            from acquire_research_papers.acquisition.corpus import load_prior_delivery
            prior = load_prior_delivery(selection, args.reuse_from, args.reuse_selection,
                                        inputs_only=True)
            inputs.extend(prior.inputs())
    _check_paths(args, paths, inputs, output, run)
    # Options that change how a command reports, not what it computes, stay out of the
    # run fingerprint, so adding them to a rerun still resumes the same step.
    parameters = {name: str(value.resolve()) if isinstance(value, Path) else value
                  for name, value in vars(args).items()
                  if name not in {"env_file", "result_file", "progress", "fresh", "preview", "library_plan"}
                  and not (name in {"reuse_from", "reuse_selection"} and value is None)}
    if args.command == "discover" and (args.venue or args.issn or args.preset):
        # Older outputs and --run steps can contain unfiltered records, or a
        # completed search that did not send the requested journal restriction.
        parameters["venue_filter_version"] = 2

    owned: Application | None = None

    def app():
        nonlocal owned
        if application is not None:
            return application
        if owned is None:
            from acquire_research_papers.cli import _stderr_discovery_progress
            owned = Application.default(
                env_file=args.env_file, load_discovery_api_keys=True,
                ieee_profile=getattr(args, "ieee_profile", None),
                discovery_progress=(_stderr_discovery_progress if getattr(args, "progress", False)
                                    else None))
        return owned

    def operation(*, resume: bool):
        payload = {}
        if args.command == "metadata":
            if args.metadata_mode == "resolve":
                if identity_path is not None:
                    identity_record = read_value(identity_path)
                    if not isinstance(identity_record, dict):
                        raise ValueError("identity JSON input must contain one candidate object")
                    payload = resolve_identity(identity_record)
                else:
                    payload = resolve_identity(args.input)
            else:
                service = app().discovery_coordinator
                if service is None:
                    raise ValueError("metadata service is not configured")
                payload = metadata_snapshots(read_records(Path(args.input)), coordinator=service,
                                             request=request_for("metadata enrichment"))
        elif args.command == "collection":
            left, right = read_records(args.left), read_records(args.right)
            payload = (compare_collections(left, right) if args.collection_mode == "compare"
                       else merge_collection([*left, *right]))
        elif args.command == "verify":
            payload = verify_local_pair(args.pdf, args.bibtex, read_value(args.expected))
        elif args.command == "parse":
            cache = application.mineru_cache if application else MineruCache(paths.cache,
                runner=MineruCliRunner(token_provider=config.credential_manager(paths,
                    env_file=args.env_file).api_provider("mineru", "mineru.net")))
            if cache is None:
                raise ValueError("parser cache is not configured")
            parsed = cache.parse(args.pdf.resolve())
            pdf_hash = sha256_file(args.pdf)
            payload = {"pdf": str(args.pdf.resolve()), "markdown": str(parsed.markdown),
                       "paper_id": "sha256:" + pdf_hash,
                       "full_text_sha256": pdf_hash,
                       "markdown_sha256": sha256_file(parsed.markdown), "mode": parsed.mode,
                       "source_trust": "user-supplied", "official_acquisition_complete": False,
                       "outputs": [str(parsed.markdown)]}
        elif args.command == "selection":
            assert run is not None
            return freeze_selection(read_records(args.records), read_records(args.decisions), run,
                                    policy=args.policy, maximum=args.maximum)
        elif args.command == "review":
            rows = validate_reviews(read_records(args.records), read_records(args.decisions), policy=args.policy)
            reviewed = {r["identity"] for r in rows if r["decision"] != "pending"}
            outstanding = sorted({resolve_identity(r)["identity"] for r in read_records(args.records)
                                  if resolve_identity(r)["identity"]} - reviewed)
            payload = {"records": rows, "completed": len(reviewed), "pending": len(outstanding),
                       "status": "review_required" if outstanding else "complete",
                       "next_actions": [{"action": "review", "identity": key,
                                         "policy": args.policy} for key in outstanding]}
        elif args.command == "discover":
            from acquire_research_papers.research.workflow import ResearchDiscoverer, scope_request

            if not math.isfinite(args.provider_timeout) or args.provider_timeout <= 0:
                raise ValueError("--provider-timeout must be positive and finite")
            if any(not venue.strip() for venue in args.venue):
                raise ValueError("--venue must not be empty")
            journals = [*args.issn, *args.preset]
            issns = [*args.issn, *preset_issns(args.preset)]
            if not issns and args.venue:
                # Push a journal restriction upstream only if it covers every
                # requested venue. Mixed searches can also include conferences.
                issns = list(scope_request({"venues": args.venue}).query_filters.issns)
            filters = query_filters(publication_types=args.type, doi_prefixes=args.doi_prefix,
                                    issns=issns,
                                    title_terms=args.title_term)
            request = request_for(args.query, venues=args.venue, years=args.year,
                                  maximum=args.maximum, filters=filters)
            searched = {"queries": list(request.queries), "years": list(request.years),
                        "venues": list(args.venue), "maximum": args.maximum,
                        "keep_unmatched": args.keep_unmatched, **filters.to_dict()}
            if "venue_filter_version" in parameters:
                searched["venue_filter_version"] = parameters["venue_filter_version"]
                searched["journals"] = journals
            fingerprint = content_hash(searched)
            previous = _previous_candidates(output, fingerprint) if resume else None
            if previous is not None:
                # Same search into the same output: keep what earlier runs found and query
                # again only the sources that did not finish.
                request = request.with_completed_slices(previous[1]).with_seed_candidates(
                    previous[0]).with_seed_coverage(previous[2])
            service = app()
            coordinator = service.candidate_coordinator or service.discovery_coordinator
            if coordinator is None:
                raise ValueError("discovery service is not configured")
            batch = coordinator.discover(request, provider_timeout_seconds=args.provider_timeout,
                                         partial_on_interrupt=True, parallel_search=True)
            found = {candidate_identity(r): r for r in request.seed_candidates}
            found.update((candidate_identity(r), r) for r in batch.candidates)
            # Venue listings and merged records get the same checks as the keyword search.
            # Each option group is a union. When both are given, a paper must
            # satisfy both. Recheck merged metadata, including cached records.
            scopes = [{"venues": group} for group in (args.venue, journals) if group]
            filtered = [r for r in found.values() if matches_query_filters(r, request)
                        and all(ResearchDiscoverer.in_scope(r, scope) for scope in scopes)]
            records, unmatched = rank(filtered, request.queries,
                                      keep_unmatched=args.keep_unmatched,
                                      prefer_named_reviews="review" in filters.publication_types)
            # Abstract lookups are not kept as finished: they run again for new candidates.
            labels = request.completed_slices.union(batch.complete_slice_labels)
            completed_sources = sorted(
                label for label in labels if not label.endswith(":doi-batch")
                and not (":query:" in label and label.partition(":query:")[0] in labels))
            coverage = {r.label: r for r in (*request.seed_coverage, *batch.coverage)}
            payload = {"records": [r.to_dict() for r in records],
                "coverage": [asdict(r) for r in coverage.values()],
                "diagnostics": [asdict(r) for r in batch.diagnostics],
                "filters": {"queries": searched["queries"], "years": searched["years"],
                            **({"venues": searched["venues"]} if args.venue else {}),
                            **filters.to_dict()},
                "search_fingerprint": fingerprint,
                "completed_sources": completed_sources,
                "resumed": previous is not None,
                "dropped_unmatched": unmatched,
                "interrupted": batch.interrupted,
                "completed": len(records)}
            # A source that cannot apply a filter is a fact about the result, not a failure.
            failures = [r for r in batch.diagnostics if r.error_code != "filter_unsupported"]
            if batch.interrupted or failures or any(r.state != "complete" for r in batch.coverage):
                payload.update(status="partial", next_actions=[{"action": "resume",
                    "provider": r.provider_id, "reason": r.error_code,
                    "message": "rerun the same command with the same --output; finished "
                               "sources are kept"} for r in failures])
        elif args.command == "evidence":
            parse_result = read_value(args.parse_result)
            payload = validate_fulltext(parse_result, read_records(args.records))
        elif args.command == "acquire":
            assert output is not None
            result = app().corpus_acquisition.run(args.selection, output,
                                                  reuse_from=args.reuse_from,
                                                  reuse_selection=args.reuse_selection,
                                                  deferred_hosts=args.defer_host,
                                                  retry_manual=args.retry_manual,
                                                  parallel_hosts=args.parallel_hosts)
            rows = read_records(result.acquisition_path)
            states = {"delivered": "complete", "manual_required": "user_download",
                      "retryable": "retryable", "contract_error": "failed"}
            items = {r["selection_id"]: {"status": "rate_limited" if r.get("error_code") == "rate_limited"
                     else states[r["state"]], **({"retry_at": r["retry_at"]} if "retry_at" in r else {})}
                     for r in rows}
            artifacts = [result.acquisition_path, output / "selection-binding.json",
                         result.manual_download_path, result.manual_page_path,
                         result.retryable_path, result.paper_manifest_path, result.manifest_path]
            artifacts.extend(Path(r[k]) for r in rows if r["state"] == "delivered"
                             for k in ("pdf", "bibtex", "provenance"))
            return {"status": "complete" if result.status == "delivered" else (
                        "failed" if result.contract_error and not result.manual_required
                        and not result.retryable else "pending"),
                    "completed": result.delivered, "pending": len(rows) - result.delivered,
                    "reused_from_prior": result.reused_from_prior,
                    **({"next_retry_at": result.next_retry_at} if result.next_retry_at else {}),
                    "items": items, "outputs": [str(p) for p in artifacts if p is not None],
                    "next_actions": [{"action": "manual-fetch" if item["status"] == "user_download"
                        else "inspect-source" if item["status"] == "failed" else "resume",
                        "item": key, **({"retry_at": item["retry_at"]} if "retry_at" in item else {})}
                        for key, item in items.items() if item["status"] != "complete"]}
        elif args.command == "export":
            assert output is not None
            atomic_write_bytes(output, _export(sanitize_artifact_value(read_records(args.input)), args.format))
            return OperationResult(completed=1, outputs=(str(output),)).to_dict()
        payload = {**OperationResult(completed=1).to_dict(), **payload}
        if payload.get("status") in {"resolved", "unresolved", "ambiguous"}:
            payload["identity_status"] = payload.pop("status")
            payload["status"] = "complete"
        payload = sanitize_artifact_value(payload)
        validate_contract(payload, "operation-result.schema.json")
        assert output is not None
        _write(output, payload)
        payload["outputs"] = [*payload.get("outputs", []), str(output)]
        return payload

    def guarded(*, resume: bool = False):
        try:
            return operation(resume=resume)
        except ApiKeyLoadError:
            return {"status": "configuration_required", "completed": 0,
                    "next_actions": [{"action": "config setup", "provider": "mineru" if args.command == "parse" else "required-provider"}]}
        except MineruRateLimited:
            return {"status": "rate_limited", "completed": 0,
                    "next_actions": [{"action": "resume", "reason": "rate_limited"}]}
        except MineruExtractionError:
            return {"status": "failed", "completed": 0,
                    "next_actions": [{"action": "doctor", "reason": "parser_failed"}]}
        finally:
            if owned is not None:
                owned.registry.close()

    reuse = not getattr(args, "fresh", False)
    if run:
        mode = next((str(v) for k, v in vars(args).items() if k.endswith("_mode")), "default")
        step = args.command + ":" + mode + ":" + content_hash(parameters)[:12]
        if args.command == "acquire":
            assert output is not None
            required = [output / "selection-binding.json", output / "delivery-manifest.json",
                        output / "acquisition-manifest.jsonl", output / "paper-manifest.csv"]
        elif args.command == "selection":
            required = [run / "selection-manifest.json", run / "selected-papers.jsonl"]
        else:
            assert output is not None
            required = [output]
        return RunContext(run).execute(
            step, inputs=inputs, parameters=parameters, operation=guarded, reuse=reuse,
            required_outputs=required,
            resume_partial=(lambda: guarded(resume=True)) if args.command == "discover" else None,
        )
    return guarded(resume=reuse)
