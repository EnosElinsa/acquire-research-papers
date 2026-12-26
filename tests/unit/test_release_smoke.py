from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("release_smoke", ROOT / "scripts" / "release_smoke.py")
release_smoke = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = release_smoke
spec.loader.exec_module(release_smoke)


def fake_cli(workspace: Path, *, fetch_outcomes: dict[str, str] | None = None):
    outcomes = {reference: expected[0] for _, reference, expected in release_smoke.FETCHES}
    outcomes.update(fetch_outcomes or {})
    calls = []

    def invoke(*arguments: str, raw: bool = False):
        calls.append(arguments)
        command = arguments[0]
        if command == "--version":
            return 0, {"version": "9.9.9"}, ""
        if command == "doctor":
            return 0, {"skill": {"runtime_matches_pin": True}}, ""
        if command == "manual-fetch":
            return 0, {}, "usage: ... --open-all ..."
        if command == "sources":
            return 0, {"venue_presets": [{}] * 3, "requested_slices": [
                {"venue": "INFOCOM", "preset": "ieee-infocom", "crossref": {"available": False},
                 "openalex_venue": {"sources": ["S7407087743"]}},
                {"venue": "IEEE TMC", "preset": "ieee-tmc", "crossref": {"available": True},
                 "openalex_venue": {"sources": []}}]}, ""
        if command == "fetch":
            outcome = outcomes[arguments[2]]
            if outcome == "delivered":
                return 0, {"status": "delivered"}, ""
            return 69, {"status": "error", "error_code": outcome}, ""
        if command == "discover":
            output = Path(arguments[arguments.index("--output") + 1])
            output.mkdir(parents=True, exist_ok=True)
            (output / "coverage.jsonl").write_text(json.dumps(
                {"provider_id": "pmlr", "state": "complete",
                 "records_recognized": release_smoke.ICML_2023_PAPERS}) + "\n", encoding="utf-8")
            (output / "candidates.jsonl").write_text("".join(
                json.dumps({"abstract": "a", "official_url": "u"}) + "\n"
                for _ in range(release_smoke.ICML_2023_PAPERS)), encoding="utf-8")
            return 0, {"status": "review_required"}, ""
        if command == "--background":
            return 0, {"status": "started"}, ""
        if command == "job":
            return 0, {"status": "finished", "exit_code": 0, "result": {"status": "delivered"}}, ""
        raise AssertionError(arguments)

    return invoke, calls


def run(tmp_path: Path, **outcomes):
    invoke, calls = fake_cli(tmp_path, **outcomes)
    lines: list[str] = []
    checks = release_smoke.Smoke(invoke, tmp_path, version="9.9.9", presets=3,
                                 progress=lines.append, sleeper=lambda seconds: None).run()
    return checks, calls, lines


def test_every_check_passes_when_the_cli_answers_as_expected(tmp_path):
    checks, calls, lines = run(tmp_path)

    assert all(item["passed"] for item in checks), [i for i in checks if not i["passed"]]
    assert len(checks) == 20 and len(lines) == 20
    assert sum(call[0] == "discover" for call in calls) == 2
    springer = next(item for item in checks if item["check"] == "fetch Springer URL")
    assert springer["expected"] == ["delivered", "access_required"]


def test_an_unexpected_outcome_fails_only_its_check(tmp_path):
    elsevier = next(ref for label, ref, _ in release_smoke.FETCHES if label == "Elsevier DOI")
    springer = next(ref for label, ref, _ in release_smoke.FETCHES if label == "Springer URL")

    checks, _, lines = run(tmp_path, fetch_outcomes={elsevier: "delivered",
                                                     springer: "access_required"})

    failed = [item["check"] for item in checks if not item["passed"]]
    assert failed == ["fetch Elsevier DOI"]
    assert any(line.startswith("FAIL fetch Elsevier DOI") for line in lines)


def test_a_transient_fetch_is_retried_once_into_a_fresh_directory(tmp_path):
    outputs, pauses = [], []
    answers = iter([(75, {"error_code": "network_transient"}, ""), (0, {"status": "delivered"}, "")])

    def fetch(output):
        outputs.append(output)
        return next(answers)

    observed, retried = release_smoke.fetch_with_retry(fetch, tmp_path, ("delivered",),
                                                      pause=7, sleeper=pauses.append)

    assert (observed, retried, pauses) == ("delivered", True, [7])
    assert outputs[0] != outputs[1]


def test_smoke_does_not_retry_before_a_publishers_deadline(tmp_path):
    for delay, retried in [(31, False), (30, True), (2, True)]:
        calls, pauses = [], []

        def fetch(output):
            calls.append(output)
            return 75, {"error_code": "rate_limited", "retry_after_seconds": delay}, ""

        assert release_smoke.fetch_with_retry(
            fetch, tmp_path, ("delivered",), pause=30, sleeper=pauses.append,
        ) == ("rate_limited", retried)
        assert len(calls) == 1 + int(retried)
        assert pauses == ([30] if retried else [])


def test_a_lasting_or_non_transient_failure_is_not_retried_forever(tmp_path):
    calls = []

    def fetch(code):
        def run(output):
            calls.append(output)
            return 1, {"error_code": code}, ""
        return run

    assert release_smoke.fetch_with_retry(fetch("network_transient"), tmp_path, ("delivered",),
                                          sleeper=lambda s: None) == ("network_transient", True)
    assert len(calls) == 2
    calls.clear()
    assert release_smoke.fetch_with_retry(fetch("contract_error"), tmp_path, ("delivered",),
                                          sleeper=lambda s: None) == ("contract_error", False)
    assert len(calls) == 1


def test_public_smoke_stops_after_three_unsuccessful_bootstraps(tmp_path, monkeypatch):
    import zipfile

    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "9.9.9"\n')
    with zipfile.ZipFile(tmp_path / "acquire-research-papers-skill-9.9.9.zip", "w"):
        pass
    calls, pauses, progress = [], [], []

    def factory(skill, environment):
        assert "ARP_LOCAL_WHEEL" not in environment

        def invoke(*args):
            calls.append(args)
            assert args == ("--version",)
            return 2, {"stderr": "private.invalid"}, ""
        return invoke

    monkeypatch.setattr(release_smoke.time, "sleep", pauses.append)
    monkeypatch.setattr(release_smoke, "_preset_count", lambda _: 3)
    result = release_smoke.smoke(tmp_path, dist=tmp_path, public=True, invoke_factory=factory,
                                 progress=progress.append)
    assert len(calls) == 3 and pauses == [10, 10]
    assert result["status"] == "failed"
    assert result["failed"] == ["public runtime bootstrap"]
    assert result["checks"][0]["observed"] == {"attempts": 3, "exit_code": 2}
    assert result["checks"][0]["passed"] is False
    assert "private.invalid" not in json.dumps([result, progress])
