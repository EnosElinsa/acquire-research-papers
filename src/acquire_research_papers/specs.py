from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from acquire_research_papers.discovery.venue_presets import apply_presets
from acquire_research_papers.schema_resources import schema


class SpecValidationError(ValueError):
    """A structured task file does not satisfy its public contract."""


def _read_mapping(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
        value = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    except (OSError, json.JSONDecodeError, yaml.YAMLError) as exc:
        raise SpecValidationError(f"unable to read {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise SpecValidationError("$: expected an object")
    return value


def _validate(value: dict[str, Any], schema_name: str) -> dict[str, Any]:
    contract = schema(schema_name)
    errors = sorted(
        Draft202012Validator(contract).iter_errors(value),
        key=lambda item: list(item.path),
    )
    if errors:
        error = errors[0]
        location = ".".join(str(part) for part in error.absolute_path)
        raise SpecValidationError(f"{location or '$'}: {error.message}")
    return copy.deepcopy(value)


def load_corpus_spec(path: Path) -> dict[str, Any]:
    spec = _validate(_read_mapping(path), "corpus-spec.schema.json")
    target = spec["target"]
    minimum = target["minimum"]
    maximum = target["maximum"]
    if maximum < minimum:
        raise SpecValidationError("target.maximum: must be greater than or equal to target.minimum")
    target.setdefault("preferred", (minimum + maximum) // 2)
    if not minimum <= target["preferred"] <= maximum:
        raise SpecValidationError("target.preferred: must be between target.minimum and target.maximum")
    try:
        # Expanded here so request-spec.json records the identifiers each preset supplied.
        spec = apply_presets(spec)
    except ValueError as exc:
        raise SpecValidationError(f"scope.venues: {exc}") from exc
    spec.setdefault("scope", {})
    spec.setdefault("quotas", {})
    spec.setdefault(
        "delivery",
        {
            "require_pdf": True,
            "require_official_bibtex": True,
            "export_markdown": False,
            "profile": "generic",
        },
    )
    for index, group in enumerate(spec["quotas"].get("groups", [])):
        group_maximum = group.get("maximum")
        if group_maximum is not None and group_maximum < group["minimum"]:
            raise SpecValidationError(
                f"quotas.groups.{index}.maximum: must be greater than or equal to minimum"
            )
    delivery = spec["delivery"]
    template = str(delivery.get("naming_template", ""))
    if delivery.get("profile") == "numbered" and not all(
        token in template for token in ("{number}", "{ext}")
    ):
        raise SpecValidationError(
            "delivery.naming_template: numbered profile requires {number} and {ext}"
        )
    return spec


def load_research_brief(path: Path) -> dict[str, Any]:
    brief = _validate(_read_mapping(path), "research-brief.schema.json")
    brief.setdefault("work_under_review", {})
    brief.setdefault("claims", [])
    seen: set[str] = set()
    for index, claim in enumerate(brief["claims"], start=1):
        if isinstance(claim, str):
            key, text = f"claim-{index}", claim
        else:
            key, text = claim["id"].strip(), claim["text"]
            claim["id"] = key
        if not key or not text.strip():
            raise SpecValidationError(f"claims.{index - 1}: expected nonempty ID and text")
        if key in seen:
            raise SpecValidationError(f"claims.{index - 1}: duplicate claim ID {key}")
        seen.add(key)
    brief.setdefault("seed_papers", [])
    brief.setdefault("analysis", {})
    brief["analysis"].setdefault("max_full_text_papers", 20)
    brief["analysis"].setdefault("graph_seed_limit", 3)
    brief["analysis"].setdefault("graph_neighbors_per_direction", 25)
    brief.setdefault("scope", {})
    brief.setdefault("delivery", {"write_narrative": False, "export_markdown": False})
    return brief
