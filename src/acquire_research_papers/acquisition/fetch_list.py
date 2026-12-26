"""Fetch an explicit list of DOIs or official URLs in one process (``fetch --input-file``).

One process means one shared IEEE browser and one institution login for the whole list. Each
input gets one ledger row (``fetch-ledger.jsonl`` in the output directory), rewritten after every
paper, so an interrupted list can be inspected and rerun: papers already verified in the same
output are answered from the registry without contacting the publisher again.
"""
from __future__ import annotations

import json
import os
import shlex
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from acquire_research_papers.acquisition.corpus import _HostGuard, _batch_lock, normalized_state
from acquire_research_papers.acquisition.outcomes import failure_outcome
from acquire_research_papers.acquisition.retry import RetrySchedule, earliest_retry, normalized_host
from acquire_research_papers.acquisition.router import (
    canonical_landing_url,
    doi_publisher_host,
    landing_url_key,
)
from acquire_research_papers.artifacts import atomic_write_bytes, sha256_file
from acquire_research_papers.delivery import DeliveryResult
from acquire_research_papers.models import DOI_HOSTS, doi_reference

LEDGER_FILE = "fetch-ledger.jsonl"
MAX_INPUTS = 1000


def _command_argument(value: str) -> str:
    """Quote a suggested command argument for PowerShell or a POSIX shell."""
    quoted = shlex.quote(value)
    if os.name == "nt" and quoted != value:
        return "'" + value.replace("'", "''") + "'"
    return quoted


def _key(value: str) -> str:
    doi = doi_reference(value)
    if doi:
        return f"doi:{doi}"
    # Paper IDs in the path or query can be case-sensitive (e.g. OpenReview).
    try:
        return "url:" + landing_url_key(value)
    except ValueError:
        return "invalid:" + value


