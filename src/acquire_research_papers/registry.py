from __future__ import annotations

import json
import re
import sqlite3
import threading
import unicodedata
import uuid
import weakref
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from acquire_research_papers.acquisition.router import landing_url_key
from acquire_research_papers.artifacts import sha256_file
from acquire_research_papers.models import ErrorCode, PaperStatus, doi_reference, normalize_doi


class StateTransitionError(ValueError):
    """A paper was asked to skip a required durable state."""


ALLOWED_TRANSITIONS: dict[PaperStatus, set[PaperStatus]] = {
    PaperStatus.DISCOVERED: {
        PaperStatus.AUTO_ACCEPTED,
        PaperStatus.PENDING_REVIEW,
        PaperStatus.REJECTED,
    },
    PaperStatus.AUTO_ACCEPTED: {PaperStatus.RESOLVING},
    PaperStatus.RESOLVING: {PaperStatus.DOWNLOADED},
    PaperStatus.DOWNLOADED: {PaperStatus.PAIR_VERIFIED},
    PaperStatus.PAIR_VERIFIED: {
        PaperStatus.TEMPORARILY_PARSED,
        PaperStatus.NUMBERED,
        PaperStatus.DELIVERED,
    },
    PaperStatus.TEMPORARILY_PARSED: {PaperStatus.NUMBERED, PaperStatus.DELIVERED},
    PaperStatus.NUMBERED: {PaperStatus.DELIVERED},
}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _url_key(value: object) -> str:
    # A malformed row in an older registry must not prevent opening the database.
    if isinstance(value, str):
        try:
            return landing_url_key(value)
        except ValueError:
            pass
    return ""


def _identity_part(value: str | None) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").casefold()
    return re.sub(r"[^\w]+", "", normalized)


def _identity_key(
    title: str,
    year: int | None,
    first_author: str | None,
    venue: str | None,
) -> str:
    return "|".join(
        (_identity_part(title), str(year or ""), _identity_part(first_author), _identity_part(venue))
    )


