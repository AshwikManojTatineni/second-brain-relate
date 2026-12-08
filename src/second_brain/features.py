"""Feature extraction, independent of every taste head.

`CueFeatureExtractor` turns local graph signals into versioned numeric
features. `VisualFeatureExtractor` is a replaceable seam: the synthetic demo
uses fixture-supplied descriptors (labeled as such); a private build can plug
in a local OpenCLIP / SigLIP encoder. A post known only by URL or with no
media never receives a visual claim.
"""

from __future__ import annotations

from typing import Any, Protocol

from .taste.base import FEATURE_SCHEMA_VERSION


class CueFeatureExtractor:
    version = FEATURE_SCHEMA_VERSION

    def extract(self, s: dict[str, Any]) -> dict[str, float]:
        acts = max(1, int(s.get("n_activities", 0)))
        return {
            "explicit_feedback": float(s.get("votes_for", 0) - s.get("votes_against", 0)),
            "save_ratio": s.get("n_save", 0) / acts,
            "like_ratio": s.get("n_like", 0) / acts,
            "share_ratio": s.get("n_share", 0) / acts,
            "revisit_ratio": s.get("n_revisit", 0) / acts,
            "cluster_size": min(float(s.get("cluster_size") or 0), 8.0) / 8.0,
            "cluster_days": min(float(s.get("cluster_days") or 0), 5.0) / 5.0,
            "coherence": float(s.get("coherence") or 0.0),
            "recency": float(s.get("recency") or 0.0),
            "cue_specificity": float(s.get("cue_specificity") or 1.0),
            "goal_alignment": 1.0 if s.get("goal_confirmed") else 0.0,
            "open_priority": float(s.get("priority") or 0.5),
            "novelty": 0.0 if s.get("researched_before") else 1.0,
        }


class VisualFeatureExtractor(Protocol):
    name: str

    def describe(self, content: dict[str, Any]) -> list[str]: ...


class FixtureVisualDescriptors:
    """Synthetic demo only: returns descriptors shipped in the fixture, never inferred."""

    name = "fixture_visual_v1"

    def describe(self, content: dict[str, Any]) -> list[str]:
        return list(content.get("visual_descriptors") or [])


class NoVisual:
    name = "none"

    def describe(self, content: dict[str, Any]) -> list[str]:
        return []


class LocalEncoderVisual:
    """Placeholder for an on-device OpenCLIP/SigLIP encoder (private build).

    Refuses posts without authorized local media, so the app never claims visual
    recognition for a URL-only item.
    """

    name = "local_encoder"

    def __init__(self, encoder: Any | None = None, labels: list[str] | None = None):
        self.encoder = encoder
        self.labels = labels or []

    def describe(self, content: dict[str, Any]) -> list[str]:
        if not content.get("media_path") or self.encoder is None:
            return []
        return self.encoder(content["media_path"], self.labels)
