"""Small, host-independent execution records; never an application workflow engine."""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from acquire_research_papers.artifacts import (
    atomic_write_bytes, sanitize_artifact_value, sha256_bytes, sha256_file,
)
from acquire_research_papers.contracts import validate_contract


class RunLocked(ValueError):
    """Another process owns this run directory."""


LOCK_FILE = ".arp-run.lock"


def _record_lock_owner(path: Path, pid: int | None) -> None:
    """Write the owning process ID after the locked first byte; clear it on release.

    Only byte 0 is locked, so this second handle can rewrite the rest of the file.
    """
    try:
        with path.open("r+b") as owner:
            owner.seek(1)
            if pid is not None:
                owner.write(str(pid).encode("ascii"))
            owner.truncate()
    except OSError:
        pass  # the PID is diagnostic only; the lock itself is already held


def _lock_owner(path: Path) -> int | None:
    try:
        with path.open("rb") as handle:
            handle.seek(1)  # Windows refuses reads of the locked byte 0 itself
            text = handle.read(32).decode("ascii").strip()
    except (OSError, UnicodeError):
        return None
    return int(text) if text.isdigit() else None


def lock_state(root: Path, *, alive: Callable[[int], bool] | None = None) -> dict[str, Any]:
    """Whether a live process holds the run lock, read without touching the lock itself.

    The operating system releases the lock when its process ends, so a lock file left behind
    by an ended or killed command never blocks a rerun.
    """
    path = root.resolve() / LOCK_FILE
    if not path.exists():
        return {"state": "free"}
    from acquire_research_papers.jobs import pid_alive
    is_alive = alive or pid_alive
    pid = _lock_owner(path)
    if pid is not None and is_alive(pid):
        return {"state": "held", "pid": pid}
    state: dict[str, Any] = {"state": "free"}
    if pid is not None:
        state["ended_pid"] = pid
        state["note"] = ("the process that last held this run ended without releasing it; "
                         "the operating system released its lock, so a rerun can start")
    return state


def content_hash(value: Any) -> str:
    return sha256_bytes(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":")).encode("utf-8"))


def artifact_reference(path: Path, *, step: str = "", kind: str = "file") -> dict:
    resolved = path.resolve(strict=True)
    result = {"type": kind, "path": str(resolved), "sha256": sha256_file(resolved), "step": step}
    validate_contract(result, "artifact-reference.schema.json")
    return result


def _unchanged(references: Sequence[Mapping], hashes: dict[Path, str] | None = None) -> bool:
    hashes = {} if hashes is None else hashes
    try:
        for item in references:
            path = Path(item["path"])
            if path not in hashes:
                hashes[path] = sha256_file(path)
            if hashes[path] != item["sha256"]:
                return False
        return True
    except (OSError, KeyError, ValueError):
        return False


def _outputs_match(step: Mapping, hashes: dict[Path, str] | None = None,
                   *, required: Sequence[Path] = ()) -> bool:
    """A result is reusable only with a matching reference for each reported output."""
    result = step.get("result")
    if not isinstance(result, dict) or result.get("status", "complete") != step["status"]:
        return False
    outputs = result.get("outputs", [])
    artifacts = step["artifacts"]
    if not isinstance(outputs, list) or len(outputs) != len(artifacts):
        return False
    try:
        for path, artifact in zip(outputs, artifacts, strict=True):
            if not isinstance(path, str) or Path(path).resolve() != Path(artifact["path"]):
                return False
        if required and not {path.resolve() for path in required}.issubset(
            Path(artifact["path"]) for artifact in artifacts
        ):
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    return _unchanged(artifacts, hashes)


