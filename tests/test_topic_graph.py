from __future__ import annotations

import pytest

from second_brain import graph, topic_graph

from .conftest import ev


def _events():
    vpr = [ev(i, f"v{i}", at=f"2026-11-0{i}T10:00:00Z", hints=("visual place recognition", "slam"),
              title=f"VPR demo {i}") for i in range(1, 6)]
    # A post that only shares 'slam' (a spammy one the owner will strip).
    vpr.append(ev(9, "spam", at="2026-11-07T10:00:00Z", hints=("slam", "giveaway"), title="Win a robot"))
    return vpr


def _cluster(st):
    return st.one("MATCH (cl:InterestCluster {status:'active'}) RETURN cl.id AS id, cl.size AS size, cl.rep_cues AS rep")


def test_topic_graph_shows_the_proof(make_profile):
    s, st = make_profile("private-proof", events=_events(), confirm=False)
    cl = _cluster(st)
    g = topic_graph.topic_graph(st, s.profile, cl["id"])
    assert g["n_posts"] == len(g["posts"]) >= 5
    titles = {p["title"] for p in g["posts"]}
    assert "VPR demo 1" in titles
    assert all(p["actions"] and p["day"] for p in g["posts"])
    names = {c["name"]: c for c in g["cues"]}
    assert names["slam"]["defining"] and names["slam"]["posts"] >= 5
    assert g["repeats"] and g["total_repeats"] >= len(g["repeats"])
    ids = {p["id"] for p in g["posts"]}
    assert all(r["source"] in ids and r["target"] in ids and r["shared"] for r in g["repeats"])
    assert all(set(p["cues_shown"]) <= set(names) for p in g["posts"])


def test_strip_post_and_cue_survive_rebuild_and_undo(make_profile):
    s, st = make_profile("private-strip", events=_events(), confirm=False)
    cl = _cluster(st)
    g = topic_graph.topic_graph(st, s.profile, cl["id"])
    n0, size0 = g["n_posts"], cl["size"]
    one = next(p for p in g["posts"] if p["title"] == "VPR demo 1")
    a = topic_graph.strip(st, s.profile, cl["id"], "post", one["id"])
    assert a["posts_removed"] == 1
    g1 = topic_graph.topic_graph(st, s.profile, cl["id"])
    assert one["id"] not in {p["id"] for p in g1["posts"]} and g1["n_posts"] == n0 - 1
    # A full rebuild re-forms the cluster from activity; the strip is re-applied.
    graph.rebuild(st, s)
    cl2 = _cluster(st)
    g2 = topic_graph.topic_graph(st, s.profile, cl2["id"])
    assert one["id"] not in {p["id"] for p in g2["posts"]}
    assert [x["id"] for x in g2["strips"]] == [a["strip"]]
    with pytest.raises(KeyError):
        topic_graph.strip(st, s.profile, cl2["id"], "post", "content-nope")
    with pytest.raises(ValueError):
        topic_graph.strip(st, s.profile, cl2["id"], "edge", "x")
    # Undo puts the post back with its original role, and the counts match the start.
    topic_graph.unstrip(st, s.profile, a["strip"])
    g3 = topic_graph.topic_graph(st, s.profile, cl2["id"])
    assert g3["n_posts"] == n0 and not g3["strips"]
    assert _cluster(st)["size"] == size0
    graph.rebuild(st, s)
    assert topic_graph.topic_graph(st, s.profile, _cluster(st)["id"])["n_posts"] == n0


def test_strip_cue(make_profile):
    s, st = make_profile("private-stripcue", events=_events(), confirm=False)
    cl = _cluster(st)
    rep = cl["rep"]
    assert len(rep) >= 2
    other = [k for k in rep if k != rep[0]]
    out = topic_graph.strip(st, s.profile, cl["id"], "cue", rep[0])
    after = st.one("MATCH (cl:InterestCluster {id:$id}) RETURN cl.rep_cues AS rep, cl.label AS label", {"id": cl["id"]})
    assert rep[0] not in after["rep"] and rep[0] not in after["label"]
    g = topic_graph.topic_graph(st, s.profile, cl["id"])
    # Every remaining post still carries one of the remaining defining cues.
    assert all(set(p["cues"]) & set(other) for p in g["posts"])
    with pytest.raises(ValueError):
        for k in other:
            topic_graph.strip(st, s.profile, cl["id"], "cue", k)
    graph.rebuild(st, s)
    assert rep[0] not in _cluster(st)["rep"]
    topic_graph.unstrip(st, s.profile, out["strip"])
    assert rep[0] in st.one("MATCH (cl:InterestCluster {id:$id}) RETURN cl.rep_cues AS rep", {"id": _cluster(st)["id"]})["rep"]


def test_topic_graph_on_page_and_connector(make_profile, monkeypatch):
    from fastapi.testclient import TestClient

    from second_brain.web import create_app

    monkeypatch.setenv("INGEST_TOKEN", "t0k")
    s, st = make_profile("private-proofweb", events=_events(), confirm=False)
    cl = _cluster(st)
    c = TestClient(create_app(s, st))
    page = c.get("/").text
    assert "#/topic/" in page and "renderTopicPage" in page and "Why this is a topic" in page and "Remove this post from the topic" in page
    g = c.get(f"/api/interests/{cl['id']}/graph").json()
    assert g["posts"] and g["cues"]
    assert c.get("/api/interests/nope/graph").status_code == 400
    r = c.post(f"/api/interests/{cl['id']}/strip", json={"kind": "post", "value": g["posts"][0]["id"]}).json()
    assert r["posts_removed"] == 1
    assert c.post(f"/api/strips/{r['strip']}/undo").json()["posts_restored"] == 1
    assert c.post("/api/strips/nope/undo").status_code == 400
    h = {"authorization": "Bearer t0k"}
    call = lambda name, args: c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                              "params": {"name": name, "arguments": args}}).json()["result"]
    res = call("get_topic_evidence", {"ref": cl["id"]})
    assert not res.get("isError") and "repeats" in res["content"][0]["text"]
    res = call("strip_from_topic", {"ref": cl["id"], "kind": "post", "value": g["posts"][1]["id"]})
    assert not res.get("isError")
