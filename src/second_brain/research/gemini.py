"""Live Gemini provider: Google Search grounding for discovery, a separate tool-free
structured-output call for synthesis. One judge-owned key covers both."""

from __future__ import annotations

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
        self._genai = genai
        self._client = genai.Client(api_key=api_key)  # the key is passed explicitly, never logged

    def search(self, question: str) -> SearchResult:
        types = self._genai.types
        try:
            resp = self._client.models.generate_content(
                model=self.model,
                contents=SEARCH_PROMPT.format(question=question),
                config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]),
            )
        except Exception as exc:  # noqa: BLE001 - mapped to an actionable, redacted error
            raise _actionable(exc, self.model) from None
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
        if not sources:
            raise ProviderError("Gemini returned no grounded sources for the approved question; nothing was stored.")
        return SearchResult(sources, _usage(resp), queries)

    def passages(self, question: str, sources: list[SourceCandidate], cues: list[str]) -> list[Passage]:
        return fetch_passages(question, sources, cues)

    def synthesize(self, question: str, passages: list[Passage]) -> SynthesisResult:
        types = self._genai.types
        block = "\n\n".join(f"[{p.source_id}] {p.title} ({p.locator})\n<<<\n{p.text}\n>>>" for p in passages)
        try:
            resp = self._client.models.generate_content(
                model=self.model,
                contents=SYNTHESIS_PROMPT.format(question=question, passages=block),
                config=types.GenerateContentConfig(response_mime_type="application/json", response_schema=_Claims),
            )
        except Exception as exc:  # noqa: BLE001
            raise _actionable(exc, self.model) from None
        parsed = getattr(resp, "parsed", None)
        if parsed is None:
            try:
                parsed = _Claims.model_validate_json(resp.text or "{}")
            except Exception:  # noqa: BLE001
                raise ProviderError("Gemini synthesis did not return the required structured claims.") from None
        claims = [ClaimDraft(**c.model_dump()) for c in parsed.claims]
        return SynthesisResult(claims, _usage(resp))
