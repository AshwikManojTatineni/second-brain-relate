"""Muse custom connector: an MCP endpoint that closes the loop.

    Muse --push_instagram_activity--> Relate taste graph --clusters/goals/gaps-->
    Muse <--get_brief / next_question-- research (Gemini, cited, verified)
    Muse --record_preference--> Feedback in Relate --> taste head retrains

Transport: MCP "streamable HTTP" with plain JSON responses (POST /mcp, JSON-RPC
2.0). Auth: `Authorization: Bearer $INGEST_TOKEN`; without the token the endpoint
is disabled. The profile comes from server configuration, never from a call.
Research needs `approve: true`, which a tool description tells Muse to set only
after the user says yes, because research sends the question to Gemini.
"""

from __future__ import annotations

import hmac
import json
from typing import Any, Callable

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from . import goals, graph, ingest, pipeline
from .config import Settings, redact
from .research import ProviderError
from .store import Store

PROTOCOL_VERSION = "2025-06-18"
MAX_EVENTS = 2000

EVENT_SCHEMA = {
    "type": "object",
    "required": ["schema_version", "action"],
    "properties": {
        "schema_version": {"type": "integer", "enum": [1]},
        "platform": {"type": "string", "enum": ["instagram"]},
        "event_id": {"type": "string"},
        "content_ref": {"type": "string", "description": "post permalink or stable id"},
        "permalink": {"type": "string"},
        "action": {"type": "string", "enum": sorted(ingest.ACTIONS)},
        "occurred_at": {"type": ["string", "null"], "description": "ISO-8601; null if unknown"},
        "title": {"type": "string"},
        "caption": {"type": "string"},
        "topic_hints": {"type": "array", "items": {"type": "string"}},
        "user_tags": {"type": "array", "items": {"type": "string"}, "description": "collection names"},
        "content_kind": {"type": "string"},
    },
}

