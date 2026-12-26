"""Validate provider result lists before recording a search as complete."""
from __future__ import annotations

from typing import Any


def result_rows(payload: object, key: str) -> list[dict[str, Any]]:
    """An explicit empty list is valid. Error envelopes are never empty results."""
    rows = payload.get(key) if isinstance(payload, dict) and not payload.get("error") else None
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not row or row.get("error") for row in rows
    ):
        raise ValueError(f"unexpected provider response for {key}")
    return rows
