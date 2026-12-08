"""Contracts shared by every taste head.

A taste head is pure: it sees versioned numeric features and returns scores.
It has no database handle, tool access or network client. Goal confirmation,
tier changes and every write stay in orchestration code.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol, Sequence, runtime_checkable

FEATURE_SCHEMA_VERSION = "taste_features_v1"


@dataclass(frozen=True)
class Candidate:
    id: str
    features: dict[str, float]
    topic: str = ""  # cluster id: the key for per-topic offsets


@dataclass(frozen=True)
class TasteContext:
    profile: str
    feature_schema_version: str = FEATURE_SCHEMA_VERSION
    features: dict[str, float] = field(default_factory=dict)
    goal_attributes: dict[str, Any] = field(default_factory=dict)  # permitted attributes only


@dataclass(frozen=True)
class RankedCandidate:
    id: str
    score: float
    uncertainty: float
    reason_codes: tuple[str, ...]
    head_version: str


@dataclass(frozen=True)
class PairwiseScore:
    left_id: str
    right_id: str
    p_left: float
    uncertainty: float
    head_version: str


@dataclass(frozen=True)
class Comparison:
    left: Candidate
    right: Candidate
    winner: str  # "left" or "right"
    at: str


@dataclass(frozen=True)
class TrainingSnapshot:
    profile: str
    feature_schema_version: str
    cutoff: str
    comparisons: tuple[Comparison, ...]


@dataclass
class ModelArtifact:
    head: str
    head_version: str
    feature_schema_version: str
    profile: str
    training_cutoff: str
    n_samples: int
    params: dict[str, Any]
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@runtime_checkable
class TasteHead(Protocol):
    name: str
    version: str

    def rank(self, context: TasteContext, candidates: Sequence[Candidate]) -> Sequence[RankedCandidate]: ...
    def compare(self, context: TasteContext, left: Candidate, right: Candidate) -> PairwiseScore: ...
    def fit(self, snapshot: TrainingSnapshot) -> ModelArtifact: ...


@runtime_checkable
class FeatureExtractor(Protocol):
    version: str

    def extract(self, signals: dict[str, Any]) -> dict[str, float]: ...


@runtime_checkable
class GoalResolver(Protocol):
    def propose(self, cluster: dict[str, Any], current: dict[str, Any] | None) -> dict[str, Any] | None: ...
