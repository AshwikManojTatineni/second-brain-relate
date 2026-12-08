"""CLI, web view, ingress and packaging checks."""

from __future__ import annotations

import json
import subprocess

from fastapi.testclient import TestClient

from second_brain import cli
from second_brain.config import redact, settings_for
from second_brain.store import Store
from second_brain.web import create_app

from .conftest import ROOT, ev


def test_demo_replay_exits_zero_and_is_labeled(tmp_path, capsys):
    assert cli.main(["--data", str(tmp_path), "demo", "--replay"]) == 0
    out = capsys.readouterr().out
    assert "REPLAY MODE" in out and "NOT live research" in out
    assert "persisted in Relate" in out and "answered question is skipped" in out


def test_demo_live_without_key_fails_nonzero_and_never_replays(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    code = cli.main(["--data", str(tmp_path), "demo", "--live"])
    captured = capsys.readouterr()
    assert code != 0 and "GEMINI_API_KEY is missing" in captured.err
    assert "REPLAY" not in captured.out
    assert not (tmp_path / "demo-nav").exists() or not list((tmp_path / "demo-nav").glob("*.rl"))


def test_demo_profile_refuses_private_import(tmp_path):
    f = tmp_path / "private.jsonl"
    f.write_text(json.dumps(ev(1, "p1")))
    try:
        cli.main(["--data", str(tmp_path), "--profile", "demo-nav", "import", str(f)])
        raise AssertionError("expected refusal")
    except SystemExit as e:
        assert "refusing private import" in str(e)


def test_query_command_is_read_only(tmp_path, capsys):
    assert cli.main(["--data", str(tmp_path), "--profile", "demo-nav", "query", "MATCH (n) DETACH DELETE n"]) == 2


def test_watcher_consumes_complete_files_only(tmp_path, capsys):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "batch1.jsonl").write_text("\n".join(json.dumps(ev(i, f"p{i}")) for i in range(3)) + "\n{bad json")
    (inbox / "batch2.jsonl.tmp").write_text(json.dumps(ev(9, "p9")))
    assert cli.main(["--data", str(tmp_path), "--profile", "private-w", "watch", str(inbox), "--once"]) == 0
    out = capsys.readouterr().out
    assert "accepted=3 duplicate=0 rejected=1" in out
    assert (inbox / "processed" / "batch1.jsonl").exists() and (inbox / "batch2.jsonl.tmp").exists()


def test_web_state_and_research_never_leak_key(tmp_path, monkeypatch):
    cli.seed_demo("demo-nav", tmp_path, quiet=True)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSECRETSECRETSECRETSECRET99")
    s = settings_for("demo-nav", tmp_path)
    with Store(s.store_path) as st:
        c = TestClient(create_app(s, st))
        state = c.get("/api/state").json()
        assert state["clusters"] and state["gaps"]
        r = c.post("/api/research", json={"backend": "replay"}).json()
        assert r["status"] == "completed"
        assert c.get(f"/api/runs/{r['run']}").json()["evidence"]
        assert c.get("/api/graph").json()["repeats"]
        body = json.dumps(state) + json.dumps(r) + c.get("/").text
        assert "AIzaSECRET" not in body


def test_batch_ingress_requires_token_and_ignores_batch_profile(tmp_path, monkeypatch):
    s = settings_for("private-http", tmp_path)
    with Store(s.store_path) as st:
        c = TestClient(create_app(s, st))
        assert c.post("/v1/activities/batch", json=[ev(1, "p1")]).status_code == 503
        s.ingest_token = "tok-123456789"
        assert c.post("/v1/activities/batch", json=[ev(1, "p1")], headers={"Authorization": "Bearer nope"}).status_code == 401
        payload = {"profile": "someone-else", "events": [ev(1, "p1"), ev(1, "p1"), {"schema_version": 9}]}
        r = c.post("/v1/activities/batch", json=payload, headers={"Authorization": "Bearer tok-123456789"}).json()
        assert r["accepted"] == 1 and r["duplicate"] == 1 and r["rejected"] == 1
        assert st.one("MATCH (p:Profile) RETURN collect(p.id) AS ids")["ids"] == ["private-http"]
        big = [ev(i, f"p{i}", caption="x" * 2000) for i in range(600)]
        assert c.post("/v1/activities/batch", json=big, headers={"Authorization": "Bearer tok-123456789"}).status_code == 413


def test_redaction():
    assert "AIza" not in redact("key=AIzaSyA1234567890abcdefghijklmnop failed")
    assert "[REDACTED]" in redact("Authorization: Bearer abcdefghijkl")


def test_env_template_tracked_and_env_ignored():
    assert (ROOT / ".env.example").read_text().splitlines() == [
        "RESEARCH_PROVIDER=gemini", "GEMINI_MODEL=gemini-3.8-flash", "GEMINI_API_KEY="]
    ignored = subprocess.run(["git", "check-ignore", ".env"], cwd=ROOT, capture_output=True, text=True)
    assert ignored.returncode == 0
    template = subprocess.run(["git", "check-ignore", ".env.example"], cwd=ROOT, capture_output=True, text=True)
    assert template.returncode == 1


def test_demo_fixtures_are_synthetic_and_publishable():
    for f in (ROOT / "fixtures").rglob("*"):
        if f.is_file():
            text = f.read_text(encoding="utf-8")
            assert "SB-PRIVATE-CANARY" not in text
            assert "instagram.com/" not in text
