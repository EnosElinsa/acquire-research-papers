from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re

from platformdirs import user_config_dir, user_data_dir

_EXTENDED_DRIVE = re.compile(r"\\\\\?\\(?=[A-Za-z]:\\)")
_EXTENDED_UNC = "\\\\?\\UNC\\"


def resolve_path(path: Path) -> Path:
    """Resolve ``path`` and drop the Windows extended-length ``\\\\?\\`` prefix.

    On Windows, ``Path.resolve()`` keeps that prefix when another thread creates a missing
    folder on the path during the call, so one file can resolve to two spellings. Both
    spellings name the same file; path comparisons need a single one.
    """
    resolved = Path(path).resolve()
    if os.name != "nt":
        return resolved
    text = str(resolved)
    if text.startswith(_EXTENDED_UNC):
        return Path("\\\\" + text[len(_EXTENDED_UNC):])
    if _EXTENDED_DRIVE.match(text):
        return Path(text[4:])
    return resolved


def inside_directories(target: Path, roots: Sequence[Path]) -> bool:
    # Resolve links first. Existing ancestors may also alias a run via a
    # case-insensitive or Unicode-normalizing filesystem.
    target = resolve_path(target)
    resolved = {resolve_path(root) for root in roots}
    if any(target.is_relative_to(root) for root in resolved):
        return True
    identities = set()
    for root in resolved:
        if root.is_dir():
            info = root.stat()
            if info.st_ino:
                identities.add((info.st_dev, info.st_ino))
    for parent in (target, *target.parents):
        if parent.is_dir():
            info = parent.stat()
            if (info.st_dev, info.st_ino) in identities:
                return True
    return False


@dataclass(frozen=True)
class ConfigPaths:
    root: Path
    settings: Path
    env_file: Path
    institutions: Path
    credentials: Path

    @classmethod
    def for_root(cls, root: Path) -> ConfigPaths:
        root = root.expanduser().resolve()
        return cls(root, root / "config.toml", root / ".env", root / "institutions",
                   root / "credentials")


@dataclass(frozen=True)
class AppPaths:
    registry: Path
    cache: Path
    secrets: Path
    profiles: Path
    dependencies: Path
    runs: Path
    config: Path

    @property
    def config_paths(self) -> ConfigPaths:
        return ConfigPaths.for_root(self.config)

    @classmethod
    def default(cls) -> AppPaths:
        # Environment overrides are resolved only here; for_root() honours its arguments.
        explicit_config = os.environ.get("ARP_CONFIG_ROOT")
        if os.environ.get("ARP_DATA_ROOT"):
            return cls.for_root(
                Path(os.environ["ARP_DATA_ROOT"]).expanduser(),
                config_root=Path(explicit_config).expanduser() if explicit_config else None,
            )
        legacy = Path(user_data_dir("Codex", appauthor=False))
        markers = (legacy / "paper-acquisition" / "registry.sqlite",
                   legacy / "secrets" / "acquire-research-papers" / "secrets.clixml",
                   legacy / "paper-acquisition" / "institutions")
        root = legacy if any(p.exists() for p in markers) else Path(
            user_data_dir("acquire-research-papers", appauthor=False))
        config = Path(explicit_config or user_config_dir(
            "acquire-research-papers", appauthor=False)).expanduser()
        return cls.for_root(root, config_root=config)

    @classmethod
    def for_root(cls, local: Path, *, config_root: Path | None = None) -> AppPaths:
        root = local.resolve()
        config = Path(config_root) if config_root is not None else root / "config"
        return cls(
            registry=root / "paper-acquisition" / "registry.sqlite",
            cache=root / "cache" / "acquire-research-papers",
            secrets=root / "secrets" / "acquire-research-papers",
            profiles=root / "browser-profiles" / "acquire-research-papers",
            dependencies=root / "deps" / "acquire-research-papers",
            runs=root / "paper-acquisition" / "runs",
            config=config.expanduser().resolve(),
        )

    def create_directories(self) -> None:
        directories = {
            self.registry.parent,
            self.cache,
            self.secrets,
            self.profiles,
            self.dependencies,
            self.runs,
        }
        for directory in directories:
            directory.mkdir(parents=True, exist_ok=True)


def ensure_outside_repository(candidate: Path, repository: Path) -> Path:
    resolved_candidate = candidate.resolve()
    resolved_repository = repository.resolve()
    if resolved_candidate == resolved_repository or resolved_repository in resolved_candidate.parents:
        raise ValueError("delivery and runtime paths must stay outside the skill repository")
    return resolved_candidate