TOOLS: list[dict[str, Any]] = [
    {"name": "push_instagram_activity",
     "description": "Send Instagram saves/likes/unsaves you can verify for the user into their private taste graph. "
                    "Omit messages, recipients, handles and tracking parameters. Returns accepted/duplicate/rejected counts "
                    "and how many repeat links and interest clusters changed.",
     "inputSchema": {"type": "object", "required": ["events"],
                     "properties": {"events": {"type": "array", "maxItems": MAX_EVENTS, "items": EVENT_SCHEMA}}}},
    {"name": "get_taste_profile",
     "description": "The user's interest clusters discovered from repeated cues, strongest first, with the cues that "
                    "define each and example activity.",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 8}}}},
    {"name": "get_goals",
     "description": "Proposed and confirmed research goals, one per strong interest cluster.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "confirm_goal",
     "description": "Keep a suggested goal (optionally retitled) after the user agrees. A kept goal becomes an approach guide: research on how this specific approach is done, who has already done it, and similar approaches.",
     "inputSchema": {"type": "object", "required": ["goal_id"],
                     "properties": {"goal_id": {"type": "string"}, "title": {"type": "string"}}}},
    {"name": "next_research_questions",
     "description": "Open research questions ranked by the user's taste head, with scores and reasons.",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 5}}}},
    {"name": "run_research",
     "description": "Research one question on the public web (Gemini with Google Search grounding), verify citations "
                    "and save a cited brief. Set approve=true ONLY after the user explicitly says yes: the question "
                    "text is sent to Gemini.",
     "inputSchema": {"type": "object", "required": ["approve"],
                     "properties": {"question_id": {"type": "string"}, "approve": {"type": "boolean"}}}},
    {"name": "get_briefs",
     "description": "Latest cited briefs per interest cluster.",
     "inputSchema": {"type": "object", "properties": {"cluster_id": {"type": "string"}}}},
    {"name": "get_preference_pair",
     "description": "The two research directions the taste model is least sure between. Ask the user which they prefer.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "record_preference",
     "description": "Record which of two questions the user preferred; the taste head retrains from this feedback.",
     "inputSchema": {"type": "object", "required": ["left", "right", "winner"],
                     "properties": {"left": {"type": "string"}, "right": {"type": "string"},
                                    "winner": {"type": "string", "enum": ["left", "right"]}}}},
    {"name": "add_goal",
     "description": "Create a goal the user defines themselves (no suggestion needed): topics, optional title, "
                    "priority 0-100 and their own questions. It is researched as an approach guide.",
     "inputSchema": {"type": "object", "required": ["topics"],
                     "properties": {"topics": {"type": "array", "items": {"type": "string"}},
                                    "title": {"type": "string"},
                                    "priority": {"type": "number"},
                                    "questions": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "ask_question",
     "description": "Add the user's own research question under a goal or interest (id or label).",
     "inputSchema": {"type": "object", "required": ["ref", "text"],
                     "properties": {"ref": {"type": "string"}, "text": {"type": "string"}}}},
    {"name": "dismiss_suggestion",
     "description": "Decline a goal the user does not want (a suggestion or a kept goal), or all suggestions with all=true. Declined goals are not offered again.",
     "inputSchema": {"type": "object", "properties": {"goal_id": {"type": "string"}, "all": {"type": "boolean"}}}},
    {"name": "archive_interest",
     "description": "Archive an interest the user says is outdated. It stops generating goals and research, "
                    "and stays archived across rebuilds until restored.",
     "inputSchema": {"type": "object", "required": ["ref"],
                     "properties": {"ref": {"type": "string"}, "reason": {"type": "string"}}}},
    {"name": "restore_interest",
     "description": "Restore an archived interest.",
     "inputSchema": {"type": "object", "required": ["ref"], "properties": {"ref": {"type": "string"}}}},
    {"name": "set_goal_priority",
     "description": "Set how much a kept goal matters to the user, 0-100 (50 neutral). Higher moves its research "
                    "questions up the queue.",
     "inputSchema": {"type": "object", "required": ["goal_id", "priority"],
                     "properties": {"goal_id": {"type": "string"}, "priority": {"type": "number"}}}},
    {"name": "get_interest_map",
     "description": "K-means map of the user's interests: groups of related interests with their top cues, "
                    "and SIMILAR_TO links between interests (shared cues and score). Use to explore nearby interests.",
     "inputSchema": {"type": "object", "properties": {"rebuild": {"type": "boolean"}}}},
    {"name": "get_topic_evidence",
     "description": "The proof behind one interest: the user's posts in it (title, date, like/save), the cues "
                    "they share, the repeat links between them and nearby interests. Use before asking the user "
                    "to keep or decline it.",
     "inputSchema": {"type": "object", "required": ["ref"], "properties": {"ref": {"type": "string"}}}},
    {"name": "strip_from_topic",
     "description": "Remove a post (kind=post, value=content id) or a cue (kind=cue, value=cue name) that the "
                    "user says does not belong to an interest. It stays removed across rebuilds.",
     "inputSchema": {"type": "object", "required": ["ref", "kind", "value"],
                     "properties": {"ref": {"type": "string"}, "kind": {"type": "string", "enum": ["post", "cue"]},
                                    "value": {"type": "string"}}}},
    {"name": "list_interests",
     "description": "Current interests (found from activity or set by the user), or archived ones.",
     "inputSchema": {"type": "object", "properties": {"archived": {"type": "boolean"}}}},
]


class ToolError(Exception):
    pass


def _clip(text: Any, n: int = 240) -> Any:
    return text[:n] if isinstance(text, str) else text


def call_tool(store: Store, settings: Settings, name: str, args: dict[str, Any]) -> Any:
    if name == "push_instagram_activity":
        events = args.get("events")
        if not isinstance(events, list) or not events:
            raise ToolError("events must be a non-empty list")
        if len(events) > MAX_EVENTS:
            raise ToolError(f"at most {MAX_EVENTS} events per call")
        report = ingest.import_events(store, settings.profile, events, "muse-connector", trusted_origin="muse_connector")
        upd = graph.update(store, settings, report.touched_content)
        props = goals.propose_goals(store, settings.profile)
        return {**report.as_dict(), "links": upd["links"], "changed_clusters": len(upd["changed_clusters"]),
                "new_goal_proposals": [p["id"] for p in props]}
    if name == "get_taste_profile":
        limit = int(args.get("limit") or 8)
        out = []
        for c in graph.clusters(store, settings.profile)[:limit]:
            members = c.get("members") or []
            examples = [m.get("title") for m in members if m.get("role") == "core" and m.get("title")]
            out.append({"id": c["id"], "label": c.get("label"), "score": c.get("score"), "status": c.get("status"),
                        "size": c.get("size"), "cues": c.get("rep_cues"), "first_day": c.get("first_day"),
                        "latest_day": c.get("latest_day"), "examples": [_clip(t, 120) for t in dict.fromkeys(examples)][:3]})
        return {"profile": settings.profile, "clusters": out}
    if name == "get_goals":
        from . import queries as Q
        return store.query(Q.GET_GOAL_CONTEXT, {"profile": settings.profile, "cluster": None})
    if name == "confirm_goal":
        try:
            return goals.confirm_goal(store, args["goal_id"], args.get("title"))
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from None
    if name == "next_research_questions":
        r = pipeline.rank_gaps(store, settings)
        return {"head": r["head"], "questions": r["ranked"][: int(args.get("limit") or 5)]}
    if name == "run_research":
        if args.get("approve") is not True:
            raise ToolError("research needs approve=true after the user agrees to send the question to Gemini")
        try:
            return pipeline.run_research(store, settings, "live", approve=True,
                                         question_id=args.get("question_id"), log=lambda *_: None)
        except ProviderError as exc:
            raise ToolError(redact(exc)) from None
    if name == "get_briefs":
        ids = [args["cluster_id"]] if args.get("cluster_id") else [c["id"] for c in graph.clusters(store, settings.profile)]
        return [{"cluster": cid, **b} for cid in ids if (b := pipeline.latest_brief(store, cid))]
    if name == "get_preference_pair":
        return pipeline.ab_pair(store, settings) or {"note": "need at least two open questions"}
    if name == "record_preference":
        try:
            return pipeline.record_vote(store, settings, args["left"], args["right"], args["winner"])
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from None
    if name == "get_interest_map":
        from . import interest_map
        if args.get("rebuild"):
            interest_map.rebuild_map(store, settings.profile)
        m = interest_map.read_map(store, settings.profile)
        return {"groups": [{**g, "interests": [{k: i[k] for k in ("id", "label", "similarity", "goals")}
                                               for i in g["interests"]]} for g in m["groups"]],
                "similar": m["similar"]}
    if name in ("get_topic_evidence", "strip_from_topic"):
        from . import topic_graph
        try:
            if name == "strip_from_topic":
                return topic_graph.strip(store, settings.profile, args["ref"], args["kind"], args["value"])
            g = topic_graph.topic_graph(store, settings.profile, args["ref"])
            g["posts"] = [{k: (_clip(v, 160) if k == "title" else v) for k, v in p.items() if k != "cues_shown"}
                          for p in g["posts"][:60]]
            g["repeats"] = g["repeats"][:60]
            return g
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc.args[0] if exc.args else exc)) from None
    if name == "set_goal_priority":
        from . import interests
        try:
            return interests.set_priority(store, settings.profile, args["goal_id"], args["priority"])
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc.args[0] if exc.args else exc)) from None
    if name in ("add_goal", "ask_question", "dismiss_suggestion", "archive_interest", "restore_interest", "list_interests"):
        from . import interests
        try:
            if name == "add_goal":
                out = interests.add_user_goal(store, settings.profile, args.get("title") or "", list(args.get("topics") or []),
                                              "Learn", list(args.get("questions") or []))
                if args.get("priority") is not None:
                    interests.set_priority(store, settings.profile, out["goal"], args["priority"])
                return out
            if name == "ask_question":
                return {"question": interests.ask(store, settings.profile, args["ref"], args["text"])}
            if name == "dismiss_suggestion":
                return {"dismissed": interests.dismiss(store, settings.profile, args.get("goal_id"), bool(args.get("all")))}
            if name == "archive_interest":
                return interests.archive(store, settings.profile, args["ref"], args.get("reason"))
            if name == "restore_interest":
                return interests.restore(store, settings.profile, args["ref"])
            return interests.list_interests(store, settings.profile, bool(args.get("archived")))
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc.args[0] if exc.args else exc)) from None
    raise ToolError(f"unknown tool {name}")


