from __future__ import annotations

from second_brain import goals, graph, ingest

from .conftest import ev


def _clusters(st, s):
    return [c for c in graph.clusters(st, s.profile) if c["status"] == "active"]


def test_two_demo_profiles_discover_different_interests_from_shared_broad_tag(make_profile):
    s1, st1 = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    s2, st2 = make_profile("demo-grip", "fixtures/demo/demo-grip.jsonl")
    c1, c2 = _clusters(st1, s1), _clusters(st2, s2)
    assert len(c1) == 1 and len(c2) == 1
    assert "visual place recognition" in c1[0]["rep_cues"]
    assert "fin ray effect" in c2[0]["rep_cues"]
    assert "robotics" not in c1[0]["rep_cues"] + c2[0]["rep_cues"]  # broad tag never anchors a cluster
    q1 = st1.query("MATCH (q:Question) RETURN q.text AS t")
    q2 = st2.query("MATCH (q:Question) RETURN q.text AS t")
    assert {r["t"] for r in q1}.isdisjoint({r["t"] for r in q2})


def test_isolated_like_cannot_qualify(make_profile):
    s, st = make_profile(events=[ev(1, "p1", action="like")])
    assert _clusters(st, s) == []


def test_broad_tag_only_stays_separate(make_profile):
    s, st = make_profile(events=[ev(i, f"p{i}", hints=("robotics",), at=f"2026-11-0{i}T10:00:00Z") for i in range(1, 5)])
    assert st.one("MATCH ()-[r:REPEATED_CUE_IN]->() RETURN count(r) AS n")["n"] == 0
    assert _clusters(st, s) == []


def test_both_actions_on_same_content_count_once(make_profile):
    s, st = make_profile(events=[
        ev(1, "p1", at="2026-11-01T10:00:00Z"), ev(2, "p1", action="like", at="2026-11-01T10:05:00Z"),
        ev(3, "p2", at="2026-11-02T10:00:00Z"),
    ])
    c = _clusters(st, s)[0]
    assert c["size"] == 2 and c["research_ready"] is False  # 2 distinct items < 3


def test_missing_timestamp_cannot_establish_direction(make_profile):
    s, st = make_profile(events=[ev(1, "p1", at=None), ev(2, "p2", at="2026-11-02T10:00:00Z")])
    r = st.one("MATCH ()-[r:REPEATED_CUE_IN]->() RETURN r.chronology AS c")
    assert r["c"] == "unknown"


def test_known_order_points_earlier_to_later(make_profile):
    s, st = make_profile(events=[ev(1, "late", at="2026-11-09T10:00:00Z"), ev(2, "early", at="2026-11-02T10:00:00Z")])
    r = st.one("MATCH (a:Activity)-[r:REPEATED_CUE_IN]->(b:Activity) RETURN a.day AS a, b.day AS b, r.chronology AS c")
    assert r == {"a": "2026-11-02", "b": "2026-11-09", "c": "forward"}


def test_undated_evidence_cannot_make_cluster_ready(make_profile):
    s, st = make_profile(events=[ev(i, f"p{i}", at=None) for i in range(1, 5)])
    c = _clusters(st, s)[0]
    assert c["size"] == 4 and c["research_ready"] is False


def test_weak_chaining_is_refused(make_profile):
    # A-B share x, B-C share y; A and C share nothing specific -> no single cluster of three.
    s, st = make_profile(events=[
        ev(1, "a", hints=("alpha cue",), at="2026-11-01T10:00:00Z"),
        ev(2, "b", hints=("alpha cue", "beta cue"), at="2026-11-02T10:00:00Z"),
        ev(3, "c", hints=("beta cue",), at="2026-11-03T10:00:00Z"),
    ])
    assert all(c["size"] < 3 for c in _clusters(st, s))


def test_removing_signal_changes_readiness_and_marks_stale(make_profile):
    s, st = make_profile(events=[ev(i, f"p{i}", at=f"2026-11-0{i}T10:00:00Z") for i in range(1, 4)])
    c = _clusters(st, s)[0]
    assert c["research_ready"] is True
    r = ingest.import_events(st, s.profile, [ev(9, "p3", action="unsave", at="2026-11-08T10:00:00Z")], "t")
    graph.update(st, s, r.touched_content)
    c2 = graph.clusters(st, s.profile, c["id"])[0]
    assert c2["id"] == c["id"]  # stable id
    assert c2["research_ready"] is False and c2["revision"] > c["revision"]
    r = ingest.import_events(st, s.profile, [ev(10, "p2", action="unsave", at="2026-11-08T10:00:00Z")], "t")
    graph.update(st, s, r.touched_content)
    assert graph.clusters(st, s.profile, c["id"])[0]["status"] == "stale"


def test_unseen_domain_from_csv_discovers_cluster_and_questions(make_profile):
    # A domain the planner has never seen: no curated aliases, no preset interest.
    s, st = make_profile("private-ceramics", "fixtures/unseen/ceramics.csv")
    c = _clusters(st, s)
    assert c and c[0]["rep_cues"][0] == "crawl glaze" and c[0]["research_ready"]  # specific cue leads
    qs = st.query("MATCH (q:Question) RETURN q.text AS t")
    assert qs and all("crawl glaze" in q["t"] for q in qs)


def test_extra_generic_tags_keep_unseen_broad_tag_from_linking(make_profile, monkeypatch):
    monkeypatch.setenv("EXTRA_GENERIC_TAGS", "ceramics")
    s, st = make_profile("private-ceramics", "fixtures/unseen/ceramics.csv")
    c = _clusters(st, s)[0]
    assert c["rep_cues"] == ["crawl glaze"] and c["size"] == 3  # the wheel-throwing post stays out


def test_material_shift_proposes_goal_revision(make_profile):
    s, st = make_profile(events=[ev(i, f"p{i}", at=f"2026-11-0{i}T10:00:00Z") for i in range(1, 4)])
    cl = _clusters(st, s)[0]
    st.query("MATCH (g:GoalCard {status:'confirmed'}) SET g.public_scope=['something else']")
    props = goals.propose_goals(st, s.profile)
    assert props and props[0]["cluster"] == cl["id"] and props[0]["revision"] == 2


def test_dense_medium_import_falls_back_to_whole_graph_scope(make_profile):
    # 238 densely tagged posts: under FULL_SCOPE_AT, so recluster first tries the 3-hop walk, which is too big here
    s, st = make_profile("demo-studio", "fixtures/demo/demo-studio.jsonl")
    labels = " ".join(c["label"] for c in _clusters(st, s))
    assert len(_clusters(st, s)) >= 4
    for word in ("ikat", "generative", "temple"):
        assert word in labels
