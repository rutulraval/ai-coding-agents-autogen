"""Optional Tavily web search discovery adapter.

Reuses the TavilyClient pattern from `tavillyWebSearchDemo.py` and
`tavilywithAgent.py`, wrapped with `asyncio.to_thread()` to avoid blocking
the event loop (fixing the note in the original demo).
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Optional


async def search_with_tavily(
    query: str,
    *,
    max_results: int = 10,
    allowed_domains: Optional[list[str]] = None,
    api_key: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Run a Tavily web search asynchronously and return normalized link records."""
    resolved_key = (api_key or os.getenv("TAVILY_API_KEY", "")).strip()
    if not resolved_key:
        return []

    def _run_sync() -> dict[str, Any]:
        from tavily import TavilyClient  # Optional dependency

        client = TavilyClient(api_key=resolved_key)
        kwargs: dict[str, Any] = {"max_results": max_results}
        if allowed_domains:
            kwargs["include_domains"] = allowed_domains
        return client.search(query, **kwargs)

    response = await asyncio.to_thread(_run_sync)
    results = []
    for item in response.get("results", []):
        results.append(
            {
                "url": item.get("url", ""),
                "title": item.get("title", ""),
                "snippet": item.get("content", ""),
                "score": item.get("score", 0.0),
                "is_pdf_candidate": ".pdf" in (item.get("url", "").lower()),
            }
        )
    return results
