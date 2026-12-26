from __future__ import annotations

import argparse
import json
import subprocess

import httpx
import pytest

from acquire_research_papers.acquisition.adapters import ieee


def subject():
    from acquire_research_papers import host_support
    return host_support


def arguments(*values):
    parser = argparse.ArgumentParser()
    subject().register(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(values)


def skill(tmp_path):
    root = tmp_path / "skill"
    (root / "scripts").mkdir(parents=True)
    (root / "SKILL.md").write_text("---\nname: acquire-research-papers\n---\n")
    (root / "scripts" / "arp.py").write_text("")
    (root / "runtime.json").write_text(json.dumps({
        "schema_version": 1, "package": "acquire-research-papers", "version": "0.5.0",
        "wheel": {"sha256": "a" * 64},
    }))
    return root


@pytest.mark.parametrize(("host", "relative"), [
    ("codex", ".agents/skills/acquire-research-papers"),
    ("claude-code", ".claude/skills/acquire-research-papers"),
    ("kiro-ide", ".kiro/skills/acquire-research-papers"),
    ("kiro-cli", ".kiro/skills/acquire-research-papers"),
])
def test_host_paths_resolve_user_and_project_installations(tmp_path, host, relative):
    assert subject().skill_directory(host, home=tmp_path) == tmp_path / relative
    assert subject().skill_directory(host, project_root=tmp_path) == tmp_path / relative


def test_doctor_is_local_and_does_not_claim_host_load_or_entitlement(tmp_path, monkeypatch):
    module = subject()
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path / "config"))
    monkeypatch.setenv("ARP_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("unexpected network"))
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: pytest.fail("unexpected process"))
    monkeypatch.setattr(module.platform, "uname", lambda: pytest.fail("process-capable platform API"))
    report = module.dispatch(arguments("doctor", "--host", "kiro-cli", "--skill-directory",
                                       str(skill(tmp_path))))
    assert report["skill"]["status"] == "present"
    from acquire_research_papers import __version__
    assert report["runtime"]["version"] == __version__
    assert report["platform"]["system"]
    assert report["platform"]["release"]
    assert report["schemas"]["status"] == "valid"
    assert report["remote"]["status"] == "unknown"
    assert report["institution_access"]["status"] == "unverified"
    assert report["host_load"]["status"] == "unverified"
    assert not (tmp_path / "config").exists()


