from __future__ import annotations

import pytest

from second_brain import guide


def _cluster(st):
    return st.one("MATCH (g:GoalCard {status:'confirmed'})-[:FOR_CLUSTER]->(cl) RETURN cl.id AS id ORDER BY cl.id LIMIT 1")["id"]


def test_results_list_only_kept_topics_and_fill_in_after_research(make_profile, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    topics = guide.kept_topics(st, s.profile)
    assert topics and all(t["kept"] > 0 and t["answered"] == 0 for t in topics)
    cl = _cluster(st)
    with pytest.raises(ValueError):
        guide.build_plan(st, s, cl)  # nothing verified yet: no guide out of thin air
    job = guide.research_topic(st, s, cl, "replay", background=False)
    assert job["state"] == "done" and job["done"] == job["total"] > 0
    res = guide.topic_results(st, s.profile, cl)
    verified = {c["id"] for c in res["claims"] if c["status"] == "verified"}
    assert verified and res["plan"] and res["plan"]["method"] == "from_claims"
    cited = [c for sec in ("steps", "precedents", "similar") for it in res["plan"][sec] for c in it["cites"]]
    assert cited and set(cited) <= verified  # every guide item cites a verified finding
    row = next(t for t in guide.kept_topics(st, s.profile) if t["id"] == cl)
    assert row["answered"] >= 1 and row["plan_at"]


def test_plan_drops_items_that_cite_nothing():
    ids = {"C1"}
    items = [{"title": "Do x", "detail": "d", "cites": ["C1"]}, {"title": "Made up", "detail": "d", "cites": ["C9"]},
             {"title": "No cite", "detail": "d", "cites": []}]
    assert [i["title"] for i in guide._cited(items, ids, ("title", "detail"))] == ["Do x"]


def test_results_page_and_api(make_profile, monkeypatch):
    from fastapi.testclient import TestClient

    from second_brain.web import create_app

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    c = TestClient(create_app(s, st))
    page = c.get("/").text
    assert '["chat","Chat"]' in page and "renderResultPage" in page and "Research trace" not in page and "Cited brief" not in page
    assert c.get("/static/hairline-kernel.js").text.startswith("/* hairline kernel")
    cl = _cluster(st)
    assert any(t["id"] == cl for t in c.get("/api/results").json())
    assert c.post(f"/api/results/{cl}/plan").status_code == 400
    r = c.get(f"/api/results/{cl}").json()
    assert r["tasks"] and r["claims"] == [] and r["plan"] is None


def test_conversation_shows_sources_reading_and_direction(make_profile, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    cl = _cluster(st)
    d = guide.set_direction(st, s.profile, cl, "focus on low-cost setups")
    guide.research_topic(st, s, cl, "replay", background=False)
    convo = guide.conversation(st, s.profile, cl)
    runs = [e for e in convo["events"] if e["type"] == "run" and e["status"] != "failed"]
    assert runs and convo["directions"][0]["text"] == "focus on low-cost setups"
    first = runs[0]
    assert first["saved_reading"] and first["sources"] and "low-cost" in first["search_text"]
    src = next(x for x in first["sources"] if x["took"])
    assert src["passages"] and src["took"][0]["excerpt"]  # what it read and what it took from it
    assert any(e["type"] == "direction" for e in convo["events"])
    # Marking a source off-topic keeps it out of the guide; dropping the direction is kept in the thread.
    guide.mark_source(st, s.profile, cl, src["url"], True)
    plan = guide.build_plan(st, s, cl, use_model=False)
    cited_urls = {c["url"] for c in guide.topic_results(st, s.profile, cl)["claims"]
                  if c["id"] in {x for sec in ("steps", "precedents", "similar") for it in plan[sec] for x in it["cites"]}}
    assert src["url"] not in cited_urls
    guide.drop_direction(st, s.profile, cl, d["id"])
    assert guide.directions(st, cl) == []
    # A question is answered from the saved sources only (without a key: the matching findings).
    out = guide.ask(st, s, cl, "what does the guide say about " + src["took"][0]["text"].split()[0])
    assert out["answer"]
    chat = [e for e in guide.conversation(st, s.profile, cl)["events"] if e["type"] == "chat"]
    assert [e["role"] for e in chat] == ["user", "agent"]


def test_conversation_api(make_profile, monkeypatch):
    from fastapi.testclient import TestClient

    from second_brain.web import create_app

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    c = TestClient(create_app(s, st))
    cl = _cluster(st)
    assert c.post(f"/api/results/{cl}/direction", json={"text": "only open-source tools"}).json()["id"]
    assert c.post(f"/api/results/{cl}/direction", json={"text": "  "}).status_code == 400
    r = c.get(f"/api/results/{cl}/conversation").json()
    assert r["directions"][0]["text"] == "only open-source tools"
    assert c.post(f"/api/results/{cl}/ask", json={"text": "what tools?"}).json()["answer"]
    assert c.post(f"/api/results/{cl}/source", json={"url": "https://x.example/a", "off_topic": True}).json()["excluded"]
    assert "Conversation: sources and how I read them" in c.get("/").text
