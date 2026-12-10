"""Live Gemini provider: Google Search grounding for discovery, a separate tool-free
structured-output call for synthesis. One judge-owned key covers both."""

from __future__ import annotations

import os
import time
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..config import redact
from .base import (SEARCH_PROMPT, SYNTHESIS_PROMPT, ClaimDraft, Passage, ProviderError, SearchResult,
                   SourceCandidate, SynthesisResult)
from .fetch import fetch_passages


class _Claim(BaseModel):
    source_id: str
    locator: str
    evidence: str
    claim: str
    limitations: str
    rea_label: Literal["Observed", "Derived", "Inferred", "Unknown"]
    aspect: str = ""
    polarity: Literal["supports", "contradicts", "neutral"] = "neutral"


class _Claims(BaseModel):
    claims: list[_Claim] = Field(default_factory=list)


def _usage(resp: Any) -> dict[str, Any]:
    u = getattr(resp, "usage_metadata", None)
    if not u:
        return {}
    return {k: getattr(u, k) for k in ("prompt_token_count", "candidates_token_count", "total_token_count")
            if getattr(u, k, None) is not None}


def _actionable(exc: Exception, model: str) -> ProviderError:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    msg = redact(getattr(exc, "message", None) or str(exc))[:300]
    if code in (400, 401, 403) and ("key" in msg.lower() or "permission" in msg.lower() or code in (401, 403)):
        hint = "GEMINI_API_KEY was rejected. Create a key at https://aistudio.google.com/apikey and put it in .env."
    elif code == 404:
        hint = f"Model {model!r} was not found for this key. Set GEMINI_MODEL in .env to a model your key can use."
    elif code == 429:
        hint = "Gemini quota or rate limit reached. Wait, or use a key/project with available quota."
    else:
        hint = "The live Gemini request failed. Check network access and the key, then retry."
    return ProviderError(f"{hint} (provider said: HTTP {code}: {msg})")


# Grounded search falls back to these when the configured model has no Google Search
# quota on this key (HTTP 429) or is not available to it (404). Gemma 4 26B grounds with
# Google Search on free keys. Override with GEMINI_SEARCH_FALLBACKS (comma-separated).
SEARCH_FALLBACKS = ("gemma-4-26b-a4b-it",)
SKIP_CODES = (404, 429)   # try the next model
RETRY_CODES = (500, 502, 503, 504)  # same model, after a short wait
RETRIES = 5  # a busy model usually frees up within a minute


def _code(exc: Exception) -> Any:
    return getattr(exc, "code", None) or getattr(exc, "status_code", None)


class GeminiProvider:
    name = "gemini"
    backend = "live"

    def __init__(self, api_key: str | None, model: str):
        if not api_key:
            raise ProviderError(
                "GEMINI_API_KEY is missing. Copy .env.example to .env and set your own key "
                "(https://aistudio.google.com/apikey). The live demo never falls back to replay."
            )
        from google import genai  # imported lazily so replay and tests need no SDK setup

        self.model = model
        env = os.environ.get("GEMINI_SEARCH_FALLBACKS")
        fallbacks = [m.strip() for m in env.split(",") if m.strip()] if env is not None else list(SEARCH_FALLBACKS)
        self.search_models = list(dict.fromkeys([model] + fallbacks))
        self.synthesis_models = list(dict.fromkeys([model] + fallbacks))
        self.used: dict[str, str] = {}
        self._genai = genai
        self._client = genai.Client(api_key=api_key)  # the key is passed explicitly, never logged

    def search(self, question: str) -> SearchResult:
        types = self._genai.types
        config = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
        tried: list[str] = []
        for model in self.search_models:
            resp = self._call(model, SEARCH_PROMPT.format(question=question), config, tried)
            if resp is None:
                continue
            found = self._grounded(resp)
            if found[0]:
                self.used["search"] = model
                return SearchResult(found[0], _usage(resp), found[1])
            tried.append(f"{model}: no grounded sources")
        raise ProviderError("No model could run a grounded Google search for this question; nothing was stored. "
                            "Tried " + "; ".join(tried) + ". Set GEMINI_SEARCH_FALLBACKS or use a key with "
                            "Google Search grounding quota.")

    def _call(self, model: str, contents: str, config: Any, tried: list[str], retries: int = RETRIES) -> Any:
        """One model, retried while the service is busy; None means try the next model.
        Interactive chat passes fewer retries so a busy service answers in seconds, not minutes."""
        last: Exception | None = None
        for attempt in range(retries):
            try:
                return self._client.models.generate_content(model=model, contents=contents, config=config)
            except Exception as exc:  # noqa: BLE001 - mapped to an actionable, redacted error
                last, code = exc, _code(exc)
                if code in RETRY_CODES and attempt < retries - 1:
                    time.sleep(min(20, 3 * 2 ** attempt))  # 3, 6, 12, 20 s
                    continue
                if code in SKIP_CODES or code in RETRY_CODES:
                    tried.append(f"{model}: HTTP {code}")
                    return None
                raise _actionable(exc, model) from None
        tried.append(f"{model}: {_code(last) if last else '?'}")
        return None

    @staticmethod
    def _grounded(resp: Any) -> tuple[list[SourceCandidate], list[str]]:
        sources: list[SourceCandidate] = []
        queries: list[str] = []
        for cand in resp.candidates or []:
            gm = getattr(cand, "grounding_metadata", None)
            if not gm:
                continue
            queries += list(getattr(gm, "web_search_queries", None) or [])
            snippets: dict[int, list[str]] = {}
            for sup in getattr(gm, "grounding_supports", None) or []:
                seg = getattr(getattr(sup, "segment", None), "text", "") or ""
                for idx in getattr(sup, "grounding_chunk_indices", None) or []:
                    snippets.setdefault(idx, []).append(seg)
            for i, chunk in enumerate(getattr(gm, "grounding_chunks", None) or []):
                web = getattr(chunk, "web", None)
                if web and getattr(web, "uri", None):
                    sources.append(SourceCandidate(web.uri, getattr(web, "title", "") or "", " ".join(snippets.get(i, []))[:500]))
        return sources, queries

    def passages(self, question: str, sources: list[SourceCandidate], cues: list[str]) -> list[Passage]:
        return fetch_passages(question, sources, cues)

    def synthesize(self, question: str, passages: list[Passage]) -> SynthesisResult:
        types = self._genai.types
        block = "\n\n".join(f"[{p.source_id}] {p.title} ({p.locator})\n<<<\n{p.text}\n>>>" for p in passages)
        config = types.GenerateContentConfig(response_mime_type="application/json", response_schema=_Claims)
        tried: list[str] = []
        resp = None
        for model in self.synthesis_models:
            resp = self._call(model, SYNTHESIS_PROMPT.format(question=question, passages=block), config, tried)
            if resp is not None:
                self.used["synthesis"] = model
                break
        if resp is None:
            raise ProviderError("No model could write the cited answer: " + "; ".join(tried) + ". Nothing was stored.")
        parsed = getattr(resp, "parsed", None)
        if parsed is None:
            try:
                parsed = _Claims.model_validate_json(resp.text or "{}")
            except Exception:  # noqa: BLE001
                raise ProviderError("Gemini synthesis did not return the required structured claims.") from None
        claims = [ClaimDraft(**c.model_dump()) for c in parsed.claims]
        return SynthesisResult(claims, _usage(resp))
