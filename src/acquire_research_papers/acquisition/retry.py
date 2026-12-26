"""Remember publisher Retry-After deadlines only within a batch output directory."""
from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from acquire_research_papers.artifacts import atomic_write_bytes
from acquire_research_papers.paths import resolve_path
from acquire_research_papers.run_context import LOCK_FILE

WORK_DIRECTORY = ".arp-acquisition"
RETRY_FILE = Path(WORK_DIRECTORY) / "retry-after.json"


def utc_now() -> datetime:
    return datetime.now(UTC)


def check_work_directory(output: Path) -> None:
    root = resolve_path(output)
    work = root / WORK_DIRECTORY
    if work.is_symlink() or resolve_path(work) != work or (work.exists() and not work.is_dir()):
        raise ValueError("invalid acquisition working directory")
    for path in (work / LOCK_FILE, root / RETRY_FILE):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"invalid acquisition path for {path.name}")


def retry_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", value,
    ):
        raise ValueError("invalid acquisition retry timestamp")
    return datetime.fromisoformat(value)


def retry_deadlines(rows: Iterable[Mapping[str, Any]]) -> tuple[str | None, tuple[str, ...]]:
    """Compact job summaries retain all distinct deadlines without paper identities."""
    times = {retry_timestamp(row["retry_at"]) for row in rows if "retry_at" in row}
    now = utc_now()
    ordered = sorted(times)
    return next((t.isoformat() for t in ordered if t > now), None), tuple(t.isoformat() for t in ordered)


def earliest_retry(rows: Iterable[Mapping[str, Any]]) -> str | None:
    now = utc_now()
    deadlines = (retry_timestamp(row["retry_at"]) for row in rows if "retry_at" in row)
    first = min((t for t in deadlines if t > now), default=None)
    return first.isoformat() if first else None


def normalized_host(host: str) -> str:
    """Share one publisher bucket across case, final dots and IDNA spellings."""
    host = host.strip().rstrip(".")
    try:
        return host.encode("idna").decode("ascii").casefold().rstrip(".")
    except UnicodeError:
        return host.casefold()


def _valid_host(host: str) -> bool:
    return len(host) <= 253 and all(
        re.fullmatch(r"(?!-)[a-z0-9-]{1,63}(?<!-)", part) for part in host.split(".")
    )


class RetrySchedule:
    """Read once at batch start. Save each new limit before checkpointing the paper."""

    def __init__(self, output: Path) -> None:
        self._output = output
        self._lock = threading.Lock()
        self.hosts: dict[str, str] = {}
        now = utc_now()
        try:
            data = json.loads((output / RETRY_FILE).read_bytes())
            if (not isinstance(data, dict) or type(data.get("schema_version")) is not int
                    or data["schema_version"] != 1 or not isinstance(data.get("hosts"), dict)):
                raise ValueError
            for host, value in data["hosts"].items():
                if not _valid_host(host):
                    raise ValueError
                instant = retry_timestamp(value)
                if instant > now:
                    self.hosts[host] = instant.isoformat()
        except FileNotFoundError:
            pass
        except (OSError, ValueError, OverflowError, RecursionError) as exc:
            raise ValueError("cannot read acquisition retry-after.json; check the saved deadlines") from exc

    def deadline(self, host: str, uses_doi: bool) -> str | None:
        """A DOI may need both the resolver and the publisher to be available."""
        publisher = self.hosts.get(host)
        resolver = self.hosts.get("doi.org") if uses_doi else None
        if publisher and resolver:
            return max(publisher, resolver, key=retry_timestamp)
        return publisher or resolver

    def record(self, host: str, delay: Any) -> str | None:
        if type(delay) is not int or delay <= 0 or not _valid_host(host):
            return None
        try:
            deadline = utc_now() + timedelta(seconds=delay)
        except OverflowError:
            # An unrepresentable delay cannot be scheduled. Keep the in-run pause.
            return None
        with self._lock:
            if host in self.hosts:
                deadline = max(deadline, retry_timestamp(self.hosts[host]))
            self.hosts[host] = deadline.isoformat()
            data = {"schema_version": 1, "hosts": self.hosts}
            try:
                check_work_directory(self._output)
                atomic_write_bytes(self._output / RETRY_FILE,
                                   (json.dumps(data, sort_keys=True) + "\n").encode())
            except OSError as exc:
                raise ValueError("cannot save acquisition retry-after.json") from exc
        return deadline.isoformat()
