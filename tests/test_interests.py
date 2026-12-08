from __future__ import annotations

from second_brain import goals, graph, interests, pipeline

from .conftest import ev


def _events():
    vpr = [ev(i, f"v{i}", at=f"2026-11-0{i}T10:00:00Z", hints=("visual place recognition", "slam")) for i in range(1, 5)]
    grip = [ev(10 + i, f"g{i}", at=f"2026-11-1{i}T10:00:00Z", hints=("soft gripper", "fin ray")) for i in range(1, 5)]
    return vpr + grip


def _gap_clusters(st, s):
    return {g["cluster_id"] for g in pipeline.rank_gaps(st, s)["ranked"]}


def test_user_goal_without_suggestions(make_profile, monkeypatch):
    monkeypatch.setenv("GOAL_SUGGESTIONS", "off")
    s, st = make_profile("private-own", events=_events(), confirm=False)
    assert goals.propose_goals(st, s.profile) == []
    assert not st.query("MATCH (g:GoalCard {status:'proposed'}) RETURN g.id AS id")
    out = interests.add_user_goal(st, s.profile, "Start with SLAM", ["SLAM", "lidar"], "Do", ["Which lidar under $300?"])
    assert out["evidence"] == 4 and len(out["questions"]) >= 3
    ranked = pipeline.rank_gaps(st, s)["ranked"]
    assert {g["cluster_id"] for g in ranked} == {out["cluster"]}
    assert any(g["text"] == "Which lidar under $300?" for g in ranked)
    # A full rebuild leaves the owner's interest alone.
    graph.rebuild(st, s)
    row = st.one("MATCH (cl:InterestCluster {id:$id}) RETURN cl.status AS status, cl.size AS size", {"id": out["cluster"]})
    assert row == {"status": "active", "size": 4}
    assert out["cluster"] in _gap_clusters(st, s)


def test_archive_survives_rebuild_and_restore(make_profile):
    s, st = make_profile("private-arch", events=_events(), confirm=True)
    before = _gap_clusters(st, s)
    assert len(before) == 2
    vpr = next(c for c in graph.clusters(st, s.profile) if "slam" in (c["rep_cues"] or []))
    out = interests.archive(st, s.profile, vpr["id"], "done with this")
    assert out["goals_archived"] >= 1
    assert vpr["id"] not in _gap_clusters(st, s)
    graph.rebuild(st, s)
    assert vpr["id"] not in _gap_clusters(st, s)
    assert goals.propose_goals(st, s.profile) == [] or all(p["cluster"] != vpr["id"] for p in goals.propose_goals(st, s.profile))
    assert [r["id"] for r in interests.list_interests(st, s.profile, archived=True)] == [vpr["id"]]
    # A cluster rebuilt under a new id is re-archived by its cues.
    st.query("MATCH (cl:InterestCluster {id:$id}) SET cl.archived=false", {"id": vpr["id"]})
    assert interests.apply_archives(st, s.profile) == [vpr["id"]]
    interests.restore(st, s.profile, vpr["id"])
    assert vpr["id"] in _gap_clusters(st, s)
    assert not interests.list_interests(st, s.profile, archived=True)


def test_dismissed_suggestion_is_not_offered_again(make_profile):
    s, st = make_profile("private-dismiss", events=_events(), confirm=False)
    proposed = st.query("MATCH (g:GoalCard {status:'proposed'}) RETURN g.id AS id")
    assert len(proposed) == 2
    assert interests.dismiss(st, s.profile, proposed[0]["id"]) == 1
    assert goals.propose_goals(st, s.profile) == []
    assert interests.dismiss(st, s.profile, all_proposed=True) == 1
    assert not st.query("MATCH (g:GoalCard {status:'proposed'}) RETURN g.id AS id")
    assert interests.ask(st, s.profile, proposed[0]["id"], "my own question?").startswith("q-")
