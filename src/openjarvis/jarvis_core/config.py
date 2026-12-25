"""Configuration & security defaults for JARVIS Core.

Never stores or returns secret API key values — only boolean presence checks.
Reads credentials from environment variables (and Windows User registry on
Windows when a background service starts without refreshed env).
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
from typing import Any

HOME = pathlib.Path.home()
OJ_DIR = HOME / ".openjarvis"
SETTINGS_FILE = OJ_DIR / "jarvis_settings.json"
MEMORY_DB_PATH = OJ_DIR / "jarvis_memory.db"
SCREENSHOT_DIR = OJ_DIR / "screenshots"

# Authorized directories for file search/read/create/organize operations.
# Users can add more in Settings, never system roots (Windows/System32/etc.).
DEFAULT_AUTHORIZED_DIRS: list[pathlib.Path] = [
    HOME / "Documents",
    HOME / "Downloads",
    HOME / "Desktop",
    HOME / "OneDrive" / "Desktop",
    HOME / "OneDrive" / "Documents",
    HOME / "Pictures",
    OJ_DIR,
]

# Read-only allow-listed terminal commands (no arbitrary AI shell execution).
ALLOWED_TERMINAL_COMMANDS: dict[str, list[str]] = {
    "system_info": ["systeminfo"],
    "disk_usage": ["powershell", "-NoProfile", "-Command", "Get-PSDrive -PSProvider FileSystem | Format-Table -AutoSize"],
    "ip_info": ["ipconfig"],
    "process_top": ["powershell", "-NoProfile", "-Command", "Get-Process | Sort-Object CPU -Descending | Select-Object -First 10 Name,Id,CPU,WorkingSet | Format-Table -AutoSize"],
    "uptime": ["powershell", "-NoProfile", "-Command", "(Get-Date) - (Get-CimInstance Win32_OperatingSystem).LastBootUpTime | Select-Object Days,Hours,Minutes | Format-List"],
    "battery": ["powershell", "-NoProfile", "-Command", "Get-CimInstance Win32_Battery | Select-Object EstimatedChargeRemaining,BatteryStatus | Format-List"],
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "owner_title": "Boss",
    "provider": "auto",  # "auto" | "ollama" | "openai" | "gemini"
    "ollama_model": "llama3.1:8b",
    "openai_model": "gpt-4o-mini",
    "gemini_model": "gemini-2.5-flash",
    "vision_model": "moondream:latest",
    "voice_id": "nPczCjzI2devNBz1zQrb",  # Brian
    "tts_enabled": True,
    "tts_speed": 1.08,
    "continuous_listening": False,
    "conversation_mode_enabled": True,
    "inactivity_timeout_sec": 45,
    "wake_sensitivity": 0.35,
    "vad_sensitivity": 1.0,
    "silence_end_sec": 0.85,
    "stt_language": "en",  # "en" | "hi" | "auto"
    "voice_interrupt_enabled": True,
    "wake_mic": "auto",
    "speak_replies": True,
    "authorized_dirs": [str(p) for p in DEFAULT_AUTHORIZED_DIRS if p.exists()],
}


def get_secret(name: str) -> str:
    """Read a secret from env (or HKCU\\Environment on Windows). Never log it."""
    val = os.environ.get(name, "").strip()
    if val:
        return val
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as k:
                reg_val, _ = winreg.QueryValueEx(k, name)
                return str(reg_val or "").strip()
        except Exception:
            return ""
    return ""


def get_provider_key_status() -> dict[str, bool]:
    """Return ONLY whether keys are configured — never return key values."""
    return {
        "elevenlabs": bool(get_secret("ELEVENLABS_API_KEY")),
        "openai": bool(get_secret("OPENAI_API_KEY")),
        "gemini": bool(get_secret("GEMINI_API_KEY") or get_secret("GOOGLE_API_KEY")),
        "google_oauth": (OJ_DIR / "connectors" / "google.json").exists(),
    }


def load_settings() -> dict[str, Any]:
    OJ_DIR.mkdir(parents=True, exist_ok=True)
    merged = dict(DEFAULT_SETTINGS)
    if SETTINGS_FILE.exists():
        try:
            raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged.update(raw)
        except Exception:
            pass
    return merged


def save_settings(updates: dict[str, Any]) -> dict[str, Any]:
    allowed_keys = set(DEFAULT_SETTINGS.keys())
    current = load_settings()
    for k, v in updates.items():
        if k in allowed_keys:
            current[k] = v
    OJ_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(current, indent=2), encoding="utf-8")
    return current


def get_authorized_dirs() -> list[pathlib.Path]:
    settings = load_settings()
    dirs: list[pathlib.Path] = []
    for raw in settings.get("authorized_dirs", []):
        try:
            p = pathlib.Path(raw).expanduser().resolve()
            if p.exists() and p.is_dir():
                dirs.append(p)
        except Exception:
            continue
    if not dirs:
        for p in DEFAULT_AUTHORIZED_DIRS:
            if p.exists():
                dirs.append(p.resolve())
    return dirs


def is_path_authorized(target: str | pathlib.Path) -> tuple[bool, pathlib.Path | None]:
    """Prevent path traversal and restrict file ops to authorized directories."""
    try:
        resolved = pathlib.Path(target).expanduser().resolve()
    except Exception:
        return False, None
    # Hard block system dirs even if somehow listed
    low = str(resolved).lower()
    for blocked in (r"c:\windows", r"c:\program files", r"c:\programdata", r"\.ssh", r"\.aws"):
        if blocked in low:
            return False, resolved
    for root in get_authorized_dirs():
        try:
            resolved.relative_to(root)
            return True, resolved
        except ValueError:
            continue
    return False, resolved


def read_persona_context() -> str:
    parts: list[str] = []
    for fname in ("SOUL.md", "USER.md", "MEMORY.md"):
        p = OJ_DIR / fname
        if p.exists():
            try:
                content = p.read_text(encoding="utf-8").strip()
                if content:
                    parts.append(content)
            except Exception:
                pass
    return "\n\n".join(parts)