def handle_rpc(store: Store, settings: Settings, msg: dict[str, Any]) -> dict[str, Any] | None:
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:  # notification (e.g. notifications/initialized)
        return None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    if method == "initialize":
        return ok({"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "second-brain-relate", "version": "0.2.0"},
                   "instructions": "The user's private Instagram taste graph in Relate. Push verified activity, read "
                                   "interests and cited briefs, and record preferences. Ask before run_research."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        try:
            result = call_tool(store, settings, params.get("name", ""), params.get("arguments") or {})
            text = redact(json.dumps(result, default=str, ensure_ascii=False))
            return ok({"content": [{"type": "text", "text": text}], "isError": False})
        except ToolError as exc:
            return ok({"content": [{"type": "text", "text": str(exc)}], "isError": True})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def router(store_fn: Callable[[], Store], settings: Settings) -> APIRouter:
    r = APIRouter()

    def auth(authorization: str | None) -> None:
        token = settings.ingest_token
        if not token:
            raise HTTPException(503, "connector disabled: set INGEST_TOKEN")
        if not authorization or not hmac.compare_digest(authorization, f"Bearer {token}"):
            raise HTTPException(401, "invalid credentials")
        if settings.mode == "demo":
            raise HTTPException(403, "demo profiles do not accept a live connector")

    @r.post("/mcp")
    async def mcp(request: Request, authorization: str | None = Header(default=None)) -> Response:
        auth(authorization)
        raw = await request.body()
        if len(raw) > 2_000_000:
            raise HTTPException(413, "request too large")
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
        st = store_fn()
        if isinstance(msg, list):
            out = [x for m in msg if (x := handle_rpc(st, settings, m)) is not None]
            return JSONResponse(out) if out else Response(status_code=202)
        res = handle_rpc(st, settings, msg)
        return JSONResponse(res) if res is not None else Response(status_code=202)

    @r.get("/mcp")
    async def mcp_get(authorization: str | None = Header(default=None)) -> Response:
        auth(authorization)
        return Response(status_code=405)  # no server-initiated stream

    return r
