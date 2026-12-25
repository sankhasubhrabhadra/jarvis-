"""Structured Tool Registry for JARVIS 2.0.

Every tool declares:
- ``name``: stable identifier used by the LLM task planner
- ``description``: clear explanation so the LLM selects the right tool
- ``parameters``: JSON-like parameter hint dictionary
- ``permission``: ``"safe"`` or ``"confirm"`` (sensitive actions require approval)
- ``handler(args)``: real executable Python function returning structured JSON

The LLM decides *what* needs to be done; dedicated verified tools decide *how*.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Any, Callable

from openjarvis.jarvis_core import automation, memory_db, web_intel, youtube_intel
from openjarvis.jarvis_core.browser_ctrl import browser_ctrl
from openjarvis.jarvis_core.config import ALLOWED_TERMINAL_COMMANDS, get_authorized_dirs


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, str]
    permission: str  # "safe" | "confirm"
    handler: Callable[[dict[str, Any]], dict[str, Any]]


def _h_youtube_play_latest(args: dict[str, Any]) -> dict[str, Any]:
    creator = str(args.get("creator") or args.get("query") or "").strip()
    if not creator:
        return {"ok": False, "message": "Please tell me which YouTube creator you'd like to watch, Boss."}
    found = youtube_intel.find_latest_video(creator)
    if not found.get("ok"):
        return {"ok": False, "verified": False, "message": f"Couldn't find a latest video for {creator} on YouTube, Boss."}
    v = found["video"]
    try:
        play = browser_ctrl.youtube_play(v["url"], expected_id=v["id"], expected_title=v["title"], channel=v["channel"])
    except Exception as e:
        # Fallback: open exact video URL directly if Chrome automation was busy
        os.startfile(v["url"])
        return {
            "ok": True,
            "verified": False,
            "video": v,
            "url": v["url"],
            "message": f"Opened {v['channel'] or creator}'s latest video '{v['title']}' in your browser, Boss.",
            "note": str(e),
        }
    return {
        "ok": play.get("ok", False),
        "verified": play.get("verified", False),
        "video": v,
        "url": play.get("url", v["url"]),
        "message": (
            f"Playing {v['channel'] or creator}'s latest video: {v['title']}, Boss."
            if play.get("verified")
            else f"Opened {v['title']} on YouTube, Boss, though playback wasn't confirmed yet."
        ),
    }


def _h_youtube_play_search(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "message": "Please tell me what to play on YouTube, Boss."}
    res = youtube_intel.search_videos(query, max_results=5)
    if not res.get("ok") or not res.get("videos"):
        return {"ok": False, "verified": False, "message": f"Couldn't find '{query}' on YouTube, Boss."}
    top = res["videos"][0]
    try:
        play = browser_ctrl.youtube_play(top["url"], expected_id=top["id"], expected_title=top["title"], channel=top["channel"])
    except Exception as e:
        os.startfile(top["url"])
        return {"ok": True, "verified": False, "video": top, "url": top["url"], "message": f"Opened '{top['title']}' on YouTube, Boss.", "note": str(e)}
    return {
        "ok": play.get("ok", False),
        "verified": play.get("verified", False),
        "video": top,
        "url": play.get("url", top["url"]),
        "candidates": [v["title"] for v in res["videos"][:3]],
        "message": (
            f"Playing {top['title']} on YouTube, Boss."
            if play.get("verified")
            else f"Opened {top['title']} on YouTube, Boss."
        ),
    }


def _h_youtube_search_list(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    res = youtube_intel.search_videos(query, max_results=5)
    if not res.get("ok"):
        return {"ok": False, "message": f"Couldn't search YouTube for '{query}', Boss."}
    vids = res["videos"]
    sources = [{"title": v["title"], "url": v["url"], "snippet": f"Channel: {v['channel']}"} for v in vids]
    names = ", ".join(v["title"] for v in vids[:3])
    return {"ok": True, "verified": True, "videos": vids, "sources": sources, "message": f"Top YouTube results for '{query}': {names}."}


def _h_youtube_control(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "").strip().lower()
    res = browser_ctrl.youtube_control(action)
    if not res.get("ok"):
        return res
    label_map = {
        "pause": "Paused the video, Boss.",
        "resume": "Resumed playback, Boss.",
        "fullscreen": "Full screen enabled, Boss." if res.get("verified") else "Sent full-screen command to YouTube, Boss.",
        "exit_fullscreen": "Exited full screen, Boss.",
        "next": f"Skipped to {res.get('title') or 'the next video'}, Boss.",
        "mute": "Muted the video, Boss.",
        "unmute": "Unmuted the video, Boss.",
    }
    res["message"] = label_map.get(action, f"Done ({action}), Boss.")
    return res


def _h_youtube_subscriptions(_args: dict[str, Any]) -> dict[str, Any]:
    return browser_ctrl.open_url("https://www.youtube.com/feed/subscriptions", slot="youtube")


def _h_netflix_find(args: dict[str, Any]) -> dict[str, Any]:
    title = str(args.get("title") or args.get("query") or "").strip()
    action = str(args.get("action") or "play").strip().lower()
    return browser_ctrl.netflix_action(title=title, action=action)


def _h_whatsapp_draft(args: dict[str, Any]) -> dict[str, Any]:
    recipient = str(args.get("recipient") or "").strip()
    message_text = str(args.get("message") or "").strip()
    if not recipient:
        return {"ok": False, "message": "Who should I message on WhatsApp, Boss?"}
    if not message_text:
        return {"ok": False, "message": f"What would you like me to write to {recipient}, Boss?"}
    res = browser_ctrl.whatsapp_draft(recipient, message_text)
    if res.get("ok"):
        final_recipient = res.get("recipient") or recipient
        conf = memory_db.create_confirmation(
            "whatsapp_send",
            {"recipient": final_recipient, "text": message_text},
            f"Send WhatsApp message to '{final_recipient}': \"{message_text}\"",
        )
        res["needs_confirmation"] = True
        res["confirmation"] = conf
    return res


def _h_whatsapp_unread(_args: dict[str, Any]) -> dict[str, Any]:
    return browser_ctrl.whatsapp_read_unread()


def _h_web_search(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    sources = web_intel.search_web(query, max_results=5)
    if sources:
        browser_ctrl.context["last_sources"] = sources
    memory_db.log_activity("web_search", query, "ok", f"{len(sources)} results")
    return {"ok": bool(sources), "verified": bool(sources), "query": query, "sources": sources}


def _h_web_news(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    sources = web_intel.search_news(query, max_results=5)
    if sources:
        browser_ctrl.context["last_sources"] = sources
    memory_db.log_activity("web_news", query, "ok", f"{len(sources)} results")
    return {"ok": bool(sources), "verified": bool(sources), "query": query, "sources": sources}


def _h_open_search_result(args: dict[str, Any]) -> dict[str, Any]:
    idx = max(1, int(args.get("index") or 1)) - 1
    sources = browser_ctrl.context.get("last_sources") or []
    if not sources or idx >= len(sources):
        return {"ok": False, "verified": False, "message": "I don't have a recent article list open yet, boss."}
    chosen = sources[idx]
    url = str(chosen.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return {"ok": False, "verified": False, "message": "That article link isn't directly openable, boss."}
    try:
        res = browser_ctrl.open_url(url, slot="web")
        res["message"] = f"Opening {chosen.get('title', 'the article')[:60]}, boss."
        return res
    except Exception as e:
        os.startfile(url)
        return {"ok": True, "verified": False, "url": url, "message": "Opening it now, boss.", "note": str(e)}


def _h_web_summarize_url(args: dict[str, Any]) -> dict[str, Any]:
    url = str(args.get("url") or "").strip()
    res = web_intel.fetch_webpage_text(url, max_chars=4500)
    if res.get("ok"):
        res["sources"] = [{"title": res.get("title", url), "url": res.get("url", url), "snippet": res.get("text", "")[:220]}]
    return res


def _h_open_app(args: dict[str, Any]) -> dict[str, Any]:
    target = str(args.get("target") or "").strip().lower()
    aliases = {
        "vs code": "vscode",
        "visual studio code": "vscode",
        "google chrome": "chrome",
        "browser": "chrome",
        "file explorer": "explorer",
        "files": "explorer",
        "google calendar": "calendar",
        "email": "gmail",
        "mail": "gmail",
    }
    norm = aliases.get(target, target)
    return automation.open_app_or_site(norm)


def _h_open_project_vscode(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("project") or "").strip()
    if not query:
        return automation.open_app_or_site("vscode")
    res = automation.search_files(query, limit=10)
    dirs = [f for f in res.get("files", []) if f.get("is_dir")]
    if not dirs:
        return {"ok": False, "message": f"Couldn't find a project folder matching '{query}' in your authorized folders, Boss."}
    chosen = dirs[0]["path"]
    try:
        subprocess.Popen(["cmd", "/c", "start", "", "code", chosen], shell=False)
        memory_db.log_activity("open_vscode_project", chosen, "ok")
        return {"ok": True, "verified": True, "path": chosen, "message": f"Opening {dirs[0]['name']} in VS Code, Boss."}
    except Exception as e:
        return {"ok": False, "message": f"Failed to launch VS Code: {e}"}


def _h_close_app(args: dict[str, Any]) -> dict[str, Any]:
    target = str(args.get("target") or "").strip().lower()
    norm = "vscode" if target in ("vs code", "visual studio code") else target
    return automation.request_close_app(norm)


def _h_set_volume(args: dict[str, Any]) -> dict[str, Any]:
    level = args.get("level")
    delta = args.get("delta")
    mute = args.get("mute")
    lvl_i = int(level) if level is not None else None
    dlt_i = int(delta) if delta is not None else None
    mute_b = bool(mute) if mute is not None else None
    res = automation.set_volume(level=lvl_i, delta=dlt_i, mute=mute_b)
    if res.get("ok"):
        res["message"] = f"Volume is now {res['level']}%" + (" (muted)" if res.get("muted") else "") + ", Boss."
    return res


def _h_search_files(args: dict[str, Any]) -> dict[str, Any]:
    return automation.search_files(str(args.get("query") or ""), limit=12)


def _h_create_file(args: dict[str, Any]) -> dict[str, Any]:
    return automation.create_authorized_file(str(args.get("path") or ""), str(args.get("content") or ""))


def _h_read_file(args: dict[str, Any]) -> dict[str, Any]:
    return automation.read_authorized_file(str(args.get("path") or ""))


def _h_delete_file(args: dict[str, Any]) -> dict[str, Any]:
    return automation.request_delete_file(str(args.get("path") or ""))


def _h_system_status(_args: dict[str, Any]) -> dict[str, Any]:
    m = automation.get_system_metrics()
    return {"ok": True, "verified": True, "metrics": m}


def _h_run_safe_command(args: dict[str, Any]) -> dict[str, Any]:
    return automation.run_allowlisted_command(str(args.get("command_id") or ""))


def _h_gmail_recent(_args: dict[str, Any]) -> dict[str, Any]:
    from openjarvis.jarvis_core.ai_brain import _fetch_gmail_text

    return {"ok": True, "verified": True, "emails": _fetch_gmail_text()}


def _h_calendar_upcoming(_args: dict[str, Any]) -> dict[str, Any]:
    from openjarvis.jarvis_core.ai_brain import _fetch_calendar_text

    return {"ok": True, "verified": True, "events": _fetch_calendar_text()}


TOOLS: list[ToolSpec] = [
    ToolSpec("youtube_play_latest", "Find and play a YouTube creator's truly latest uploaded video (e.g. MrBeast).", {"creator": "string"}, "safe", _h_youtube_play_latest),
    ToolSpec("youtube_play_search", "Search YouTube for a video/song/tutorial and play the best match in Chrome.", {"query": "string"}, "safe", _h_youtube_play_search),
    ToolSpec("youtube_search_list", "Search YouTube and list matching videos without auto-playing.", {"query": "string"}, "safe", _h_youtube_search_list),
    ToolSpec("youtube_control", "Control currently playing YouTube video ('it'). Actions: pause, resume, fullscreen, exit_fullscreen, next, mute, unmute.", {"action": "string"}, "safe", _h_youtube_control),
    ToolSpec("youtube_subscriptions", "Open the user's YouTube subscriptions page.", {}, "safe", _h_youtube_subscriptions),
    ToolSpec("netflix_find", "Search or play a movie/series/genre or continue watching on Netflix in Chrome. Respects login & catalogue.", {"title": "string", "action": "play|search|continue_watching|genre"}, "safe", _h_netflix_find),
    ToolSpec("whatsapp_draft", "Find a WhatsApp Web contact, open their chat, type a drafted message, and ask confirmation before sending (NEVER sends automatically).", {"recipient": "string", "message": "string"}, "confirm", _h_whatsapp_draft),
    ToolSpec("whatsapp_unread", "Check and list unread WhatsApp Web chats.", {}, "safe", _h_whatsapp_unread),
    ToolSpec("web_search", "Search Google/web for current facts, answers, prices, weather, comparisons.", {"query": "string"}, "safe", _h_web_search),
    ToolSpec("web_news", "Search recent news articles about a topic.", {"query": "string"}, "safe", _h_web_news),
    ToolSpec("open_search_result", "Open article #N (1-based index) from the most recent web/news search results.", {"index": "int"}, "safe", _h_open_search_result),
    ToolSpec("web_summarize_url", "Fetch and read a webpage URL so you can summarize it.", {"url": "string"}, "safe", _h_web_summarize_url),
    ToolSpec("open_app", "Open an approved Windows app or website: chrome, vscode, netflix, spotify, whatsapp, calculator, notepad, explorer, terminal, youtube, gmail, calendar, github, google, or an https URL.", {"target": "string"}, "safe", _h_open_app),
    ToolSpec("open_project_vscode", "Find a local dev project folder in authorized dirs and open it in VS Code.", {"project": "string"}, "safe", _h_open_project_vscode),
    ToolSpec("close_app", "Request confirmation to close an open Windows app.", {"target": "string"}, "confirm", _h_close_app),
    ToolSpec("set_volume", "Adjust Windows system volume (level 0-100, delta +/-, or mute true/false).", {"level": "int?", "delta": "int?", "mute": "bool?"}, "safe", _h_set_volume),
    ToolSpec("search_files", "Search files and folders inside authorized user directories.", {"query": "string"}, "safe", _h_search_files),
    ToolSpec("create_file", "Create a document/file inside authorized user directories.", {"path": "string", "content": "string"}, "safe", _h_create_file),
    ToolSpec("read_file", "Read a file inside authorized user directories.", {"path": "string"}, "safe", _h_read_file),
    ToolSpec("delete_file", "Request confirmation to delete a file inside authorized directories.", {"path": "string"}, "confirm", _h_delete_file),
    ToolSpec("system_status", "Get live CPU, RAM, GPU, disk, battery, and volume telemetry.", {}, "safe", _h_system_status),
    ToolSpec("run_safe_command", f"Run a read-only allow-listed command: {', '.join(sorted(ALLOWED_TERMINAL_COMMANDS))}", {"command_id": "string"}, "safe", _h_run_safe_command),
    ToolSpec("gmail_recent", "Read the 5 most recent Gmail messages (read-only).", {}, "safe", _h_gmail_recent),
    ToolSpec("calendar_upcoming", "Read upcoming Google Calendar events for the next 7 days (read-only).", {}, "safe", _h_calendar_upcoming),
]

TOOL_MAP: dict[str, ToolSpec] = {t.name: t for t in TOOLS}


def get_tool(name: str) -> ToolSpec | None:
    return TOOL_MAP.get(name)


def list_tools_metadata() -> list[dict[str, Any]]:
    return [
        {
            "name": t.name,
            "description": t.description,
            "parameters": t.parameters,
            "permission": t.permission,
        }
        for t in TOOLS
    ]


def describe_for_prompt() -> str:
    lines = []
    for t in TOOLS:
        params = ", ".join(f"{k}: {v}" for k, v in t.parameters.items()) or "none"
        lines.append(f"- {t.name}({params}) [{t.permission}]: {t.description}")
    return "\n".join(lines)
