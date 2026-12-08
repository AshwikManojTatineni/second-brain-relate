"""Minimal browser view (loopback) plus the optional authenticated batch ingress.

The page shows the inbox, the activity-to-cluster graph, goal review, ranked
gaps, research traces and the cited brief with A/B feedback. The Gemini key
never reaches the browser: research runs server-side and responses are redacted.
"""

from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import egress, goals, graph, ingest, muse_connector, pipeline
from . import queries as Q
from .config import Settings, redact
from .research import ProviderError
from .store import Store
from .taste import load_head

MAX_BATCH_BYTES = 1_000_000


def create_app(settings: Settings, store: Store | None = None) -> FastAPI:
    st = store or Store(settings.store_path)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        if store is None:
            st.close()

    app = FastAPI(title="Second Brain with Relate", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.store = st

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")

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
