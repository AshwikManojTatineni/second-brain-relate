"""Replay provider: recorded fixtures, no keys, no network. Always labeled as replay."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .base import ClaimDraft, Passage, ProviderError, SearchResult, SourceCandidate, SynthesisResult


class ReplayProvider:
    name = "replay"
    model = "fixture"
    backend = "replay"

    def __init__(self, fixture: Path):
        data = json.loads(Path(fixture).read_text(encoding="utf-8"))
        self.provenance: str = data["provenance"]
        self.recorded_at: str = data.get("recorded_at", "unknown")
        self.entries: list[dict[str, Any]] = data["entries"]

    def _entry(self, question: str) -> dict[str, Any]:
        q = question.lower()
        for e in self.entries:
            if all(m.lower() in q for m in e["match"]):
                return e
        raise ProviderError("REPLAY: no recorded fixture matches this question; run --live to research it.")

    def search(self, question: str) -> SearchResult:
        e = self._entry(question)
        return SearchResult([SourceCandidate(s["url"], s["title"]) for s in e["sources"]],
                            {"replay": True}, ["(replay) " + question])

    def passages(self, question: str, sources: list[SourceCandidate], cues: list[str]) -> list[Passage]:
        e = self._entry(question)
        out = []
        for s in e["sources"]:
            for p in s["passages"]:
                out.append(Passage(f"S{len(out) + 1}", s["url"], s["title"], p["text"], p["locator"],
                                   self.recorded_at, "replay_fixture"))
        return out

    def synthesize(self, question: str, passages: list[Passage]) -> SynthesisResult:
        e = self._entry(question)
        by_url_loc = {(p.url, p.locator): p.source_id for p in passages}
        claims = []
        for c in e["claims"]:
            sid = by_url_loc.get((c["url"], c["locator"]), c.get("source_id", "S?"))
            claims.append(ClaimDraft(sid, c["locator"], c["evidence"], c["claim"], c.get("limitations", ""),
                                     c["rea_label"], c.get("aspect", ""), c.get("polarity", "neutral")))
        return SynthesisResult(claims, {"replay": True})
