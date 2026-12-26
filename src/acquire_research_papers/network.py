"""Per-host proxy preferences and public, value-free connection diagnostics."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property
import os
import re
import ssl
import tomllib

import httpx

from acquire_research_papers import __version__
from acquire_research_papers.paths import AppPaths


_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class NetworkConfigurationError(ValueError):
    """A local network setting prevented construction of an HTTP client."""


def _read_routes() -> tuple[str, dict[str, None]]:
    """Select httpx's default transport only for explicit, exact DNS names.

    Leaving trust_env enabled preserves TLS certificate settings and the proxy
    configuration for all other destinations, including redirects.
    """
    override = os.environ.get("ARP_DIRECT_HOSTS")
    if override is not None:
        source = "environment"
        values = override.split(",") if override.strip() else []
    else:
        try:
            with AppPaths.default().config_paths.settings.open("rb") as stream:
                network = tomllib.load(stream).get("network", {})
        except FileNotFoundError:
            return "default", {}
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            raise NetworkConfigurationError("Cannot read network settings in config.toml") from None
        if not isinstance(network, dict):
            raise NetworkConfigurationError("Use a [network] table in config.toml")
        source = "config" if "direct_hosts" in network else "default"
        values = network.get("direct_hosts", [])
    invalid = "Use exact host names in network.direct_hosts or ARP_DIRECT_HOSTS"
    if not isinstance(values, list):
        raise NetworkConfigurationError(invalid)
    mounts: dict[str, None] = {}
    for value in values:
        host = value.strip().lower().removesuffix(".") if isinstance(value, str) else ""
        if len(host) > 253 or not all(_LABEL.fullmatch(part) for part in host.split(".")):
            raise NetworkConfigurationError(invalid)
        mounts[f"all://{host}"] = None
    return source, mounts


class NetworkSession:
    """One command's lazy routing and TLS state. Clients keep separate cookies and pools."""

    def __init__(self) -> None:
        self.clients: set[httpx.Client] = set()

    @cached_property
    def routes(self) -> tuple[str, dict[str, None]]:
        return _read_routes()

    @cached_property
    def _tls(self) -> ssl.SSLContext:
        return httpx.create_ssl_context()

    def client(
        self, *, timeout: float, user_agent: str | None = None, trust_env: bool = True,
    ) -> httpx.Client:
        mounts = self.routes[1] if trust_env else None
        try:
            return httpx.Client(
                follow_redirects=False, timeout=timeout, trust_env=trust_env, mounts=mounts,
                verify=self._tls if trust_env else True,
                headers={"User-Agent": user_agent or f"acquire-research-papers/{__version__}"},
            )
        except (httpx.InvalidURL, OSError, ImportError, ValueError) as exc:
            # httpx errors can include proxy credentials or certificate paths.
            raise NetworkConfigurationError(
                "Cannot initialize HTTP client. Check proxy and TLS certificate settings "
                f"({type(exc).__name__})."
            ) from None


_SESSION: ContextVar[NetworkSession | None] = ContextVar("arp_network_session", default=None)


def current_network() -> NetworkSession:
    return _SESSION.get() or NetworkSession()


def direct_mounts() -> dict[str, None]:
    return current_network().routes[1].copy()


@contextmanager
def network_session() -> Iterator[None]:
    """Own the clients constructed by this command only, even for nested CLI calls."""
    session = NetworkSession()
    token = _SESSION.set(session)
    try:
        yield
    finally:
        _SESSION.reset(token)
        while session.clients:
            session.clients.pop().close()


def transport_reason(error: BaseException) -> str:
    """Classify wrapped TLS failures without rendering exception values."""
    cause: BaseException | None = error
    for _ in range(8):
        if cause is None:
            break
        if isinstance(cause, ssl.SSLCertVerificationError):
            return "certificate_error"
        if isinstance(cause, ssl.SSLError):
            return "tls_error"
        cause = cause.__cause__ or cause.__context__
    for kind, reason in (
        (httpx.ProxyError, "proxy_error"),
        (httpx.ConnectTimeout, "connect_timeout"),
        (httpx.ReadTimeout, "read_timeout"),
        (httpx.TimeoutException, "timeout"),
        (httpx.ConnectError, "connect_error"),
        (httpx.RemoteProtocolError, "protocol_error"),
    ):
        if isinstance(error, kind):
            return reason
    return "network_error"
