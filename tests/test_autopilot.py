from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from second_brain import autopilot, chat
from second_brain.web import create_app

from .conftest import ev


def _events():
    return [ev(i, f"k{i}", at=f"2026-11-0{i}T10:00:00Z", hints=("ikat", "pochampally", "weaving"),
               title=f"Pochampally sample {i}") for i in range(1, 6)]


def _lens(st, profile):
    cid = st.one("MATCH (cl:InterestCluster {status:'active'}) RETURN cl.id AS id")["id"]
    return chat.resolve(st, profile, [cid], [], [])["id"], cid


class Steps:
    def __init__(self, fail=()):
        self.calls, self.fail = [], set(fail)

    def research(self, store, settings, cid, backend, only=None, background=True):
        self.calls.append(("research", cid, backend, background))
        if "research" in self.fail:
            raise RuntimeError("provider down")
        return {"total": 2, "done": 2}

    def curate(self, store, settings, cid):
        self.calls.append(("curate", cid))
        return {"id": cid, "items": [{}, {}, {}]}

    def ask(self, store, settings, lens_id, message):
        self.calls.append(("ask", message))
        if "ask" in self.fail:
            raise RuntimeError("Gemini is busy")
        return {"answer": "ok"}

    def kw(self):
        return {"research": self.research, "curate": self.curate, "ask": self.ask}


def test_configure_needs_an_instruction_and_clamps_the_schedule(make_profile):
    s, st = make_profile("private-auto", events=_events(), confirm=True)
    lid, _ = _lens(st, s.profile)
    with pytest.raises(ValueError):
        autopilot.configure(st, s.profile, lid, "   ")
    t = autopilot.configure(st, s.profile, lid, "find exhibition ideas", every=1, cap=500)
    assert t["enabled"] and t["every"] == autopilot.MIN_EVERY and t["cap"] == 96
    with pytest.raises(KeyError):
        autopilot.configure(st, s.profile, "lens-nope", "x")


def test_a_run_researches_refreshes_pictures_and_answers_from_a_new_angle(make_profile):
    s, st = make_profile("private-auto", events=_events(), confirm=True)
    lid, cid = _lens(st, s.profile)
    autopilot.configure(st, s.profile, lid, "find exhibition ideas", every=30)
    steps = Steps()
    one = autopilot.run_once(st, s, lid, **steps.kw())
    two = autopilot.run_once(st, s, lid, **steps.kw())
    assert ("research", cid, "live", False) in steps.calls and ("curate", cid) in steps.calls
    asks = [c[1] for c in steps.calls if c[0] == "ask"]
    assert asks[0].startswith("Auto-research run 1: find exhibition ideas")
    assert one["angle"] and two["angle"] and one["angle"] != two["angle"]  # each run covers new ground
    t = autopilot.get(st, s.profile, lid)
    assert t["runs"] == 2 and t["runs_today"] == 2 and "answered in the chat" in t["last_note"]
    assert t["next_run"] > t["last_run"]


def test_a_failing_step_does_not_stop_the_others(make_profile):
    s, st = make_profile("private-auto", events=_events(), confirm=True)
    lid, _ = _lens(st, s.profile)
    autopilot.configure(st, s.profile, lid, "find exhibition ideas")
    steps = Steps(fail={"research", "ask"})
    out = autopilot.run_once(st, s, lid, **steps.kw())
    assert any(c[0] == "curate" for c in steps.calls) and not out["answered"]
    t = autopilot.get(st, s.profile, lid)
    assert "provider down" in t["last_error"] and "Gemini is busy" in t["last_error"]


def test_scheduler_runs_only_due_enabled_blends_under_the_daily_cap(make_profile):
    s, st = make_profile("private-auto", events=_events(), confirm=True)
    lid, _ = _lens(st, s.profile)
    steps = Steps()
    autopilot.configure(st, s.profile, lid, "find exhibition ideas", every=60, cap=2, start_now=False)
    assert autopilot.run_due(st, s, **steps.kw()) == []           # not due yet
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    assert len(autopilot.run_due(st, s, now=later, **steps.kw())) == 1
    assert len(autopilot.run_due(st, s, now=later + timedelta(hours=2), **steps.kw())) == 1
    assert autopilot.run_due(st, s, now=later + timedelta(hours=4), **steps.kw()) == []  # cap of 2 reached
    autopilot.stop(st, s.profile, lid)
    assert autopilot.due(st, later + timedelta(days=2)) == []     # stopped


def test_auto_api(make_profile, monkeypatch):
    s, st = make_profile("private-auto", events=_events(), confirm=True)
    lid, _ = _lens(st, s.profile)
    steps = Steps()
    real = autopilot.run_once
    monkeypatch.setattr(autopilot, "run_once", lambda store, settings, lens_id: real(store, settings, lens_id, **steps.kw()))
    c = TestClient(create_app(s, st))
    assert c.get(f"/api/chat/{lid}/auto").json() == {"enabled": False}
    assert c.post(f"/api/chat/{lid}/auto", json={"instruction": ""}).status_code == 400
    t = c.post(f"/api/chat/{lid}/auto", json={"instruction": "keep finding exhibition ideas", "every": 30}).json()
    assert t["enabled"] and t["every"] == 30
    r = c.post(f"/api/chat/{lid}/auto/run").json()
    assert r["run"] == 1 and r["answered"]
    assert c.post(f"/api/chat/{lid}/auto/stop").json()["enabled"] is False
