from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from acquire_research_papers import __version__
from acquire_research_papers.network import direct_mounts, transport_reason


def request_host(url: str) -> str:
    try:
        return urlsplit(url).hostname or "unknown host"
    except ValueError:
        return "unknown host"


class HostBoundaryError(ValueError):
    """A request or redirect escaped the adapter's approved hosts."""


class HttpStatusError(RuntimeError):
    def __init__(self, status_code: int, url: str, *, bot_challenge: bool = False) -> None:
        super().__init__(f"HTTP {status_code} for {request_host(url)}")
        self.status_code = status_code
        self.url = url
        # The site answered with a bot check (e.g. Cloudflare) rather than an access decision.
        self.bot_challenge = bot_challenge


_MAX_RETRY_AFTER_SECONDS = 300.0


def _bounded_retry_after(value: object) -> float | None:
    if not isinstance(value, (int, float, str)):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, _MAX_RETRY_AFTER_SECONDS)


class RateLimited(HttpStatusError):
    """A provider explicitly requested that acquisition stop."""

    def __init__(
        self,
        status_code: int,
        url: str,
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(status_code, url)
        self.retry_after_seconds = _bounded_retry_after(retry_after_seconds)


class NetworkTransient(RuntimeError):
    """Bounded connection retries were exhausted."""


_SENSITIVE_HEADERS = {
    "authorization",
    "cookie",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "x-els-apikey",
}


class SafeHttpClient:
    def __init__(
        self,
        *,
        allowed_hosts: set[str] | frozenset[str],
        timeout: float = 30.0,
        max_redirects: int = 5,
        retries: int = 2,
        sleeper: Callable[[float], None] = time.sleep,
        user_agent: str | None = None,
        trust_env: bool = True,
        backoff_seconds: float = 0.25,
    ) -> None:
        self.allowed_hosts = frozenset(host.casefold().rstrip(".") for host in allowed_hosts)
        self.max_redirects = max_redirects
        self.retries = retries
        self.backoff_seconds = backoff_seconds
        self._sleeper = sleeper
        self._client = httpx.Client(
            follow_redirects=False,
            timeout=httpx.Timeout(timeout),
            headers={"User-Agent": user_agent or f"acquire-research-papers/{__version__}"},
            trust_env=trust_env,
            mounts=direct_mounts() if trust_env else None,
        )

    def close(self) -> None:
        self._client.close()

    def _hostname(self, url: str) -> str:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise HostBoundaryError("unsupported request URL")
        hostname = parsed.hostname.casefold().rstrip(".")
        if hostname not in self.allowed_hosts:
            raise HostBoundaryError(f"host is outside adapter boundary: {hostname}")
        return hostname

    def _request_with_retries(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str] | None,
        json_data: Any = None,
    ) -> httpx.Response:
        last_error: Exception | None = None
        retries = self.retries if method == "GET" else 0
        for attempt in range(retries + 1):
            try:
                response = self._client.request(method, url, headers=headers, json=json_data)
            except httpx.TransportError as exc:
                last_error = exc
                if attempt == retries:
                    raise NetworkTransient(
                        f"network retries exhausted for {request_host(url)} ({transport_reason(exc)})"
                    ) from exc
                self._sleeper(self.backoff_seconds * (2**attempt))
                continue
            if response.status_code == 429:
                raise RateLimited(
                    429,
                    url,
                    retry_after_seconds=_bounded_retry_after(
                        response.headers.get("Retry-After")
                    ),
                )
            if 500 <= response.status_code <= 599:
                if attempt == retries:
                    raise HttpStatusError(response.status_code, url)
                self._sleeper(self.backoff_seconds * (2**attempt))
                continue
            if response.status_code >= 400:
                raise HttpStatusError(
                    response.status_code, url,
                    bot_challenge=response.headers.get("cf-mitigated", "").casefold() == "challenge",
                )
            return response
        raise NetworkTransient(f"network retries exhausted for {request_host(url)}") from last_error

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_data: Any = None,
    ) -> httpx.Response:
        normalized_method = method.upper()
        if normalized_method not in {"GET", "POST"}:
            raise ValueError(f"unsupported HTTP method: {method}")
        current_url = url
        current_host = self._hostname(current_url)
        current_headers = dict(headers or {})
        for redirect_count in range(self.max_redirects + 1):
            response = self._request_with_retries(
                normalized_method,
                current_url,
                current_headers,
                json_data,
            )
            if response.status_code not in {301, 302, 303, 307, 308}:
                return response
            if normalized_method != "GET":
                raise HttpStatusError(response.status_code, current_url)
            if redirect_count == self.max_redirects:
                raise HttpStatusError(response.status_code, current_url)
            location = response.headers.get("Location")
            if not location:
                raise HttpStatusError(response.status_code, current_url)
            target_url = urljoin(current_url, location)
            target_host = self._hostname(target_url)
            if target_host != current_host:
                current_headers = {
                    name: value
                    for name, value in current_headers.items()
                    if name.casefold() not in _SENSITIVE_HEADERS
                }
            current_url = target_url
            current_host = target_host
        raise AssertionError("redirect loop escaped its bound")

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        return self.request("GET", url, headers=headers)

    def post_json(
        self,
        url: str,
        payload: Any,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        return self.request("POST", url, headers=headers, json_data=payload)
