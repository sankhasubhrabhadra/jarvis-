"""FastAPI router for JARVIS Core Command Center (``/api/jarvis/*``)."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from openjarvis.jarvis_core import ai_brain, automation, config, memory_db, vision, voice, web_intel
from openjarvis.jarvis_core.wake_engine import wake_manager

router = APIRouter(prefix="/api/jarvis", tags=["jarvis-core"])


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------
class ChatRequest(BaseModel):
    message: str
    session_id: str = "default"
    use_web: bool | None = None
    provider: str = ""


class MemoryCreateRequest(BaseModel):
    content: str
    category: str = "fact"
    title: str = ""
    importance: int = 3


class MemoryUpdateRequest(BaseModel):
    content: str | None = None
    category: str | None = None
    title: str | None = None
    importance: int | None = None


class OpenAppRequest(BaseModel):
    target: str


class VolumeRequest(BaseModel):
    level: int | None = None
    delta: int | None = None
    mute: bool | None = None


class FileSearchRequest(BaseModel):
    query: str
    limit: int = 25


class FileReadRequest(BaseModel):
    path: str


class FileCreateRequest(BaseModel):
    path: str
    content: str


class FileDeleteRequest(BaseModel):
    path: str


class TerminalCommandRequest(BaseModel):
    command_id: str


class ConfirmRequest(BaseModel):
    token: str
    approve: bool


class WebSearchRequest(BaseModel):
    query: str
    max_results: int = 5


class ScreenshotRequest(BaseModel):
    prompt: str = "Describe what is currently on my screen and highlight anything important."


class TTSRequest(BaseModel):
    text: str
    voice_id: str = ""


class SettingsUpdateRequest(BaseModel):
    updates: dict[str, Any]


# ---------------------------------------------------------------------------
# Health / Status / Settings
# ---------------------------------------------------------------------------
@router.get("/status")
async def get_status() -> dict[str, Any]:
    metrics = await asyncio.to_thread(automation.get_system_metrics)
    return {
        "ok": True,
        "system": metrics,
        "settings": config.load_settings(),
        "keys": config.get_provider_key_status(),
        "voice": voice.voice_daemon_status(),
        "web": web_intel.web_status(),
        "allowed_commands": sorted(config.ALLOWED_TERMINAL_COMMANDS.keys()),
        "known_apps": sorted(automation.KNOWN_APPS.keys()),
        "known_websites": sorted(automation.KNOWN_WEBSITES.keys()),
        "pending_confirmations": memory_db.list_confirmations(),
    }


@router.get("/system")
async def get_system() -> dict[str, Any]:
    return await asyncio.to_thread(automation.get_system_metrics)


@router.get("/settings")
async def get_settings() -> dict[str, Any]:
    return {
        "settings": config.load_settings(),
        "keys": config.get_provider_key_status(),
        "authorized_dirs": [str(p) for p in config.get_authorized_dirs()],
    }


@router.put("/settings")
async def update_settings(req: SettingsUpdateRequest) -> dict[str, Any]:
    saved = config.save_settings(req.updates)
    memory_db.log_activity("settings_update", ",".join(sorted(req.updates.keys())), "ok")
    return {"ok": True, "settings": saved}


# ---------------------------------------------------------------------------
# AI Brain & Conversations
# ---------------------------------------------------------------------------
@router.post("/chat")
async def chat(req: ChatRequest) -> dict[str, Any]:
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")
    return await asyncio.to_thread(
        ai_brain.chat_reply,
        req.message.strip(),
        req.session_id,
        req.use_web,
        req.provider,
    )


@router.get("/conversations/{session_id}")
async def get_conversation(session_id: str = "default", limit: int = 50) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "messages": memory_db.get_messages(session_id, limit=limit),
    }


@router.delete("/conversations/{session_id}")
async def clear_conversation(session_id: str = "default") -> dict[str, Any]:
    removed = memory_db.clear_messages(session_id)
    return {"ok": True, "removed": removed}


# ---------------------------------------------------------------------------
# Long-Term Memory CRUD
# ---------------------------------------------------------------------------
@router.get("/memories")
async def list_memories(category: str = "", q: str = "", limit: int = 100) -> dict[str, Any]:
    return {
        "memories": memory_db.list_memories(category=category, query=q, limit=limit),
        "top_commands": memory_db.top_commands(limit=8),
    }


@router.post("/memories")
async def create_memory(req: MemoryCreateRequest) -> dict[str, Any]:
    if not req.content.strip():
        raise HTTPException(status_code=400, detail="Memory content cannot be empty.")
    item = memory_db.add_memory(req.content, category=req.category, title=req.title, importance=req.importance)
    memory_db.log_activity("memory_add", req.title or req.category, "ok")
    return {"ok": True, "memory": item}


@router.put("/memories/{mem_id}")
async def edit_memory(mem_id: int, req: MemoryUpdateRequest) -> dict[str, Any]:
    updated = memory_db.update_memory(
        mem_id, content=req.content, category=req.category, title=req.title, importance=req.importance
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Memory not found.")
    memory_db.log_activity("memory_edit", str(mem_id), "ok")
    return {"ok": True, "memory": updated}


@router.delete("/memories/{mem_id}")
async def remove_memory(mem_id: int) -> dict[str, Any]:
    deleted = memory_db.delete_memory(mem_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Memory not found.")
    memory_db.log_activity("memory_delete", str(mem_id), "ok")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Windows Automation & Activity Log & Confirmations
# ---------------------------------------------------------------------------
@router.post("/automation/open")
async def open_app(req: OpenAppRequest) -> dict[str, Any]:
    return await asyncio.to_thread(automation.open_app_or_site, req.target)


@router.post("/automation/close")
async def close_app(req: OpenAppRequest) -> dict[str, Any]:
    return automation.request_close_app(req.target)


@router.post("/automation/volume")
async def set_volume(req: VolumeRequest) -> dict[str, Any]:
    return await asyncio.to_thread(automation.set_volume, req.level, req.delta, req.mute)


@router.post("/automation/files/search")
async def file_search(req: FileSearchRequest) -> dict[str, Any]:
    return await asyncio.to_thread(automation.search_files, req.query, req.limit)


@router.post("/automation/files/read")
async def file_read(req: FileReadRequest) -> dict[str, Any]:
    return await asyncio.to_thread(automation.read_authorized_file, req.path)


@router.post("/automation/files/create")
async def file_create(req: FileCreateRequest) -> dict[str, Any]:
    return await asyncio.to_thread(automation.create_authorized_file, req.path, req.content)


@router.post("/automation/files/delete")
async def file_delete(req: FileDeleteRequest) -> dict[str, Any]:
    return automation.request_delete_file(req.path)


@router.post("/automation/command")
async def run_command(req: TerminalCommandRequest) -> dict[str, Any]:
    return await asyncio.to_thread(automation.run_allowlisted_command, req.command_id)


@router.get("/activity")
async def activity(limit: int = 50) -> dict[str, Any]:
    return {"activity": memory_db.get_activity_log(limit=limit)}


@router.get("/confirmations")
async def confirmations() -> dict[str, Any]:
    return {"confirmations": memory_db.list_confirmations()}


@router.post("/confirm")
async def confirm(req: ConfirmRequest) -> dict[str, Any]:
    return await asyncio.to_thread(automation.execute_confirmation, req.token, req.approve)


# ---------------------------------------------------------------------------
# Web Intelligence
# ---------------------------------------------------------------------------
@router.post("/web/search")
async def web_search(req: WebSearchRequest) -> dict[str, Any]:
    sources = await asyncio.to_thread(web_intel.search_web, req.query, req.max_results)
    memory_db.log_activity("web_search", req.query, "ok", f"{len(sources)} results")
    return {"ok": True, "query": req.query, "sources": sources}


# ---------------------------------------------------------------------------
# Computer Vision (Explicit user trigger only!)
# ---------------------------------------------------------------------------
@router.post("/vision/screenshot")
async def vision_screenshot(req: ScreenshotRequest) -> dict[str, Any]:
    return await asyncio.to_thread(vision.analyze_screenshot, req.prompt)


@router.post("/vision/analyze")
async def vision_analyze(
    file: UploadFile = File(...),
    prompt: str = Form("Describe clearly what you see in this image."),
) -> dict[str, Any]:
    data = await file.read()
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Image too large (max 15 MB).")
    return await asyncio.to_thread(vision.analyze_image_bytes, data, prompt)


# ---------------------------------------------------------------------------
# Voice API (STT / TTS / Desktop daemon trigger)
# ---------------------------------------------------------------------------
@router.post("/voice/stt")
async def voice_stt(file: UploadFile = File(...)) -> dict[str, Any]:
    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio upload.")
    return await asyncio.to_thread(
        voice.transcribe_audio_bytes,
        audio_bytes,
        file.filename or "audio.webm",
        file.content_type or "audio/webm",
    )


@router.post("/voice/tts")
async def voice_tts(req: TTSRequest) -> Response:
    out = await asyncio.to_thread(voice.synthesize_speech, req.text, req.voice_id)
    if out is None:
        raise HTTPException(status_code=503, detail="ElevenLabs TTS unavailable or key missing.")
    audio_bytes, mime_type = out
    return Response(content=audio_bytes, media_type=mime_type)


@router.post("/voice/trigger-daemon")
async def voice_trigger() -> dict[str, Any]:
    return await asyncio.to_thread(voice.trigger_voice_daemon)


# ---------------------------------------------------------------------------
# Always-On Local Wake-Word Engine (openWakeWord hey_jarvis ONNX + WebSocket)
# ---------------------------------------------------------------------------
@router.get("/wake/status")
async def wake_status() -> dict[str, Any]:
    return wake_manager.snapshot()


@router.post("/wake/start")
async def wake_start() -> dict[str, Any]:
    return wake_manager.start()


@router.post("/wake/stop")
async def wake_stop() -> dict[str, Any]:
    return await asyncio.to_thread(wake_manager.stop)


@router.post("/wake/pause")
async def wake_pause() -> dict[str, Any]:
    return wake_manager.pause()


@router.post("/wake/resume")
async def wake_resume() -> dict[str, Any]:
    return wake_manager.resume()


@router.post("/wake/conversation")
async def wake_enter_conversation() -> dict[str, Any]:
    return wake_manager.enter_conversation()


@router.post("/wake/sleep")
async def wake_sleep() -> dict[str, Any]:
    return wake_manager.sleep_to_standby()


@router.post("/wake/stop-talking")
async def wake_stop_talking() -> dict[str, Any]:
    return wake_manager.stop_talking()


@router.get("/wake/mics")
async def wake_mics() -> dict[str, Any]:
    from openjarvis.jarvis_core.wake_engine import list_input_mics

    return {
        "mics": list_input_mics(),
        "selected": wake_manager.mic_preference,
        "active": wake_manager.mic_name,
    }


@router.post("/wake/mic")
async def wake_set_mic(payload: dict[str, Any]) -> dict[str, Any]:
    mic_pref = str(payload.get("mic") or "auto").strip()
    return wake_manager.set_mic_preference(mic_pref)


@router.get("/tools")
async def list_tools() -> dict[str, Any]:
    from openjarvis.jarvis_core import tool_registry

    return {"tools": tool_registry.list_tools_metadata()}


@router.get("/context")
async def get_browser_context() -> dict[str, Any]:
    from openjarvis.jarvis_core.browser_ctrl import browser_ctrl

    return {"context": browser_ctrl.get_context()}


@router.websocket("/ws/wake")
async def ws_wake(websocket: WebSocket) -> None:
    await websocket.accept()
    loop = asyncio.get_running_loop()
    q = wake_manager.subscribe(loop)
    try:
        # Push initial real snapshot immediately
        await websocket.send_json(wake_manager.snapshot())
        while True:
            event = await q.get()
            await websocket.send_json(event)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        wake_manager.unsubscribe(loop, q)
