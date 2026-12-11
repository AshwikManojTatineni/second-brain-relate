"""Auto-research: a standing instruction on a chat blend that the app keeps working on while you are away.

Turning it on is the owner's approval for what each run sends, the same as pressing Send or Research by hand:
the instruction and tag names to Gemini, kept task texts to the research provider, tag words to the open image
sources. Each run, in order:

1. researches kept tasks on the blend's topics that have no verified answer yet,
2. refreshes "Curated for your taste" pictures for those topics,
3. answers the instruction in the blend's chat from a new angle: it cycles through the blend's strongest tags so
   runs build different material instead of repeating the first answer.

Runs never share post text (that needs a per-message preview). A daily cap bounds what auto-research can spend,
and an error stops nothing but that run. The schedule lives in Relate as (ContextSet|InterestCluster)-[:AUTO]->
(AutoTask), so it survives restarts; the server's scheduler thread calls `run_due` every TICK seconds.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import chat, guide, inspire
from .config import Settings
from .store import Store

log = logging.getLogger(__name__)

TICK = 30
MIN_EVERY, MAX_EVERY = 5, 24 * 60
DEFAULT_EVERY, DEFAULT_CAP = 60, 12
_RUNNING = threading.Lock()  # the scheduler skips a tick while it is still busy
_ONE = threading.Lock()  # a "Run now" and a scheduled run take turns, never overlap


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def _tid(lens_id: str) -> str:
    return "auto-" + hashlib.sha1(lens_id.encode()).hexdigest()[:12]


def get(store: Store, profile: str, lens_id: str) -> dict[str, Any] | None:
    chat.lens(store, profile, lens_id)  # the blend must exist (raises KeyError otherwise)
    return store.one(
        "MATCH (t:AutoTask {id:$id}) RETURN t.id AS id, t.lens AS lens, t.instruction AS instruction, "
        "t.every AS every, t.cap AS cap, t.enabled AS enabled, t.runs AS runs, t.runs_today AS runs_today, "
        "t.day AS day, t.last_run AS last_run, t.next_run AS next_run, t.last_note AS last_note, "
        "t.last_error AS last_error", {"id": _tid(lens_id)})


def configure(store: Store, profile: str, lens_id: str, instruction: str, every: int = DEFAULT_EVERY,
              cap: int = DEFAULT_CAP, enabled: bool = True, start_now: bool = True) -> dict[str, Any]:
    chat.lens(store, profile, lens_id)
    instruction = " ".join((instruction or "").split())[:500]
    if enabled and not instruction:
        raise ValueError("tell auto-research what to keep working on")
    every = max(MIN_EVERY, min(MAX_EVERY, int(every)))
    cap = max(1, min(96, int(cap)))
    label = chat._label(lens_id)
    nxt = _now() if start_now else _now() + timedelta(minutes=every)
    store.query(
        f"MATCH (n:{label} {{id:$lens}}) MERGE (t:AutoTask {{id:$id}}) "
        "ON CREATE SET t.runs = 0, t.runs_today = 0, t.day = '' "
        "SET t.lens=$lens, t.instruction=$ins, t.every=$every, t.cap=$cap, t.enabled=$on, t.next_run=$next "
        "MERGE (n)-[:AUTO]->(t)",
        {"lens": lens_id, "id": _tid(lens_id), "ins": instruction, "every": every, "cap": cap, "on": bool(enabled),
         "next": _iso(nxt)})
    return get(store, profile, lens_id) or {}


def stop(store: Store, profile: str, lens_id: str) -> dict[str, Any]:
    chat.lens(store, profile, lens_id)
    store.query("MATCH (t:AutoTask {id:$id}) SET t.enabled = false", {"id": _tid(lens_id)})
    return get(store, profile, lens_id) or {"enabled": False}


def _angle(store: Store, lz: dict[str, Any], run: int) -> str:
    """A different strong tag of the blend for each run, so the answers cover new ground."""
    tags: list[str] = []
    for cid in lz["clusters"]:
        tags += [t["name"] for t in inspire.taste_terms(store, cid, limit=5)]
    tags += [i["name"] for i in chat.ingredients(store, lz) if i["kind"] == "tag"]
    seen = list(dict.fromkeys(tags))
    return seen[run % len(seen)] if seen else ""


def _recorded_tasks(store: Store, settings: Settings, cid: str) -> list[str]:
    """Offline (replay) runs only take tasks that have a recorded answer, so they never log failed attempts."""
    from .config import repo_root
    from .research import REPLAY_FIXTURE, ProviderError
    from .research.replay import ReplayProvider

    replay = ReplayProvider(repo_root() / REPLAY_FIXTURE)
    out = []
    for t in guide.topic_results(store, settings.profile, cid)["tasks"]:
        try:
            replay._entry(t["text"])
            out.append(t["id"])
        except ProviderError:
            pass
    return out


def run_once(store: Store, settings: Settings, lens_id: str,
             research: Callable[..., Any] | None = None, curate: Callable[..., Any] | None = None,
             ask: Callable[..., Any] | None = None) -> dict[str, Any]:
    """One auto-research run on this blend. Each step's error is recorded, and the others still run."""
    with _ONE:
        return _run_once(store, settings, lens_id, research, curate, ask)


