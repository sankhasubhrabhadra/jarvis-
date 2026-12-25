"""JARVIS 2.0 Low-Latency Reasoning, Streaming & Multi-Step Task Engine.

Optimizations over v1:
- Persistent keep-alive ``httpx.Client`` for Ollama (eliminates per-call TCP setup).
- ``keep_alive: "30m"`` keeps ``llama3.1:8b`` pinned in VRAM/RAM (no cold reload lag).
- Compact planner prompt (~55% fewer tokens) + ``num_predict: 180``.
- Streaming sentence generation (``stream_llm_sentences``) so TTS begins speaking
  sentence 1 while sentence 2 is still generating.
- Short-TTL cache for repeated read-only results (``web_news`` 90s, ``system_status`` 3s).
- Explicit conversation-control commands (wake up / go to sleep / goodbye /
  pause listening / continue listening / stop talking / repeat that / clear conversation).
- Full per-stage millisecond timing breakdown (``plan_ms``, ``tool_ms``, ``synth_ms``, ``total_ms``).
"""

from __future__ import annotations

import datetime
import json
import re
import time
from typing import Any, Callable, Iterator

import httpx

from openjarvis.jarvis_core import automation, memory_db, tool_registry
from openjarvis.jarvis_core.browser_ctrl import browser_ctrl
from openjarvis.jarvis_core.config import get_secret, load_settings, read_persona_context

OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"
MAX_PLAN_STEPS = 4

# Persistent HTTP client for Ollama keep-alive connections
_OLLAMA_CLIENT = httpx.Client(timeout=httpx.Timeout(60.0, connect=5.0))

# Simple TTL cache for identical read-only queries
_QUERY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_TTL = {"web_news": 90.0, "web_search": 60.0, "system_status": 3.0}

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _cache_get(tool_name: str, args: dict[str, Any]) -> dict[str, Any] | None:
    ttl = _CACHE_TTL.get(tool_name)
    if not ttl:
        return None
    key = f"{tool_name}:{json.dumps(args, sort_keys=True)}"
    hit = _QUERY_CACHE.get(key)
    if hit and (time.monotonic() - hit[0]) < ttl:
        return hit[1]
    return None


