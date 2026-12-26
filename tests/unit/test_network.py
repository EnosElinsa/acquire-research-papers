"""Offline checks for network configuration, command lifetime and DOI diagnostics."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import ssl

import httpx
import pytest

from acquire_research_papers import network
from acquire_research_papers.cli import Application, run_cli
from acquire_research_papers.http import SafeHttpClient
from acquire_research_papers.resolver import DoiRedirectResolver


@pytest.fixture(autouse=True)
def isolated_network(monkeypatch):
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("unexpected request"))


def doctor(capsys, *args):
    skill = Path(__file__).resolve().parents[2] / "skills" / "acquire-research-papers"
    code = run_cli(["doctor", "--agent-host", "codex", "--skill-directory", str(skill), *args])
    return code, json.loads(capsys.readouterr().out)


def test_local_doctor_validates_route_settings_without_building_a_client(
    tmp_path, monkeypatch, capsys,
):
    monkeypatch.setattr(httpx, "Client", lambda **kw: pytest.fail("unexpected client"))
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path))
    path = tmp_path / "config.toml"
    path.write_text('[credentials]\nbackend = "file"\n[network]\ndirect_hosts = ["*.private.invalid"]\n')
    for args in [(), ("--remote-check",)]:
        code, report = doctor(capsys, *args)
        assert code == 78 and report["status"] == "attention_required"
        assert report["configuration"]["status"] == "checked"
        assert report["network"]["status"] == "invalid"
        assert report["remote"]["checked"] is False
        assert "private.invalid" not in json.dumps(report)
        assert "direct_hosts" in str(report["next_actions"])
    monkeypatch.setenv("ARP_DIRECT_HOSTS", "")
    code, report = doctor(capsys)
    assert code == 0
    assert report["network"] == {"status": "checked", "source": "environment",
                                 "direct_host_count": 0}
    monkeypatch.setenv("ARP_DIRECT_HOSTS", "private.invalid,PRIVATE.INVALID.")
    code, report = doctor(capsys)
    assert code == 0 and report["network"]["direct_host_count"] == 1
    assert "private.invalid" not in json.dumps(report)


def test_invalid_credentials_configuration_skips_requested_probe(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path))
    (tmp_path / "config.toml").write_text('[network]\ndirect_hosts = ["private.invalid"]\n')
    code, report = doctor(capsys, "--remote-check")
    assert code == 78 and report["configuration"]["status"] == "invalid"
    assert report["network"]["source"] == "config"
    assert report["remote"]["checked"] is False
    assert "private.invalid" not in json.dumps(report)


def test_invalid_network_settings_return_configuration_errors_across_cli(
    tmp_path, monkeypatch, capsys,
):
    monkeypatch.setenv("ARP_DIRECT_HOSTS", "*.private.invalid")
    for args in (
        ["sources", "--find-openalex", "Robotics"],
        ["discover", "candidates", "--query", "Planning", "--output", str(tmp_path / "search")],
        ["library", "update", str(tmp_path), "--output", str(tmp_path / "update")],
    ):
        assert run_cli(args) == 78
        payload = json.loads(capsys.readouterr().out)
        assert payload["error_code"] == "configuration_error"
        assert "private.invalid" not in json.dumps(payload)


@pytest.mark.parametrize("failure", ["bad_port", "bad_scheme", "missing_cert", "missing_extra"])
def test_client_configuration_errors_are_sanitized_and_not_sent(
    failure, tmp_path, monkeypatch, capsys,
):
    if failure == "missing_cert":
        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "private.invalid"))
    elif failure == "missing_extra":
        def unsupported(**kwargs):
            raise ImportError("private.invalid")
        monkeypatch.setattr(httpx, "Client", unsupported)
    else:
        monkeypatch.delenv("NO_PROXY")
        monkeypatch.delenv("no_proxy", raising=False)
        value = "http://private.invalid:bad-port" if failure == "bad_port" else "ftp://private.invalid"
        monkeypatch.setenv("https_proxy", value)
    code, report = doctor(capsys, "--remote-check", "doi")
    assert code == 78 and report["status"] == "attention_required"
    assert report["configuration"]["status"] == "checked"
    assert report["remote"]["checked"] is False
    assert report["remote"]["reason"] == "client_configuration_error"
    assert "private.invalid" not in json.dumps(report)
    assert run_cli(["fetch", "--input", "10.1000/sample", "--output", str(tmp_path)]) == 78
    payload = json.loads(capsys.readouterr().out)
    assert payload["error_code"] == "configuration_error"
    assert "private.invalid" not in json.dumps(payload)
    with pytest.raises(network.NetworkConfigurationError) as caught:
        DoiRedirectResolver().resolve("10.1000/sample")
    assert "private.invalid" not in str(caught.value)


@pytest.mark.parametrize(("status", "code", "reason"), [
    (401, 69, "access_required"), (403, 69, "access_required"),
    (404, 64, "invalid_input"), (429, 75, "rate_limited"),
])
def test_doi_status_reports_access_separately_from_input_without_retries(
    tmp_path, monkeypatch, capsys, status, code, reason,
):
    calls = []
    def send(client, request, **kwargs):
        calls.append(request.url.host)
        return httpx.Response(status, request=request)
    monkeypatch.setattr(httpx.Client, "send", send)
    app = Application.for_test(app_root=tmp_path / "app", repository_root=tmp_path / "repo")
    try:
        assert run_cli(["fetch", "--input", "10.1000/private", "--output", str(tmp_path / "out")],
                       application=app) == code
        result = json.loads(capsys.readouterr().out)
        assert result["error_code"] == reason and "private" not in result["message"]
        assert calls == ["doi.org"]
        if status in {401, 403}:
            records = tmp_path / "list.txt"
            records.write_text("10.1000/private\n")
            assert run_cli(["fetch", "--input-file", str(records), "--output", str(tmp_path / "out")],
                           application=app) == 0
            item, = json.loads(capsys.readouterr().out)["items"]
            assert item["state"] == "manual_required" and item["error_code"] == reason
            assert calls == ["doi.org", "doi.org"]
    finally:
        app.registry.close()


def test_network_session_reuses_tls_not_cookies_and_closes_its_own_clients(monkeypatch):
    contexts = []
    original = ssl.create_default_context
    def counted(*args, **kwargs):
        context = original(*args, **kwargs)
        contexts.append(context)
        return context
    def send(client, request, **kwargs):
        return httpx.Response(302, request=request, headers={"location": "https://example.org/paper"})
    monkeypatch.setattr(ssl, "create_default_context", counted)
    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setenv("ARP_DIRECT_HOSTS", "doi.org")
    with network.network_session():
        a = SafeHttpClient(allowed_hosts={"doi.org"})
        b = SafeHttpClient(allowed_hosts={"doi.org"})
        a._client.cookies.set("local", "private")
        assert "local" not in b._client.cookies
        resolver = DoiRedirectResolver()
        monkeypatch.setenv("ARP_DIRECT_HOSTS", "*.invalid")
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(resolver.resolve, "10.1000/x").result() == "https://example.org/paper"
        assert len(contexts) == 1 and contexts[0].verify_mode == ssl.CERT_REQUIRED
        assert network.direct_mounts() == {"all://doi.org": None}
        assert not a._client.is_closed and not b._client.is_closed
    assert a._client.is_closed and b._client.is_closed
    with network.network_session():
        with pytest.raises(network.NetworkConfigurationError):
            SafeHttpClient(allowed_hosts={"doi.org"})
        monkeypatch.setenv("SSL_CERT_FILE", "missing.pem")
        c = SafeHttpClient(allowed_hosts={"doi.org"}, trust_env=False)
        assert len(contexts) == 2 and contexts[-1] is not contexts[0]
    assert c._client.is_closed


def test_nested_network_sessions_do_not_close_borrowed_clients_or_share_settings(monkeypatch):
    standalone = SafeHttpClient(allowed_hosts={"example.org"})
    try:
        monkeypatch.setenv("ARP_DIRECT_HOSTS", "example.org")
        with network.network_session():
            outer = SafeHttpClient(allowed_hosts={"example.org"})
            monkeypatch.setenv("ARP_DIRECT_HOSTS", "other.example")
            with pytest.raises(RuntimeError, match="command stopped"), network.network_session():
                inner = SafeHttpClient(allowed_hosts={"other.example"})
                assert network.direct_mounts() == {"all://other.example": None}
                raise RuntimeError("command stopped")
            assert inner._client.is_closed and not outer._client.is_closed
            assert network.direct_mounts() == {"all://example.org": None}
        assert outer._client.is_closed and not standalone._client.is_closed
        assert network.direct_mounts() == {"all://other.example": None}
    finally:
        standalone.close()


def test_cli_uses_one_tls_context_per_command_and_reloads_on_next_run(
    tmp_path, monkeypatch, capsys,
):
    contexts = []
    clients = []
    original = httpx.Client
    def client(**kwargs):
        contexts.append(kwargs["verify"])
        instance = original(**kwargs)
        clients.append(instance)
        return instance
    monkeypatch.setattr(httpx, "Client", client)
    args = ["fetch", "--input", "not a DOI", "--output", str(tmp_path / "out")]
    assert run_cli(args) == 64
    assert len(clients) > 1 and len(set(contexts)) == 1
    assert all(instance.is_closed for instance in clients)
    assert run_cli(args) == 64
    assert len(set(contexts)) == 2
    monkeypatch.setenv("ARP_DIRECT_HOSTS", "*.private.invalid")
    assert run_cli(args) == 78
    assert "private.invalid" not in capsys.readouterr().out
