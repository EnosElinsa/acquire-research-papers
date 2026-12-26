"""Synthetic diagnostics for a single representative IEEE download."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from acquire_research_papers import configuration_commands as config
from acquire_research_papers.acquisition.adapters.ieee import IeeeBridgeResult, IeeeTransientError
from acquire_research_papers.cli import run_cli
from acquire_research_papers.paths import AppPaths


PRIVATE = "private-material"
REFERENCE = "10.1109/test.1"
ARGS = ["config", "ieee", "doctor", "--profile", "campus", "--reference", REFERENCE]
RESULT = IeeeBridgeResult(
    title="A Test Paper", authors=("Ada Lovelace",), year=2025, venue="IEEE Testing",
    doi=REFERENCE, landing_url="https://ieeexplore.ieee.org/document/1",
    pdf_url="https://ieeexplore.ieee.org/stamp/1.pdf",
    bibtex_url="https://ieeexplore.ieee.org/xpl/downloadCitations",
    pdf_bytes=b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n",
    bibtex="@article{k,title={A Test Paper},author={Lovelace, Ada},year={2025},"
           "journal={IEEE Testing},doi={10.1109/test.1}}",
    access="institutional",
)


@pytest.fixture
def check(tmp_path, monkeypatch, capsys):
    paths = AppPaths.for_root(tmp_path)
    monkeypatch.setattr(config, "runtime_paths", lambda: paths)
    store = config.store_for(paths)
    for identifier in ("other", "campus"):
        store.save({"schema_version": 2, "id": identifier, "organization": PRIVATE,
                    "mode": "assisted", "entry_url": "https://library.example.edu/"})
    store.record_validation("campus", {"download_verified": True, "access": "institutional"})

    def run(outcome, code, *, reference=REFERENCE):
        calls = []

        def retrieve(value):
            calls.append(value)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(config, "bridge_for", lambda *a, **kw: SimpleNamespace(retrieve=retrieve))
        assert run_cli([*ARGS[:-1], reference]) == code
        assert calls == [reference]
        raw = capsys.readouterr().out
        assert PRIVATE not in raw
        output = json.loads(raw)
        history = store.get("campus")["last_validation"]
        assert PRIVATE not in json.dumps(history)
        assert "next_actions" not in history
        assert store.active()["id"] == "other" and "last_validation" not in store.active()
        if code:
            assert output["next_actions"] == [output["message"]]
            assert history == output["diagnostics"]
            assert history["download_verified"] is history["institutional_entitlement_verified"] is False
            assert history["phase"] == output["phase"]
        else:
            assert history["checked_at"] == output["checked_at"]
            assert output["download_verified"] is output["configuration_valid"] is True
        return output
    return run


@pytest.mark.parametrize("access,expected,keyword", [
    ("institutional", True, ""),
    ("public", False, "subscription"),
    ("existing_session_or_network", False, "network"),
    ("unknown", False, "access"),
    (PRIVATE, False, "access"),
])
def test_success_only_confirms_institutional_access_for_the_checked_paper(
    check, access, expected, keyword,
):
    report = check(replace(RESULT, access=access), 0)
    assert report["institutional_entitlement_verified"] is expected
    assert report["access"] == ("unknown" if access == PRIVATE else access)
    if expected:
        assert report["next_actions"] == []
    else:
        assert report["institution_login_completed"] is None
        assert keyword in report["next_actions"][0].lower()


@pytest.mark.parametrize("phase,code,keyword", [
    ("manual-login-timeout", 69, "login"),
    ("assisted-login-timeout", 69, "login"),
    ("institutional-return", 69, "ieee"),
    ("access-required", 69, "library"),
    ("download-after-auth", 69, "library"),
    ("unexpected-auth-host", 69, "host"),
    ("credential-read", 69, "profile"),
    ("attribute-release-required", 69, "release"),
    ("profile-in-use", 78, "profile"),
    ("form-contract", 78, "form"),
    ("unsupported-platform", 78, "manual-fetch"),
    ("dependency-install", 78, "playwright"),
    ("paper-metadata", 78, "reference"),
    ("citation-export", 78, "bibtex"),
])
def test_failure_has_safe_phase_specific_guidance(check, phase, code, keyword):
    outcome = config.IeeeBridgeError(phase, f"https://private.test/?ticket={PRIVATE}")
    report = check(outcome, code)
    assert report["phase"] == phase
    assert keyword in report["message"].lower()
    if code == 69:
        assert report["diagnostics"]["requires_user_action"] is True


@pytest.mark.parametrize("phase", ["pdf-request-timeout", "citation-request-timeout",
                                   "paper-http-418", "paper-navigation", "pdf-frame",
                                   "carsi-ieee-resource", "carsi-navigation", "institutional-return"])
def test_retryable_failure_retains_the_step_but_not_raw_urls(check, phase):
    report = check(IeeeTransientError(phase, PRIVATE), 75)
    assert report["phase"] == phase
    assert report["error_code"] == "network_transient"
    assert report["diagnostics"]["requires_user_action"] is False
    assert "later" in report["message"].lower()


def test_unknown_transient_phase_uses_generic_transport_error(check):
    report = check(IeeeTransientError(PRIVATE, PRIVATE), 75)
    assert report["phase"] == "publisher-transport"


@pytest.mark.parametrize("failure,phase", [
    (config.IeeeBridgeError(PRIVATE, PRIVATE), "automation"),
    (OSError(PRIVATE), "local-io"),
    (ValueError(PRIVATE), "configuration"),
    (config.MetadataMismatch(PRIVATE), "artifact-validation"),
    (config.InvalidPdfError(PRIVATE), "artifact-validation"),
    (replace(RESULT, year=17), "artifact-validation"),
    (replace(RESULT, bibtex=RESULT.bibtex.replace("IEEE Testing", PRIVATE)), "artifact-validation"),
])
def test_untrusted_failure_details_never_become_output_or_history(check, failure, phase):
    report = check(failure, 78)
    assert report["phase"] == phase


def test_download_for_a_different_doi_cannot_prove_access(check):
    report = check(RESULT, 78, reference="10.1109/other")
    assert report["phase"] == "artifact-validation"


@pytest.mark.parametrize("access", ["institutional", "public", "existing_session_or_network", "unknown"])
def test_verified_download_requires_evidence_of_the_requested_doi(check, access):
    missing = replace(RESULT, access=access, doi="", bibtex=RESULT.bibtex.replace(",doi={10.1109/test.1}", ""))
    report = check(missing, 78)
    assert report["phase"] == "artifact-validation"


def test_non_official_result_does_not_prove_login_or_return_to_ieee(check):
    report = check(replace(RESULT, landing_url=f"https://other.test/?q={PRIVATE}"), 78)
    assert report["phase"] == "artifact-validation"
    assert report["diagnostics"]["returned_to_ieee"] is None
    assert report["diagnostics"]["institution_login_completed"] is None
    assert report["diagnostics"]["access"] == "unknown"


def test_download_for_a_different_ieee_document_cannot_prove_access(check):
    report = check(RESULT, 78, reference="https://ieeexplore.ieee.org/document/2")
    assert report["phase"] == "artifact-validation"


def test_doctor_accepts_matching_document_url_with_query_without_echoing_it(check):
    report = check(RESULT, 0, reference=f"https://ieeexplore.ieee.org/document/1/?q={PRIVATE}")
    assert report["institutional_entitlement_verified"] is True