def _cache_put(tool_name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
    if tool_name in _CACHE_TTL and result.get("ok"):
        key = f"{tool_name}:{json.dumps(args, sort_keys=True)}"
        _QUERY_CACHE[key] = (time.monotonic(), result)


def warmup_ollama() -> None:
    """Keep the default Ollama model warm in memory so the first turn is fast."""
    try:
        model = load_settings().get("ollama_model", "llama3.1:8b")
        _OLLAMA_CLIENT.post(
            OLLAMA_CHAT_URL,
            json={"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": False, "keep_alive": "30m", "options": {"num_predict": 1}},
            timeout=15.0,
        )
    except Exception:
        pass


def detect_conversation_control(text: str) -> str | None:
    """Detect explicit voice conversation-control commands (not general AI intents)."""
    low = re.sub(r"^(?:hey|hi|ok|okay)?[\s,]*jarvis[\s,.:!?-]*", "", text.strip(), flags=re.IGNORECASE)
    low = low.lower().strip(" .,!?")
    if low in ("wake up", "start conversation", "conversation mode", "talk to me"):
        return "wake_up"
    if low in ("go to sleep", "sleep", "goodbye", "good bye", "bye", "stop conversation", "that's all", "thats all", "standby", "stand by"):
        return "sleep"
    if low in ("pause listening", "stop listening", "mute mic", "pause mic"):
        return "pause_listening"
    if low in ("continue listening", "resume listening", "unmute mic", "resume"):
        return "resume_listening"
    if low in ("stop talking", "be quiet", "quiet", "shut up", "silence", "stop speaking"):
        return "stop_talking"
    if low in ("repeat that", "say that again", "repeat", "what did you say"):
        return "repeat"
    if low in ("clear conversation", "clear chat", "forget this chat", "reset conversation"):
        return "clear_conversation"
    # Also handle trailing "goodbye jarvis" / "bye jarvis"
    if re.fullmatch(r"(?:good\s*bye|bye|go to sleep|sleep)\s+jarvis", text.strip().lower().strip(" .,!?")):
        return "sleep"
    return None


def _call_llm_json(messages: list[dict[str, str]], model: str, provider_pref: str = "auto") -> tuple[dict[str, Any] | None, str]:
    order = (
        [provider_pref] + [p for p in ("ollama", "gemini", "openai") if p != provider_pref]
        if provider_pref in ("ollama", "gemini", "openai")
        else ["ollama", "gemini", "openai"]
    )
    for prov in order:
        try:
            if prov == "ollama":
                r = _OLLAMA_CLIENT.post(
                    OLLAMA_CHAT_URL,
                    json={
                        "model": model,
                        "messages": messages,
                        "stream": False,
                        "think": False,
                        "keep_alive": "30m",
                        "format": "json",
                        "options": {"temperature": 0.1, "num_predict": 180},
                    },
                    timeout=35.0,
                )
                r.raise_for_status()
                raw = (r.json()["message"]["content"] or "").strip()
                return json.loads(raw), f"ollama:{model}"
            if prov == "openai" and get_secret("OPENAI_API_KEY"):
                from openai import OpenAI

                s = load_settings()
                client = OpenAI(api_key=get_secret("OPENAI_API_KEY"))
                resp = client.chat.completions.create(
                    model=s.get("openai_model", "gpt-4o-mini"),
                    messages=messages,
                    response_format={"type": "json_object"},
                    temperature=0.1,
                    max_tokens=200,
                )
                return json.loads((resp.choices[0].message.content or "").strip()), f"openai:{s.get('openai_model', 'gpt-4o-mini')}"
            if prov == "gemini" and (get_secret("GEMINI_API_KEY") or get_secret("GOOGLE_API_KEY")):
                from google import genai
                from google.genai import types

                s = load_settings()
                client = genai.Client(api_key=get_secret("GEMINI_API_KEY") or get_secret("GOOGLE_API_KEY"))
                sys_p = "\n".join(m["content"] for m in messages if m["role"] == "system")
                usr_p = "\n".join(m["content"] for m in messages if m["role"] != "system")
                resp = client.models.generate_content(
                    model=s.get("gemini_model", "gemini-2.5-flash"),
                    contents=usr_p,
                    config=types.GenerateContentConfig(
                        system_instruction=sys_p,
                        response_mime_type="application/json",
                        temperature=0.1,
                        max_output_tokens=200,
                    ),
                )
                return json.loads((resp.text or "").strip()), f"gemini:{s.get('gemini_model', 'gemini-2.5-flash')}"
        except Exception:
            continue
    return None, "none"


def stream_ollama_sentences(messages: list[dict[str, str]], model: str, num_predict: int = 200) -> Iterator[str]:
    """Yield complete natural sentences incrementally as Ollama streams tokens."""
    buf = ""
    with _OLLAMA_CLIENT.stream(
        "POST",
        OLLAMA_CHAT_URL,
        json={
            "model": model,
            "messages": messages,
            "stream": True,
            "think": False,
            "keep_alive": "30m",
            "options": {"temperature": 0.5, "num_predict": num_predict},
        },
        timeout=50.0,
    ) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines():
            if not line:
                continue
            try:
                chunk = json.loads(line)
            except Exception:
                continue
            delta = (chunk.get("message") or {}).get("content") or ""
            if delta:
                buf += delta
                # Yield complete sentences immediately so TTS begins speaking fast!
                parts = _SENTENCE_SPLIT_RE.split(buf)
                if len(parts) > 1:
                    for complete in parts[:-1]:
                        s = complete.strip()
                        if s:
                            yield s
                    buf = parts[-1]
            if chunk.get("done"):
                break
    tail = buf.strip()
    if tail:
        yield tail


def _call_llm_text(messages: list[dict[str, str]], model: str, provider_pref: str = "auto", on_sentence: Callable[[str], None] | None = None) -> tuple[str, str]:
    order = (
        [provider_pref] + [p for p in ("ollama", "gemini", "openai") if p != provider_pref]
        if provider_pref in ("ollama", "gemini", "openai")
        else ["ollama", "gemini", "openai"]
    )
    last_err = ""
    for prov in order:
        try:
            if prov == "ollama":
                if on_sentence is not None:
                    collected: list[str] = []
                    for sent in stream_ollama_sentences(messages, model):
                        collected.append(sent)
                        on_sentence(sent)
                    full = " ".join(collected).strip()
                    if full:
                        return full, f"ollama:{model}"
                else:
                    r = _OLLAMA_CLIENT.post(
                        OLLAMA_CHAT_URL,
                        json={
                            "model": model,
                            "messages": messages,
                            "stream": False,
                            "think": False,
                            "keep_alive": "30m",
                            "options": {"temperature": 0.5, "num_predict": 200},
                        },
                        timeout=45.0,
                    )
                    r.raise_for_status()
                    txt = (r.json()["message"]["content"] or "").strip()
                    if txt:
                        return txt, f"ollama:{model}"
            if prov == "openai" and get_secret("OPENAI_API_KEY"):
                from openai import OpenAI

                s = load_settings()
                client = OpenAI(api_key=get_secret("OPENAI_API_KEY"))
                resp = client.chat.completions.create(
                    model=s.get("openai_model", "gpt-4o-mini"),
                    messages=messages,
                    temperature=0.5,
                    max_tokens=220,
                )
                txt = (resp.choices[0].message.content or "").strip()
                if txt:
                    if on_sentence:
                        for sent in _SENTENCE_SPLIT_RE.split(txt):
                            if sent.strip():
                                on_sentence(sent.strip())
                    return txt, f"openai:{s.get('openai_model', 'gpt-4o-mini')}"
            if prov == "gemini" and (get_secret("GEMINI_API_KEY") or get_secret("GOOGLE_API_KEY")):
                from google import genai
                from google.genai import types

                s = load_settings()
                client = genai.Client(api_key=get_secret("GEMINI_API_KEY") or get_secret("GOOGLE_API_KEY"))
                sys_p = "\n".join(m["content"] for m in messages if m["role"] == "system")
                convo = [
                    types.Content(role="model" if m["role"] == "assistant" else "user", parts=[types.Part.from_text(text=m["content"])])
                    for m in messages
                    if m["role"] != "system"
                ]
                resp = client.models.generate_content(
                    model=s.get("gemini_model", "gemini-2.5-flash"),
                    contents=convo,
                    config=types.GenerateContentConfig(system_instruction=sys_p, temperature=0.5, max_output_tokens=220),
                )
                txt = (resp.text or "").strip()
                if txt:
                    if on_sentence:
                        for sent in _SENTENCE_SPLIT_RE.split(txt):
                            if sent.strip():
                                on_sentence(sent.strip())
                    return txt, f"gemini:{s.get('gemini_model', 'gemini-2.5-flash')}"
        except Exception as exc:
            last_err = f"{prov}:{type(exc).__name__}"
            continue
    return "", last_err


def _maybe_handle_pending_confirmation(user_text: str, owner: str) -> dict[str, Any] | None:
    pending = memory_db.list_confirmations()
    if not pending:
        return None
    low = user_text.lower().strip(" .,!?")
    latest = pending[0]
    approve = {"yes", "yeah", "yep", "yes send it", "send it", "approve", "go ahead", "yes go ahead", "yes do it", "do it", "confirm", "yes please", "haan", "bhej do"}
    deny = {"no", "nope", "cancel", "stop", "don't send", "dont send", "abort", "no cancel", "never mind", "nevermind", "mat bhejo", "nahi"}
    if low in approve:
        res = automation.execute_confirmation(latest["token"], True)
        return {"handled": True, "reply": res.get("message") or res.get("error") or f"Done, {owner}.", "provider": "confirmation", "verified": bool(res.get("verified", res.get("ok")))}
    if low in deny:
        res = automation.execute_confirmation(latest["token"], False)
        return {"handled": True, "reply": res.get("message") or f"Action cancelled, {owner}.", "provider": "confirmation", "verified": True}
    return None


def _compact_tool_catalog() -> str:
    """Compact tool descriptions (~55% fewer prompt tokens for faster planning)."""
    return (
        "youtube_play_latest(creator) - play creator's newest video\n"
        "youtube_play_search(query) - search & play YouTube video/song\n"
        "youtube_search_list(query) - list YouTube results\n"
        "youtube_control(action: pause|resume|fullscreen|exit_fullscreen|next|mute|unmute)\n"
        "youtube_subscriptions() - open subscriptions\n"
        "netflix_find(title, action: play|search|continue_watching|genre)\n"
        "whatsapp_draft(recipient, message) - draft WhatsApp msg (asks confirm, never auto-sends)\n"
        "whatsapp_unread() - list unread WhatsApp chats\n"
        "web_search(query) - web search\n"
        "web_news(query) - recent news search\n"
        "open_search_result(index: 1..5) - open article #N from last search/news\n"
        "web_summarize_url(url) - read webpage URL\n"
        "open_app(target: chrome|vscode|netflix|spotify|whatsapp|calculator|notepad|explorer|terminal|youtube|gmail|calendar|github|google)\n"
        "open_project_vscode(project) - open local folder in VS Code\n"
        "close_app(target) - ask confirm to close app\n"
        "set_volume(level?, delta?, mute?) - system volume (e.g. delta=-15 for lower)\n"
        "search_files(query) | create_file(path,content) | read_file(path) | delete_file(path)\n"
        "system_status() - CPU/RAM/GPU/disk/battery\n"
        "gmail_recent() | calendar_upcoming()"
    )


def _build_planner_prompt(user_text: str, history: list[dict[str, Any]], ctx: dict[str, Any], owner: str) -> list[dict[str, str]]:
    recent = [f"{'U' if h['role']=='user' else 'J'}: {h['content'][:120]}" for h in history[-4:]]
    n_src = len(ctx.get("last_sources") or [])
    ctx_line = (
        f"platform={ctx.get('active_platform') or 'none'} "
        f"yt={ctx.get('youtube_title') or 'none'} "
        f"nf={ctx.get('netflix_title') or 'none'} "
        f"wa_draft={ctx.get('whatsapp_draft_contact') or 'none'} "
        f"articles={n_src}"
    )
    sys_prompt = (
        "You are JARVIS's tool planner. Plan ONLY the steps needed for NEW USER MESSAGE — NEVER repeat actions from earlier turns.\n"
        'Return ONLY JSON: {"needs_tools": true|false, "steps": [{"tool": "<name>", "args": {...}}], "direct_reply": ""}\n'
        f"Context: {ctx_line}\n"
        f"Tools:\n{_compact_tool_catalog()}\n"
        "Examples:\n"
        'NEW: Open YouTube -> {"needs_tools":true,"steps":[{"tool":"open_app","args":{"target":"youtube"}}],"direct_reply":""}\n'
        'NEW: Play the latest MrBeast video -> {"needs_tools":true,"steps":[{"tool":"youtube_play_latest","args":{"creator":"MrBeast"}}],"direct_reply":""}\n'
        'NEW: Make it full screen -> {"needs_tools":true,"steps":[{"tool":"youtube_control","args":{"action":"fullscreen"}}],"direct_reply":""}\n'
        'NEW: Lower the volume -> {"needs_tools":true,"steps":[{"tool":"set_volume","args":{"delta":-15}}],"direct_reply":""}\n'
        'NEW: What is the latest AI news? -> {"needs_tools":true,"steps":[{"tool":"web_news","args":{"query":"AI news"}}],"direct_reply":""}\n'
        'NEW: Open the first article -> {"needs_tools":true,"steps":[{"tool":"open_search_result","args":{"index":1}}],"direct_reply":""}\n'
        'NEW: What is your name? -> {"needs_tools":false,"steps":[],"direct_reply":""}\n'
        "Rules: Use 1 step unless multi-step is strictly required. youtube_play_latest and youtube_play_search already open YouTube (never add open_app). Play/watch X on Netflix -> netflix_find(title=X,action='play'). WhatsApp msg -> write REAL warm message text (no placeholders). Casual chat only -> steps=[]."
    )
    user_payload = (
        ("Earlier context (already done, DO NOT repeat):\n" + "\n".join(recent) + "\n\n" if recent else "")
        + f"NEW USER MESSAGE: {user_text}"
    )
    return [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_payload}]


