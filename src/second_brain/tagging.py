"""Local topic and cue mapping.

Cues come only from local evidence: curated aliases, Muse topic hints, user
tags, the content kind, creator descriptions and (for the synthetic demo)
fixture-supplied visual descriptors. A broad tag such as "robotics" or "ai" is
recorded but marked generic: it can retrieve neighbours, never link them.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass

FEATURE_VERSION = "cues_v1"

GENERIC_TERMS = {
    "ai", "art", "robotics", "robot", "tech", "technology", "design", "science", "diy",
    "video", "reel", "reels", "inspiration", "creative", "tutorial", "fun", "cool",
    "engineering", "music", "food", "travel", "fashion", "photography", "life", "learning",
    "machine learning", "ml", "education", "howto", "how to",
}

# Curated aliases: a phrase found in a title or hint maps to a canonical cue.
ALIASES: dict[str, tuple[str, str]] = {
    "vpr": ("visual place recognition", "technique"),
    "place recognition": ("visual place recognition", "technique"),
    "visual place recognition": ("visual place recognition", "technique"),
    "slam": ("slam", "technique"),
    "indoor navigation": ("indoor navigation", "topic"),
    "indoor nav": ("indoor navigation", "topic"),
    "lidar": ("lidar", "medium"),
    "soft gripper": ("soft gripper", "technique"),
    "soft robotic gripper": ("soft gripper", "technique"),
    "compliant gripper": ("compliant mechanism", "technique"),
    "compliant mechanism": ("compliant mechanism", "technique"),
    "fin ray": ("fin ray effect", "technique"),
    "fin-ray": ("fin ray effect", "technique"),
    "tpu": ("tpu printing", "medium"),
    "3d print": ("3d printing", "medium"),
    "3d printed": ("3d printing", "medium"),
}

KIND_FORMAT = {
    "tutorial": "tutorial", "demo": "tool demo", "tool_demo": "tool demo", "example": "example",
    "showcase": "example", "explainer": "explainer", "paper": "paper", "review": "review",
    "workflow": "workflow", "timelapse": "timelapse",
}


@dataclass(frozen=True)
class CueAssignment:
    cue_id: str
    name: str
    kind: str  # topic | technique | medium | aesthetic | format | visual
    generic: bool
    method: str  # alias | topic_hint | user_tag | content_kind | visual_fixture | creator_desc
    evidence_type: str
    confidence: float


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9+#\- ]", " ", text.lower())).strip()


def cue_id(name: str) -> str:
    return "cue-" + hashlib.sha1(norm(name).encode()).hexdigest()[:10]


def topic_id(name: str) -> str:
    return "topic-" + hashlib.sha1(norm(name).encode()).hexdigest()[:10]


def is_generic(name: str) -> bool:
    """Broad tags retrieve neighbours but never link them. Extend with EXTRA_GENERIC_TAGS."""
    extra = {norm(t) for t in os.environ.get("EXTRA_GENERIC_TAGS", "").split(",") if t.strip()}
    return norm(name) in GENERIC_TERMS or norm(name) in extra


def _aliases_in(text: str) -> list[tuple[str, str]]:
    t = f" {norm(text)} "
    found = []
    for alias, target in ALIASES.items():
        if f" {norm(alias)} " in t:
            found.append(target)
    return found


def extract_cues(event: dict) -> list[CueAssignment]:
    """Cues for one normalized event; de-duplicated by cue id, best confidence wins."""
    out: dict[str, CueAssignment] = {}

    def add(name: str, kind: str, method: str, evidence: str, conf: float) -> None:
        name = norm(name)
        if not name or len(name) > 80:
            return
        generic = is_generic(name)
        a = CueAssignment(cue_id(name), name, kind, generic, method, evidence, conf * (0.5 if generic else 1.0))
        prev = out.get(a.cue_id)
        if prev is None or prev.confidence < a.confidence:
            out[a.cue_id] = a

    for hint in event.get("topic_hints") or []:
        alias = ALIASES.get(norm(hint))
        if alias:
            add(alias[0], alias[1], "alias", "muse_topic_hint", 0.9)
        else:
            add(hint, "topic", "topic_hint", "muse_topic_hint", 0.8)
    for tag in event.get("user_tags") or []:
        add(tag, "topic", "user_tag", "user_tag", 0.95)
    for cue in event.get("cues") or []:
        if isinstance(cue, dict) and cue.get("name"):
            add(cue["name"], cue.get("kind", "topic"), "source_cue", "muse_cue", 0.85)
        elif isinstance(cue, str):
            add(cue, "topic", "source_cue", "muse_cue", 0.85)
    for text, evidence in ((event.get("title") or "", "title"), (event.get("creator_description") or "", "creator_desc")):
        for name, kind in _aliases_in(text):
            add(name, kind, "alias", evidence, 0.75)
    kind = KIND_FORMAT.get(norm(event.get("content_kind") or "").replace(" ", "_"))
    if kind:
        add(kind, "format", "content_kind", "muse_content_kind", 0.9)
    for desc in event.get("visual_descriptors") or []:
        # Synthetic demo only: descriptors shipped in the fixture, labeled as such.
        add(desc, "aesthetic", "visual_fixture", "fixture_visual_descriptor", 0.7)
    return list(out.values())


def topics_for(cues: list[CueAssignment]) -> list[tuple[str, str, bool]]:
    """Canonical topics: every topic/technique cue, generic or not."""
    return [(topic_id(c.name), c.name, c.generic) for c in cues if c.kind in ("topic", "technique")]
