from __future__ import annotations

import pytest

from second_brain import goals, interest_map, interests, pipeline

from .conftest import ev


def _events():
    out = []
    topics = [("vpr", ("visual place recognition", "slam")), ("grip", ("soft gripper", "fin ray")),
              ("cook", ("sourdough", "levain")), ("pasta", ("fresh pasta", "semolina"))]
    for t, (name, hints) in enumerate(topics):
        out += [ev(100 * t + i, f"{name}{i}", at=f"2026-11-{10 + i:02d}T10:00:00Z", hints=hints) for i in range(1, 5)]
    # One-off posts that mention two topics together: not enough for a cluster of their own,
    # but they tell the map which interests are related.
    bridges = [("slam", "fin ray"), ("visual place recognition", "soft gripper"),
               ("sourdough", "fresh pasta"), ("levain", "semolina")]
    out += [ev(900 + i, f"bridge{i}", at="2026-11-20T10:00:00Z", hints=h) for i, h in enumerate(bridges)]
    return out


def test_kept_goal_is_an_approach_guide(make_profile):
    s, st = make_profile("private-guide", events=_events()[:8], confirm=True)
    rows = st.query("MATCH (g:GoalCard {status:'confirmed'})-[:FOR_CLUSTER]->()-[:MOTIVATES]->(q:Question) "
                    "RETURN g.title AS title, q.kind AS kind, q.text AS text, q.status AS status")
    assert rows and all(r["title"].startswith("Approach guide: ") for r in rows)
    kinds = {r["kind"] for r in rows}
    assert {"approach", "precedent", "similar"} <= kinds and len(kinds) > 3  # the guide plus topic-specific tasks
    assert any("Who has already done" in r["text"] for r in rows)
    assert {r["status"] for r in rows} == {"open"}  # keeping the whole goal keeps every task
    # An outdated wording nobody acted on retires; the current tasks stay.
    cl = st.one("MATCH (g:GoalCard {status:'confirmed'})-[:FOR_CLUSTER]->(cl) RETURN cl.id AS id LIMIT 1")["id"]
    st.query("MATCH (cl:InterestCluster {id:$cl}) CREATE (cl)-[:MOTIVATES]->(:Question {id:'q-old', kind:'identify', "
             "status:'suggested', text:'What is x?', priority:0.9})", {"cl": cl})
    goals.derive_questions(st, cl)
    assert st.one("MATCH (q:Question {id:'q-old'}) RETURN q.status AS s")["s"] == "retired"


def test_keep_or_decline_each_task(make_profile):
    s, st = make_profile("private-tasks", events=_events()[:8], confirm=False)
    ts = interests.tasks(st, s.profile)
    assert len(ts) >= 8 and {t["status"] for t in ts} == {"suggested"}  # several per topic, none researched yet
    assert pipeline.rank_gaps(st, s)["ranked"] == []
    first = ts[0]
    one_topic = [t for t in ts if t["cluster_id"] == first["cluster_id"]]
    interests.keep_task(st, s.profile, first["id"])  # keeping one task keeps its topic as a goal
    assert st.one("MATCH (g:GoalCard)-[:FOR_CLUSTER]->(:InterestCluster {id:$c}) RETURN g.status AS s",
                  {"c": first["cluster_id"]})["s"] == "confirmed"
    assert [r["id"] for r in pipeline.rank_gaps(st, s)["ranked"]] == [first["id"]]
    interests.decline_task(st, s.profile, one_topic[1]["id"])
    interests.decline_task(st, s.profile, first["id"])  # a kept task can be declined: research stops
    assert pipeline.rank_gaps(st, s)["ranked"] == []
    goal = st.one("MATCH (g:GoalCard {status:'confirmed'})-[:FOR_CLUSTER]->(:InterestCluster {id:$c}) RETURN g.id AS id",
                  {"c": first["cluster_id"]})["id"]
    interests.keep(st, s.profile, goal)  # "Keep all": the waiting ones, not the declined ones
    status = {t["id"]: t["status"] for t in interests.tasks(st, s.profile)}
    assert status[first["id"]] == status[one_topic[1]["id"]] == "declined"
    assert all(status[t["id"]] == "open" for t in one_topic[2:])