def _short_concise_reply(tool_name: str, res: dict[str, Any], owner: str) -> str | None:
    """Keep simple action confirmations crisp and natural for fast TTS."""
    msg = str(res.get("message") or "").strip()
    if tool_name == "open_app" and res.get("ok"):
        return msg or f"Done, {owner}."
    if tool_name == "youtube_control" and res.get("ok"):
        short_map = {
            "pause": "Paused, boss.",
            "resume": "Resuming, boss.",
            "fullscreen": "Full screen, boss.",
            "exit_fullscreen": "Exiting full screen.",
            "next": msg or "Skipped, boss.",
            "mute": "Muted, boss.",
            "unmute": "Unmuted, boss.",
        }
        return short_map.get(str(res.get("action") or ""), msg)
    if tool_name == "set_volume" and res.get("ok"):
        return msg or f"Volume set to {res.get('level')}%, {owner}."
    if tool_name in (
        "youtube_play_latest", "youtube_play_search", "youtube_subscriptions",
        "netflix_find", "whatsapp_draft", "open_search_result",
        "open_project_vscode", "close_app", "delete_file",
    ) and msg:
        return msg
    return None


def _format_tool_results_for_reply(steps_log: list[dict[str, Any]]) -> str:
    parts = []
    for i, s in enumerate(steps_log, 1):
        clean_res = dict(s["result"])
        if "sources" in clean_res and isinstance(clean_res["sources"], list):
            clean_res["sources"] = [
                {"title": src.get("title", ""), "snippet": src.get("snippet", "")[:140]}
                for src in clean_res["sources"][:4]
            ]
        if "text" in clean_res and isinstance(clean_res["text"], str):
            clean_res["text"] = clean_res["text"][:1600]
        parts.append(f"{s['tool']}: {json.dumps(clean_res, ensure_ascii=False)}")
    return "\n".join(parts)


