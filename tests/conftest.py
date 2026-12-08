from __future__ import annotations

import json
from pathlib import Path

import pytest

from second_brain import goals, graph, ingest
from second_brain.config import repo_root, settings_for
from second_brain.store import Store

ROOT = repo_root()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("GEMINI_API_KEY", "TASTE_HEAD", "INGEST_TOKEN", "AUTO_RESEARCH_TOPICS", "SECOND_BRAIN_DATA"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TASTE_HEAD", "heuristic_v1")


@pytest.fixture
def make_profile(tmp_path):
    opened = []

    def _make(profile: str = "demo-nav", fixture: str | None = None, events: list | None = None, confirm: bool = True):
        s = settings_for(profile, tmp_path / "data")
        st = Store(s.store_path)
        opened.append(st)
        if fixture or events is not None:
            if fixture:
                report = ingest.import_file(st, s.profile, ROOT / fixture)
            else:
                report = ingest.import_events(st, s.profile, events, "test")
            graph.update(st, s, report.touched_content)
            for p in goals.propose_goals(st, s.profile):
                if confirm:
                    goals.confirm_goal(st, p["id"])
        return s, st

    yield _make
    for st in opened:
        try:
            st.close()
        except Exception:
            pass


def ev(i, ref, action="save", at="2026-11-01T10:00:00Z", hints=("visual place recognition",), title=None, **kw):
    e = {"schema_version": 1, "platform": "instagram", "origin": "muse_export", "event_id": f"e-{i}",
         "content_ref": ref, "action": action, "occurred_at": at, "title": title or f"Post {ref}",
         "topic_hints": list(hints), "content_kind": kw.pop("kind", "example")}
    e.update(kw)
    return e


def write_jsonl(path: Path, events: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    return path