def read_input_list(path: Path) -> list[str]:
    """One DOI or official URL per line; blank lines and ``#`` comments are skipped."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"--input-file could not be read as UTF-8 text: {path}") from exc
    inputs: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        key = _key(value)
        if key in seen:
            continue  # the same paper twice would only be answered from the registry again
        seen.add(key)
        inputs.append(value)
    if not inputs:
        raise ValueError("--input-file lists no DOI or official URL")
    if len(inputs) > MAX_INPUTS:
        raise ValueError(f"--input-file lists more than {MAX_INPUTS} papers; split the list")
    return inputs


def input_host(value: str) -> str:
    """The publisher host an input will reach, named offline for request spacing."""
    candidate = value.strip()
    parsed = urlsplit(candidate)
    if parsed.scheme in {"http", "https"} and parsed.hostname:
        host = normalized_host(parsed.hostname)
        if host in DOI_HOSTS:
            return doi_publisher_host(doi_reference(candidate)) or host
        try:
            return normalized_host(urlsplit(canonical_landing_url(candidate)).hostname or host)
        except ValueError:
            return host
    return doi_publisher_host(doi_reference(candidate)) or "doi.org"


def _row(index: int, value: str, outcome: Mapping[str, Any]) -> dict[str, Any]:
    state = normalized_state(outcome)
    row: dict[str, Any] = {
        "index": index, "input": value, "state": state,
        "error_code": "" if state == "delivered" else str(outcome.get("error_code", "")),
        "message": " ".join(str(outcome.get("message") or "").split())[:500],
        "pdf": "", "bibtex": "", "provenance": "", "pdf_sha256": "", "bibtex_sha256": "",
        "provenance_sha256": "",
        **({"retry_at": outcome["retry_at"]} if outcome.get("retry_at") else {}),
    }
    if state == "delivered":
        for kind in ("pdf", "bibtex", "provenance"):
            row[kind] = str(outcome[kind])
            row[f"{kind}_sha256"] = sha256_file(Path(row[kind]))
    return row


def _ledger_line(row: Mapping[str, Any]) -> bytes:
    return (json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode()


class FetchListWorkflow:
    def __init__(
        self,
        *,
        fetch: Callable[[str, Path], DeliveryResult],
        cached: Callable[[str, Path], Mapping[str, Path] | None] | None = None,
        min_host_interval_seconds: float = 0.0,
        host_intervals: Mapping[str, float] | None = None,
        transient_failure_limit: int = 3,
        sleeper: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.fetch = fetch
        self.cached = cached
        self.min_host_interval_seconds = min_host_interval_seconds
        self.host_intervals = dict(host_intervals or {})
        self.transient_failure_limit = transient_failure_limit
        self._sleeper = sleeper
        self._monotonic = monotonic
        self._progress = progress or (lambda event: None)

    def run(self, inputs: list[str], output: Path, *, command: str = "arp") -> dict[str, Any]:
        with _batch_lock(output):
            return self._fetch_all(inputs, output, command)

    def _fetch_all(self, inputs: list[str], output: Path, command: str) -> dict[str, Any]:
        ledger_path = output / LEDGER_FILE
        guard = _HostGuard(
            schedule=RetrySchedule(output),
            min_interval_seconds=self.min_host_interval_seconds,
            transient_failure_limit=self.transient_failure_limit,
            sleeper=self._sleeper, monotonic=self._monotonic, host_intervals=self.host_intervals,
        )
        rows: list[dict[str, Any]] = []
        interrupted = False

        # Serialize each row once while retaining atomic, whole-file checkpoints.
        ledger = bytearray()

        total = len(inputs)

        def acquire(index: int, value: str) -> Mapping[str, Any]:
            try:
                host = input_host(value)
            except ValueError:
                return {"error_code": "contract_error", "message": "invalid input URL"}
            # A cache hit never consumes publisher quota or resets its failure streak.
            started = {"event": "paper_started", "index": index, "total": total, "input": value}
            if self.cached is not None:
                try:
                    cached = self.cached(value, output)
                except Exception as exc:
                    return failure_outcome(exc)
                if cached is not None:
                    self._progress({**started, "cached": True})
                    return {**cached, "status": "delivered"}
            paused = guard.paused(host, doi_reference(value) is not None)
            if paused is not None:
                return paused
            guard.wait(host)
            self._progress(started)
            try:
                result = self.fetch(value, output)
                outcome = {"status": "delivered", "pdf": result.pdf,
                           "bibtex": result.bibtex, "provenance": result.provenance}
            except Exception as exc:
                # Keep internal pause hints for the guard. Rows only expose public fields.
                outcome = failure_outcome(exc)
            return guard.record(host, outcome)

        try:
            for index, value in enumerate(inputs, start=1):
                outcome = acquire(index, value)
                try:
                    row = _row(index, value, outcome)
                except OSError:
                    # A concurrent move or unreadable file invalidates just this delivery.
                    row = _row(index, value, {"error_code": "contract_error",
                                              "message": "cannot verify delivered files"})
                ledger.extend(_ledger_line(row))
                try:
                    atomic_write_bytes(ledger_path, bytes(ledger))
                    rows.append(row)
                except KeyboardInterrupt:
                    # Ctrl+C may arrive after the atomic replacement but before append.
                    # Count the row only when the entire checkpoint matches this run.
                    if len(rows) < index:
                        with suppress(OSError), ledger_path.open("rb") as stream:
                            if stream.read(len(ledger) + 1) == ledger:
                                rows.append(row)
                    raise
                self._progress({"event": "paper_finished", "index": index, "total": total,
                                "state": row["state"], "error_code": row["error_code"],
                                **({"retry_at": row["retry_at"]} if "retry_at" in row else {})})
        except KeyboardInterrupt:
            # Stop during a request, verification, checkpoint or progress notification.
            interrupted = True
        not_attempted = inputs[len(rows):]
        if not rows and not ledger_path.exists():
            atomic_write_bytes(ledger_path, b"")
        if guard.schedule.hosts and rows:
            # Only rewrite the final ledger if a later 429 changed an earlier retry.
            changed = False
            for row in rows:
                if row["state"] == "retryable":
                    value = row["input"]
                    changed |= guard.refresh_retry(row, input_host(value), doi_reference(value) is not None)
            if changed:
                try:
                    atomic_write_bytes(ledger_path, b"".join(map(_ledger_line, rows)))
                except KeyboardInterrupt:
                    # The schedule is already durable. Keep the result aligned with the last
                    # committed ledger even if Ctrl+C interrupted its final refresh.
                    interrupted = True
                    rows = [json.loads(line) for line in ledger_path.read_bytes().splitlines()]
        counts = {state: sum(row["state"] == state for row in rows)
                  for state in ("delivered", "manual_required", "retryable", "contract_error")}
        quoted_output = _command_argument(str(output))
        next_actions: list[dict[str, Any]] = [
            {"action": "manual-fetch", "input": row["input"], "reason": row["error_code"],
             "command": f"{command} manual-fetch --input {_command_argument(row['input'])} "
                        f"--output {quoted_output}"}
            for row in rows if row["state"] == "manual_required"
        ]
        next_retry = earliest_retry(rows)
        timing = {"next_retry_at": next_retry} if next_retry else {}
        if counts["retryable"] or not_attempted:
            next_actions.append({
                "action": "rerun", **timing,
                "reason": ("interrupted" if not_attempted else "retryable"),
                "message": "rerun the same fetch --input-file command with the same --output "
                           "later; verified papers are not fetched again",
            })
        return {
            "status": "delivered" if counts["delivered"] == total else "partial",
            "total": total, **counts, "not_attempted": len(not_attempted),
            "interrupted": interrupted, **timing,
            "fetch_ledger": str(ledger_path),
            "items": [{key: row[key] for key in ("index", "input", "state", "error_code",
                                                  "message", "pdf", "bibtex", "provenance",
                                                  "retry_at") if key in row}
                      for row in rows],
            "next_actions": next_actions,
        }
