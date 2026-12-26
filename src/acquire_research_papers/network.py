"""Per-host proxy preferences and public, value-free connection diagnostics."""
from __future__ import annotations

import os
import re
import ssl
import tomllib

import httpx

from acquire_research_papers.paths import AppPaths


_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def direct_mounts() -> dict[str, None]:
    """Select httpx's default transport only for explicit, exact DNS names.

    Leaving trust_env enabled preserves TLS certificate settings and the proxy
    configuration for all other destinations, including redirects.
    """
    override = os.environ.get("ARP_DIRECT_HOSTS")
    if override is not None:
        values = override.split(",") if override.strip() else []
    else:
        try:
            with AppPaths.default().config_paths.settings.open("rb") as stream:
                network = tomllib.load(stream).get("network", {})
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            raise ValueError("Cannot read network settings in config.toml") from None
        values = network.get("direct_hosts", []) if isinstance(network, dict) else None
    invalid = "Use exact host names in network.direct_hosts or ARP_DIRECT_HOSTS"
    if not isinstance(values, list):
        raise ValueError(invalid)
    mounts: dict[str, None] = {}
    for value in values:
        host = value.strip().lower().removesuffix(".") if isinstance(value, str) else ""
        if len(host) > 253 or not all(_LABEL.fullmatch(part) for part in host.split(".")):
            raise ValueError(invalid)
        mounts[f"all://{host}"] = None
    return mounts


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
