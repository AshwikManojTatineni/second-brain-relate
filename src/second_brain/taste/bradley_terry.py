"""bradley_terry_v1: regularized pairwise preference model learned from explicit A/B choices.

P(left beats right) = sigmoid(w_base . (x_l - x_r) + w_topic(l) . x_l - w_topic(r) . x_r)

A shared base within the profile plus per-topic offsets (topic = cluster id)
regularized more strongly than the base. Topics with fewer than
TOPIC_MIN_COMPARISONS comparisons back off to the base; with fewer than
BASE_MIN_COMPARISONS comparisons overall the head backs off to heuristic_v1.
Scores are ranking signals, not calibrated probabilities.
"""

from __future__ import annotations

import math
from typing import Sequence

from .base import (FEATURE_SCHEMA_VERSION, Candidate, ModelArtifact, PairwiseScore, RankedCandidate,
                   TasteContext, TrainingSnapshot)
from .heuristic import HeuristicV1, _check

BASE_MIN_COMPARISONS = 1
TOPIC_MIN_COMPARISONS = 3
L2_BASE = 0.05
L2_TOPIC = 0.5
EPOCHS = 400
LR = 0.3


def _sig(z: float) -> float:
    return 1 / (1 + math.exp(-max(-30.0, min(30.0, z))))


class BradleyTerryV1:
    name = "bradley_terry_v1"
    version = "bradley_terry_v1.0"

    def __init__(self, base: dict[str, float] | None = None, topics: dict[str, dict[str, float]] | None = None,
                 n_samples: int = 0, prior: HeuristicV1 | None = None):
        self.base = base or {}
        self.topics = topics or {}
        self.n_samples = n_samples
        self.prior = prior or HeuristicV1()

    @property
    def trained(self) -> bool:
        return self.n_samples >= BASE_MIN_COMPARISONS

    def _utility(self, c: Candidate) -> float:
        prior = self.prior._score(c)[0] * 0.1  # weak heuristic prior keeps cold topics ordered
        u = sum(self.base.get(k, 0.0) * v for k, v in c.features.items())
        off = self.topics.get(c.topic)
        if off:
            u += sum(off.get(k, 0.0) * v for k, v in c.features.items())
        return prior + u

    def rank(self, context: TasteContext, candidates: Sequence[Candidate]) -> Sequence[RankedCandidate]:
        _check(context)
        if not self.trained:
            return [RankedCandidate(r.id, r.score, r.uncertainty, ("fallback:heuristic_v1",) + r.reason_codes, self.version)
                    for r in self.prior.rank(context, candidates)]
        out = []
        unc = round(1 / math.sqrt(1 + self.n_samples), 4)
        for c in candidates:
            contrib = {k: self.base.get(k, 0.0) * v for k, v in c.features.items()}
            reasons = tuple(f"learned:{k}:{v:+.2f}" for k, v in sorted(contrib.items(), key=lambda kv: -abs(kv[1]))[:3] if v)
            if c.topic in self.topics:
                reasons += (f"topic_offset:{c.topic}",)
            out.append(RankedCandidate(c.id, round(self._utility(c), 6), unc, reasons, self.version))
        return sorted(out, key=lambda r: (-r.score, r.id))

    def compare(self, context: TasteContext, left: Candidate, right: Candidate) -> PairwiseScore:
        _check(context)
        p = _sig(self._utility(left) - self._utility(right))
        return PairwiseScore(left.id, right.id, p, round(1 / math.sqrt(1 + self.n_samples), 4), self.version)

    def fit(self, snapshot: TrainingSnapshot) -> ModelArtifact:
        if snapshot.feature_schema_version != FEATURE_SCHEMA_VERSION:
            raise ValueError("training snapshot uses an incompatible feature schema")
        comps = list(snapshot.comparisons)
        keys = sorted({k for c in comps for side in (c.left, c.right) for k in side.features})
        base = {k: 0.0 for k in keys}
        topic_counts: dict[str, int] = {}
        for c in comps:
            for t in {c.left.topic, c.right.topic}:
                topic_counts[t] = topic_counts.get(t, 0) + 1
        dense_topics = sorted(t for t, n in topic_counts.items() if t and n >= TOPIC_MIN_COMPARISONS)
        topics = {t: {k: 0.0 for k in keys} for t in dense_topics}
        model = BradleyTerryV1(base, topics, len(comps), self.prior)
        for _ in range(EPOCHS if comps else 0):
            gb = {k: L2_BASE * base[k] for k in keys}
            gt = {t: {k: L2_TOPIC * topics[t][k] for k in keys} for t in topics}
            for c in comps:
                y = 1.0 if c.winner == "left" else 0.0
                p = _sig(model._utility(c.left) - model._utility(c.right))
                err = p - y
                for k in keys:
                    xl, xr = c.left.features.get(k, 0.0), c.right.features.get(k, 0.0)
                    gb[k] += err * (xl - xr) / len(comps)
                    if c.left.topic in topics:
                        gt[c.left.topic][k] += err * xl / len(comps)
                    if c.right.topic in topics:
                        gt[c.right.topic][k] -= err * xr / len(comps)
            for k in keys:
                base[k] -= LR * gb[k]
                for t in topics:
                    topics[t][k] -= LR * gt[t][k]
        notes = []
        if len(comps) < BASE_MIN_COMPARISONS:
            notes.append(f"fewer than {BASE_MIN_COMPARISONS} comparisons: ranks fall back to heuristic_v1")
        sparse = sorted(t for t, n in topic_counts.items() if t and n < TOPIC_MIN_COMPARISONS)
        if sparse:
            notes.append(f"{len(sparse)} sparse topic(s) back off to the shared base")
        return ModelArtifact(self.name, self.version, FEATURE_SCHEMA_VERSION, snapshot.profile, snapshot.cutoff,
                             len(comps), {"base": {k: round(v, 6) for k, v in base.items()},
                                          "topics": {t: {k: round(v, 6) for k, v in w.items()} for t, w in topics.items()}},
                             notes)

    @classmethod
    def from_artifact(cls, artifact: ModelArtifact) -> "BradleyTerryV1":
        return cls(artifact.params.get("base"), artifact.params.get("topics"), artifact.n_samples)


def most_informative_pair(head, context: TasteContext, candidates: Sequence[Candidate]) -> tuple[Candidate, Candidate] | None:
    """The closest-to-even comparison: the most informative pair to ask the user about."""
    best, best_gap = None, 2.0
    cs = list(candidates)
    for i in range(len(cs)):
        for j in range(i + 1, len(cs)):
            gap = abs(head.compare(context, cs[i], cs[j]).p_left - 0.5)
            if gap < best_gap:
                best, best_gap = (cs[i], cs[j]), gap
    return best