def test_doctor_reports_ieee_browser_prerequisites_without_starting_them(tmp_path, monkeypatch):
    module = subject()
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path / "config"))
    monkeypatch.setenv("ARP_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: pytest.fail("unexpected process"))
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    monkeypatch.setattr(module, "_chrome_installed", lambda: False)
    monkeypatch.setattr(ieee, "browser_platform_supported", lambda: True)
    report = module.dispatch(arguments("doctor", "--host", "kiro-cli", "--skill-directory",
                                       str(skill(tmp_path))))
    browser = report["ieee_browser"]
    assert browser["status"] == "missing_prerequisites"
    assert set(browser["missing"]) == {"node", "chrome", "playwright_or_npm"}
    assert browser["playwright_core"]["installed"] is None
    # IEEE is optional: without a configured institution this is not an attention item.
    assert not any("IEEE" in action for action in report["next_actions"])

    from acquire_research_papers.institution_profiles import InstitutionStore
    InstitutionStore(tmp_path / "config" / "institutions").save(
        {"schema_version": 2, "id": "campus", "organization": "Example", "mode": "assisted",
         "entry_url": "https://library.example.edu/"})
    report = module.dispatch(arguments("doctor", "--host", "kiro-cli", "--skill-directory",
                                       str(tmp_path / "skill")))
    assert any("IEEE browser automation is missing" in action for action in report["next_actions"])


def test_doctor_reports_a_platform_limit_as_a_note_not_an_install_action(tmp_path, monkeypatch):
    module = subject()
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path / "config"))
    monkeypatch.setenv("ARP_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: pytest.fail("unexpected process"))
    monkeypatch.setattr(module, "_chrome_installed", lambda: False)
    monkeypatch.setattr(ieee, "browser_platform_supported", lambda: False)
    from acquire_research_papers.institution_profiles import InstitutionStore
    InstitutionStore(tmp_path / "config" / "institutions").save(
        {"schema_version": 2, "id": "campus", "organization": "Example", "mode": "assisted",
         "entry_url": "https://library.example.edu/"})
    from acquire_research_papers import __version__
    installed = skill(tmp_path)
    manifest = json.loads((installed / "runtime.json").read_text())
    (installed / "runtime.json").write_text(json.dumps({**manifest, "version": __version__}))

    report = module.dispatch(arguments("doctor", "--host", "codex", "--skill-directory",
                                       str(installed)))

    assert report["ieee_browser"]["status"] == "unsupported_platform"
    assert report["ieee_browser"]["missing"] == []
    assert report["status"] == "local_checks_complete"
    assert not any("IEEE" in action for action in report["next_actions"])
    assert any("runs only on Windows" in note and "manual-fetch" in note
               for note in report["notes"])


def test_ieee_outside_windows_is_a_manual_download_not_a_configuration_error(tmp_path, monkeypatch):
    from acquire_research_papers.acquisition.adapters.ieee import IeeeBridge, IeeeBridgeError
    from acquire_research_papers.acquisition.outcomes import failure_outcome
    monkeypatch.setattr(ieee, "browser_platform_supported", lambda: False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("unexpected installer"))
    bridge = IeeeBridge(script=tmp_path / "ieee-playwright.mjs", profile_root=tmp_path / "profiles",
                        dependency_root=tmp_path / "deps", work_root=tmp_path / "runs",
                        secret_path=tmp_path / "secrets")

    with pytest.raises(IeeeBridgeError) as raised:
        bridge.retrieve("https://ieeexplore.ieee.org/document/1")

    outcome = failure_outcome(raised.value)
    assert outcome["error_code"] == "unsupported_adapter"
    assert "manual-fetch" in outcome["message"]


def test_doctor_reports_config_presence_without_secret_values(tmp_path, monkeypatch):
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path / "config"))
    monkeypatch.setenv("ARP_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("SEMANTIC_SCHOLAR_API_KEY", raising=False)
    config = tmp_path / "config"
    config.mkdir()
    (config / ".env").write_text("SEMANTIC_SCHOLAR_API_KEY=private-sentinel\nOPENALEX_API_KEY=\n")
    report = subject().dispatch(arguments("doctor", "--host", "codex", "--skill-directory",
                                          str(skill(tmp_path))))
    assert report["configuration"]["api_keys"]["semantic_scholar"] is True
    assert report["configuration"]["api_keys"]["openalex"] is False
    assert "private-sentinel" not in json.dumps(report)
    assert report["remote"]["status"] == "unknown"


def test_doctor_checks_executable_version_only_when_requested(tmp_path, monkeypatch):
    module = subject()
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path / "config"))
    monkeypatch.setenv("ARP_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(module.shutil, "which", lambda name: "/tools/" + name)
    def version(command, **kwargs):
        assert command == ["/tools/claude", "--version"]
        assert kwargs["timeout"] == 10
        return subprocess.CompletedProcess(command, 0, "Claude Code 1.2.3\n", "")
    monkeypatch.setattr(module.subprocess, "run", version)
    report = module.dispatch(arguments("doctor", "--host", "claude-code", "--skill-directory",
                                       str(skill(tmp_path)), "--check-host-version"))
    assert report["host_executable"]["version"] == "Claude Code 1.2.3"
    assert report["host_load"]["status"] == "unverified"


def test_doctor_missing_skill_is_actionable_and_never_bootstraps(tmp_path, monkeypatch):
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path / "config"))
    monkeypatch.setenv("ARP_DATA_ROOT", str(tmp_path / "data"))
    report = subject().dispatch(arguments("doctor", "--host", "kiro-ide", "--skill-directory",
                                          str(tmp_path / "absent")))
    assert report["status"] == "attention_required"
    assert report["skill"]["status"] == "missing"
    assert report["next_actions"]
    assert not (tmp_path / "absent").exists()


