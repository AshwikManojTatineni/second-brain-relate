"""Chat through a chosen lens: retrieval, directions set by talking, own key, and nothing private sent."""

from types import SimpleNamespace

from second_brain import chat, goals, guide


def _setup(make_profile):
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    for p in goals.propose_goals(st, s.profile):
        goals.confirm_goal(st, p["id"])
    topic = chat.catalog(st, s.profile)["topics"][0]
    guide.research_topic(st, s, topic["id"], "replay", background=False)
    return s, st, topic


def test_lens_from_single_tags_and_saved_lenses_combine(make_profile, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    s, st, topic = _setup(make_profile)
    assert topic["tags"] and topic["kept"]
    one, two = topic["tags"][1]["id"], topic["tags"][2]["id"]
    a = chat.resolve(st, s.profile, cues=[one])
    b = chat.resolve(st, s.profile, cues=[two])
    assert a["id"].startswith("lens-") and a["id"] != b["id"]
    chat.save_lens(st, s.profile, a["id"], "first")
    chat.save_lens(st, s.profile, b["id"], "second")
    both = chat.resolve(st, s.profile, lenses=[a["id"], b["id"]])
    assert set(both["cues"]) == {one, two}
    assert {x["name"] for x in chat.catalog(st, s.profile)["lenses"]} == {"first", "second"}
    assert chat.resolve(st, s.profile)["id"] == chat.ALL
    assert chat.resolve(st, s.profile, clusters=[topic["id"]])["id"] == topic["id"]  # whole topic shares its research
    ctx = chat.retrieve(st, s.profile, both, "camera localization in corridors")
    assert ctx["mine"] and ctx["items"] <= chat.retrieve(st, s.profile, chat.lens(st, s.profile, chat.ALL), "x")["items"]
    assert ctx["claims"] or ctx["passages"]


def test_direction_is_set_by_talking_and_followed(make_profile, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    s, st, topic = _setup(make_profile)
    out = chat.ask(st, s, chat.ALL, "Focus on low-cost hardware only")
    assert out["direction"]["text"] == "Focus on low-cost hardware only"
    t = chat.thread(st, s.profile, chat.ALL)
    assert [d["text"] for d in t["directions"]] == ["Focus on low-cost hardware only"]
    assert [x["role"] for x in t["turns"]] == ["user", "agent"]
    chat.drop_direction(st, s.profile, chat.ALL, out["direction"]["id"])
    assert chat.thread(st, s.profile, chat.ALL)["directions"] == []
    # a whole-topic lens shares directions with that topic's research
    chat.ask(st, s, topic["id"], "only indoor robots")
    assert guide.directions(st, topic["id"])[0]["text"] == "only indoor robots"


def test_own_key_is_used_and_captions_never_sent(make_profile, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    s, st, topic = _setup(make_profile)
    seen = {}

    class Fake:
        def __init__(self, key, model):
            seen["key"] = key
            self.synthesis_models = ["fake"]
            self._genai = SimpleNamespace(types=SimpleNamespace(GenerateContentConfig=lambda **kw: kw))

        def _call(self, model, prompt, config, tried, retries=5):
            seen["prompt"] = prompt
            parsed = config["response_schema"](answer="Start with global retrieval [P1].", cites=["P1"],
                                               direction="Keep to cheap cameras", suggest_task="")
            return SimpleNamespace(parsed=parsed, text="")

    import second_brain.research.gemini as gm
    monkeypatch.setattr(gm, "GeminiProvider", Fake)
    lz = chat.resolve(st, s.profile, clusters=[topic["id"]])
    out = chat.ask(st, s, lz["id"], "where do I start, cheaply?", key="my-own-key")
    assert seen["key"] == "my-own-key" and out["cites"][0]["ref"] == "P1"
    assert out["direction"]["text"] == "Keep to cheap cameras" and out["context"]["mine"]
    for m in out["context"]["mine"]:  # shown to the owner, but not in what went out
        assert m["title"] not in seen["prompt"]
        if len(m["caption"]) >= 8:
            assert m["caption"][:60] not in seen["prompt"]
    assert topic["tags"][0]["name"] in seen["prompt"]


def test_chat_api(make_profile, monkeypatch):
    from fastapi.testclient import TestClient

    from second_brain.web import create_app

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    s, st, topic = _setup(make_profile)
    c = TestClient(create_app(s, st))
    cat = c.get("/api/chat/catalog").json()
    lid = c.post("/api/chat/lens", json={"cues": [cat["topics"][0]["tags"][0]["id"]]}).json()["id"]
    assert c.post(f"/api/chat/{lid}", json={"text": "avoid expensive lidar"}).json()["direction"]
    assert c.post(f"/api/chat/{lid}", json={"text": " "}).status_code == 400
    th = c.get(f"/api/chat/{lid}").json()
    assert th["directions"][0]["text"] == "avoid expensive lidar" and len(th["turns"]) == 2
    assert c.post("/api/chat/lens", json={"cues": th["cues"], "save": True, "name": "mine"}).json()["name"] == "mine"
    assert c.get("/api/chat/lens-nope").status_code == 400
    page = c.get("/").text
    assert '["chat","Chat"]' in page and "Your blend" in page and "Preview what will be sent" in page and "Open in chat" in page
