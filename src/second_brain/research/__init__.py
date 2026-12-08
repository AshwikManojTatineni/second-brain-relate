from __future__ import annotations

from ..config import Settings, repo_root
from .base import ClaimDraft, Passage, ProviderError, ResearchProvider, SourceCandidate
from .replay import ReplayProvider

REPLAY_FIXTURE = "fixtures/replay/sources.json"


def build_provider(settings: Settings, backend: str) -> ResearchProvider:
    """live -> the configured hosted provider; replay -> recorded fixtures. Never silently swapped."""
    if backend == "replay":
        return ReplayProvider(repo_root() / REPLAY_FIXTURE)
    if backend != "live":
        raise ValueError("backend must be live or replay")
    if settings.research_provider == "gemini":
        from .gemini import GeminiProvider

        return GeminiProvider(settings.gemini_key(), settings.gemini_model)
    raise ProviderError(
        f"RESEARCH_PROVIDER={settings.research_provider!r} is not available in this build. "
        "Supported: gemini. A Nemotron adapter can implement research.base.ResearchProvider."
    )


__all__ = ["build_provider", "ClaimDraft", "Passage", "ProviderError", "ResearchProvider", "SourceCandidate",
           "ReplayProvider"]
