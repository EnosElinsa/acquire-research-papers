from datetime import UTC, datetime
from email.utils import formatdate

import httpx
import pytest

from acquire_research_papers.acquisition.outcomes import failure_outcome, public_outcome
from acquire_research_papers.http import RateLimited, SafeHttpClient
from acquire_research_papers.resolver import DoiRedirectResolver


@pytest.mark.parametrize("host", ["publisher.example", "doi.org"])
@pytest.mark.parametrize("as_date", [False, True])
def test_429_preserves_acquisition_delay_without_repeating_request(monkeypatch, host, as_date):
    now = 1_800_000_000
    monkeypatch.setattr("acquire_research_papers.http.time.time", lambda: now + 0.5)
    retry_after = formatdate(now + 600, usegmt=True) if as_date else "600"
    calls = []
    waits = []

    def send(self, request, **kwargs):
        calls.append(request.url.host)
        return httpx.Response(429, request=request, headers={"Retry-After": retry_after})

    monkeypatch.setattr(httpx.Client, "send", send)
    with pytest.raises(RateLimited) as caught:
        if host == "doi.org":
            DoiRedirectResolver(sleeper=waits.append).resolve("10.1000/private")
        else:
            client = SafeHttpClient(allowed_hosts={host}, sleeper=waits.append)
            try:
                client.get(f"https://{host}/private?token=secret")
            finally:
                client.close()

    assert calls == [host]
    assert waits == []
    assert caught.value.retry_after_seconds == 300.0
    assert public_outcome(failure_outcome(caught.value)) == {
        "error_code": "rate_limited",
        "message": f"HTTP 429 from {host}",
        "retry_after_seconds": 600,
    }


@pytest.mark.parametrize("value", [
    None, "", "invalid-secret", "0", "-1", "NaN", "Inf", "1e999", True, 10**400,
    "1_000", "1e9", "+25", "２５", "600, 300",
    "Mon, 31 Feb 2031 11:45:00 GMT", "Sun, 06 Nov 1994 08:49:37 GMT",
    "Sun, 06 Nov 99999999999999999999999 08:49:37 GMT",
    "Sun, 01 Jan 2040 00:00:00 NOPE", "Sun, 01 Jan 2040 00:00:00",
    "Sun, 01 Jan 2040 00:00:00 GMT extra", "Sun, 01 Jan 2040 00:00:00 +0000",
    "Bad, 01 Jan 2040 00:00:00 GMT", "Sun, 01 Jan 2040 24:00:00 GMT",
    "Sunday, 01-Jan-40 00:00:00", "Sun Jan  1 00:00:00 2040 GMT",
    "Sun, 01 Jan 0040 00:00:00 GMT", "Mon, 01 Jan 2040 00:00:00 GMT",
])
def test_unusable_or_elapsed_retry_after_adds_no_delay(monkeypatch, value):
    monkeypatch.setattr("acquire_research_papers.http.time.time", lambda: 1_800_000_000)
    error = RateLimited(429, "https://example.org/?token=secret", retry_after_seconds=value)
    assert failure_outcome(error) == {
        "error_code": "rate_limited",
        "message": "HTTP 429 from example.org",
    }


@pytest.mark.parametrize("value", [
    "Sun, 06 Nov 1994 08:49:37 GMT",
    "Sunday, 06-Nov-94 08:49:37 GMT",
    "Sun Nov  6 08:49:37 1994",
])
def test_http_date_formats_are_utc(monkeypatch, value):
    monkeypatch.setattr("acquire_research_papers.http.time.time", lambda: 784111770.5)
    error = RateLimited(429, "https://example.org/", retry_after_seconds=value)
    assert error.retry_after_seconds == 6.5
    assert failure_outcome(error)["retry_after_seconds"] == 7


@pytest.mark.parametrize(("year", "expected"), [(2019, False), (2020, True), (2069, True)])
def test_obsolete_http_date_uses_rolling_century(monkeypatch, year, expected):
    now = datetime(year, 1, 1, tzinfo=UTC)
    monkeypatch.setattr("acquire_research_papers.http.time.time", now.timestamp)
    error = RateLimited(429, "https://example.org/",
                        retry_after_seconds="Wednesday, 01-Jan-70 00:00:00 GMT")
    delay = (datetime(2070, 1, 1, tzinfo=UTC) - now).total_seconds()
    assert error.requested_retry_after_seconds == (delay if expected else None)


@pytest.mark.parametrize(("value", "delay"), [
    (0.01, 1), ("2.5", 3), ("999999999", 999999999), ("\t  030 \t", 30),
])
def test_acquisition_delay_rounds_up_without_shortening_long_waits(value, delay):
    error = RateLimited(429, "https://example.org/", retry_after_seconds=value)
    assert failure_outcome(error)["retry_after_seconds"] == delay
