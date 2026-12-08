"""Settings, `.env` loading and credential redaction.

`.env` is read from the repository root (the folder holding `pyproject.toml`)
at process start. Variables already set in the environment win over `.env`.
The Gemini key never leaves this module except as an explicit argument to the
provider SDK, and every string that may reach a log goes through `redact`.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
DEMO_PROFILES = ("demo-nav", "demo-grip")


def repo_root() -> Path:
    """The documented repository root: nearest ancestor with pyproject.toml."""
    here = Path(__file__).resolve()
    for parent in [Path.cwd(), *Path.cwd().parents, *here.parents]:
        if (parent / "pyproject.toml").is_file() and (parent / "src" / "second_brain").is_dir():
            return parent
    return Path.cwd()


_LOADED = False
_SECRETS: set[str] = set()


def load_env() -> None:
    """Load `.env` from the repo root once; existing variables take precedence."""
    global _LOADED
    if _LOADED:
        return
    env_file = repo_root() / ".env"
    if env_file.is_file():
        for key, value in dotenv_values(env_file).items():
            if value is not None and key not in os.environ:
                os.environ[key] = value
    for name in ("GEMINI_API_KEY", "NVIDIA_API_KEY", "INGEST_TOKEN", "GOOGLE_API_KEY"):
        if os.environ.get(name):
            _SECRETS.add(os.environ[name])
    _LOADED = True


_KEY_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"(?i)(api[_-]?key|token|authorization|bearer)([\"'=:\s]+)([A-Za-z0-9_\-\.]{8,})"),
    re.compile(r"(?i)key=[A-Za-z0-9_\-]{8,}"),
]


def redact(text: object) -> str:
    """Remove known secrets and anything shaped like a key from text."""
    s = str(text)
    for secret in _SECRETS:
        if secret and len(secret) >= 6:
            s = s.replace(secret, "[REDACTED]")
    s = _KEY_PATTERNS[0].sub("[REDACTED]", s)
    s = _KEY_PATTERNS[1].sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", s)
    s = _KEY_PATTERNS[2].sub("key=[REDACTED]", s)
    return s


@dataclass
class Settings:
    profile: str
    mode: str  # "demo" or "private"
    data_dir: Path
    taste_head: str = "heuristic_v1"
    research_provider: str = "gemini"
    gemini_model: str = "gemini-3.8-flash"
    min_cluster_items: int = 3
    min_cluster_days: int = 2
    min_link_score: float = 0.34
    auto_research_topics: tuple[str, ...] = ()
    ingest_token: str | None = field(default=None, repr=False)

    @property
    def profile_dir(self) -> Path:
        return self.data_dir / self.profile

    @property
    def store_path(self) -> Path:
        return self.profile_dir / f"{self.profile}.rl"

    @property
    def models_dir(self) -> Path:
        return self.profile_dir / "models"

    @property
    def inbox_dir(self) -> Path:
        return self.profile_dir / "inbox"

    def gemini_key(self) -> str | None:
        """The judge-owned key, read only when a live provider is built."""
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        return key or None


def settings_for(profile: str | None = None, data_dir: str | Path | None = None) -> Settings:
    load_env()
    profile = profile or os.environ.get("SECOND_BRAIN_PROFILE", "demo-nav")
    if not PROFILE_RE.match(profile):
        raise ValueError(f"invalid profile name {profile!r}")
    mode = "demo" if profile.startswith("demo-") else "private"
    base = Path(data_dir or os.environ.get("SECOND_BRAIN_DATA", repo_root() / "data"))
    allow = tuple(
        t.strip().lower() for t in os.environ.get("AUTO_RESEARCH_TOPICS", "").split(",") if t.strip()
    )
    return Settings(
        profile=profile,
        mode=mode,
        data_dir=base,
        taste_head=os.environ.get("TASTE_HEAD", "heuristic_v1"),
        research_provider=os.environ.get("RESEARCH_PROVIDER", "gemini"),
        gemini_model=os.environ.get("GEMINI_MODEL", "gemini-3.8-flash"),
        min_cluster_items=int(os.environ.get("MIN_CLUSTER_ITEMS", "3")),
        min_cluster_days=int(os.environ.get("MIN_CLUSTER_DAYS", "2")),
        auto_research_topics=allow,
        ingest_token=os.environ.get("INGEST_TOKEN") or None,
    )
