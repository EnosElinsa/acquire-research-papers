import ssl

import httpx
import pytest

from acquire_research_papers import __version__
from acquire_research_papers.http import (
    HostBoundaryError,
    HttpStatusError,
    NetworkTransient,
    RateLimited,
    SafeHttpClient,
)


def test_default_user_agent_matches_package_version() -> None:
    client = SafeHttpClient(allowed_hosts={"publisher.example"})

    assert client._client.headers["User-Agent"] == f"acquire-research-papers/{__version__}"


def test_redirect_outside_allowed_hosts_is_rejected(httpserver) -> None:
    httpserver.expect_request("/paper").respond_with_data(
        "", status=302, headers={"Location": "https://attacker.example/capture"}
    )
    client = SafeHttpClient(allowed_hosts={httpserver.host})
    with pytest.raises(HostBoundaryError):
        client.get(httpserver.url_for("/paper"))


def test_same_host_relative_redirect_is_followed(httpserver) -> None:
    httpserver.expect_ordered_request("/paper").respond_with_data(
        "", status=302, headers={"Location": "/paper.pdf"}
    )
    httpserver.expect_ordered_request("/paper.pdf").respond_with_data(
        "%PDF-1.7", content_type="application/pdf"
    )
    client = SafeHttpClient(allowed_hosts={httpserver.host})
    response = client.get(httpserver.url_for("/paper"))
    assert response.url.path == "/paper.pdf"


def test_server_error_is_retried_twice(httpserver) -> None:
    httpserver.expect_ordered_request("/flaky").respond_with_data("wait", status=503)
    httpserver.expect_ordered_request("/flaky").respond_with_data("wait", status=503)
    httpserver.expect_ordered_request("/flaky").respond_with_data("ok", status=200)
    client = SafeHttpClient(allowed_hosts={httpserver.host}, sleeper=lambda _: None)
    assert client.get(httpserver.url_for("/flaky")).text == "ok"


def test_rate_limit_is_classified_without_retry(httpserver) -> None:
    httpserver.expect_request("/limited").respond_with_data("slow down", status=429)
    client = SafeHttpClient(allowed_hosts={httpserver.host})
    with pytest.raises(RateLimited):
        client.get(httpserver.url_for("/limited"))


def test_rate_limit_preserves_a_bounded_numeric_retry_after(httpserver) -> None:
    httpserver.expect_request("/limited").respond_with_data(
        "slow down",
        status=429,
        headers={"Retry-After": "600"},
    )
    client = SafeHttpClient(allowed_hosts={httpserver.host})

    with pytest.raises(RateLimited) as caught:
        client.get(httpserver.url_for("/limited"))

    assert caught.value.retry_after_seconds == 300.0


def test_remote_protocol_disconnect_is_retried_for_get(monkeypatch) -> None:
    client = SafeHttpClient(
        allowed_hosts={"publisher.example"},
        sleeper=lambda _: None,
    )
    calls = 0

    def request(method, url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.RemoteProtocolError("proxy disconnected")
        return httpx.Response(200, request=httpx.Request(method, url), content=b"ok")

    monkeypatch.setattr(client._client, "request", request)
    assert client.get("https://publisher.example/paper.pdf").content == b"ok"
    assert calls == 2


def test_exhausted_transport_disconnect_is_network_transient(monkeypatch) -> None:
    client = SafeHttpClient(
        allowed_hosts={"publisher.example"},
        retries=1,
        sleeper=lambda _: None,
    )

    def request(*args, **kwargs):
        raise httpx.RemoteProtocolError("proxy disconnected")

    monkeypatch.setattr(client._client, "request", request)
    with pytest.raises(NetworkTransient, match="network retries exhausted"):
        client.get("https://publisher.example/paper.pdf")


def test_elsevier_api_key_is_stripped_on_cross_host_redirect(monkeypatch) -> None:
    client = SafeHttpClient(
        allowed_hosts={"api.elsevier.test", "pdf.elsevier.test"},
        retries=0,
    )
    observed: list[tuple[str, dict[str, str]]] = []

    def request(method, url, **kwargs):
        headers = dict(kwargs.get("headers") or {})
        observed.append((url, headers))
        request = httpx.Request(method, url)
        if url == "https://api.elsevier.test/article":
            return httpx.Response(
                302,
                request=request,
                headers={"Location": "https://pdf.elsevier.test/paper.pdf"},
            )
        return httpx.Response(200, request=request, content=b"%PDF-1.7")

    monkeypatch.setattr(client._client, "request", request)
    response = client.get(
        "https://api.elsevier.test/article",
        headers={"X-ELS-APIKey": "synthetic-key", "Accept": "application/pdf"},
    )

    assert response.content.startswith(b"%PDF-")
    assert observed[0][1]["X-ELS-APIKey"] == "synthetic-key"
    assert "X-ELS-APIKey" not in observed[1][1]


@pytest.mark.parametrize("setting", [
    '"*"', '["*"]', '[".example.org"]', '["host:8080"]', '["a..b"]',
    '[1]', '["https://token@example.org"]', '["bad/path"]',
])
def test_invalid_routes_are_rejected_without_disclosing_values(tmp_path, monkeypatch, setting):
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path))
    (tmp_path / "config.toml").write_text(f"[network]\ndirect_hosts = {setting}\n")
    with pytest.raises(ValueError, match="direct_hosts") as caught:
        SafeHttpClient(allowed_hosts={"example.org"})
    assert "token" not in str(caught.value)


