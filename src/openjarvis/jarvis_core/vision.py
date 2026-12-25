"""Explicit Computer Vision module for JARVIS Core.

Uses local Ollama vision model (``moondream:latest``) so screenshots and images
stay private and free on your laptop.

PRIVACY: Never runs background screen or camera monitoring. Screenshots and
image analysis ONLY happen when explicitly triggered by the user.
"""

from __future__ import annotations

import base64
import datetime
import io
import pathlib
from typing import Any

import httpx
try:
    from PIL import Image
except ImportError:
    Image = None  # type: ignore[assignment]

from openjarvis.jarvis_core.config import SCREENSHOT_DIR, load_settings
from openjarvis.jarvis_core.memory_db import log_activity

OLLAMA_GENERATE_URL = "http://127.0.0.1:11434/api/generate"


def capture_screenshot(save_to_disk: bool = True) -> dict[str, Any]:
    """Capture a single screenshot explicitly requested by the user."""
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    img = None
    last_err = ""

    try:
        import mss

        cls = getattr(mss, "MSS", mss.mss)
        with cls() as sct:
            monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            raw = sct.grab(monitor)
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    except Exception as e:
        last_err = f"mss: {e}"

    if img is None:
        try:
            from PIL import ImageGrab

            img = ImageGrab.grab().convert("RGB")
        except Exception as e:
            last_err = f"{last_err}; ImageGrab: {e}" if last_err else f"ImageGrab: {e}"

    if img is None:
        log_activity("screenshot", "desktop", "error", last_err[:200])
        return {"ok": False, "error": f"Screen capture unavailable ({last_err}). Unlock desktop or upload an image file instead."}

    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = SCREENSHOT_DIR / f"screenshot_{ts}.png"
    if save_to_disk:
        img.save(str(out_path), format="PNG")

    thumb = img.copy()
    thumb.thumbnail((1280, 720))
    buf = io.BytesIO()
    thumb.save(buf, format="JPEG", quality=82)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    log_activity("screenshot", str(out_path), "ok", f"{img.width}x{img.height}")
    return {
        "ok": True,
        "path": str(out_path) if save_to_disk else "",
        "width": img.width,
        "height": img.height,
        "image_base64": b64,
        "mime_type": "image/jpeg",
    }


def analyze_image_bytes(
    image_bytes: bytes,
    prompt: str = "Describe clearly what you see in this image and highlight anything important.",
    model: str = "",
) -> dict[str, Any]:
    """Analyze an image or screenshot locally via Ollama vision (moondream:latest)."""
    settings = load_settings()
    vision_model = model or settings.get("vision_model", "moondream:latest")

    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    img.thumbnail((1024, 1024))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    try:
        r = httpx.post(
            "http://127.0.0.1:11434/api/chat",
            json={
                "model": vision_model,
                "messages": [
                    {
                        "role": "user",
                        "content": prompt.strip() or "Describe what is visible in this image.",
                        "images": [b64],
                    }
                ],
                "stream": False,
            },
            timeout=90.0,
        )
        r.raise_for_status()
        text = ((r.json().get("message") or {}).get("content") or "").strip()
        log_activity("vision_analyze", vision_model, "ok", prompt[:120])
        return {
            "ok": True,
            "model": vision_model,
            "analysis": text or "I couldn't extract a description from this image.",
            "image_base64": b64,
            "mime_type": "image/jpeg",
        }
    except Exception as e:
        log_activity("vision_analyze", vision_model, "error", str(e))
        return {
            "ok": False,
            "model": vision_model,
            "analysis": f"Local vision model ({vision_model}) is unavailable right now: {type(e).__name__}. Make sure Ollama is running.",
            "error": str(e),
        }


def analyze_screenshot(prompt: str = "Describe what is currently on my screen and summarize any key text or apps open.") -> dict[str, Any]:
    shot = capture_screenshot(save_to_disk=True)
    if not shot.get("ok"):
        return {
            "ok": False,
            "model": "none",
            "analysis": shot.get("error", "Could not capture screenshot."),
            "error": shot.get("error", ""),
        }
    img_bytes = base64.b64decode(shot["image_base64"])
    result = analyze_image_bytes(img_bytes, prompt=prompt)
    result["screenshot_path"] = shot["path"]
    result["width"] = shot["width"]
    result["height"] = shot["height"]
    return result
