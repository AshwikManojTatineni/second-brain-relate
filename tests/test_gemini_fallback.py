from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

pytest.importorskip("google.genai")

from second_brain.research import gemini as G
from second_brain.research.base import ProviderError


class _Err(Exception):
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.code = code


def _grounded():
    chunk = NS(web=NS(uri="https://example.org/a", title="A"))
    gm = NS(web_search_queries=["q"], grounding_supports=[], grounding_chunks=[chunk])
    return NS(candidates=[NS(grounding_metadata=gm)], usage_metadata=None)


def _provider(behaviour, monkeypatch):
    monkeypatch.setattr(G.time, "sleep", lambda *_: None)
    calls = []

    def generate_content(model, contents, config):
        calls.append(model)
        out = behaviour[model].pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    p = object.__new__(G.GeminiProvider)
    p.model, p.used = "main", {}
    p.search_models = ["main", "backup"]
    p.synthesis_models = ["main", "backup"]
    from google import genai
    p._genai = genai
    p._client = NS(models=NS(generate_content=generate_content))
    return p, calls


def test_search_falls_back_when_grounding_quota_is_exhausted(monkeypatch):
    p, calls = _provider({"main": [_Err(429)], "backup": [_Err(503), _grounded()]}, monkeypatch)
    res = p.search("How is x done?")
    assert [s.url for s in res.sources] == ["https://example.org/a"]
    assert calls == ["main", "backup", "backup"] and p.used["search"] == "backup"


def test_search_reports_every_model_tried(monkeypatch):
    p, _ = _provider({"main": [_Err(429)], "backup": [_Err(404)]}, monkeypatch)
    with pytest.raises(ProviderError) as e:
        p.search("How is x done?")
    assert "main: HTTP 429" in str(e.value) and "backup: HTTP 404" in str(e.value)


def test_a_rejected_key_is_not_retried(monkeypatch):
    p, calls = _provider({"main": [_Err(401)], "backup": [_grounded()]}, monkeypatch)
    with pytest.raises(ProviderError):
        p.search("How is x done?")
    assert calls == ["main"]
