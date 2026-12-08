"""Deterministic evidence verifier (the write gate).

Checks, per claim: the citation resolves to a passage from this run, the
evidence is an excerpt of that passage, every number in the claim appears in
the evidence with the same unit, and the claim is lexically attributable to
the evidence. Inferred claims, or claims the lexical check cannot attribute,
stay pending review: matching an excerpt does not prove entailment. Unknown
becomes an open question. Nothing unsupported is ever promoted to verified.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Protocol

from .research.base import ClaimDraft, Passage

NUM = re.compile(r"(\d+(?:[.,]\d+)?)\s*(%|mm/s|mm|cm|m|km|ms|s|hz|fps|kg|g|n|mb|gb|x)?\b", re.I)
STOP = set("the a an of to and or in on for with by is are was were be as at from that this it its into than "
           "then can may also which their them they these those such".split())
ATTRIBUTION_MIN = 0.5


@dataclass
class Verdict:
    status: str  # verified | pending_review | rejected | open_question
    reasons: list[str]
    passage: Passage | None = None


def _norm(s: str) -> str:
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = s.replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", s).strip().lower()


def excerpt_matches(evidence: str, passage: str) -> bool:
    e, p = _norm(evidence), _norm(passage)
    if not e or len(e) < 12:
        return False
    if e in p:
        return True
    # Tolerate tiny transcription differences only (punctuation, a word or two).
    sm = SequenceMatcher(None, p, e, autojunk=False)
    blocks = sum(b.size for b in sm.get_matching_blocks())
    return blocks / len(e) >= 0.95


def numbers_ok(claim: str, evidence: str) -> bool:
    ev = {(n.replace(",", "."), (u or "").lower()) for n, u in NUM.findall(evidence)}
    ev_nums = {n for n, _ in ev}
    for n, u in NUM.findall(claim):
        n = n.replace(",", ".")
        if n not in ev_nums:
            return False
        if u and (n, u.lower()) not in ev:
            return False
    return True


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", _norm(s)) if w not in STOP and len(w) > 2}


def attribution(claim: str, evidence: str) -> float:
    cw = _words(claim)
    return len(cw & _words(evidence)) / max(1, len(cw))


def verify_claim(draft: ClaimDraft, passages: dict[str, Passage]) -> Verdict:
    label = draft.rea_label
    if label == "Unknown":
        return Verdict("open_question", ["model reported the passages do not answer this"])
    p = passages.get(draft.source_id)
    if p is None:
        return Verdict("rejected", ["citation does not resolve to a passage from this run"])
    if len(draft.claim.strip()) < 20:
        return Verdict("rejected", ["claim is not substantive"], p)
    if not excerpt_matches(draft.evidence, p.text):
        return Verdict("rejected", ["evidence is not an excerpt of the cited passage"], p)
    if not numbers_ok(draft.claim, draft.evidence):
        return Verdict("rejected", ["a number or unit in the claim is absent from the evidence"], p)
    if label == "Inferred":
        return Verdict("pending_review", ["inferred beyond the excerpt: entailment needs review"], p)
    if attribution(draft.claim, draft.evidence) < ATTRIBUTION_MIN:
        return Verdict("pending_review", ["claim wording is not attributable to the excerpt"], p)
    return Verdict("verified", ["citation resolves", "excerpt matches", "numbers consistent", "lexically attributable"], p)


class SecondModelVerifier(Protocol):
    """Seam for the parent plan's frozen second-model review of entailment."""

    def review(self, draft: ClaimDraft, passage: Passage) -> str | None: ...


class NoSecondModel:
    def review(self, draft: ClaimDraft, passage: Passage) -> str | None:
        return None
