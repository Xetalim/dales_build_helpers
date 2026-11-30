from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping


def _default_cache_dir() -> Path:
    return (
        Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "dales-builds"
    )


@dataclass(frozen=True)
class BuildConfig:
    cache_dir: Path = field(default_factory=_default_cache_dir)
    repo_urls: Mapping[str, str | Path] = field(
        default_factory=lambda: {"origin": "https://github.com/dalesteam/dales.git"}
    )
    revision: str = "origin/dev"
    source_dir: Path | None = None
    checkout_dir: Path | None = None
    build_dir: Path | None = None
    jobs: int = field(default_factory=lambda: os.cpu_count() or 1)

    def __post_init__(self) -> None:
        cache_dir = Path(self.cache_dir).expanduser().resolve()
        object.__setattr__(self, "cache_dir", cache_dir)
        if self.checkout_dir is None:
            object.__setattr__(self, "checkout_dir", cache_dir / "source")
        else:
            object.__setattr__(
                self, "checkout_dir", Path(self.checkout_dir).expanduser().resolve()
            )
        if self.source_dir is not None:
            object.__setattr__(
                self, "source_dir", Path(self.source_dir).expanduser().resolve()
            )
        if self.build_dir is not None:
            object.__setattr__(
                self, "build_dir", Path(self.build_dir).expanduser().resolve()
            )
        if "origin" not in self.repo_urls:
            raise ValueError("repo_urls must include an origin repository")
        if self.jobs < 1:
            raise ValueError("jobs must be positive")
