from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from acquire_research_papers.network import current_network, transport_reason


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


_MAX_DISCOVERY_SLEEP_SECONDS = 300.0
# The mail date parser also accepts missing or unknown zones and trailing text.
# Check the three HTTP-date spellings before using it for calendar validation.
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_DAY = "(?:" + "|".join(day[:3] for day in _WEEKDAYS) + ")"
_CLOCK = r"\d\d:\d\d:\d\d"
_HTTP_DATE = re.compile(
    rf"{_DAY}, \d\d [A-Z][a-z][a-z] [1-9]\d\d\d {_CLOCK} GMT"
    rf"|(?:{'|'.join(_WEEKDAYS)}), \d\d-[A-Z][a-z][a-z]-(\d\d) {_CLOCK} GMT"
    rf"|{_DAY} [A-Z][a-z][a-z] [ \d]\d {_CLOCK} [1-9]\d\d\d",
    re.ASCII,
)


def _retry_after_seconds(value: float | str | None) -> float | None:
    """Accept delay seconds or an HTTP-date. An obsolete asctime date is also UTC."""
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip(" \t")
    try:
        if isinstance(value, str) and (match := _HTTP_DATE.fullmatch(value)):
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            now = datetime.fromtimestamp(time.time(), UTC)
            if match.group(1):
                # RFC 9110 gives two-digit years a rolling 50-year future window.
                offset = (date.year - now.year) % 100
                if offset > 50 or (offset == 50 and (date.month, date.day, date.time())
                                   > (now.month, now.day, now.time())):
                    return None
                date = date.replace(year=now.year + offset)
            if not _WEEKDAYS[date.weekday()].startswith(value[:3]):
                return None
            seconds = (date - now).total_seconds()
        elif isinstance(value, str) and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
            return None
        else:
            seconds = float(value)
    except (ValueError, OverflowError, OSError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


class RateLimited(HttpStatusError):
    """A provider explicitly requested that acquisition stop."""

    def __init__(
        self,
        status_code: int,
        url: str,
        *,
        retry_after_seconds: float | str | None = None,
    ) -> None:
        super().__init__(status_code, url)
        # Acquisition can defer a later run without extending in-process discovery sleeps.
        delay = _retry_after_seconds(retry_after_seconds)
        self.requested_retry_after_seconds = delay
        self.retry_after_seconds = (
            min(delay, _MAX_DISCOVERY_SLEEP_SECONDS) if delay is not None else None
        )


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
        self._network = current_network()
        self._client = self._network.client(
            timeout=timeout, user_agent=user_agent, trust_env=trust_env)
        self._network.clients.add(self._client)

    def close(self) -> None:
        self._client.close()
        self._network.clients.discard(self._client)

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
                    retry_after_seconds=response.headers.get("Retry-After"),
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
