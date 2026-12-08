"""Standalone contract tests for the replaceable taste head."""

from __future__ import annotations

import json

import pytest

from second_brain import pipeline
from second_brain.config import settings_for
from second_brain.taste import (REGISTRY, BradleyTerryV1, Candidate, Comparison, HeuristicV1, ModelArtifact,
                                RankedCandidate, TasteContext, TasteHead, TrainingSnapshot, load_head, register,
                                rollback, save_and_promote)
from second_brain.taste.base import FEATURE_SCHEMA_VERSION

FEATS = {"save_ratio": 0.5, "like_ratio": 0.5, "cluster_size": 0.5, "open_priority": 0.7, "novelty": 1.0}
A = Candidate("qa", {**FEATS, "open_priority": 0.9}, "cl-1")
B = Candidate("qb", {**FEATS, "open_priority": 0.6, "recency": 0.4}, "cl-2")
CTX = TasteContext("demo-nav")


@pytest.mark.parametrize("head", [HeuristicV1(), BradleyTerryV1()])
def test_both_heads_satisfy_the_same_contract(head):
    assert isinstance(head, TasteHead)
    ranked = head.rank(CTX, [B, A])
    assert [r.id for r in ranked] == sorted([r.id for r in ranked], key=lambda i: -next(x.score for x in ranked if x.id == i))
    assert all(isinstance(r, RankedCandidate) and r.head_version and r.reason_codes for r in ranked)
    p = head.compare(CTX, A, B)
    assert 0.0 <= p.p_left <= 1.0
    art = head.fit(TrainingSnapshot("demo-nav", FEATURE_SCHEMA_VERSION, "2026-12-01T00:00:00Z", ()))
    assert art.feature_schema_version == FEATURE_SCHEMA_VERSION


def test_heads_reject_incompatible_feature_schema():
    with pytest.raises(ValueError):
        HeuristicV1().rank(TasteContext("demo-nav", "taste_features_v0"), [A])


def test_controlled_feedback_changes_bradley_terry_ranking():
    head = BradleyTerryV1()
    assert head.rank(CTX, [A, B])[0].id == "qa"
    snap = TrainingSnapshot("demo-nav", FEATURE_SCHEMA_VERSION, "t", tuple(Comparison(A, B, "right", "t") for _ in range(3)))
    trained = BradleyTerryV1.from_artifact(head.fit(snap))
    assert trained.rank(CTX, [A, B])[0].id == "qb"


def test_registry_swap_touches_only_registration_and_config(tmp_path, monkeypatch):
    class ConstantHead:
        name, version = "constant_v1", "constant_v1.0"

        def rank(self, context, candidates):
            return [RankedCandidate(c.id, 1.0, 0.0, ("constant",), self.version) for c in sorted(candidates, key=lambda c: c.id)]

        def compare(self, context, left, right):
            from second_brain.taste import PairwiseScore
            return PairwiseScore(left.id, right.id, 0.5, 1.0, self.version)

        def fit(self, snapshot):
            return ModelArtifact(self.name, self.version, FEATURE_SCHEMA_VERSION, snapshot.profile, snapshot.cutoff, 0, {})

    register("constant_v1", ConstantHead, lambda art: ConstantHead())
    try:
        monkeypatch.setenv("TASTE_HEAD", "constant_v1")
        s = settings_for("demo-nav", tmp_path)
        lh = load_head(s.models_dir, s.taste_head, s.profile)
        assert lh.active == "constant_v1" and lh.head.rank(CTX, [B, A])[0].reason_codes == ("constant",)
    finally:
        REGISTRY.pop("constant_v1")


def test_missing_or_incompatible_weights_fall_back_to_heuristic(tmp_path):
    lh = load_head(tmp_path, "unknown_head", "demo-nav")
    assert lh.active == "heuristic_v1" and lh.fallback_reason
    art = BradleyTerryV1().fit(TrainingSnapshot("other-profile", FEATURE_SCHEMA_VERSION, "t", (Comparison(A, B, "left", "t"),)))
    save_and_promote(tmp_path, art)
    lh = load_head(tmp_path, "bradley_terry_v1", "demo-nav")
    assert lh.active == "heuristic_v1" and "incompatible" in lh.fallback_reason


def test_atomic_promotion_and_rollback(tmp_path):
    a1 = BradleyTerryV1().fit(TrainingSnapshot("demo-nav", FEATURE_SCHEMA_VERSION, "2026-12-01T00:00:00Z", (Comparison(A, B, "left", "t"),)))
    a2 = BradleyTerryV1().fit(TrainingSnapshot("demo-nav", FEATURE_SCHEMA_VERSION, "2026-12-02T00:00:00Z", (Comparison(A, B, "right", "t"),) * 2))
    p1 = save_and_promote(tmp_path, a1)
    p2 = save_and_promote(tmp_path, a2)
    assert load_head(tmp_path, "bradley_terry_v1", "demo-nav").artifact == p2.name
    assert rollback(tmp_path, "bradley_terry_v1") == p1.name
    assert load_head(tmp_path, "bradley_terry_v1", "demo-nav").artifact == p1.name
    assert p1.exists() and p2.exists()  # previous artifacts are retained


def test_one_vote_changes_later_ranking_and_profiles_are_isolated(make_profile, monkeypatch):
    monkeypatch.setenv("TASTE_HEAD", "bradley_terry_v1")
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    s2, st2 = make_profile("demo-grip", "fixtures/demo/demo-grip.jsonl")
    before = [g["id"] for g in pipeline.rank_gaps(st, s)["ranked"]]
    other_before = [(g["id"], g["score"]) for g in pipeline.rank_gaps(st2, s2)["ranked"]]
    out = pipeline.record_vote(st, s, before[0], before[-1], "right")
    assert out["trained"]["n_samples"] == 1
    after = [g["id"] for g in pipeline.rank_gaps(st, s)["ranked"]]
    assert after[0] == before[-1]
    assert [(g["id"], g["score"]) for g in pipeline.rank_gaps(st2, s2)["ranked"]] == other_before
    assert not (s2.models_dir / "bradley_terry_v1").exists()
    # feedback lives in Relate, so another head can replay it
    snap = pipeline.training_snapshot(st, s.profile)
    assert len(snap.comparisons) == 1 and json.dumps(snap.comparisons[0].left.features)


def test_switching_heads_preserves_graph_and_feedback(make_profile, monkeypatch):
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    ids = [g["id"] for g in pipeline.rank_gaps(st, s)["ranked"]]
    pipeline.record_vote(st, s, ids[0], ids[1], "left")
    n_nodes = st.one("MATCH (n) RETURN count(n) AS n")["n"]
    monkeypatch.setenv("TASTE_HEAD", "bradley_terry_v1")
    s_bt = settings_for("demo-nav", s.data_dir)
    pipeline.train_head(st, s_bt)
    assert pipeline.rank_gaps(st, s_bt)["head"] == "bradley_terry_v1"
    assert st.one("MATCH (n) RETURN count(n) AS n")["n"] == n_nodes
    assert st.one("MATCH (f:Feedback) RETURN count(f) AS n")["n"] == 1
