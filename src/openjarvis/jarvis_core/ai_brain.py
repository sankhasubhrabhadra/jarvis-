"""Modular multi-provider AI Brain for JARVIS Core.

Supports:
- Local Ollama (default, free & private: qwen3.5:2b / llama3.1:8b)
- OpenAI API (when OPENAI_API_KEY is set)
- Google Gemini API (when GEMINI_API_KEY / GOOGLE_API_KEY is set)

Includes:
- Automatic fallback chain if a cloud provider is unavailable or unconfigured.
- Persistent contextual conversation history + SQLite long-term memory recall.
- Live read-only Gmail & Google Calendar context when relevant.
- Separated Web Intelligence retrieval with source citations.
"""

from __future__ import annotations

import datetime
import json
import pathlib
import re
from typing import Any

import httpx

from openjarvis.jarvis_core import automation, memory_db, web_intel
from openjarvis.jarvis_core.config import (
    OJ_DIR,
    get_secret,
    load_settings,
    read_persona_context,
)

OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"


def _load_google_creds():
    gpath = OJ_DIR / "connectors" / "google.json"
    if not gpath.exists():
        return None
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    data = json.loads(gpath.read_text(encoding="utf-8"))
    creds = Credentials(
        token=data.get("access_token"),
        refresh_token=data.get("refresh_token"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=data.get("client_id"),
        client_secret=data.get("client_secret"),
    )
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        data["access_token"] = creds.token
        gpath.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return creds


def _fetch_calendar_text() -> str:
    try:
        from googleapiclient.discovery import build

        creds = _load_google_creds()
        if not creds:
            return "Google Calendar not connected."
        cal = build("calendar", "v3", credentials=creds, cache_discovery=False)
        now = datetime.datetime.now().astimezone()
        start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        end = (now + datetime.timedelta(days=7)).isoformat()
        events = (
            cal.events()
            .list(
                calendarId="primary",
                timeMin=start,
                timeMax=end,
                singleEvents=True,
                orderBy="startTime",
                maxResults=10,
            )
            .execute()
            .get("items", [])
        )
        if not events:
            return "No calendar events scheduled for today or the next 7 days."
        return "\n".join(
            f"- {e.get('start', {}).get('dateTime', e.get('start', {}).get('date', ''))}: {e.get('summary', '(untitled)')}"
            for e in events
        )
    except Exception:
        return "Could not read Google Calendar right now."


def _fetch_gmail_text() -> str:
    try:
        from googleapiclient.discovery import build

        creds = _load_google_creds()
        if not creds:
            return "Gmail not connected."
        gmail = build("gmail", "v1", credentials=creds, cache_discovery=False)
        msgs = gmail.users().messages().list(userId="me", maxResults=5).execute().get("messages", [])
        if not msgs:
            return "No recent emails."
        lines = []
        for m in msgs:
            meta = (
                gmail.users()
                .messages()
                .get(userId="me", id=m["id"], format="metadata", metadataHeaders=["Subject", "From"])
                .execute()
            )
            hdrs = {h["name"]: h["value"] for h in meta.get("payload", {}).get("headers", [])}
            sender = hdrs.get("From", "Unknown").split("<")[0].strip().strip('"')
            lines.append(f"- From {sender}: {hdrs.get('Subject', '(no subject)')}")
        return "\n".join(lines)
    except Exception:
        return "Could not read Gmail right now."


def strip_wake_prefix(text: str) -> str:
    """Remove a leading wake phrase like 'Hey Jarvis,' so commands match cleanly."""
    cleaned = re.sub(r"^(?:hey|hi|ok|okay)?[\s,]*jarvis[\s,.:!?-]+", "", text.strip(), flags=re.IGNORECASE).strip()
    return cleaned if cleaned else text.strip()


def _detect_inline_action(text: str) -> dict[str, Any] | None:
    """Safely detect explicit local actions requested in chat/voice."""
    low = strip_wake_prefix(text).lower().strip(" .,!?")

    # Volume commands
    if "mute" in low and "unmute" not in low:
        return {"kind": "volume", "result": automation.set_volume(mute=True)}
    if "unmute" in low:
        return {"kind": "volume", "result": automation.set_volume(mute=False)}
    m_vol = re.search(r"volume\s+(?:to\s+)?(\d{1,3})", low)
    if m_vol:
        lvl = max(0, min(100, int(m_vol.group(1))))
        return {"kind": "volume", "result": automation.set_volume(level=lvl)}
    if "volume up" in low or "louder" in low:
        return {"kind": "volume", "result": automation.set_volume(delta=15)}
    if "volume down" in low or "quieter" in low:
        return {"kind": "volume", "result": automation.set_volume(delta=-15)}

    # Open apps / websites
    m_open = re.match(
        r"^(?:please\s+|can you\s+|could you\s+)?(?:open|launch|start)\s+(.+?)(?:\s+on my (?:laptop|computer|pc))?$",
        low,
    )
    if m_open:
        target = m_open.group(1).strip(" .,!?")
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
        if norm in automation.KNOWN_APPS or norm in automation.KNOWN_WEBSITES:
            return {"kind": "open", "result": automation.open_app_or_site(norm)}

    # Close app (ALWAYS requires confirmation!)
    m_close = re.match(r"^(?:please\s+)?close\s+(.+)$", low)
    if m_close:
        target = m_close.group(1).strip(" .,!?")
        norm = "vscode" if target in ("vs code", "visual studio code") else target
        if norm in automation.KNOWN_APPS:
            return {"kind": "confirm", "result": automation.request_close_app(norm)}

    # Honest safety guard: never pretend to send/type messages to contacts
    if re.search(r"\b(type|send|text|message|dm|reply)\b", low) and re.search(r"\b(whatsapp|telegram|sms|email|gmail|instagram)\b", low):
        if "whatsapp" in low:
            automation.open_app_or_site("whatsapp")
            return {
                "kind": "honest",
                "reply": "I opened WhatsApp for you, Boss, but I can't type or send messages directly to contacts yet — and I always confirm with you before sending anything anyway.",
            }
        return {
            "kind": "honest",
            "reply": "I can't send messages automatically, Boss. I always ask your permission first — please review and send it directly in the app.",
        }

    return None


def _call_ollama(messages: list[dict[str, str]], model: str) -> str:
    r = httpx.post(
        OLLAMA_CHAT_URL,
        json={
            "model": model,
            "messages": messages,
            "stream": False,
            "think": False,
            "options": {"temperature": 0.6, "num_predict": 320},
        },
        timeout=90.0,
    )
    r.raise_for_status()
    return (r.json()["message"]["content"] or "").strip()


def _call_openai(messages: list[dict[str, str]], model: str) -> str:
    from openai import OpenAI

    key = get_secret("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("OPENAI_API_KEY not configured")
    client = OpenAI(api_key=key)
    resp = client.chat.completions.create(model=model, messages=messages, max_tokens=500, temperature=0.6)
    return (resp.choices[0].message.content or "").strip()


def _call_gemini(messages: list[dict[str, str]], model: str) -> str:
    from google import genai
    from google.genai import types

    key = get_secret("GEMINI_API_KEY") or get_secret("GOOGLE_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY not configured")
    client = genai.Client(api_key=key)
    sys_parts = [m["content"] for m in messages if m["role"] == "system"]
    convo = []
    for m in messages:
        if m["role"] == "system":
            continue
        role = "model" if m["role"] == "assistant" else "user"
        convo.append(types.Content(role=role, parts=[types.Part.from_text(text=m["content"])]))
    resp = client.models.generate_content(
        model=model,
        contents=convo,
        config=types.GenerateContentConfig(
            system_instruction="\n\n".join(sys_parts) if sys_parts else None,
            temperature=0.6,
            max_output_tokens=500,
        ),
    )
    return (resp.text or "").strip()


def _provider_chain(preferred: str) -> list[str]:
    if preferred == "openai":
        return ["openai", "ollama", "gemini"]
    if preferred == "gemini":
        return ["gemini", "ollama", "openai"]
    if preferred == "ollama":
        return ["ollama", "gemini", "openai"]
    return ["ollama", "gemini", "openai"]


def chat_reply(
    user_text: str,
    session_id: str = "default",
    use_web: bool | None = None,
    provider_override: str = "",
) -> dict[str, Any]:
    """Process a user message through the JARVIS 2.0 LLM planner & verified tool engine."""
    from openjarvis.jarvis_core import task_engine

    return task_engine.run_intelligent_turn(
        user_text=user_text,
        session_id=session_id,
        use_web=use_web,
        provider_override=provider_override,
    )


def _legacy_chat_reply(
    user_text: str,
    session_id: str = "default",
    use_web: bool | None = None,
    provider_override: str = "",
) -> dict[str, Any]:
    """Legacy single-turn handler preserved for reference."""
    settings = load_settings()
    owner = settings.get("owner_title", "Boss")
    memory_db.record_command_usage(user_text)
    memory_db.add_message(session_id, "user", user_text)

    # 1. Safe inline computer action (open app, volume, close w/ confirmation, honest message guard)
    action = _detect_inline_action(user_text)
    if action is not None:
        if action["kind"] == "honest":
            reply = action["reply"]
            msg = memory_db.add_message(session_id, "assistant", reply, provider="safety")
            return {"reply": reply, "provider": "safety", "sources": [], "message": msg}
        res = action["result"]
        if action["kind"] == "confirm":
            reply = f"I need your confirmation before doing that, {owner}: {res['confirmation']['description']}"
            msg = memory_db.add_message(session_id, "assistant", reply, provider="automation")
            return {
                "reply": reply,
                "provider": "automation",
                "sources": [],
                "message": msg,
                "confirmation": res["confirmation"],
            }
        if action["kind"] == "volume":
            reply = (
                f"Volume is now {res['level']}%" + (" (muted)" if res.get("muted") else "") + f", {owner}."
                if res.get("ok")
                else f"Couldn't change volume, {owner}: {res.get('error', '')}"
            )
        else:
            reply = res.get("message", f"Done, {owner}.")
        msg = memory_db.add_message(session_id, "assistant", reply, provider="automation")
        return {"reply": reply, "provider": "automation", "sources": [], "message": msg}

    # 2. Gather relevant context (only inject Gmail/Calendar when genuinely asked!)
    lower = user_text.lower()
    now = datetime.datetime.now().astimezone()
    ctx_blocks = [f"Current local date and time: {now.strftime('%A, %B %d, %Y, %I:%M %p')}."]

    recalled = memory_db.recall_relevant_memories(user_text, limit=6)
    if recalled:
        mem_lines = [f"- ({m['category']}) {m['title'] + ': ' if m['title'] else ''}{m['content']}" for m in recalled]
        ctx_blocks.append("LONG-TERM MEMORY:\n" + "\n".join(mem_lines))

    wants_day = any(k in lower for k in ("my day", "morning briefing", "daily briefing", "my schedule", "what do i have today"))
    if wants_day or any(k in lower for k in ("calendar", "appointment", "meeting today", "my events", "am i busy", "am i free")):
        ctx_blocks.append("REAL GOOGLE CALENDAR (read-only):\n" + _fetch_calendar_text())
    if wants_day or any(k in lower for k in ("my email", "my emails", "check email", "check gmail", "my inbox", "latest emails", "unread email")):
        ctx_blocks.append("REAL GMAIL (5 latest, read-only):\n" + _fetch_gmail_text())

    if use_web is None:
        use_web = any(
            k in lower
            for k in ("search", "latest", "news", "weather", "temperature", "price", "score", "who won")
        )
    sources: list[dict[str, str]] = []
    if use_web:
        sources = web_intel.search_web(user_text, max_results=4)
        if sources:
            ctx_blocks.append("WEB SEARCH RESULTS:\n" + web_intel.format_sources_for_prompt(sources))

    persona = read_persona_context()
    system_prompt = (
        f"{persona}\n\n"
        f"You are JARVIS — calm, witty, warm, confident, and genuinely helpful, like Iron Man's assistant. Call the user {owner}.\n"
        "Conversation rules:\n"
        "- Enjoy casual chat naturally! Talk like a smart friend, not a robot.\n"
        "- Keep spoken replies short and natural (1 to 3 sentences). No markdown (**bold**, bullets) unless asked.\n"
        "- NEVER pretend you opened an app, sent a message, deleted a file, or checked email/calendar unless the result is explicitly given to you.\n"
        "- If you cannot do an action, say so honestly in one friendly sentence.\n"
        f"- If you don't know a fact, say: \"I don't know, {owner}.\"\n"
        "- Match the user's language (English, Hindi, or Hinglish).\n"
    )

    history = memory_db.get_messages(session_id, limit=12)
    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    for h in history[:-1]:  # exclude the just-added user turn so we attach fresh context
        if h["role"] in ("user", "assistant"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append(
        {
            "role": "user",
            "content": "\n\n".join(ctx_blocks) + f"\n\n{owner}: {user_text}",
        }
    )

    # 3. Call LLM with automatic fallback chain
    preferred = (provider_override or settings.get("provider") or "auto").lower()
    chain = _provider_chain(preferred)
    last_err = ""
    for prov in chain:
        try:
            if prov == "ollama":
                reply_text = _call_ollama(messages, settings.get("ollama_model", "qwen3.5:2b"))
                used = f"ollama:{settings.get('ollama_model', 'qwen3.5:2b')}"
            elif prov == "openai" and get_secret("OPENAI_API_KEY"):
                reply_text = _call_openai(messages, settings.get("openai_model", "gpt-4o-mini"))
                used = f"openai:{settings.get('openai_model', 'gpt-4o-mini')}"
            elif prov == "gemini" and (get_secret("GEMINI_API_KEY") or get_secret("GOOGLE_API_KEY")):
                reply_text = _call_gemini(messages, settings.get("gemini_model", "gemini-2.5-flash"))
                used = f"gemini:{settings.get('gemini_model', 'gemini-2.5-flash')}"
            else:
                continue
            if reply_text:
                msg = memory_db.add_message(session_id, "assistant", reply_text, provider=used, sources=sources)
                return {"reply": reply_text, "provider": used, "sources": sources, "message": msg}
        except Exception as e:
            last_err = f"{prov}: {type(e).__name__}"
            continue

    fallback = f"I'm having trouble reaching my AI engine right now, {owner}. ({last_err or 'no provider available'})"
    msg = memory_db.add_message(session_id, "assistant", fallback, provider="offline-fallback", sources=sources)
    return {"reply": fallback, "provider": "offline-fallback", "sources": sources, "message": msg}