class RunContext:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.path = self.root / "run-context.json"

    @contextmanager
    def lock(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / LOCK_FILE
        # The OS releases this lock on process death. The lock file is deliberately
        # persistent: unlinking it would let another process lock a different inode.
        with path.open("a+b") as handle:
            handle.seek(0)
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                if sys.platform == "win32":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                owner = _lock_owner(path)
                by = f" by process {owner}" if owner is not None else ""
                raise RunLocked(
                    f"run is in use{by}; retry after the active command finishes") from exc
            _record_lock_owner(path, os.getpid())
            try:
                yield
            finally:
                _record_lock_owner(path, None)
                handle.seek(0)
                if sys.platform == "win32":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _load(self) -> dict:
        if not self.path.exists():
            return {"schema_version": 1, "steps": {}}
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
            if state["schema_version"] != 1 or not isinstance(state["steps"], dict):
                raise ValueError
            validate_contract(state, "run-context.schema.json")
            return state
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError("invalid run-context.json; preserve the file for diagnosis") from exc

    def _save(self, state: dict) -> None:
        validate_contract(state, "run-context.schema.json")
        atomic_write_bytes(self.path, (json.dumps(sanitize_artifact_value(state),
                            ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8"))

    def tracked_paths(self) -> Iterator[Path]:
        """Inputs and artifacts a status report must leave untouched."""
        for step in self._load()["steps"].values():
            for group in ("inputs", "artifacts"):
                for item in step[group]:
                    yield Path(item["path"])

    def status(self) -> dict:
        state = self._load()
        lock = lock_state(self.root)
        actions = []
        # A later step often consumes an earlier step's output. Hash each path once
        # for this report only, never across separate status or execute calls.
        hashes: dict[Path, str] = {}
        for name, step in state["steps"].items():
            if step["status"] in {"complete", "partial"}:
                input_changed = not _unchanged(step["inputs"], hashes)
                output_changed = not _outputs_match(step, hashes)
                if input_changed or output_changed:
                    step["status"] = "stale"
                    step["next_actions"] = [{"action": "rerun", "step": name,
                                             "reason": reason} for reason, changed in (
                        ("input_changed", input_changed), ("output_changed", output_changed)
                    ) if changed]
            if step["status"] == "running":
                # A live lock holder is still working; otherwise the step was interrupted.
                step["next_actions"] = (
                    [{"action": "wait", "step": name, "reason": "running"}]
                    if lock["state"] == "held" else
                    [{"action": "resume", "step": name, "reason": "interrupted"}])
            actions.extend(step.get("next_actions", []))
        return {**state, "run": str(self.root), "lock": lock, "next_actions": actions}

    def execute(self, name: str, *, inputs: Sequence[Path], parameters: Mapping,
                operation: Callable[[], dict], reuse: bool = True,
                required_outputs: Sequence[Path] = (),
                resume_partial: Callable[[], dict] | None = None) -> dict:
        """Only let a caller resume partial work from verified outputs under this run lock."""
        with self.lock():
            state = self._load()
            references = [artifact_reference(path) for path in inputs]
            fingerprint = content_hash({"inputs": references, "parameters": parameters})
            previous = state["steps"].get(name, {})
            resumable = resume_partial is not None and previous.get("status") == "partial"
            if (reuse and (previous.get("status") == "complete" or resumable)
                    and previous.get("input_sha256") == fingerprint
                    and previous["inputs"] == references
                    and _outputs_match(previous, required=required_outputs)):
                if previous["status"] == "complete":
                    return {**previous["result"], "reused": True}
                assert resume_partial is not None
                operation = resume_partial
            step: dict[str, Any] = {"status": "running", "input_sha256": fingerprint,
                                    "inputs": references, "artifacts": [], "next_actions": []}
            state["steps"][name] = step
            self._save(state)
            try:
                result = operation()
                # Caller returns public, structured results only. Raw exceptions and
                # configuration snapshots are never persisted.
                artifacts = [artifact_reference(Path(path), step=name)
                             for path in result.get("outputs", [])]
                if result.get("status", "complete") == "complete" and not _unchanged(references):
                    result = {**result, "status": "stale", "next_actions": [
                        {"action": "rerun", "step": name, "reason": "input_changed"}]}
                state["steps"][name] = {
                    **step, "status": result.get("status", "complete"), "result": result,
                    "artifacts": artifacts, "items": result.get("items", {}),
                    "next_actions": result.get("next_actions", []),
                }
                self._save(state)
                return result
            except BaseException:
                # Do not retry validation with a malformed or unserializable result.
                state["steps"][name] = {
                    **step, "status": "failed", "next_actions": [{"action": "resume", "step": name}],
                }
                self._save(state)
                raise
