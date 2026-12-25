"""Safe Windows 11 computer automation & live system telemetry for JARVIS Core.

Security rules enforced in code:
- All file operations restricted to authorized directories (no traversal, no system dirs).
- Sensitive actions (delete file, close app) require an explicit confirmation token.
- Terminal execution restricted strictly to read-only allow-listed command IDs.
- Every operation is recorded in ``activity_log``.
"""

from __future__ import annotations

import datetime
import os
import pathlib
import platform
import shutil
import subprocess
import sys
import urllib.parse
from typing import Any

try:
    import psutil
except ImportError:
    psutil = None  # type: ignore[assignment]

from openjarvis.jarvis_core.config import (
    ALLOWED_TERMINAL_COMMANDS,
    get_authorized_dirs,
    is_path_authorized,
)
from openjarvis.jarvis_core.memory_db import (
    create_confirmation,
    log_activity,
    pop_confirmation,
)

# Verified installed apps on Windows (AppUserModelIDs + safe shell launchers)
KNOWN_APPS: dict[str, dict[str, str]] = {
    "netflix": {"type": "uwp", "target": "4DF9E0F8.Netflix_mcm4njqhnhss8!Netflix.App", "proc": "Netflix.exe"},
    "spotify": {"type": "uwp", "target": "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify", "proc": "Spotify.exe"},
    "whatsapp": {"type": "uwp", "target": "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App", "proc": "WhatsApp.exe"},
    "calculator": {"type": "uwp", "target": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App", "proc": "CalculatorApp.exe"},
    "notepad": {"type": "uwp", "target": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App", "proc": "Notepad.exe"},
    "chrome": {"type": "exe", "target": "chrome", "proc": "chrome.exe"},
    "vscode": {"type": "exe", "target": "code", "proc": "Code.exe"},
    "explorer": {"type": "exe", "target": "explorer.exe", "proc": "explorer.exe"},
    "terminal": {"type": "exe", "target": "wt.exe", "proc": "WindowsTerminal.exe"},
}

KNOWN_WEBSITES: dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "calendar": "https://calendar.google.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
    "netflix_web": "https://www.netflix.com",
}


# ---------------------------------------------------------------------------
# Live system monitoring
# ---------------------------------------------------------------------------
def get_system_metrics() -> dict[str, Any]:
    cpu_percent = psutil.cpu_percent(interval=0.1)
    vm = psutil.virtual_memory()
    disk = psutil.disk_usage("C:\\" if sys.platform == "win32" else "/")
    boot = datetime.datetime.fromtimestamp(psutil.boot_time())
    uptime = datetime.datetime.now() - boot
    hours, rem = divmod(int(uptime.total_seconds()), 3600)
    minutes = rem // 60

    battery_info = None
    try:
        bat = psutil.sensors_battery()
        if bat is not None:
            battery_info = {
                "percent": round(bat.percent),
                "plugged": bool(bat.power_plugged),
            }
    except Exception:
        pass

    gpu_info = None
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL,
            timeout=2,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        ).strip()
        if out:
            parts = [p.strip() for p in out.splitlines()[0].split(",")]
            if len(parts) >= 4:
                gpu_info = {
                    "name": parts[0],
                    "util_percent": float(parts[1]),
                    "mem_used_mb": float(parts[2]),
                    "mem_total_mb": float(parts[3]),
                }
    except Exception:
        pass

    vol_info = get_volume()

    return {
        "os": f"{platform.system()} {platform.release()}",
        "cpu_percent": round(cpu_percent, 1),
        "cpu_cores": psutil.cpu_count(logical=True) or 0,
        "ram_percent": round(vm.percent, 1),
        "ram_used_gb": round(vm.used / (1024**3), 2),
        "ram_total_gb": round(vm.total / (1024**3), 2),
        "disk_percent": round(disk.percent, 1),
        "disk_free_gb": round(disk.free / (1024**3), 1),
        "disk_total_gb": round(disk.total / (1024**3), 1),
        "uptime": f"{hours}h {minutes}m",
        "battery": battery_info,
        "gpu": gpu_info,
        "volume": vol_info,
        "local_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------------------------------------------------------------------
# Volume control (Windows CoreAudio via pycaw)
# ---------------------------------------------------------------------------
def _get_volume_interface():
    from pycaw.pycaw import AudioUtilities

    devices = AudioUtilities.GetSpeakers()
    return devices.EndpointVolume


def get_volume() -> dict[str, Any]:
    if sys.platform != "win32":
        return {"level": None, "muted": None}
    try:
        import comtypes

        comtypes.CoInitialize()
        try:
            vol = _get_volume_interface()
            return {
                "level": round(vol.GetMasterVolumeLevelScalar() * 100),
                "muted": bool(vol.GetMute()),
            }
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return {"level": None, "muted": None}


def set_volume(level: int | None = None, delta: int | None = None, mute: bool | None = None) -> dict[str, Any]:
    if sys.platform != "win32":
        return {"ok": False, "error": "Volume control is Windows-only."}
    try:
        import comtypes

        comtypes.CoInitialize()
        try:
            vol = _get_volume_interface()
            cur = vol.GetMasterVolumeLevelScalar()
            if level is not None:
                target = max(0.0, min(1.0, float(level) / 100.0))
                vol.SetMasterVolumeLevelScalar(target, None)
            elif delta is not None:
                target = max(0.0, min(1.0, cur + float(delta) / 100.0))
                vol.SetMasterVolumeLevelScalar(target, None)
            if mute is not None:
                vol.SetMute(1 if mute else 0, None)
            final = {"level": round(vol.GetMasterVolumeLevelScalar() * 100), "muted": bool(vol.GetMute())}
            log_activity("volume", f"level={final['level']}% muted={final['muted']}", "ok")
            return {"ok": True, **final}
        finally:
            comtypes.CoUninitialize()
    except Exception as e:
        log_activity("volume", str(level or delta or mute), "error", str(e))
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------------------
# App & Website launching
# ---------------------------------------------------------------------------
def open_app_or_site(target: str) -> dict[str, Any]:
    key = target.lower().strip()
    if key in KNOWN_APPS:
        spec = KNOWN_APPS[key]
        try:
            if spec["type"] == "uwp":
                subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{spec['target']}"], shell=False)
            else:
                subprocess.Popen(["cmd", "/c", "start", "", spec["target"]], shell=False)
            log_activity("open_app", key, "ok")
            return {"ok": True, "message": f"Opening {key.title()}, Boss."}
        except Exception as e:
            log_activity("open_app", key, "error", str(e))
            return {"ok": False, "message": f"Failed to open {key}: {e}"}

    if key in KNOWN_WEBSITES:
        url = KNOWN_WEBSITES[key]
        os.startfile(url)
        log_activity("open_website", url, "ok")
        return {"ok": True, "message": f"Opening {key.replace('_', ' ').title()}, Boss."}

    # Only allow safe https:// or http:// URLs
    if key.startswith(("https://", "http://")):
        os.startfile(target.strip())
        log_activity("open_website", target.strip(), "ok")
        return {"ok": True, "message": f"Opening {target.strip()}, Boss."}

    return {"ok": False, "message": f"'{target}' is not in the approved apps list."}


def request_close_app(app_name: str) -> dict[str, Any]:
    key = app_name.lower().strip()
    spec = KNOWN_APPS.get(key)
    if not spec:
        return {"ok": False, "message": f"'{app_name}' is not a known app."}
    conf = create_confirmation(
        "close_app",
        {"app": key, "proc": spec["proc"]},
        f"Close running application '{key.title()}' ({spec['proc']})?",
    )
    return {"ok": True, "needs_confirmation": True, "confirmation": conf}


def open_search_in_browser(query: str) -> dict[str, Any]:
    url = "https://www.google.com/search?q=" + urllib.parse.quote_plus(query.strip())
    os.startfile(url)
    log_activity("browser_search", query.strip(), "ok")
    return {"ok": True, "message": f"Searching Google for '{query.strip()}', Boss.", "url": url}


# ---------------------------------------------------------------------------
# Authorized file operations
# ---------------------------------------------------------------------------
def search_files(query: str, limit: int = 25) -> dict[str, Any]:
    q = query.lower().strip()
    if not q:
        return {"ok": False, "files": [], "message": "Empty search query."}
    found: list[dict[str, Any]] = []
    for root in get_authorized_dirs():
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                # Skip noisy heavy directories
                dirnames[:] = [d for d in dirnames if d not in ("node_modules", ".git", ".venv", "__pycache__")]
                for name in filenames + dirnames:
                    if q in name.lower():
                        full = pathlib.Path(dirpath) / name
                        try:
                            stat = full.stat()
                            found.append(
                                {
                                    "name": name,
                                    "path": str(full),
                                    "is_dir": full.is_dir(),
                                    "size_bytes": stat.st_size if full.is_file() else 0,
                                }
                            )
                        except OSError:
                            continue
                        if len(found) >= limit:
                            log_activity("file_search", query, "ok", f"Found {len(found)} items")
                            return {"ok": True, "files": found}
        except OSError:
            continue
    log_activity("file_search", query, "ok", f"Found {len(found)} items")
    return {"ok": True, "files": found}


def read_authorized_file(path: str, max_chars: int = 8000) -> dict[str, Any]:
    ok, resolved = is_path_authorized(path)
    if not ok or resolved is None:
        log_activity("file_read", path, "denied", "Outside authorized directories")
        return {"ok": False, "error": "Access denied: path is outside authorized directories."}
    if not resolved.exists() or not resolved.is_file():
        return {"ok": False, "error": "File not found."}
    if resolved.suffix.lower() in (".env", ".pem", ".key", ".pfx"):
        return {"ok": False, "error": "Refusing to read sensitive credential file."}
    try:
        text = resolved.read_text(encoding="utf-8", errors="replace")[:max_chars]
        log_activity("file_read", str(resolved), "ok", f"{len(text)} chars")
        return {"ok": True, "path": str(resolved), "content": text}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def create_authorized_file(path: str, content: str) -> dict[str, Any]:
    ok, resolved = is_path_authorized(path)
    if not ok or resolved is None:
        log_activity("file_create", path, "denied", "Outside authorized directories")
        return {"ok": False, "error": "Access denied: path is outside authorized directories."}
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding="utf-8")
        log_activity("file_create", str(resolved), "ok", f"{len(content)} chars")
        return {"ok": True, "path": str(resolved), "message": f"Created {resolved.name}."}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def request_delete_file(path: str) -> dict[str, Any]:
    ok, resolved = is_path_authorized(path)
    if not ok or resolved is None:
        return {"ok": False, "error": "Access denied: path is outside authorized directories."}
    if not resolved.exists():
        return {"ok": False, "error": "Path does not exist."}
    conf = create_confirmation(
        "delete_file",
        {"path": str(resolved)},
        f"Permanently delete '{resolved.name}' at {resolved}?",
    )
    return {"ok": True, "needs_confirmation": True, "confirmation": conf}