def test_direct_route_only_overrides_exact_host_and_preserves_proxy_on_redirect(
    tmp_path, monkeypatch, httpserver,
):
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path))
    (tmp_path / "config.toml").write_text('[network]\ndirect_hosts = ["LOCALHOST."]\n')
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("http_proxy", httpserver.url_for("/"))
    httpserver.expect_request("/start").respond_with_data(
        "", status=302, headers={"Location": "http://sub.localhost/final"})
    httpserver.expect_request("/final").respond_with_data("via proxy")
    client = SafeHttpClient(allowed_hosts={"localhost", "sub.localhost"}, retries=0)
    try:
        # Only the proxy can reach /final. The redirect has no local server port.
        url = httpserver.url_for("/start").replace(httpserver.host, "localhost")
        assert client.get(url).text == "via proxy"
        with pytest.raises(HostBoundaryError):
            client.get("http://other.example")
    finally:
        client.close()


def test_direct_override_replaces_config_and_can_be_cleared(tmp_path, monkeypatch):
    from acquire_research_papers.network import direct_mounts
    monkeypatch.setenv("ARP_CONFIG_ROOT", str(tmp_path))
    (tmp_path / "config.toml").write_text('[network]\ndirect_hosts = ["example.org"]\n')
    assert direct_mounts() == {"all://example.org": None}
    monkeypatch.setenv("ARP_DIRECT_HOSTS", "doi.org, API.CROSSREF.ORG")
    assert direct_mounts() == {"all://doi.org": None, "all://api.crossref.org": None}
    monkeypatch.setenv("ARP_DIRECT_HOSTS", "")
    assert direct_mounts() == {}


@pytest.mark.parametrize(("failure", "reason"), [
    (httpx.ProxyError, "proxy_error"), (httpx.ConnectTimeout, "connect_timeout"),
    (httpx.ReadTimeout, "read_timeout"), (ssl.SSLEOFError, "tls_error"),
    (ssl.SSLCertVerificationError, "certificate_error"),
])
def test_transport_errors_show_only_host_and_reason(monkeypatch, failure, reason):
    def request(*args, **kwargs):
        try:
            raise failure("secret-sentinel")
        except ssl.SSLError as exc:
            raise httpx.ConnectError(str(exc)) from exc
    client = SafeHttpClient(allowed_hosts={"example.org"}, retries=0)
    monkeypatch.setattr(client._client, "request", request)
    url = "https://example.org/private?token=secret-sentinel"
    with pytest.raises(NetworkTransient) as caught:
        client.get(url)
    assert str(caught.value) == f"network retries exhausted for example.org ({reason})"
    assert str(HttpStatusError(403, url)) == "HTTP 403 for example.org"
    assert str(RateLimited(429, url)) == "HTTP 429 for example.org"
    client.close()