def test_doctor_remote_probe_requires_opt_in_and_has_no_credentials(tmp_path, monkeypatch):
    module = subject()
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path / "config"))
    monkeypatch.setenv("ARP_DATA_ROOT", str(tmp_path / "data"))
    def send(client, request, **kwargs):
        assert str(request.url) == "https://api.crossref.org/works?rows=0"
        assert not {"authorization", "x-api-key", "cookie"} & set(request.headers)
        assert client.timeout.connect == client.timeout.read == 10
        assert not client.follow_redirects
        return httpx.Response(200, request=request)
    monkeypatch.setattr(httpx.Client, "send", send)
    report = module.dispatch(arguments("doctor", "--host", "codex", "--skill-directory",
                                       str(skill(tmp_path)), "--remote-check"))
    assert report["remote"]["status"] == "reachable"
    assert report["institution_access"]["status"] == "unverified"


def test_doctor_checks_the_explicitly_selected_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path / "config"))
    monkeypatch.setenv("ARP_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    selected = tmp_path / "selected.env"
    selected.write_text("OPENALEX_API_KEY=selected-private-value\n")
    args = arguments("doctor", "--host", "codex", "--skill-directory", str(skill(tmp_path)))
    args.env_file = selected
    report = subject().dispatch(args)
    assert report["configuration"]["api_keys"]["openalex"] is True
    assert report["configuration"]["env_file"] == str(selected.resolve())
    assert "selected-private-value" not in json.dumps(report)


def test_failed_remote_check_does_not_expose_exception_values(tmp_path, monkeypatch):
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path / "config"))
    monkeypatch.setenv("ARP_DATA_ROOT", str(tmp_path / "data"))
    def failure(*args, **kwargs):
        raise OSError("secret-sentinel https://private.example/?token=hidden")
    monkeypatch.setattr(httpx.Client, "send", failure)
    report = subject().dispatch(arguments("doctor", "--host", "codex", "--skill-directory",
                                          str(skill(tmp_path)), "--remote-check"))
    assert report["remote"]["status"] == "unavailable"
    assert "secret-sentinel" not in json.dumps(report)
    assert "private.example" not in json.dumps(report)


@pytest.mark.parametrize(("status", "state", "reason"), [
    (302, "redirect", None), (403, "unavailable", "access_required"),
    (429, "unavailable", "rate_limited"), (503, "unavailable", "http_error"),
])
def test_doctor_reports_one_public_response_without_following_or_retrying(
    monkeypatch, status, state, reason,
):
    calls = []
    def send(client, request, **kwargs):
        calls.append(request.url.host)
        return httpx.Response(status, request=request, headers={
            "location": "https://example.org/?token=secret-sentinel"})
    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setenv("ARP_DIRECT_HOSTS", "link.springer.com")
    probe = arguments("doctor", "--agent-host", "codex", "--remote-check", "springer")
    report = subject()._remote(probe.remote_check)
    assert calls == ["link.springer.com"]
    assert report["status"] == state and report.get("reason") == reason
    assert report["route"] == "direct" and report["http_status"] == status
    assert "secret-sentinel" not in json.dumps(report)


def test_doctor_only_accepts_known_probes():
    with pytest.raises(SystemExit):
        arguments("doctor", "--agent-host", "codex", "--remote-check", "https://example.org")


def test_agent_host_is_the_same_option_as_host():
    # Kiro's shell refuses any command line containing "--host" as a suspected server start.
    assert arguments("doctor", "--agent-host", "kiro-ide").host == "kiro-ide"
    assert arguments("doctor", "--host", "kiro-cli").host == "kiro-cli"


def test_the_crossref_contact_address_comes_only_from_the_user(tmp_path):
    from acquire_research_papers.configuration_commands import contact_email
    from acquire_research_papers.paths import AppPaths

    paths = AppPaths.for_root(tmp_path / "data", config_root=tmp_path / "config")
    assert contact_email(paths, environ={}) is None
    paths.config_paths.root.mkdir(parents=True)
    paths.config_paths.settings.write_text(
        '[credentials]\nbackend = "file"\n\n[discovery]\ncontact_email = "me@example.org"\n',
        encoding="utf-8")
    assert contact_email(paths, environ={}) == "me@example.org"
    assert contact_email(paths, environ={"ARP_CONTACT_EMAIL": "x@example.net"}) == "x@example.net"
    with pytest.raises(ValueError, match="not an email address"):
        contact_email(paths, environ={"ARP_CONTACT_EMAIL": "nobody"})
