"""Head registry, per-profile artifacts, atomic promotion and rollback.

Artifacts live under <profile>/models/<head>/<feature_version>/ and are named
by training cutoff. `current.json` names the promoted artifact; `previous.json`
keeps the one it replaced. Swapping heads touches only this registry and the
TASTE_HEAD setting.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .base import FEATURE_SCHEMA_VERSION, ModelArtifact, TasteHead
from .bradley_terry import BradleyTerryV1
from .heuristic import HeuristicV1

REGISTRY: dict[str, tuple[Callable[[], TasteHead], Callable[[ModelArtifact], TasteHead]]] = {
    "heuristic_v1": (HeuristicV1, HeuristicV1.from_artifact),
    "bradley_terry_v1": (BradleyTerryV1, BradleyTerryV1.from_artifact),
}


def register(name: str, factory: Callable[[], TasteHead], loader: Callable[[ModelArtifact], TasteHead]) -> None:
    REGISTRY[name] = (factory, loader)


@dataclass
class LoadedHead:
    head: TasteHead
    requested: str
    active: str
    artifact: str | None
    fallback_reason: str | None = None


def _dir(models_dir: Path, head: str) -> Path:
    return models_dir / head / FEATURE_SCHEMA_VERSION


def _write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def save_and_promote(models_dir: Path, artifact: ModelArtifact) -> Path:
    d = _dir(models_dir, artifact.head)
    safe_cutoff = artifact.training_cutoff.replace(":", "").replace("-", "")
    path = d / f"artifact-{safe_cutoff}-n{artifact.n_samples}.json"
    _write_atomic(path, artifact.to_json())
    cur = d / "current.json"
    if cur.exists():
        _write_atomic(d / "previous.json", json.loads(cur.read_text(encoding="utf-8")))
    _write_atomic(cur, {"artifact": path.name})
    return path


def rollback(models_dir: Path, head: str) -> str | None:
    d = _dir(models_dir, head)
    prev, cur = d / "previous.json", d / "current.json"
    if not prev.exists():
        return None
    old_cur = json.loads(cur.read_text(encoding="utf-8")) if cur.exists() else None
    _write_atomic(cur, json.loads(prev.read_text(encoding="utf-8")))
    if old_cur:
        _write_atomic(prev, old_cur)
    return json.loads(cur.read_text(encoding="utf-8"))["artifact"]


def load_head(models_dir: Path, name: str, profile: str) -> LoadedHead:
    """Validate the configured head at startup; fall back to heuristic_v1 when needed."""
    if name not in REGISTRY:
        return LoadedHead(HeuristicV1(), name, "heuristic_v1", None, f"unknown TASTE_HEAD {name!r}")
    factory, loader = REGISTRY[name]
    d = _dir(models_dir, name)
    cur = d / "current.json"
    if not cur.exists():
        head = factory()
        reason = None if name == "heuristic_v1" else "no trained artifact yet: cold start"
        return LoadedHead(head, name, name, None, reason)
    try:
        ref = json.loads(cur.read_text(encoding="utf-8"))["artifact"]
        data = json.loads((d / ref).read_text(encoding="utf-8"))
        art = ModelArtifact(**data)
        if art.feature_schema_version != FEATURE_SCHEMA_VERSION or art.profile != profile or art.head != name:
            raise ValueError("artifact is incompatible with this profile, head or feature schema")
        return LoadedHead(loader(art), name, name, ref)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return LoadedHead(HeuristicV1(), name, "heuristic_v1", None, f"incompatible or missing weights ({exc})")