def test_keep_decline_and_priority_slider(make_profile):
    s, st = make_profile("private-prio", events=_events()[:8], confirm=False)
    a, b = [r["id"] for r in st.query("MATCH (g:GoalCard {status:'proposed'}) RETURN g.id AS id ORDER BY g.id")]
    interests.keep(st, s.profile, a, priority=10)
    interests.keep(st, s.profile, b, priority=90)
    ranked = pipeline.rank_gaps(st, s)["ranked"]
    assert ranked[0]["goal_id"] == b and ranked[-1]["goal_id"] == a
    assert any(r.startswith("owner_priority:+") for r in ranked[0]["reasons"])
    interests.set_priority(st, s.profile, a, 100)
    interests.set_priority(st, s.profile, b, 0)
    assert pipeline.rank_gaps(st, s)["ranked"][0]["goal_id"] == a
    with pytest.raises(ValueError):
        interests.set_priority(st, s.profile, a, 101)
    # Decline works on a kept goal too: its research stops and it is not offered again.
    assert interests.dismiss(st, s.profile, a) == 1
    assert {r["goal_id"] for r in pipeline.rank_gaps(st, s)["ranked"]} == {b}
    assert goals.propose_goals(st, s.profile) == []
    with pytest.raises(ValueError):
        interests.keep(st, s.profile, a)


def test_kmeans_interest_map_is_traversable(make_profile):
    s, st = make_profile("private-map", events=_events(), confirm=False)
    n = st.one("MATCH (cl:InterestCluster {status:'active'}) RETURN count(cl) AS n")["n"]
    assert n >= 4
    out = interest_map.rebuild_map(st, s.profile)
    assert out["interests"] == n and 2 <= out["groups"] <= n - 1
    # Every interest is in exactly one group; groups hang off the profile.
    assert st.one("MATCH (cl:InterestCluster {status:'active'}) WHERE NOT (:InterestGroup)-[:GROUPS]->(cl) "
                  "RETURN count(cl) AS n")["n"] == 0
    assert st.one("MATCH (:InterestGroup)-[r:GROUPS]->(cl) WITH cl, count(r) AS c WHERE c > 1 RETURN count(cl) AS n")["n"] == 0
    # Robotics topics end up together; baking topics together, apart from robotics.
    grp = {r["cue"]: r["g"] for r in st.query(
        "MATCH (g:InterestGroup)-[:GROUPS]->(cl:InterestCluster) UNWIND cl.rep_cues AS cue RETURN cue, g.id AS g")}
    assert grp["slam"] == grp["fin ray effect"] and grp["sourdough"] == grp["fresh pasta"] and grp["slam"] != grp["sourdough"]
    # Traversal: group -> interest -> activity, and SIMILAR_TO hops between interests.
    path = st.query("MATCH (:Profile {id:$p})-[:HAS_GROUP]->(g:InterestGroup)-[:GROUPS]->(:InterestCluster)"
                    "-[:HAS_MEMBER]->(a:Activity) RETURN count(a) AS n", {"p": s.profile})
    assert path[0]["n"] >= 20
    sim = st.query("MATCH (a:InterestCluster)-[r:SIMILAR_TO]->(b) RETURN r.score AS s, r.shared AS shared")
    assert sim and all(0 < r["s"] <= 1.0001 and r["shared"] for r in sim)
    assert len(st.one("MATCH (cl:InterestCluster {status:'active'}) RETURN cl.embedding AS e LIMIT 1")["e"]) == 64
    # Deterministic, and a rebuild replaces rather than duplicates.
    again = interest_map.rebuild_map(st, s.profile)
    assert again == out
    assert st.one("MATCH (g:InterestGroup) RETURN count(g) AS n")["n"] == out["groups"]
    # Archived interests leave the map.
    cl = st.one("MATCH (cl:InterestCluster {status:'active'}) RETURN cl.id AS id LIMIT 1")["id"]
    interests.archive(st, s.profile, cl, "old")
    assert interest_map.rebuild_map(st, s.profile)["interests"] == n - 1


def test_map_on_page_api_and_connector(make_profile, monkeypatch):
    from fastapi.testclient import TestClient

    from second_brain.web import create_app

    monkeypatch.setenv("INGEST_TOKEN", "t0k")
    s, st = make_profile("private-mapweb", events=_events(), confirm=False)
    c = TestClient(create_app(s, st))
    assert "Interest map" in c.get("/").text
    m = c.get("/api/map").json()
    assert m["groups"] and "similar" in m
    gid = next(g for g in c.get("/api/state").json()["goals"] if g["status"] == "proposed")["id"]
    assert c.post(f"/api/goals/{gid}/keep", json={"priority": 80}).status_code == 200
    assert c.post(f"/api/goals/{gid}/priority", json={"priority": 500}).status_code == 400
    assert c.post(f"/api/goals/{gid}/priority", json={"priority": 30}).json()["priority"] == 30
    assert c.post("/api/map/rebuild", json={"k": 2}).json()["groups"] == 2
    h = {"authorization": "Bearer t0k"}
    r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": "get_interest_map", "arguments": {}}}).json()
    assert not r["result"].get("isError") and "groups" in r["result"]["content"][0]["text"]