def run_allowlisted_command(command_id: str) -> dict[str, Any]:
    cmd = ALLOWED_TERMINAL_COMMANDS.get(command_id)
    if not cmd:
        log_activity("terminal_cmd", command_id, "denied", "Not in allow-list")
        return {
            "ok": False,
            "error": f"Command '{command_id}' is not allowed. Allowed: {', '.join(sorted(ALLOWED_TERMINAL_COMMANDS))}",
        }
    try:
        out = subprocess.check_output(
            cmd,
            stderr=subprocess.STDOUT,
            timeout=15,
            text=True,
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )[:4000]
        log_activity("terminal_cmd", command_id, "ok")
        return {"ok": True, "command_id": command_id, "output": out}
    except Exception as e:
        log_activity("terminal_cmd", command_id, "error", str(e))
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------------------
# Confirmation execution
# ---------------------------------------------------------------------------
def execute_confirmation(token: str, approve: bool) -> dict[str, Any]:
    item = pop_confirmation(token)
    if item is None:
        return {"ok": False, "error": "Confirmation token expired or not found."}
    if not approve:
        log_activity(item["action"], str(item["payload"]), "cancelled", "User declined")
        return {"ok": True, "approved": False, "message": "Action cancelled, Boss."}

    action = item["action"]
    payload = item["payload"]
    if action == "close_app":
        proc = payload.get("proc", "")
        subprocess.run(
            ["taskkill", "/IM", proc, "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        log_activity("close_app", proc, "ok", "Confirmed by user")
        return {"ok": True, "approved": True, "message": f"Closed {payload.get('app', proc).title()}, Boss."}

    if action == "delete_file":
        target = payload.get("path", "")
        ok, resolved = is_path_authorized(target)
        if not ok or resolved is None or not resolved.exists():
            return {"ok": False, "error": "File no longer accessible or outside authorized dirs."}
        if resolved.is_dir():
            shutil.rmtree(resolved)
        else:
            resolved.unlink()
        log_activity("delete_file", str(resolved), "ok", "Confirmed by user")
        return {"ok": True, "approved": True, "message": f"Deleted {resolved.name}, Boss."}

    if action == "whatsapp_send":
        from openjarvis.jarvis_core.browser_ctrl import browser_ctrl

        recipient = str(payload.get("recipient") or "")
        text = str(payload.get("text") or "")
        res = browser_ctrl.whatsapp_send_confirmed(recipient, text)
        return {"approved": True, **res}

    return {"ok": False, "error": f"Unknown action: {action}"}
