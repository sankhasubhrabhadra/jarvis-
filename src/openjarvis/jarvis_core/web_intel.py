"""Separated Web Intelligence module for JARVIS 2.0.

Uses DuckDuckGo (free, no API key required) for web & news search, and
BeautifulSoup for clean webpage reading/summarization grounding.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import httpx


def search_web(query: str, max_results: int = 5) -> list[dict[str, str]]:
    """Search the web and return structured sources: [{title, url, snippet}]."""
    q = query.strip()
    if not q:
        return []
    max_r = max(1, min(10, int(max_results)))
    try:
        from ddgs import DDGS

        results: list[dict[str, str]] = []
        with DDGS() as ddgs:
            for item in ddgs.text(q, max_results=max_r):
                if not isinstance(item, dict):
                    continue
                results.append(
                    {
                        "title": str(item.get("title") or "").strip(),
                        "url": str(item.get("href") or item.get("url") or "").strip(),
                        "snippet": str(item.get("body") or item.get("snippet") or "").strip(),
                    }
                )
        if results:
            return results
    except Exception:
        pass
    # Resilient fallback: try DuckDuckGo News if text search hit transient empty/error
    news_hits = search_news(q, max_results=max_r)
    if news_hits:
        return [
            {
                "title": n.get("title", ""),
                "url": n.get("url", ""),
                "snippet": n.get("snippet", ""),
            }
            for n in news_hits
        ]
    return []


def search_news(query: str, max_results: int = 5) -> list[dict[str, str]]:
    """Search recent news articles via DuckDuckGo News."""
    q = query.strip()
    if not q:
        return []
    max_r = max(1, min(10, int(max_results)))
    try:
        from ddgs import DDGS

        results: list[dict[str, str]] = []
        with DDGS() as ddgs:
            for item in ddgs.news(q, max_results=max_r):
                if not isinstance(item, dict):
                    continue
                results.append(
                    {
                        "title": str(item.get("title") or "").strip(),
                        "url": str(item.get("url") or item.get("href") or "").strip(),
                        "snippet": str(item.get("body") or "").strip(),
                        "date": str(item.get("date") or "").strip(),
                        "source": str(item.get("source") or "").strip(),
                    }
                )
        return results
    except Exception:
        return []


def fetch_webpage_text(url: str, max_chars: int = 5000) -> dict[str, Any]:
    """Safely fetch and extract readable text from an http/https webpage."""
    raw = (url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {"ok": False, "error": "Only valid http/https URLs are supported."}
    try:
        r = httpx.get(
            raw,
            follow_redirects=True,
            timeout=12.0,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"},
        )
        r.raise_for_status()
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(r.text, "html.parser")
        title = (soup.title.string or "").strip() if soup.title and soup.title.string else raw
        for tag in soup(["script", "style", "noscript", "svg", "header", "footer", "nav", "aside"]):
            tag.decompose()
        text = " ".join(soup.get_text(" ", strip=True).split())
        return {
            "ok": True,
            "url": str(r.url),
            "title": title,
            "text": text[:max_chars],
        }
    except Exception as e:
        return {"ok": False, "url": raw, "error": f"Could not read webpage: {e}"}


def format_sources_for_prompt(sources: list[dict[str, str]]) -> str:
    if not sources:
        return ""
    lines = []
    for i, s in enumerate(sources, 1):
        meta = f" [{s['source']}]" if s.get("source") else ""
        lines.append(f"[{i}]{meta} {s.get('title', 'Result')} ({s.get('url', '')}): {s.get('snippet', '')}")
    return "\n".join(lines)


def web_status() -> dict[str, Any]:
    return {"engine": "duckduckgo", "available": True, "requires_key": False, "features": ["search", "news", "summarize"]}