def run_intelligent_turn(
    user_text: str,
    session_id: str = "default",
    use_web: bool | None = None,
    provider_override: str = "",
    on_stage: Callable[[str], None] | None = None,
    on_sentence: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Low-latency JARVIS 2.0 turn with optional streaming sentence callback & stage hooks."""
    t_total = time.monotonic()
    settings = load_settings()
    owner = settings.get("owner_title", "Boss")
    ollama_model = settings.get("ollama_model", "llama3.1:8b")
    preferred = (provider_override or settings.get("provider") or "auto").lower()

    memory_db.record_command_usage(user_text)
    memory_db.add_message(session_id, "user", user_text)

    # 0. Explicit conversation control commands (<1 ms)
    ctrl = detect_conversation_control(user_text)
    if ctrl is not None:
        if ctrl == "repeat":
            msgs = memory_db.get_messages(session_id, limit=8)
            prev = next((m["content"] for m in reversed(msgs) if m["role"] == "assistant"), f"Nothing to repeat yet, {owner}.")
            reply = prev
        elif ctrl == "clear_conversation":
            memory_db.clear_messages(session_id)
            reply = f"Conversation cleared, {owner}."
        elif ctrl == "wake_up":
            reply = f"Yes, {owner}."
        elif ctrl == "sleep":
            reply = f"Going to sleep, {owner}. Call me anytime."
        elif ctrl == "pause_listening":
            reply = f"Listening paused, {owner}."
        elif ctrl == "resume_listening":
            reply = f"Back online, {owner}."
        else:  # stop_talking
            reply = ""
        if reply:
            if on_sentence:
                on_sentence(reply)
            msg = memory_db.add_message(session_id, "assistant", reply, provider="control")
        else:
            msg = None
        return {
            "reply": reply,
            "control": ctrl,
            "provider": "control",
            "sources": [],
            "message": msg,
            "verified": True,
            "plan": [],
            "timings": {"plan_ms": 0, "tool_ms": 0, "synth_ms": 0, "total_ms": round((time.monotonic() - t_total) * 1000)},
        }

    # 1. Explicit spoken approval/cancellation of pending confirmation
    conf_hit = _maybe_handle_pending_confirmation(user_text, owner)
    if conf_hit is not None:
        if on_sentence:
            on_sentence(conf_hit["reply"])
        msg = memory_db.add_message(session_id, "assistant", conf_hit["reply"], provider=conf_hit["provider"])
        return {
            "reply": conf_hit["reply"],
            "provider": conf_hit["provider"],
            "sources": [],
            "message": msg,
            "verified": conf_hit["verified"],
            "plan": [],
            "timings": {"plan_ms": 0, "tool_ms": 0, "synth_ms": 0, "total_ms": round((time.monotonic() - t_total) * 1000)},
        }

    # 2. Compact LLM Intent & Tool Planning
    t_plan = time.monotonic()
    history = memory_db.get_messages(session_id, limit=8)[:-1]
    ctx = browser_ctrl.get_context()
    plan, plan_provider = _call_llm_json(_build_planner_prompt(user_text, history, ctx, owner), ollama_model, provider_pref=preferred)
    plan_ms = round((time.monotonic() - t_plan) * 1000)

    steps: list[dict[str, Any]] = []
    if isinstance(plan, dict) and isinstance(plan.get("steps"), list):
        steps = [s for s in plan["steps"] if isinstance(s, dict) and tool_registry.get_tool(str(s.get("tool") or ""))][:MAX_PLAN_STEPS]
    if use_web is True and not any(s.get("tool") in ("web_search", "web_news") for s in steps):
        steps.insert(0, {"tool": "web_search", "args": {"query": user_text}})

    # 3. Pure conversational turn — stream sentences right to TTS!
    if not steps:
        t_synth = time.monotonic()
        now = datetime.datetime.now().astimezone()
        recalled = memory_db.recall_relevant_memories(user_text, limit=4)
        mem_block = (
            "Memory: " + "; ".join(f"{m['title'] or m['category']}: {m['content'][:80]}" for m in recalled)
            if recalled
            else ""
        )
        sys_msg = (
            f"You are JARVIS, concise, warm, witty like Iron Man's assistant. Call user {owner}. "
            f"Time: {now.strftime('%a %b %d, %Y %I:%M %p')}. "
            "Reply in 1-2 short natural sentences (no markdown). Never fake actions you didn't run. Match user's language."
            + (f" {mem_block}" if mem_block else "")
        )
        convo: list[dict[str, str]] = [{"role": "system", "content": sys_msg}]
        for h in history[-6:]:
            if h["role"] in ("user", "assistant"):
                convo.append({"role": h["role"], "content": h["content"][:220]})
        convo.append({"role": "user", "content": user_text})

        reply_text, used = _call_llm_text(convo, ollama_model, provider_pref=preferred, on_sentence=on_sentence)
        if not reply_text:
            direct = str((plan or {}).get("direct_reply") or "").strip() if isinstance(plan, dict) else ""
            reply_text = direct or f"I'm having trouble connecting to my AI engine right now, {owner}."
            used = plan_provider if direct else "offline-fallback"
            if on_sentence and reply_text:
                on_sentence(reply_text)
        synth_ms = round((time.monotonic() - t_synth) * 1000)
        msg = memory_db.add_message(session_id, "assistant", reply_text, provider=used)
        return {
            "reply": reply_text,
            "provider": used,
            "sources": [],
            "message": msg,
            "plan": [],
            "verified": True,
            "timings": {"plan_ms": plan_ms, "tool_ms": 0, "synth_ms": synth_ms, "total_ms": round((time.monotonic() - t_total) * 1000)},
        }

    # 4. Execute planned tools sequentially with caching & verification
    if on_stage:
        on_stage("EXECUTING")
    t_tool = time.monotonic()
    steps_log: list[dict[str, Any]] = []
    sources: list[dict[str, str]] = []
    confirmation_obj: dict[str, Any] | None = None
    all_ok = True

    for step in steps:
        tool_name = str(step.get("tool") or "")
        args = step.get("args") if isinstance(step.get("args"), dict) else {}
        spec = tool_registry.get_tool(tool_name)
        if spec is None:
            continue
        if tool_name == "whatsapp_draft":
            draft_msg = str(args.get("message") or "").strip()
            recipient = str(args.get("recipient") or "friend").strip()
            if not draft_msg or ("<" in draft_msg and ">" in draft_msg) or re.match(r"^(?:compose|write|draft|insert|your message)\b", draft_msg, re.IGNORECASE):
                composed, _ = _call_llm_text(
                    [
                        {"role": "system", "content": "Write ONLY the exact short warm WhatsApp message requested. No quotes, no placeholders."},
                        {"role": "user", "content": f"To: {recipient}. Request: {user_text}"},
                    ],
                    ollama_model,
                    provider_pref=preferred,
                )
                if composed:
                    args = {**args, "message": composed.strip().strip('"')}
        cached = _cache_get(tool_name, args)
        if cached is not None:
            res = cached
        else:
            try:
                res = spec.handler(args)
            except Exception as exc:
                res = {"ok": False, "verified": False, "error": str(exc)}
            _cache_put(tool_name, args, res)

        memory_db.log_activity(f"tool:{tool_name}", json.dumps(args, ensure_ascii=False)[:160], "ok" if res.get("ok") else "error", str(res.get("message") or res.get("error") or "")[:160])
        steps_log.append({"tool": tool_name, "args": args, "result": res})
        if isinstance(res.get("sources"), list):
            sources.extend(res["sources"])
        if res.get("confirmation"):
            confirmation_obj = res["confirmation"]
            break
        if res.get("needs_login") or res.get("ambiguous"):
            all_ok = False
            break
        if not res.get("ok"):
            all_ok = False
    tool_ms = round((time.monotonic() - t_tool) * 1000)

    # 5. Zero extra LLM call for crisp single-action verified confirmations!
    if len(steps_log) == 1:
        short_reply = _short_concise_reply(steps_log[0]["tool"], steps_log[0]["result"], owner)
        if short_reply:
            if on_sentence:
                on_sentence(short_reply)
            used_lbl = f"agent:{steps_log[0]['tool']}"
            msg = memory_db.add_message(session_id, "assistant", short_reply, provider=used_lbl, sources=sources[:6])
            out: dict[str, Any] = {
                "reply": short_reply,
                "provider": used_lbl,
                "sources": sources[:6],
                "message": msg,
                "plan": [{"tool": s["tool"], "args": s["args"], "ok": bool(s["result"].get("ok")), "verified": bool(s["result"].get("verified"))} for s in steps_log],
                "verified": bool(steps_log[0]["result"].get("verified", steps_log[0]["result"].get("ok"))),
                "timings": {"plan_ms": plan_ms, "tool_ms": tool_ms, "synth_ms": 0, "total_ms": round((time.monotonic() - t_total) * 1000)},
            }
            if confirmation_obj:
                out["confirmation"] = confirmation_obj
            return out

    # 6. Stream grounded synthesis for info / multi-step tasks
    t_synth = time.monotonic()
    tool_summary = _format_tool_results_for_reply(steps_log)
    synth_sys = (
        f"You are JARVIS speaking concisely to {owner} (1-2 short natural sentences, no markdown). "
        "Report ONLY facts from the results. Never say 'ok=false', 'tool', 'API', or 'JSON'. "
        "If sign-in is needed or nothing was found, explain calmly."
    )
    reply_text, _ = _call_llm_text(
        [{"role": "system", "content": synth_sys}, {"role": "user", "content": f"{owner}: {user_text}\nResults:\n{tool_summary}"}],
        ollama_model,
        provider_pref=preferred,
        on_sentence=on_sentence,
    )
    if not reply_text:
        msgs = [str(s["result"].get("message") or "") for s in steps_log if s["result"].get("message")]
        reply_text = " ".join(msgs).strip() or f"Done, {owner}."
        if on_sentence:
            on_sentence(reply_text)
    synth_ms = round((time.monotonic() - t_synth) * 1000)

    used_label = f"agent:{'+'.join(s['tool'] for s in steps_log)}"
    msg = memory_db.add_message(session_id, "assistant", reply_text, provider=used_label, sources=sources[:6])
    out = {
        "reply": reply_text,
        "provider": used_label,
        "sources": sources[:6],
        "message": msg,
        "plan": [{"tool": s["tool"], "args": s["args"], "ok": bool(s["result"].get("ok")), "verified": bool(s["result"].get("verified"))} for s in steps_log],
        "verified": all_ok,
        "timings": {"plan_ms": plan_ms, "tool_ms": tool_ms, "synth_ms": synth_ms, "total_ms": round((time.monotonic() - t_total) * 1000)},
    }
    if confirmation_obj:
        out["confirmation"] = confirmation_obj
    return out
