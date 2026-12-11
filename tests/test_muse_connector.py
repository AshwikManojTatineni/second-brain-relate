from __future__ import annotations

import json

from fastapi.testclient import TestClient

from second_brain import ingest, meta_export
from second_brain.config import settings_for
from second_brain.store import Store
from second_brain.web import create_app

from .conftest import ev

AUTH = {"Authorization": "Bearer tok-muse-123456"}


def rpc(c, method, params=None, mid=1):
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def tool(c, name, args=None):
    res = rpc(c, "tools/call", {"name": name, "arguments": args or {}})["result"]
    return res["isError"], json.loads(res["content"][0]["text"]) if not res["isError"] else res["content"][0]["text"]


def test_connector_loop(tmp_path):
    s = settings_for("private-muse", tmp_path)
    with Store(s.store_path) as st:
        c = TestClient(create_app(s, st))
        assert c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}).status_code == 503
        s.ingest_token = "tok-muse-123456"
        assert c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                      headers={"Authorization": "Bearer wrong"}).status_code == 401
        init = rpc(c, "initialize", {"protocolVersion": "2025-06-18"})["result"]
        assert init["capabilities"]["tools"] is not None
        assert c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=AUTH).status_code == 202
        names = {t["name"] for t in rpc(c, "tools/list")["result"]["tools"]}
        assert {"push_instagram_activity", "get_taste_profile", "run_research", "record_preference"} <= names

        events = [ev(i, f"p{i}", at=f"2026-11-0{i}T10:00:00Z", hints=("visual place recognition", "slam"))
                  for i in range(1, 5)]
        err, out = tool(c, "push_instagram_activity", {"events": events})
        assert not err and out["accepted"] == 4 and out["links"] > 0
        err, out = tool(c, "push_instagram_activity", {"events": events})
        assert out["duplicate"] == 4 and out["accepted"] == 0
        assert st.one("MATCH (a:Activity) RETURN collect(DISTINCT a.origin) AS o")["o"] == ["muse_connector"]

        err, prof = tool(c, "get_taste_profile")
        assert not err and prof["clusters"] and prof["profile"] == "private-muse"
        err, msg = tool(c, "run_research", {"approve": False})
        assert err and "approve" in msg
        err, msg = tool(c, "nope")
        assert err

        err, g = tool(c, "add_goal", {"topics": ["slam"], "priority": 80, "questions": ["Best indoor SLAM kit?"]})
        assert not err and g["evidence"] == 4
        cl = prof["clusters"][0]["id"]
        err, out = tool(c, "archive_interest", {"ref": cl})
        assert not err and out["archived"] == cl
        err, rows = tool(c, "list_interests", {"archived": True})
        assert [r["id"] for r in rows] == [cl]
        err, out = tool(c, "restore_interest", {"ref": cl})
        assert not err
        err, msg = tool(c, "archive_interest", {"ref": "no such thing"})
        assert err


SAMPLE = """<html><body><main class="_a706" role="main">
<div class="pam"><table><tr><td colspan="2" class="_a6_q">URL<div><a target="_blank" href="https://www.instagram.com/reel/AAA111/">x</a></div></td></tr>
<tr><td class="_a6_q">Caption</td><td class="_2piu _a6_r">Fin ray gripper build &#064;someone #softrobotics #viral #fyp</td></tr>
<tr><td colspan="2"><h2 class="_3-95 _2pim _a6-h _a6-i">Owner</h2><div class="_a6-p"><table><tr><td class="_a6_q">Username</td><td class="_2piu _a6_r">maker</td></tr></table></div></td></tr></table>
<div class="_3-94 _a6-o">Dec 06, 2026 12:34 pm</div></div>
<div class="pam"><table><tr><td colspan="2" class="_a6_q">URL<div><a target="_blank" href="https://www.instagram.com/p/BBB222/">x</a></div></td></tr></table>
<div class="_3-94 _a6-o">Nov 01, 2026 8:00 am</div></div>
</main></body></html>"""

COLL = """<main><table><tr><td class="_a6_q">Name</td><td class="_2piu _a6_r">Robotics</td></tr><tr><td class="_a6_q">Type</td><td>Default</td></tr>
<tr><td><a href="https://www.instagram.com/reel/AAA111/">x</a></td></tr></table>
<table><tr><td class="_a6_q">Name</td><td class="_2piu _a6_r">Others</td></tr><tr><td class="_a6_q">Type</td><td>Default</td></tr>
<tr><td><a href="https://www.instagram.com/p/BBB222/">x</a></td></tr></table></main>"""


def test_meta_html_export(tmp_path):
    root = tmp_path / "export" / "instagram"
    (root / "your_instagram_activity/saved").mkdir(parents=True)
    (root / "your_instagram_activity/saved/saved_posts.html").write_text(SAMPLE, encoding="utf-8")
    (root / "your_instagram_activity/saved/saved_collections.html").write_text(COLL, encoding="utf-8")
    (root / "your_instagram_activity/messages").mkdir()
    (root / "your_instagram_activity/messages/secret.html").write_text("DM text", encoding="utf-8")
    rows = meta_export.parse_export(tmp_path / "export")
    assert len(rows) == 2
    a, b = rows
    assert a["action"] == "save" and a["occurred_at"] == "2026-12-06T12:34:00Z"
    assert a["topic_hints"] == ["softrobotics"] and a["user_tags"] == ["Robotics"]
    assert a["title"] == "Fin ray gripper build" and "@someone" not in a["title"]
    assert b["user_tags"] == [] and b["title"] is None  # "Others" is skipped; no caption -> review
    s = settings_for("private-html", tmp_path / "data")
    with Store(s.store_path) as st:
        rep = ingest.import_file(st, s.profile, tmp_path / "export")
        assert rep.accepted == 2 and rep.review >= 1
        assert "maker" not in json.dumps(st.query("MATCH (n) RETURN properties(n) AS p"), default=str)


def test_tunnel_reaches_only_the_token_checked_endpoints(tmp_path):
    """A request forwarded by a tunnel (Cloudflare, ngrok, any reverse proxy) may reach only /mcp and the batch
    ingress, both of which check the token. The owner's pages and API stay on this computer."""
    s = settings_for("private-muse", tmp_path)
    s.ingest_token = "tok-muse-123456"
    with Store(s.store_path) as st:
        c = TestClient(create_app(s, st))
        for proxy in ({"cf-connecting-ip": "203.0.113.9"}, {"x-forwarded-for": "203.0.113.9"},
                      {"forwarded": "for=203.0.113.9"}):
            for path in ("/", "/api/chat/catalog", "/api/goals"):
                assert c.get(path, headers=proxy).status_code == 403, (proxy, path)
            r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers={**AUTH, **proxy})
            assert r.status_code == 200
            assert c.post("/mcp", json={}, headers=proxy).status_code == 401
        assert c.get("/").status_code == 200  # direct local use is unchanged
