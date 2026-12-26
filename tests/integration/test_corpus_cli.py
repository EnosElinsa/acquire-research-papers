from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import acquire_research_papers.cli as cli_module
import pytest
from acquire_research_papers.cli import (
    Application,
    _load_optional_discovery_api_keys,
    _production_discovery_enrichers,
    _production_discovery_providers,
    run_cli,
)
from acquire_research_papers.credentials import ApiKeyLoadError, CredentialStatusError
from acquire_research_papers.discovery.contracts import (
    CandidateMetadata,
    DiscoveryBatch,
    DiscoveryCapabilities,
    DiscoveryDiagnostic,
    DiscoveryRequest,
)
from acquire_research_papers.discovery.coordinator import DiscoveryCoordinator
from acquire_research_papers.discovery.corpus import CorpusDiscoveryWorkflow
from acquire_research_papers.discovery.providers import CrossrefVenueDiscoveryProvider
from acquire_research_papers.discovery.semantic_scholar import (
    SemanticScholarRequestPacer,
)


def test_discover_corpus_writes_review_evidence_without_acquiring(
    tmp_path: Path,
    capsys,
) -> None:
    spec = tmp_path / "job.yaml"
    spec.write_text(
        "mode: corpus\nname: split\ntarget:\n  minimum: 1\n"
        "  preferred: 1\n  maximum: 2\n",
        encoding="utf-8",
    )
    candidate = CandidateMetadata(
        "high",
        "High",
        2026,
        "Test",
        0.91,
        True,
        ("title", "abstract"),
        doi="10.1000/high",
        abstract="Relevant abstract",
    )
    workflow = CorpusDiscoveryWorkflow(
        discoverer=lambda request: DiscoveryBatch(
            (candidate,), covered_slices=(f"fake:{request.name}",)
        ),
    )
    application = Application.for_test(
        app_root=tmp_path / "app",
        repository_root=tmp_path / "repository",
        corpus_discovery=workflow,
    )
    output = tmp_path / "output"

    exit_code = run_cli(
        ["discover", "corpus", "--spec", str(spec), "--output", str(output)],
        application=application,
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["status"] == "review_required"
    assert Path(payload["evidence_packets"]).is_file()
    assert Path(payload["coverage"]).is_file()
    assert payload["reviewable"] == 1
    assert not (output / "selected-papers.jsonl").exists()
    assert not (output / "selection-manifest.json").exists()
    assert not (output / "acquisition-manifest.jsonl").exists()
    assert not (output / "manual-download.csv").exists()
    assert not list(output.rglob("*.pdf"))
    assert not list(output.rglob("*.bib"))
    assert "delivered" not in payload
    assert "deferred" not in payload


def test_discover_corpus_persists_sanitized_provider_diagnostics(
    tmp_path: Path,
    capsys,
) -> None:
    spec = tmp_path / "job.yaml"
    spec.write_text(
        "mode: corpus\nname: diagnostics\ntarget:\n  minimum: 1\n  maximum: 1\n",
        encoding="utf-8",
    )
    diagnostic = DiscoveryDiagnostic(
        "official",
        "index",
        "page_contract_changed",
        "official index did not match its expected structure",
        venue="Invented Venue",
        year=2026,
    )
    workflow = CorpusDiscoveryWorkflow(
        discoverer=lambda _: DiscoveryBatch(diagnostics=(diagnostic,)),
    )
    application = Application.for_test(
        app_root=tmp_path / "app",
        repository_root=tmp_path / "repository",
        corpus_discovery=workflow,
    )
    output = tmp_path / "output"

    exit_code = run_cli(
        ["discover", "corpus", "--spec", str(spec), "--output", str(output)],
        application=application,
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["status"] == "coverage_incomplete"
    rows = [
        json.loads(line)
        for line in Path(payload["discovery_errors"]).read_text(encoding="utf-8").splitlines()
    ]
    assert rows == [
        {
            "error_code": "page_contract_changed",
            "message": "official index did not match its expected structure",
            "phase": "index",
            "provider_id": "official",
            "retryable": False,
            "url": "",
            "venue": "Invented Venue",
            "year": 2026,
        }
    ]


@dataclass
class FakeProviderForVenue:
    venue: str

    def capabilities(self) -> DiscoveryCapabilities:
        return DiscoveryCapabilities(
            provider_id="invented-provider",
            source_class="official_index",
            venue_aliases=frozenset({self.venue}),
        )

    def discover(self, request: DiscoveryRequest) -> DiscoveryBatch:
        assert [venue.name for venue in request.venues] == [self.venue]
        candidate = CandidateMetadata(
            "invented-1",
            "Evolutionary Invented Paper",
            2026,
            self.venue,
            0.0,
            True,
            ("title", "abstract"),
            doi="10.1000/invented",
            abstract="Evolutionary methods for an invented domain.",
            provenance={"source": "invented-provider"},
        )
        return DiscoveryBatch((candidate,), covered_slices=("invented-provider:2026",))


def test_fake_provider_extends_corpus_without_core_venue_changes(
    tmp_path: Path,
    capsys,
) -> None:
    venue = "Invented Proceedings"
    application = Application.for_test(
        app_root=tmp_path / "app",
        repository_root=tmp_path / "repository",
        corpus_discovery=CorpusDiscoveryWorkflow(
            discoverer=DiscoveryCoordinator([FakeProviderForVenue(venue)]).discover
        ),
    )
    spec = tmp_path / "invented.yaml"
    spec.write_text(
        "mode: corpus\nname: invented\ntarget:\n  minimum: 1\n  maximum: 1\n"
        "scope:\n  venues:\n    - name: Invented Proceedings\n"
        "  years:\n    include: [2026]\n"
        "  topics:\n    include: [evolutionary]\n",
        encoding="utf-8",
    )
    output = tmp_path / "run"

    assert run_cli(
        ["discover", "corpus", "--spec", str(spec), "--output", str(output)],
        application=application,
    ) == 0
    capsys.readouterr()

    evidence = (output / "evidence-packets.jsonl").read_text(encoding="utf-8")
    assert venue in evidence
    assert "invented-provider:2026" in (
        output / "discovery-manifest.json"
    ).read_text(encoding="utf-8")


def test_production_provider_registry_fails_closed_without_optional_keys() -> None:
    crossref = SimpleNamespace(search=lambda *_args, **_kwargs: None)

    providers = _production_discovery_providers(
        crossref=crossref,
        acl_client=None,
        ijcai_client=None,
        environment={},
    )

    assert [provider.capabilities().provider_id for provider in providers] == [
        "crossref",
        "acl-anthology",
        "ijcai-proceedings",
        "openalex-venue",
        "neurips-proceedings",
        "iclr-proceedings",
        "pmlr",
        "cvf-open-access",
        "usenix",
    ]
    assert isinstance(providers[0], CrossrefVenueDiscoveryProvider)
    # Without a key the OpenAlex venue enumerator only reports configuration_required.
    assert providers[3].configured is False
    assert providers[3].capabilities().requires_credentials is True


def test_production_registry_uses_keyless_doi_enrichment() -> None:
    enrichers = _production_discovery_enrichers(environment={})

    assert [enricher.capabilities().provider_id for enricher in enrichers] == [
        "semantic-scholar"
    ]


def test_production_registry_adds_openalex_as_second_keyed_enricher() -> None:
    enrichers = _production_discovery_enrichers(
        environment={},
        api_keys={"semantic_scholar": "semantic-key", "openalex": "openalex-key"},
    )

    assert [enricher.capabilities().provider_id for enricher in enrichers] == [
        "semantic-scholar",
        "openalex",
    ]
    assert enrichers[1].batch_size == 100


def test_semantic_scholar_search_and_enrichment_share_one_request_pacer() -> None:
    crossref = SimpleNamespace(search=lambda *_args, **_kwargs: None)
    pacer = SemanticScholarRequestPacer(
        minimum_interval_seconds=0,
        sleeper=lambda _seconds: None,
    )
    providers = _production_discovery_providers(
        crossref=crossref,
        acl_client=None,
        ijcai_client=None,
        environment={},
        api_keys={"semantic_scholar": "semantic-key"},
        semantic_request_pacer=pacer,
    )
    enrichers = _production_discovery_enrichers(
        environment={},
        api_keys={"semantic_scholar": "semantic-key"},
        semantic_request_pacer=pacer,
    )

    search_client = providers[-1].searcher.__self__
    enrichment_client = enrichers[0].lookup.__self__
    assert providers[-1].capabilities().provider_id == "semantic-scholar-search"
    assert enrichers[0].capabilities().provider_id == "semantic-scholar"
    assert search_client.request_pacer is pacer
    assert enrichment_client.request_pacer is pacer


def test_environment_key_is_an_explicit_compatibility_override() -> None:
    enrichers = _production_discovery_enrichers(
        environment={"OPENALEX_API_KEY": "environment-key"},
        api_keys={"openalex": "dpapi-key"},
    )

    openalex_client = enrichers[1].lookup.__self__
    assert openalex_client.api_key == "environment-key"


def test_invalid_dpapi_payload_is_not_silently_treated_as_missing(
    tmp_path: Path, monkeypatch
) -> None:
    class BrokenProvider:
        def __init__(self, **kwargs):
            pass

        def optional(self):
            raise ApiKeyLoadError("Encrypted API key could not be loaded.")

    monkeypatch.setattr(cli_module, "_supports_dpapi", lambda: True)
    monkeypatch.setattr(cli_module, "DpapiApiKeyProvider", BrokenProvider)

    with pytest.raises(ApiKeyLoadError, match="could not be loaded"):
        _load_optional_discovery_api_keys(
            script_root=tmp_path,
            secret_path=tmp_path / "secrets.clixml",
            environment={},
        )


def test_non_windows_discovery_does_not_open_dpapi_payloads(tmp_path: Path, monkeypatch) -> None:
    def forbidden_provider(**kwargs):
        raise AssertionError("non-Windows discovery must not read DPAPI credentials")

    monkeypatch.setattr(cli_module, "_supports_dpapi", lambda: False)
    monkeypatch.setattr(cli_module, "DpapiApiKeyProvider", forbidden_provider)

    assert _load_optional_discovery_api_keys(
        script_root=tmp_path,
        secret_path=tmp_path / "secrets.clixml",
        environment={},
    ) == {}


@pytest.mark.parametrize("discovery_key,expected", [("configured", True), ("  ", False)])
def test_file_status_supports_all_api_providers_without_dpapi(
    tmp_path, monkeypatch, discovery_key: str, expected: bool
) -> None:
    def forbidden_provider(**kwargs):
        raise AssertionError("non-Windows status must not read DPAPI credentials")

    from acquire_research_papers import configuration_commands as config
    from acquire_research_papers.paths import AppPaths
    monkeypatch.setattr(config, "runtime_paths", lambda: AppPaths.for_root(tmp_path))
    monkeypatch.setattr(config, "_powershell", forbidden_provider)
    monkeypatch.setenv("MINERU_TOKEN", "configured")
    monkeypatch.setenv("ELSEVIER_API_KEY", "configured")
    monkeypatch.setenv("OPENALEX_API_KEY", discovery_key)
    monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", discovery_key)

    assert cli_module._default_credential_status() == {
        "ieee": False,
        "mineru": True,
        "elsevier": True,
        "openalex": expected,
        "semantic_scholar": expected,
    }


def test_discovery_reports_sanitized_dpapi_configuration_failure(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    def default(cls, **kwargs):
        assert kwargs["load_discovery_api_keys"] is True
        raise ApiKeyLoadError("Encrypted API key could not be loaded.")

    monkeypatch.setattr(Application, "default", classmethod(default))

    assert run_cli(
        [
            "discover",
            "corpus",
            "--spec",
            str(tmp_path / "spec.yaml"),
            "--output",
            str(tmp_path / "run"),
        ]
    ) == 78
    assert json.loads(capsys.readouterr().out) == {
        "status": "error",
        "error_code": "configuration_error",
        "message": "Encrypted API key could not be loaded.",
    }


def test_unrelated_command_does_not_load_discovery_api_keys(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    observed: dict[str, object] = {}

    def default(cls, **kwargs):
        observed.update(kwargs)
        return SimpleNamespace(
            fetch=lambda _reference, _output, **_options: SimpleNamespace(
                status="complete",
                pdf=tmp_path / "paper.pdf",
                bibtex=tmp_path / "paper.bib",
                provenance=tmp_path / "provenance.json",
            )
        )

    monkeypatch.setattr(Application, "default", classmethod(default))

    assert run_cli(
        [
            "fetch",
            "--input",
            "10.1000/example",
            "--output",
            str(tmp_path / "paper"),
        ]
    ) == 0
    assert observed["load_discovery_api_keys"] is False
    assert json.loads(capsys.readouterr().out)["status"] == "complete"


def test_config_status_skips_application_construction(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        Application,
        "default",
        classmethod(lambda cls, **kwargs: (_ for _ in ()).throw(AssertionError("unused"))),
    )
    expected = {
        "ieee": True,
        "mineru": False,
        "elsevier": False,
        "semantic_scholar": True,
        "openalex": False,
    }

    assert run_cli(["config", "status"], credential_status=lambda: expected) == 0
    assert json.loads(capsys.readouterr().out) == expected


def test_credentials_status_is_an_exact_compatibility_alias(capsys) -> None:
    expected = {
        "ieee": False,
        "mineru": False,
        "elsevier": False,
        "semantic_scholar": False,
        "openalex": False,
    }

    assert run_cli(["credentials", "status"], credential_status=lambda: expected) == 0
    assert json.loads(capsys.readouterr().out) == expected


def test_config_status_failure_is_sanitized(capsys) -> None:
    def unavailable():
        raise CredentialStatusError("Credential capability status is unavailable.")

    assert run_cli(["config", "status"], credential_status=unavailable) == 78
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "status": "error",
        "error_code": "contract_error",
        "message": "Credential capability status is unavailable.",
    }


def test_progress_is_jsonl_on_stderr_and_final_result_stays_on_stdout(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    output = tmp_path / "run"
    spec = tmp_path / "spec.yaml"
    spec.write_text("mode: corpus\nname: progress\ntarget: {minimum: 1, maximum: 1}\n")
    result = SimpleNamespace(
        status="pending_review",
        candidates_path=output / "candidates.jsonl",
        evidence_path=output / "evidence-packets.jsonl",
        pending_metadata_path=output / "pending-metadata.jsonl",
        coverage_path=output / "coverage.jsonl",
        request_path=output / "request-spec.json",
        diagnostics_path=output / "discovery-errors.jsonl",
        manifest_path=output / "discovery-manifest.json",
        reviewable=1,
        pending_metadata=0,
        hard_gate_failed=0,
        coverage_incomplete=0,
        coverage_warnings=(),
        needs_query_source=False,
    )

    class Workflow:
        def run(self, _spec, _output):
            callback("provider_started", {"provider": "crossref"})
            callback(
                "provider_completed",
                {"provider": "crossref", "candidates": 1, "diagnostics": 0},
            )
            return result

    callback = None

    def default(cls, **kwargs):
        nonlocal callback
        callback = kwargs["discovery_progress"]
        return SimpleNamespace(
            corpus_discovery=Workflow(), repository_root=tmp_path / "repository",
            paths=cli_module.AppPaths.for_root(tmp_path / "app"),
            missing_discovery_keys=(),
        )

    monkeypatch.setattr(Application, "default", classmethod(default))

    assert run_cli(
        ["discover", "corpus", "--progress", "--spec", str(spec), "--output", str(output)]
    ) == 0
    captured = capsys.readouterr()
    assert len(captured.out.splitlines()) == 1
    assert json.loads(captured.out)["status"] == "pending_review"
    progress = [json.loads(line) for line in captured.err.splitlines()]
    assert progress == [
        {"event": "provider_started", "provider": "crossref"},
        {
            "candidates": 1,
            "diagnostics": 0,
            "event": "provider_completed",
            "provider": "crossref",
        },
    ]
    assert "token" not in captured.err.casefold()
    assert "?" not in captured.err


def test_unconfigured_topic_search_suggests_setting_up_one_source(tmp_path, capsys):
    spec = tmp_path / "job.yaml"
    spec.write_text("mode: corpus\nname: robotics\ntarget: {minimum: 1, maximum: 2}\n")
    app = Application.for_test(
        app_root=tmp_path / "app", repository_root=tmp_path / "repo",
        corpus_discovery=CorpusDiscoveryWorkflow(discoverer=DiscoveryCoordinator([]).discover),
    )
    app.missing_discovery_keys = ("semantic_scholar", "openalex")
    try:
        assert run_cli(["discover", "corpus", "--spec", str(spec),
                        "--output", str(tmp_path / "out")], application=app) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "coverage_incomplete"
        actions = result["next_actions"]
        assert {a["command"] for a in actions[:-1]} == {
            "arp config setup semantic_scholar", "arp config setup openalex",
        }
        assert actions[-1]["action"] == "rerun"
    finally:
        app.registry.close()
