"""Blends: per-ingredient answers that point at the owner's posts, and consented sharing with a preview."""

from types import SimpleNamespace

import pytest

from second_brain import chat, egress, goals, guide


def _setup(make_profile, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    for p in goals.propose_goals(st, s.profile):
        goals.confirm_goal(st, p["id"])
    topic = chat.catalog(st, s.profile)["topics"][0]
    guide.research_topic(st, s, topic["id"], "replay", background=False)
    return s, st, topic


def _fake(monkeypatch, reply):
    seen = {"calls": 0}

    class Fake:
        def __init__(self, key, model):
            self.synthesis_models = ["fake"]
            self._genai = SimpleNamespace(types=SimpleNamespace(GenerateContentConfig=lambda **kw: kw))

        def _call(self, model, prompt, config, tried, retries=5):
            seen["calls"] += 1
            seen["prompt"] = prompt
            return SimpleNamespace(parsed=config["response_schema"].model_validate(reply), text="")

    import second_brain.research.gemini as gm
    monkeypatch.setattr(gm, "GeminiProvider", Fake)
    return seen


def _cue_ids(store, names):
    return [r["id"] for r in store.query("MATCH (k:Cue) WHERE k.name IN $n RETURN k.id AS id", {"n": names})]


def _disjoint_pair(st, s):
    """Two tags whose posts do not overlap (fall back to a tag plus a topic-less tag)."""
    rows = st.query("MATCH (a:Activity {active:true})-[:HAS_CUE]->(k:Cue) WHERE coalesce(k.generic,false)=false "
                    "MATCH (a)-[:ON_CONTENT]->(c:Content) RETURN k.id AS k, collect(DISTINCT c.id) AS cs")
    sets = {r["k"]: set(r["cs"]) for r in rows}
    for a in sets:
        for b in sets:
            if a < b and not sets[a] & sets[b]:
                return [a, b]
    raise AssertionError("fixture has no disjoint tags")


def test_blend_parts_point_at_own_posts(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    cues = [t["id"] for t in topic["tags"][1:3]]
    name = topic["tags"][1]["name"]
    seen = _fake(monkeypatch, {"answer": "", "parts": [{"ingredient": name, "brings": "x", "refs": ["R1"]}],
                               "meet": "m", "result": "r", "cites": []})
    lid = chat.resolve(st, s.profile, cues=cues)["id"]
    out = chat.ask(st, s, lid, "plan a demo", key="k")
    ref = out["parts"][0]["refs"][0]
    assert ref["ref"] == "R1" and ref["title"]
    assert "R1: tags" in seen["prompt"] and ref["title"] not in seen["prompt"]
    assert out["result"] == "r" and out["meet"] == "m"
    turn = chat.thread(st, s.profile, lid)["turns"][-1]
    assert turn["context"]["parts"][0]["refs"][0]["ref"] == "R1" and not turn["context"]["shared"]


def test_blend_without_overlap(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lz = chat.lens(st, s.profile, chat.resolve(st, s.profile, cues=_disjoint_pair(st, s))["id"])
    got = chat.retrieve_blend(st, s.profile, lz, "anything")
    assert got["meet"] == [] and len(got["per"]) == 2 and all(got["per"].values())


def test_single_ingredient_plain(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    seen = _fake(monkeypatch, {"answer": "plain", "parts": [{"ingredient": "x", "brings": "y", "refs": ["R1"]}],
                               "cites": []})
    lid = chat.resolve(st, s.profile, cues=[topic["tags"][0]["id"]])["id"]
    out = chat.ask(st, s, lid, "what now", key="k")
    assert out["parts"] == [] and out["answer"] == "plain" and "one ingredient" in seen["prompt"]


def test_unknown_refs_ignored(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    _fake(monkeypatch, {"answer": "", "parts": [{"ingredient": "a", "brings": "b", "refs": ["R99", "R1"]}],
                        "meet": "", "result": "r", "cites": ["R99"]})
    lid = chat.resolve(st, s.profile, cues=[t["id"] for t in topic["tags"][1:3]])["id"]
    out = chat.ask(st, s, lid, "go", key="k")
    assert [r["ref"] for r in out["parts"][0]["refs"]] == ["R1"]


def _blend_lid(st, s, topic):
    return chat.resolve(st, s.profile, cues=[t["id"] for t in topic["tags"][1:3]])["id"]


def test_mask_hides_handles_and_ids():
    assert egress.mask("shot by @some.body on act-0123456789ab") == "shot by @… on [id]"


def test_shared_send_contains_only_previewed_text(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = _blend_lid(st, s, topic)
    chat.set_switch(st, s.profile, lid, True)
    pv = chat.preview(st, s.profile, lid, "plan a demo")
    assert pv["posts"] and pv["hash"] and pv["text"]
    seen = _fake(monkeypatch, {"answer": "ok", "parts": [], "meet": "", "result": "", "cites": []})
    out = chat.ask(st, s, lid, "plan a demo", key="k", share={"hash": pv["hash"]})
    assert out["shared"]
    for p in pv["posts"]:
        assert p["text"] in seen["prompt"]
    previewed = {p["title"] for p in pv["posts"]}
    for c in st.query("MATCH (c:Content) RETURN c.title AS t"):
        if c["t"] and len(c["t"]) >= 8 and c["t"] not in previewed:
            assert c["t"] not in seen["prompt"]


def test_stale_preview_refused(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = _blend_lid(st, s, topic)
    chat.set_switch(st, s.profile, lid, True)
    pv = chat.preview(st, s.profile, lid, "plan a demo")
    seen = _fake(monkeypatch, {"answer": "ok"})
    with pytest.raises(chat.StalePreview):
        chat.ask(st, s, lid, "plan something else entirely", key="k", share={"hash": pv["hash"]})
    assert seen["calls"] == 0


def test_preview_drops_post_holding_other_private_text(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = _blend_lid(st, s, topic)
    first = chat.preview(st, s.profile, lid, "plan a demo")["posts"]
    other = st.one("MATCH (c:Content) WHERE c.title IS NOT NULL AND NOT c.title IN $t RETURN c.title AS t",
                   {"t": [p["title"] for p in first]})["t"]
    st.query("MATCH (c:Content {title:$t}) SET c.caption = coalesce(c.caption,'') + ' ' + $o",
             {"t": first[0]["title"], "o": other})
    pv = chat.preview(st, s.profile, lid, "plan a demo")
    assert first[0]["title"] in [d["title"] for d in pv["dropped"]]
    assert first[0]["title"] not in [p["title"] for p in pv["posts"]]


def test_switch_persists(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = _blend_lid(st, s, topic)
    assert chat.thread(st, s.profile, lid)["share_refs"] is False
    chat.set_switch(st, s.profile, lid, True)
    assert chat.thread(st, s.profile, lid)["share_refs"] is True
    chat.set_switch(st, s.profile, topic["id"], True)
    assert chat.thread(st, s.profile, topic["id"])["share_refs"] is True


def test_preview_api_and_stale_409(make_profile, monkeypatch):
    from fastapi.testclient import TestClient

    from second_brain.web import create_app

    s, st, topic = _setup(make_profile, monkeypatch)
    c = TestClient(create_app(s, st))
    lid = _blend_lid(st, s, topic)
    pv = c.post(f"/api/chat/{lid}/preview", json={"text": "plan a demo"}).json()
    assert pv["posts"] and "_allowed" not in pv
    assert c.post(f"/api/chat/{lid}", json={"text": "plan a demo", "share_hash": pv["hash"]}).status_code == 403
    assert c.post(f"/api/chat/{lid}/switch", json={"on": True}).json()["share_refs"] is True
    r = c.post(f"/api/chat/{lid}", json={"text": "changed", "share_hash": pv["hash"]})
    assert r.status_code == 409


def test_busy_service_fails_fast_and_saves_nothing(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    asked = []

    class Busy:
        def __init__(self, key, model):
            self.synthesis_models = ["a", "b"]
            self._genai = SimpleNamespace(types=SimpleNamespace(GenerateContentConfig=lambda **kw: kw))

        def _call(self, model, prompt, config, tried, retries=5):
            asked.append(retries)
            tried.append(f"{model}: HTTP 503")
            return None

    import second_brain.research.gemini as gm
    monkeypatch.setattr(gm, "GeminiProvider", Busy)
    lid = _blend_lid(st, s, topic)
    with pytest.raises(chat.ProviderError, match="busy"):
        chat.ask(st, s, lid, "go", key="k")
    assert asked == [chat.CHAT_RETRIES] * 2 and chat.CHAT_RETRIES <= 2
    assert chat.thread(st, s.profile, lid)["turns"] == []


def test_share_refused_when_switch_off(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = _blend_lid(st, s, topic)
    pv = chat.preview(st, s.profile, lid, "plan a demo")
    seen = _fake(monkeypatch, {"answer": "ok"})
    with pytest.raises(chat.SharingOff):
        chat.ask(st, s, lid, "plan a demo", key="k", share={"hash": pv["hash"]})
    assert seen["calls"] == 0


def test_shared_send_saves_no_model_direction(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = _blend_lid(st, s, topic)
    chat.set_switch(st, s.profile, lid, True)
    pv = chat.preview(st, s.profile, lid, "plan a demo")
    _fake(monkeypatch, {"answer": "ok", "direction": "Keep the hallway robot relocalizes idea"})
    out = chat.ask(st, s, lid, "plan a demo", key="k", share={"hash": pv["hash"]})
    assert out["direction"] is None and chat.thread(st, s.profile, lid)["directions"] == []


def test_preview_catches_masked_and_partial_copies(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = _blend_lid(st, s, topic)
    first = chat.preview(st, s.profile, lid, "plan a demo")["posts"]
    a_title, b_title = first[0]["title"], first[1]["title"]
    longb = "the secret long caption of post b that nobody else should ever see, written by @someone.private here and more"
    st.query("MATCH (c:Content {title:$t}) SET c.caption=$c", {"t": b_title, "c": longb})
    # A repeats a 70-character piece of B's caption: a partial copy
    st.query("MATCH (c:Content {title:$t}) SET c.caption=$c", {"t": a_title, "c": "intro " + longb[10:80]})
    pv = chat.preview(st, s.profile, lid, "plan a demo")
    assert a_title in [d["title"] for d in pv["dropped"]]
    # A repeats B's caption whole, where masking would have changed B's handle
    st.query("MATCH (c:Content {title:$t}) SET c.caption=$c", {"t": a_title, "c": longb + " plus my own note"})
    pv = chat.preview(st, s.profile, lid, "plan a demo")
    assert a_title in [d["title"] for d in pv["dropped"]]


def test_ref_tags_pass_the_handle_check(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = _blend_lid(st, s, topic)
    st.query("MATCH (k:Cue {id:$id}) SET k.name='@leaky.handle'", {"id": topic["tags"][0]["id"]})
    seen = _fake(monkeypatch, {"answer": "ok"})
    chat.ask(st, s, lid, "plan a demo", key="k")
    assert "@leaky.handle" not in seen["prompt"]


def test_page_links_are_safe():
    from pathlib import Path
    page = Path(__file__).resolve().parents[1].joinpath("src/second_brain/static/index.html").read_text(encoding="utf-8")
    assert "window.open('${" not in page and "function safeUrl" in page


def test_preview_catches_a_copy_whose_windows_are_shared(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = _blend_lid(st, s, topic)
    first = chat.preview(st, s.profile, lid, "x")["posts"]
    a_title, b_title, c_title = first[0]["title"], first[1]["title"], first[2]["title"]
    secret = "a fifty-plus character private caption that only post b wrote first"
    st.query("MATCH (c:Content {title:$t}) SET c.caption=$c", {"t": b_title, "c": secret})
    st.query("MATCH (c:Content {title:$t}) SET c.caption=$c", {"t": a_title, "c": "mine: " + secret})
    st.query("MATCH (c:Content {title:$t}) SET c.caption=$c", {"t": c_title, "c": secret + " and also mine"})
    dropped = [d["title"] for d in chat.preview(st, s.profile, lid, "x")["dropped"]]
    assert a_title in dropped and c_title in dropped


def test_mind_map_branches_per_interest_and_sends_nothing(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = _blend_lid(st, s, topic)
    seen = _fake(monkeypatch, {"answer": "ok"})
    m = chat.mind_map(st, s.profile, lid, "")
    assert seen["calls"] == 0
    assert m["center"]["name"] and m["center"]["n_posts"] >= 1
    assert len(m["ingredients"]) == 2
    ids = {g["id"] for g in m["ingredients"]}
    for g in m["ingredients"]:
        assert g["n"] >= 1 and {"tags", "findings", "first", "last", "saves"} <= set(g)
        assert all(t["name"] not in {x["name"] for x in m["ingredients"]} for t in g["tags"])
    assert m["posts"] and all(set(p["ingredients"]) <= ids and p["ingredients"] for p in m["posts"])
    assert set(m["meets"]) == {p["id"] for p in m["posts"] if len(p["ingredients"]) > 1}
    shown = [f["id"] for g in m["ingredients"] for f in g["findings"]]
    assert len(shown) == len(set(shown))  # each finding appears under one interest only


def test_mind_map_for_everything_branches_by_largest_topics(make_profile, monkeypatch):
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = chat.resolve(st, s.profile, [], [], [])["id"]
    m = chat.mind_map(st, s.profile, lid, "")
    assert 1 <= len(m["ingredients"]) <= chat.MAP_BRANCHES and all(g["kind"] == "topic" for g in m["ingredients"])
    assert topic["id"] in {g["id"] for g in m["ingredients"]}
    sizes = [g["n"] for g in m["ingredients"]]
    assert sizes == sorted(sizes, reverse=True) and m["posts"]


def test_mind_map_api(make_profile, monkeypatch):
    from fastapi.testclient import TestClient
    from second_brain.web import create_app
    s, st, topic = _setup(make_profile, monkeypatch)
    lid = _blend_lid(st, s, topic)
    r = TestClient(create_app(s, st)).get(f"/api/chat/{lid}/map", params={"q": "robot"})
    assert r.status_code == 200 and r.json()["ingredients"]
