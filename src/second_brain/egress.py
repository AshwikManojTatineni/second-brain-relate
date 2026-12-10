"""Outbound broker: build a fresh payload from allowed public fields and tripwire it.

Only a generic, approved research question and permitted public-source rules
leave the device. Raw activity, graph paths, interaction counts, weights,
goal cards, handles and private intent stay local. The tripwire runs on the
final request text of both the search call and the model call.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Settings, redact
from .store import Store

CANARY = "SB-PRIVATE-CANARY-7f3a"
PRIVATE_INTENT = re.compile(r"\b(i|me|my|mine|i've|i'm)\b|\bsaved\b|\bliked\b|\binstagram\b", re.I)
ID_PATTERNS = re.compile(r"\b(demo-post-\d+|act-[0-9a-f]{8,}|content-[0-9a-f]{8,}|cl-[0-9a-f]{8,}|goal-[0-9a-f-]+|batch-[0-9a-f]{8,})\b")
HANDLE = re.compile(r"(?<![\w.])@[A-Za-z0-9_.]{2,30}")
URLISH = re.compile(r"https?://", re.I)


class EgressBlocked(Exception):
    pass


@dataclass
class OutboundRequest:
    question: str
    provider: str
    purpose: str
    allowed_sources: str = "public web pages via Google Search grounding"

    def __post_init__(self) -> None:
        if self.provider == "replay":
            self.allowed_sources = "recorded synthetic fixture (no network)"
    prompts: dict[str, str] = field(default_factory=dict)

    def preview(self) -> dict[str, Any]:
        return {"provider": self.provider, "purpose": self.purpose, "query": self.question,
                "allowed_sources": self.allowed_sources,
                "prompts": {k: (v[:600] + ("..." if len(v) > 600 else "")) for k, v in self.prompts.items()}}


def private_markers(store: Store) -> list[str]:
    """Strings that must never appear in outbound text."""
    rows = store.query(
        "MATCH (c:Content) RETURN c.content_ref AS ref, c.title AS title, c.caption AS caption, c.permalink AS link "
        "UNION ALL MATCH (a:Activity) RETURN a.event_id AS ref, null AS title, null AS caption, null AS link"
    )
    markers = {CANARY}
    for r in rows:
        for v in r.values():
            if isinstance(v, str) and len(v.strip()) >= 8:
                markers.add(v.strip().lower())
    return sorted(markers)


def mask(text: str) -> str:
    """Hide account handles and internal ids in text the owner chose to share."""
    return ID_PATTERNS.sub("[id]", HANDLE.sub("@…", text))


def tripwire(text: str, markers: list[str], patterns: bool = True, allowed: set[str] | frozenset[str] = frozenset()) -> None:
    """Block outbound text holding private markers. `patterns=False` for public passages,
    which may legitimately contain handles or id-like strings. `allowed` holds the exact markers of
    posts the owner previewed and chose to share for this one request."""
    low = text.lower()
    for m in markers:
        if m in low and m not in allowed:
            raise EgressBlocked("outbound text contains a private marker")
    if not patterns:
        return
    if ID_PATTERNS.search(text):
        raise EgressBlocked("outbound text contains an internal graph identifier")
    if HANDLE.search(text):
        raise EgressBlocked("outbound text contains an account handle")


def check_question(question: str) -> None:
    if PRIVATE_INTENT.search(question):
        raise EgressBlocked("question discloses private intent; keep it queued for local research")
    if URLISH.search(question):
        raise EgressBlocked("question contains a URL")


def approve(settings: Settings, question: dict[str, Any], explicit: bool) -> tuple[bool, str]:
    """Demo profiles are synthetic and pre-approved. Private needs approval or an allowlist."""
    if settings.mode == "demo":
        return True, "synthetic demo profile: public question auto-approved"
    if explicit:
        return True, "approved for this request by the user"
    cues = {c.lower() for c in (question.get("cues") or [])}
    if cues and settings.auto_research_topics and cues <= set(settings.auto_research_topics):
        return True, "every cue is on the user's public auto-research allowlist"
    return False, "private profile: needs --approve or an AUTO_RESEARCH_TOPICS allowlist entry"


def audit(settings: Settings, request: OutboundRequest, decision: str, approved: bool) -> None:
    path = settings.profile_dir / "egress_audit.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"at": datetime.now(timezone.utc).isoformat(), "approved": approved, "decision": decision,
             "preview": request.preview()}
    with path.open("a", encoding="utf-8") as f:
        f.write(redact(json.dumps(entry)) + "\n")


def read_audit(settings: Settings, limit: int = 20) -> list[dict[str, Any]]:
    path = Path(settings.profile_dir) / "egress_audit.jsonl"
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
    return [json.loads(line) for line in lines]