class Registry:
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        # Only pass the connection's method. A bound Registry method would keep
        # the owner alive and defeat cleanup of abandoned or cyclic applications.
        self._close = weakref.finalize(self, self._connection.close)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._initialize()

    def _initialize(self) -> None:
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS papers (
                paper_id TEXT PRIMARY KEY,
                doi TEXT UNIQUE,
                identity_key TEXT NOT NULL UNIQUE,
                canonical_title TEXT NOT NULL,
                year INTEGER,
                first_author TEXT,
                venue TEXT,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS artifacts (
                artifact_id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id TEXT NOT NULL REFERENCES papers(paper_id),
                kind TEXT NOT NULL,
                path TEXT,
                sha256 TEXT,
                source_url TEXT,
                created_at TEXT NOT NULL,
                UNIQUE(paper_id, kind, sha256)
            );

            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                spec_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS task_candidates (
                task_id TEXT NOT NULL REFERENCES tasks(task_id),
                paper_id TEXT NOT NULL REFERENCES papers(paper_id),
                score REAL,
                decision TEXT,
                reasons_json TEXT,
                PRIMARY KEY(task_id, paper_id)
            );

            CREATE TABLE IF NOT EXISTS provenance (
                provenance_id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id TEXT NOT NULL REFERENCES papers(paper_id),
                source TEXT NOT NULL,
                source_url TEXT,
                url_key TEXT,
                payload_json TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS provenance_by_paper ON provenance(paper_id, provenance_id);

            CREATE TABLE IF NOT EXISTS evidence (
                evidence_id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT,
                paper_id TEXT NOT NULL REFERENCES papers(paper_id),
                claim_id TEXT,
                relation TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS number_allocations (
                task_id TEXT NOT NULL,
                group_name TEXT NOT NULL,
                paper_id TEXT NOT NULL REFERENCES papers(paper_id),
                number INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY(task_id, group_name, paper_id),
                UNIQUE(task_id, group_name, number)
            );

            CREATE TABLE IF NOT EXISTS events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id TEXT NOT NULL REFERENCES papers(paper_id),
                from_status TEXT,
                to_status TEXT,
                error_code TEXT,
                message TEXT,
                created_at TEXT NOT NULL
            );
            """
        )

        # Keep the original landing URL. Older clients can still insert rows
        # without a key, so backfill only those rows on the next open.
        def has_key() -> bool:
            columns = self._connection.execute("PRAGMA table_info(provenance)")
            return "url_key" in {row["name"] for row in columns}

        if not has_key():
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                if not has_key():  # A second opener may have finished the migration.
                    self._connection.execute("ALTER TABLE provenance ADD COLUMN url_key TEXT")
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS provenance_by_key ON provenance(url_key, provenance_id)"
        )
        if self._connection.execute("SELECT 1 FROM provenance WHERE url_key IS NULL LIMIT 1").fetchone():
            self._connection.create_function("arp_url_key", 1, _url_key)
            self._connection.execute(
                "UPDATE provenance SET url_key = arp_url_key(source_url) WHERE url_key IS NULL"
            )

    def close(self) -> None:
        self._close()

    def journal_mode(self) -> str:
        row = self._connection.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower()

    def upsert_paper(
        self,
        *,
        title: str,
        doi: str | None = None,
        year: int | None = None,
        first_author: str | None = None,
        venue: str | None = None,
        landing_url: str | None = None,
    ) -> str:
        normalized_doi = normalize_doi(doi)
        # Metadata cannot distinguish e.g. two editorials in the same issue. Existing
        # registries still find their DOI rows through the unique DOI column.
        if normalized_doi:
            identity = f"doi:{normalized_doi}"
        elif landing_url:
            identity = f"url:{landing_url_key(landing_url)}"
        else:
            identity = _identity_key(title, year, first_author, venue)
        timestamp = _now()
        paper_id = uuid.uuid4().hex
        with self._lock:
            self._connection.execute(
                """
                INSERT OR IGNORE INTO papers (
                    paper_id, doi, identity_key, canonical_title, year, first_author, venue,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    paper_id,
                    normalized_doi,
                    identity,
                    title.strip(),
                    year,
                    first_author,
                    venue,
                    PaperStatus.DISCOVERED.value,
                    timestamp,
                    timestamp,
                ),
            )
            if normalized_doi:
                row = self._connection.execute(
                    "SELECT paper_id FROM papers WHERE doi = ?", (normalized_doi,)
                ).fetchone()
            else:
                row = self._connection.execute(
                    "SELECT paper_id FROM papers WHERE identity_key = ?", (identity,)
                ).fetchone()
        if row is None:
            raise RuntimeError("paper upsert did not produce a durable record")
        return str(row["paper_id"])

    def status(self, paper_id: str) -> PaperStatus:
        row = self._connection.execute(
            "SELECT status FROM papers WHERE paper_id = ?", (paper_id,)
        ).fetchone()
        if row is None:
            raise KeyError(paper_id)
        return PaperStatus(row["status"])

    def transition(self, paper_id: str, target: PaperStatus) -> None:
        with self._lock:
            current = self.status(paper_id)
            if current is target:
                return
            if target not in ALLOWED_TRANSITIONS.get(current, set()):
                raise StateTransitionError(f"illegal paper transition: {current.value} -> {target.value}")
            timestamp = _now()
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._connection.execute(
                    "UPDATE papers SET status = ?, updated_at = ? WHERE paper_id = ? AND status = ?",
                    (target.value, timestamp, paper_id, current.value),
                )
                if cursor.rowcount != 1:
                    raise StateTransitionError("paper state changed concurrently")
                self._connection.execute(
                    """
                    INSERT INTO events (paper_id, from_status, to_status, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (paper_id, current.value, target.value, timestamp),
                )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def record_error(self, paper_id: str, code: ErrorCode, message: str) -> None:
        current = self.status(paper_id)
        self._connection.execute(
            """
            INSERT INTO events (
                paper_id, from_status, to_status, error_code, message, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (paper_id, current.value, current.value, code.value, message, _now()),
        )

    def record_artifact(
        self,
        paper_id: str,
        *,
        kind: str,
        path: Path,
        sha256: str,
        source_url: str,
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO artifacts (paper_id, kind, path, sha256, source_url, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(paper_id, kind, sha256) DO UPDATE SET
                path = excluded.path,
                source_url = excluded.source_url
            """,
            (paper_id, kind, str(path.resolve()), sha256, source_url, _now()),
        )

    def record_provenance(
        self,
        paper_id: str,
        *,
        source: str,
        source_url: str,
        payload: dict[str, Any],
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO provenance (paper_id, source, source_url, url_key, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                paper_id,
                source,
                source_url,
                _url_key(source_url),
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                _now(),
            ),
        )

    def verified_delivery(self, reference: str, output_root: Path) -> dict[str, Path] | None:
        doi = doi_reference(reference)
        url_key = "" if doi else _url_key(reference)
        if doi:
            rows = self._connection.execute(
                "SELECT paper_id, status FROM papers WHERE doi = ?",
                (doi,),
            ).fetchall()
        else:
            if not url_key:
                return None
            rows = self._connection.execute(
                """
                SELECT p.paper_id, p.status
                FROM papers AS p
                JOIN provenance AS v ON v.paper_id = p.paper_id
                WHERE v.url_key = ?
                GROUP BY p.paper_id
                ORDER BY MAX(v.provenance_id) DESC
                """,
                (url_key,),
            ).fetchall()
        # A URL may have deliveries under both the old metadata ID and the
        # new URL ID in different output directories.
        destination = output_root.resolve()
        for row in rows:
            if row["status"] == PaperStatus.DELIVERED.value:
                paths = self._verified_paths(row["paper_id"], url_key, destination)
                if paths:
                    return paths
        return None

    def _verified_paths(self, paper_id: str, url_key: str, destination: Path) -> dict[str, Path] | None:
        kinds = ("pdf", "bibtex", "provenance")
        payloads = self._connection.execute(
            "SELECT url_key, payload_json FROM provenance WHERE paper_id = ? ORDER BY provenance_id DESC",
            (paper_id,),
        ).fetchall()
        legacy: list[dict[str, Any]] = []
        for entry in payloads:
            # Pre-upgrade papers without a DOI could share an ID across URLs.
            if url_key and entry["url_key"] != url_key:
                continue
            try:
                payload = json.loads(entry["payload_json"])
                if not isinstance(payload, dict):
                    continue
                if "delivery_sha256" not in payload:
                    legacy.append(payload)
                    continue
                # Every hash and path must come from one successful delivery. The
                # artifacts table alone retains only the latest path per hash.
                paths = {kind: Path(payload[kind]).resolve() for kind in kinds}
                if (all(destination in path.parents for path in paths.values())
                        and all(path.is_file() and sha256_file(path) == payload["delivery_sha256"][kind]
                                for kind, path in paths.items())):
                    return paths
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                continue
        if not legacy:
            return None
        # Older registries bind paths in provenance and hashes in artifacts.
        artifact_rows = self._connection.execute(
            """
            SELECT kind, path, sha256
            FROM artifacts
            WHERE paper_id = ? AND kind IN ('pdf', 'bibtex', 'provenance')
            ORDER BY artifact_id DESC
            """,
            (paper_id,),
        ).fetchall()
        known = {(item["kind"], item["path"], item["sha256"]) for item in artifact_rows}
        for payload in legacy:
            try:
                if not payload and len(artifact_rows) == 3 and len(payloads) == 1:
                    payload = {item["kind"]: item["path"] for item in artifact_rows}
                paths = {kind: Path(payload[kind]).resolve() for kind in kinds}
                if not all(destination in path.parents and path.is_file()
                           and (kind, str(path), sha256_file(path)) in known
                           for kind, path in paths.items()):
                    continue
                # Legacy artifacts may be valid hashes of another paper that
                # overwrote the same paths. Check the actual delivery proof.
                if url_key and any(entry["url_key"] != url_key for entry in payloads):
                    proof = json.loads(paths["provenance"].read_bytes())
                    if (not isinstance(proof, dict)
                            or _url_key(proof.get("official_landing_url")) != url_key):
                        continue
                return paths
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                continue
        return None

    def events(self, paper_id: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            """
            SELECT from_status, to_status, error_code, message, created_at
            FROM events WHERE paper_id = ? ORDER BY event_id
            """,
            (paper_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def create_verified_paper(self, title: str, doi: str) -> str:
        paper_id = self.upsert_paper(title=title, doi=doi)
        for status in (
            PaperStatus.AUTO_ACCEPTED,
            PaperStatus.RESOLVING,
            PaperStatus.DOWNLOADED,
            PaperStatus.PAIR_VERIFIED,
        ):
            self.transition(paper_id, status)
        return paper_id

    def allocate_number(self, task_id: str, group_name: str, paper_id: str) -> int:
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                row = self._connection.execute(
                    """
                    SELECT number FROM number_allocations
                    WHERE task_id = ? AND group_name = ? AND paper_id = ?
                    """,
                    (task_id, group_name, paper_id),
                ).fetchone()
                if row is not None:
                    self._connection.execute("COMMIT")
                    return int(row["number"])
                row = self._connection.execute(
                    """
                    SELECT COALESCE(MAX(number), 0) + 1 AS next_number
                    FROM number_allocations WHERE task_id = ? AND group_name = ?
                    """,
                    (task_id, group_name),
                ).fetchone()
                number = int(row["next_number"])
                self._connection.execute(
                    """
                    INSERT INTO number_allocations (
                        task_id, group_name, paper_id, number, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (task_id, group_name, paper_id, number, _now()),
                )
                self._connection.execute("COMMIT")
                return number
            except Exception:
                self._connection.execute("ROLLBACK")
                raise

    def add_evidence(self, task_id: str, payload: dict[str, Any]) -> int:
        paper_id = str(payload.get("paper_id") or "")
        claim_id = str(payload.get("claim_id") or "")
        relation = str(payload.get("relation") or "")
        if not task_id or not paper_id or not claim_id or not relation:
            raise ValueError("task_id, paper_id, claim_id, and relation are required")
        cursor = self._connection.execute(
            """
            INSERT INTO evidence (
                task_id, paper_id, claim_id, relation, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                paper_id,
                claim_id,
                relation,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                _now(),
            ),
        )
        if cursor.lastrowid is None:
            raise RuntimeError("SQLite did not report the inserted row")
        return cursor.lastrowid

    def evidence_for_task(self, task_id: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT payload_json FROM evidence WHERE task_id = ? ORDER BY evidence_id",
            (task_id,),
        ).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]
