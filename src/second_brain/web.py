"""Minimal browser view (loopback) plus the optional authenticated batch ingress.

The page shows the inbox, the activity-to-cluster graph, goal review, ranked
gaps, research traces and the cited brief with A/B feedback. The Gemini key
never reaches the browser: research runs server-side and responses are redacted.
"""

from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
import json
import os
import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import chat, egress, goals, graph, ingest, muse_connector, pipeline
from . import queries as Q
from .config import Settings, redact
from .research import ProviderError
from .store import Store
from .taste import load_head

MAX_BATCH_BYTES = 1_000_000


PROXY_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded")
PUBLIC_PATHS = frozenset({"/mcp", "/v1/activities/batch"})


def create_app(settings: Settings, store: Store | None = None) -> FastAPI:
    st = store or Store(settings.store_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        from . import autopilot
        halt = threading.Event()
        if os.environ.get("AUTO_RESEARCH", "on").lower() != "off":
            autopilot.start_scheduler(st, settings, halt)
        yield
        halt.set()
        if store is None:
            st.close()

    app = FastAPI(title="Second Brain with Relate", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.store = st

    @app.middleware("http")
    async def local_only_behind_a_proxy(request: Request, call_next):
        # A tunnel (Cloudflare, ngrok, any reverse proxy) adds a forwarding header. Through one, only the
        # token-checked connector endpoints answer; the owner's pages and API stay on this computer.
        proxied = any(h in request.headers for h in PROXY_HEADERS)
        if proxied and request.url.path not in PUBLIC_PATHS:
            return JSONResponse({"detail": "only the Muse connector is reachable through a tunnel"}, status_code=403)
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")

    @app.get("/static/hairline-kernel.js")
    def hairline_kernel() -> Response:
        # The Hairline drawing kernel (isometric line figures), served unchanged.
        js = (Path(__file__).parent / "static" / "hairline-kernel.js").read_text(encoding="utf-8")
        return Response(js, media_type="text/javascript")

    @app.get("/api/state")
    def state() -> dict[str, Any]:
        lh = load_head(settings.models_dir, settings.taste_head, settings.profile)
        clusters = graph.clusters(st, settings.profile)
        for c in clusters:
            c["paths"] = graph.evidence_paths(st, c["id"], 6)
            b = pipeline.latest_brief(st, c["id"])
            c["brief"] = b["text"] if b else None
        return {
            "profile": settings.profile, "mode": settings.mode,
            "head": {"requested": lh.requested, "active": lh.active, "fallback": lh.fallback_reason},
            "batches": st.query("MATCH (:Profile {id:$p})-[:IMPORTED]->(b:ImportBatch) RETURN b.source AS source, "
                                "b.accepted AS accepted, b.duplicate AS duplicate, b.rejected AS rejected, b.review AS review, "
                                "b.reasons AS reasons, toString(b.at) AS at ORDER BY b.at DESC LIMIT 10", {"p": settings.profile}),
            "review": st.query("MATCH (r:ReviewItem {open:true}) OPTIONAL MATCH (r)-[:ABOUT]->(a)-[:ON_CONTENT]->(c) "
                               "RETURN r.id AS id, r.reason AS reason, c.title AS title LIMIT 50"),
            "saves": st.query(Q.SORT_SAVES, {"profile": settings.profile, "limit": 60}),
            "clusters": clusters,
            "goals": st.query(Q.GET_GOAL_CONTEXT, {"profile": settings.profile, "cluster": None}),
            "tasks": interests.tasks(st, settings.profile),
            "gaps": pipeline.rank_gaps(st, settings)["ranked"],
            "runs": st.query("MATCH (r:ResearchRun)-[:INVESTIGATES]->(q:Question) RETURN r.id AS id, r.backend AS backend, "
                             "r.status AS status, r.provider AS provider, r.model AS model, r.started_at AS at, "
                             "q.text AS question, r.error AS error ORDER BY r.started_at DESC LIMIT 20"),
            "audit": egress.read_audit(settings, 10),
        }

    @app.get("/api/graph")
    def graph_view() -> dict[str, Any]:
        nodes = st.query("MATCH (a:Activity {status:'active'})-[:ON_CONTENT]->(c:Content) RETURN a.id AS id, "
                         "c.title AS title, a.action AS action, a.day AS day, a.active AS active ORDER BY a.day")
        cl = st.query("MATCH (:Profile {id:$p})-[:HAS_INTEREST]->(cl:InterestCluster) RETURN cl.id AS id, cl.label AS label, "
                      "cl.status AS status, cl.score AS score", {"p": settings.profile})
        member = st.query("MATCH (cl:InterestCluster)-[m:HAS_MEMBER]->(a:Activity) RETURN cl.id AS source, a.id AS target, m.role AS role")
        rep = st.query("MATCH (a:Activity)-[r:REPEATED_CUE_IN]->(b:Activity) RETURN a.id AS source, b.id AS target, "
                       "r.shared_cue_names AS shared, r.chronology AS chronology, r.score AS score")
        return {"activities": nodes, "clusters": cl, "members": member, "repeats": rep}

    @app.post("/api/goals/{goal_id}/confirm")
    def confirm(goal_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        try:
            return goals.confirm_goal(st, goal_id, body.get("title"), body.get("tier"))
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/research")
    def research(body: dict[str, Any]) -> JSONResponse:
        backend = body.get("backend", "replay")
        if backend not in ("live", "replay"):
            raise HTTPException(400, "backend must be live or replay")
        try:
            out = pipeline.run_research(st, settings, backend, approve=bool(body.get("approve")),
                                        question_id=body.get("question"), log=lambda *_: None)
        except ProviderError as exc:
            return JSONResponse({"status": "failed", "error": redact(exc)}, status_code=502)
        return JSONResponse(json.loads(redact(json.dumps(out, default=str))))

    @app.get("/api/runs/{run_id}")
    def run(run_id: str) -> dict[str, Any]:
        t = pipeline.explain_run(st, run_id)
        if not t:
            raise HTTPException(404, "no such run")
        return json.loads(redact(json.dumps(t, default=str)))

    @app.get("/api/ab")
    def ab() -> dict[str, Any]:
        return pipeline.ab_pair(st, settings) or {}

    @app.post("/api/ab")
    def vote(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return pipeline.record_vote(st, settings, body["left"], body["right"], body["winner"])
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    # ---- owner control over topics and goals (loopback page) ----
    from . import interests

    def _owner(fn):
        try:
            return fn()
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc.args[0] if exc.args else exc)) from None

    @app.get("/api/interests")
    def list_topics(archived: bool = False) -> list[dict[str, Any]]:
        return interests.list_interests(st, settings.profile, archived)

    @app.post("/api/goals")
    def add_goal(body: dict[str, Any]) -> dict[str, Any]:
        topics = body.get("topics") or []
        if isinstance(topics, str):
            topics = [t.strip() for t in topics.replace(";", ",").split(",") if t.strip()]
        qs = body.get("questions") or []
        if isinstance(qs, str):
            qs = [q.strip() for q in qs.splitlines() if q.strip()]
        return _owner(lambda: interests.add_user_goal(st, settings.profile, body.get("title") or "", topics,
                                                      body.get("tier") or "Learn", qs))

    @app.post("/api/goals/{goal_id}/dismiss")
    def dismiss_goal(goal_id: str) -> dict[str, Any]:
        return {"dismissed": _owner(lambda: interests.dismiss(st, settings.profile, goal_id))}

    @app.post("/api/goals-dismiss-all")
    def dismiss_all() -> dict[str, Any]:
        return {"dismissed": interests.dismiss(st, settings.profile, all_proposed=True)}

    @app.post("/api/interests/{ref}/archive")
    def archive_topic(ref: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        return _owner(lambda: interests.archive(st, settings.profile, ref, (body or {}).get("reason")))

    @app.post("/api/interests/{ref}/restore")
    def restore_topic(ref: str) -> dict[str, Any]:
        return _owner(lambda: interests.restore(st, settings.profile, ref))

    @app.post("/api/interests/{ref}/goal")
    def set_topic_goal(ref: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        return _owner(lambda: interests.set_goal(st, settings.profile, ref, body.get("tier") or "Learn", body.get("title")))

    @app.post("/api/goals/{goal_id}/keep")
    def keep_goal(goal_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        return _owner(lambda: interests.keep(st, settings.profile, goal_id, body.get("priority"), body.get("title")))

    @app.post("/api/interests/{ref}/keep")
    def keep_topic(ref: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        return _owner(lambda: interests.keep(st, settings.profile, ref, body.get("priority"), body.get("title")))

    from . import guide

    @app.get("/api/results")
    def results_index() -> list[dict[str, Any]]:
        return guide.kept_topics(st, settings.profile)

    @app.get("/api/results/{ref}")
    def results_topic(ref: str) -> dict[str, Any]:
        cl = _owner(lambda: interests.resolve_cluster(st, settings.profile, ref))
        return json.loads(redact(json.dumps(guide.topic_results(st, settings.profile, cl["id"]), default=str)))

    @app.post("/api/results/{ref}/research")
    def results_research(ref: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        backend = body.get("backend") or ("replay" if settings.mode == "demo" else "live")
        if backend not in ("live", "replay"):
            raise HTTPException(400, "backend must be live or replay")
        cl = _owner(lambda: interests.resolve_cluster(st, settings.profile, ref))
        return _owner(lambda: guide.research_topic(st, settings, cl["id"], backend, body.get("tasks")))

    def _cl(ref: str) -> str:
        return _owner(lambda: interests.resolve_cluster(st, settings.profile, ref))["id"]

    # ---- Chat: answers inside a lens the owner picks (topics, single tags, saved lenses combined)
    @app.get("/api/chat/catalog")
    def chat_catalog() -> dict[str, Any]:
        return json.loads(redact(json.dumps(chat.catalog(st, settings.profile), default=str)))

    @app.post("/api/chat/lens")
    def chat_lens(body: dict[str, Any]) -> dict[str, Any]:
        """Resolve a selection to one lens; with `save`, keep it under a name for later combining."""
        lz = _owner(lambda: chat.resolve(st, settings.profile, body.get("clusters"), body.get("cues"), body.get("lenses")))
        if body.get("save"):
            return _owner(lambda: chat.save_lens(st, settings.profile, lz["id"], body.get("name", "")))
        if body.get("forget"):
            return _owner(lambda: chat.forget_lens(st, settings.profile, body["forget"]))
        return lz

    @app.get("/api/chat/{lens_id}")
    def chat_thread(lens_id: str) -> dict[str, Any]:
        return json.loads(redact(json.dumps(_owner(lambda: chat.thread(st, settings.profile, lens_id)), default=str)))

    @app.post("/api/chat/{lens_id}")
    def chat_ask(lens_id: str, body: dict[str, Any], x_gemini_key: str | None = Header(default=None)) -> dict[str, Any]:
        """The owner's own key may come with the request; it is used for this call only, never stored or logged."""
        key = (x_gemini_key or "").strip() or None
        share = {"hash": body["share_hash"]} if body.get("share_hash") else None
        try:
            out = _owner(lambda: chat.ask(st, settings, lens_id, body.get("text", ""), key=key, share=share))
        except chat.StalePreview as exc:
            raise HTTPException(409, str(exc)) from None
        except chat.SharingOff as exc:
            raise HTTPException(403, str(exc)) from None
        except (ProviderError, egress.EgressBlocked) as exc:
            msg = redact(exc)
            raise HTTPException(502, msg.replace(key, "[key]") if key else msg) from None
        return json.loads(redact(json.dumps(out, default=str)))

    @app.post("/api/chat/{lens_id}/preview")
    def chat_preview(lens_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Exactly what sharing your references would send; nothing is sent here."""
        pv = _owner(lambda: chat.preview(st, settings.profile, lens_id, body.get("text", "")))
        pv.pop("_allowed", None)
        return pv

    from . import autopilot

    @app.get("/api/chat/{lens_id}/auto")
    def auto_get(lens_id: str) -> dict[str, Any]:
        return _owner(lambda: autopilot.get(st, settings.profile, lens_id)) or {"enabled": False}

    @app.post("/api/chat/{lens_id}/auto")
    def auto_set(lens_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return _owner(lambda: autopilot.configure(
            st, settings.profile, lens_id, body.get("instruction", ""), body.get("every", autopilot.DEFAULT_EVERY),
            body.get("cap", autopilot.DEFAULT_CAP), bool(body.get("enabled", True)), bool(body.get("start_now", False))))

    @app.post("/api/chat/{lens_id}/auto/run")
    def auto_run(lens_id: str) -> dict[str, Any]:
        return _owner(lambda: autopilot.run_once(st, settings, lens_id))

    @app.post("/api/chat/{lens_id}/auto/stop")
    def auto_stop(lens_id: str) -> dict[str, Any]:
        return _owner(lambda: autopilot.stop(st, settings.profile, lens_id))

    @app.get("/api/chat/{lens_id}/map")
    def chat_map(lens_id: str, q: str = "") -> dict[str, Any]:
        """The blend as a mind map of your own activity; built locally, nothing is sent."""
        return json.loads(redact(json.dumps(_owner(lambda: chat.mind_map(st, settings.profile, lens_id, q)), default=str)))

    @app.post("/api/chat/{lens_id}/switch")
    def chat_switch(lens_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return _owner(lambda: chat.set_switch(st, settings.profile, lens_id, bool(body.get("on"))))

    @app.post("/api/chat/{lens_id}/direction")
    def chat_direction(lens_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if body.get("drop"):
            return _owner(lambda: chat.drop_direction(st, settings.profile, lens_id, body["drop"]))
        return _owner(lambda: chat.add_direction(st, settings.profile, lens_id, body.get("text", "")))

    @app.get("/api/results/{ref}/conversation")
    def results_conversation(ref: str) -> dict[str, Any]:
        cid = _cl(ref)
        return json.loads(redact(json.dumps(guide.conversation(st, settings.profile, cid), default=str)))

    @app.post("/api/results/{ref}/ask")
    def results_ask(ref: str, body: dict[str, Any]) -> dict[str, Any]:
        cid = _cl(ref)
        try:
            out = _owner(lambda: guide.ask(st, settings, cid, body.get("text", "")))
        except (ProviderError, egress.EgressBlocked) as exc:
            raise HTTPException(502, redact(exc)) from None
        return json.loads(redact(json.dumps(out, default=str)))

    @app.post("/api/results/{ref}/direction")
    def results_direction(ref: str, body: dict[str, Any]) -> dict[str, Any]:
        cid = _cl(ref)
        if body.get("drop"):
            return _owner(lambda: guide.drop_direction(st, settings.profile, cid, body["drop"]))
        return _owner(lambda: guide.set_direction(st, settings.profile, cid, body.get("text", "")))

    @app.post("/api/results/{ref}/source")
    def results_source(ref: str, body: dict[str, Any]) -> dict[str, Any]:
        cid = _cl(ref)
        return _owner(lambda: guide.mark_source(st, settings.profile, cid, body.get("url", ""), bool(body.get("off_topic"))))

    @app.post("/api/results/{ref}/plan")
    def results_plan(ref: str) -> dict[str, Any]:
        cl = _owner(lambda: interests.resolve_cluster(st, settings.profile, ref))
        return _owner(lambda: guide.build_plan(st, settings, cl["id"]))

    @app.post("/api/tasks/{qid}/keep")
    def keep_task(qid: str) -> dict[str, Any]:
        return _owner(lambda: interests.keep_task(st, settings.profile, qid))

    @app.post("/api/tasks/{qid}/decline")
    def decline_task(qid: str) -> dict[str, Any]:
        return _owner(lambda: interests.decline_task(st, settings.profile, qid))

    @app.post("/api/goals/{goal_id}/priority")
    def goal_priority(goal_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return _owner(lambda: interests.set_priority(st, settings.profile, goal_id, body.get("priority")))

    from . import interest_map, topic_graph

    @app.get("/api/interests/{ref}/graph")
    def topic_evidence(ref: str) -> dict[str, Any]:
        return _owner(lambda: topic_graph.topic_graph(st, settings.profile, ref))

    @app.post("/api/interests/{ref}/strip")
    def strip_node(ref: str, body: dict[str, Any]) -> dict[str, Any]:
        return _owner(lambda: topic_graph.strip(st, settings.profile, ref, body.get("kind", ""), body.get("value", "")))

    from . import inspire

    @app.get("/api/interests/{ref}/inspiration")
    def inspiration(ref: str) -> dict[str, Any]:
        return _owner(lambda: inspire.read(st, settings.profile, ref))

    @app.post("/api/interests/{ref}/inspiration")
    def find_inspiration(ref: str) -> dict[str, Any]:
        try:
            return _owner(lambda: inspire.curate(st, settings, ref))
        except egress.EgressBlocked as e:
            raise HTTPException(409, f"not searched: {e}") from e

    @app.get("/api/inspiration/{iid}/thumb")
    def inspiration_thumb(iid: str) -> Response:
        from fastapi.responses import FileResponse
        p = inspire.thumb_path(settings, iid)
        if not p:
            raise HTTPException(404, "no local copy")
        return FileResponse(p, headers={"Cache-Control": "max-age=86400"})

    @app.post("/api/strips/{strip_id}/undo")
    def undo_strip(strip_id: str) -> dict[str, Any]:
        return _owner(lambda: topic_graph.unstrip(st, settings.profile, strip_id))

    @app.get("/api/map")
    def get_map() -> dict[str, Any]:
        m = interest_map.read_map(st, settings.profile)
        if not m["groups"]:
            interest_map.rebuild_map(st, settings.profile)
            m = interest_map.read_map(st, settings.profile)
        return m

    @app.post("/api/map/rebuild")
    def rebuild_map(body: dict[str, Any] | None = None) -> dict[str, Any]:
        k = (body or {}).get("k")
        return _owner(lambda: interest_map.rebuild_map(st, settings.profile, int(k) if k else None))

    @app.post("/api/questions")
    def ask(body: dict[str, Any]) -> dict[str, Any]:
        return {"question": _owner(lambda: interests.ask(st, settings.profile, body.get("ref", ""), body.get("text", "")))}

    @app.post("/v1/activities/batch")
    async def batch(request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        token = settings.ingest_token
        if not token:
            raise HTTPException(503, "ingress disabled: set INGEST_TOKEN to enable authenticated batch delivery")
        if not authorization or not hmac.compare_digest(authorization, f"Bearer {token}"):
            raise HTTPException(401, "invalid credentials")
        if settings.mode == "demo":
            raise HTTPException(403, "demo profiles do not accept private ingress")
        raw = await request.body()
        if len(raw) > MAX_BATCH_BYTES:
            raise HTTPException(413, "batch too large")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            raise HTTPException(400, "body must be JSON") from None
        events = payload.get("events") if isinstance(payload, dict) else payload
        if not isinstance(events, list):
            raise HTTPException(400, "body must be a list of events or {\"events\": [...]}")
        # The profile comes from trusted server configuration, never from the batch.
        report = ingest.import_events(st, settings.profile, events, "http-batch", trusted_origin="local_sender")
        upd = graph.update(st, settings, report.touched_content)
        goals.propose_goals(st, settings.profile)
        return {**report.as_dict(), "links": upd["links"]}

    # Muse custom connector (MCP over streamable HTTP, bearer-token gated).
    app.include_router(muse_connector.router(lambda: st, settings))

    return app
