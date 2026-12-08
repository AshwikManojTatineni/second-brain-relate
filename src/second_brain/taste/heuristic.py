"""heuristic_v1: deterministic cold-start ranking with editable relative weights."""

from __future__ import annotations

import math
from typing import Sequence

from .base import (FEATURE_SCHEMA_VERSION, Candidate, ModelArtifact, PairwiseScore, RankedCandidate,
                   TasteContext, TrainingSnapshot)

# Explicit feedback and repeated saves outweigh likes; shares are moderate and low confidence.
DEFAULT_WEIGHTS: dict[str, float] = {
    "explicit_feedback": 3.0,
    "save_ratio": 1.2,
    "like_ratio": 0.5,
    "share_ratio": 0.3,
    "revisit_ratio": 0.8,
    "cluster_size": 1.0,
    "cluster_days": 0.8,
    "coherence": 0.6,
    "recency": 0.7,  # already time-decayed per activity
    "cue_specificity": 0.6,
    "goal_alignment": 1.0,
    "open_priority": 1.0,
    "novelty": 0.4,
}


class HeuristicV1:
    name = "heuristic_v1"
    version = "heuristic_v1.0"

    def __init__(self, weights: dict[str, float] | None = None):
        self.weights = {**DEFAULT_WEIGHTS, **(weights or {})}

    def _score(self, c: Candidate) -> tuple[float, tuple[str, ...]]:
        contrib = {k: self.weights.get(k, 0.0) * float(v) for k, v in c.features.items()}
        total = sum(contrib.values())
        reasons = tuple(f"{k}:{v:+.2f}" for k, v in sorted(contrib.items(), key=lambda kv: -abs(kv[1]))[:3] if v)
        return total, reasons

    def rank(self, context: TasteContext, candidates: Sequence[Candidate]) -> Sequence[RankedCandidate]:
        _check(context)
        scored = []
        for c in candidates:
            s, reasons = self._score(c)
            support = c.features.get("cluster_size", 0.0)
            scored.append(RankedCandidate(c.id, round(s, 6), round(1.0 / (1.0 + 4 * support), 4), reasons, self.version))
        return sorted(scored, key=lambda r: (-r.score, r.id))  # stable tie-break by id

    def compare(self, context: TasteContext, left: Candidate, right: Candidate) -> PairwiseScore:
        _check(context)
        d = self._score(left)[0] - self._score(right)[0]
        return PairwiseScore(left.id, right.id, 1 / (1 + math.exp(-d)), 0.5, self.version)

    def fit(self, snapshot: TrainingSnapshot) -> ModelArtifact:
        return ModelArtifact(self.name, self.version, FEATURE_SCHEMA_VERSION, snapshot.profile, snapshot.cutoff,
                             len(snapshot.comparisons), {"weights": self.weights},
                             ["heuristic: weights are editable, not learned"])

    @classmethod
    def from_artifact(cls, artifact: ModelArtifact) -> "HeuristicV1":
        return cls(artifact.params.get("weights"))


def _check(context: TasteContext) -> None:
    if context.feature_schema_version != FEATURE_SCHEMA_VERSION:
        raise ValueError(f"feature schema {context.feature_schema_version} != {FEATURE_SCHEMA_VERSION}")