def _run_once(store: Store, settings: Settings, lens_id: str, research: Callable[..., Any] | None,
              curate: Callable[..., Any] | None, ask: Callable[..., Any] | None) -> dict[str, Any]:
    research = research or guide.research_topic
    curate = curate or inspire.curate
    ask = ask or chat.ask
    t = get(store, settings.profile, lens_id)
    if not t:
        raise KeyError("auto-research is not set up on this blend")
    lz = chat.lens(store, settings.profile, lens_id)
    n = (t["runs"] or 0) + 1
    notes, errors = [], []
    backend = "replay" if settings.mode == "demo" else "live"
    for cid in lz["clusters"]:
        try:
            only = _recorded_tasks(store, settings, cid) if backend == "replay" else None
            if only == []:
                raise ValueError("nothing recorded to replay")
            job = research(store, settings, cid, backend, only=only, background=False)
            ok = (job.get("done") or 0) - len(job.get("errors") or [])
            if job.get("total"):
                notes.append(f"researched {ok} of {job['total']} waiting tasks")
        except ValueError:
            pass  # no kept goal on this topic: nothing to research
        except Exception as e:  # noqa: BLE001 - one failing step must not stop the run
            errors.append(f"research: {e}"[:200])
        try:
            got = curate(store, settings, cid)
            notes.append(f"{len(got.get('items', []))} pictures for {got.get('id', cid)}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"pictures: {e}"[:200])
    angle = _angle(store, lz, n - 1)
    message = f"Auto-research run {n}: {t['instruction']}" + (f" This time, go deeper on {angle}." if angle else "")
    answered = False
    try:
        ask(store, settings, lens_id, message)
        answered = True
    except Exception as e:  # noqa: BLE001
        errors.append(f"chat: {e}"[:200])
    now = _now()
    day = now.date().isoformat()
    note = "; ".join(notes + (["answered in the chat"] if answered else []))[:500]
    store.query(
        "MATCH (t:AutoTask {id:$id}) SET t.runs = $n, t.last_run = $at, t.next_run = $next, "
        "t.runs_today = CASE WHEN t.day = $day THEN t.runs_today + 1 ELSE 1 END, t.day = $day, "
        "t.last_note = $note, t.last_error = $err",
        {"id": t["id"], "n": n, "at": _iso(now), "next": _iso(now + timedelta(minutes=t["every"])), "day": day,
         "note": note, "err": "; ".join(errors)[:500]})
    return {"run": n, "angle": angle, "answered": answered, "notes": notes, "errors": errors}


def due(store: Store, now: datetime | None = None) -> list[str]:
    now = now or _now()
    rows = store.query("MATCH (t:AutoTask) WHERE t.enabled = true RETURN t.lens AS lens, t.next_run AS next, "
                       "t.day AS day, t.runs_today AS today, t.cap AS cap")
    day = now.date().isoformat()
    return [r["lens"] for r in rows
            if (r["next"] or "") <= _iso(now) and not (r["day"] == day and (r["today"] or 0) >= (r["cap"] or 0))]


def run_due(store: Store, settings: Settings, now: datetime | None = None, **steps: Any) -> list[dict[str, Any]]:
    """Run every blend whose time has come. One run at a time: a slow run delays the next, never overlaps it."""
    if not _RUNNING.acquire(blocking=False):
        return []
    try:
        out = []
        for lens_id in due(store, now):
            try:
                out.append(run_once(store, settings, lens_id, **steps))
            except Exception:  # noqa: BLE001 - keep the scheduler alive
                log.exception("auto-research run failed for %s", lens_id)
        return out
    finally:
        _RUNNING.release()


def start_scheduler(store: Store, settings: Settings, stop_event: threading.Event) -> threading.Thread:
    def loop() -> None:
        while not stop_event.wait(TICK):
            try:
                run_due(store, settings)
            except Exception:  # noqa: BLE001
                log.exception("auto-research scheduler tick failed")

    th = threading.Thread(target=loop, name="auto-research", daemon=True)
    th.start()
    return th
