"""Low-latency Voice API helpers for JARVIS Core (STT + TTS + caching + streaming).

Optimizations:
- Persistent ``httpx.Client`` for ElevenLabs keep-alive connections.
- Direct ``transcribe_array_16k()`` path (skips WAV encoding & PyAV decoding).
- Configurable STT language (``en`` / ``hi`` / ``auto``) and TTS speed.
- ElevenLabs ``eleven_flash_v2_5`` streaming endpoint with 600s quota cooldown.
- Persistent Windows ``System.Speech`` worker process (~120ms vs ~800ms per call)
  as free unlimited fallback when ElevenLabs quota is empty or offline.
- In-memory LRU audio cache for short recurring phrases (0 ms synthesis).
"""

from __future__ import annotations

import base64
import datetime
import io
import pathlib
import re
import socket
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from typing import Any

import httpx
try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]

from openjarvis.jarvis_core.config import OJ_DIR, get_secret, load_settings

_WHISPER_MODEL = None
_WHISPER_LOCK = threading.Lock()
_EL_STT_COOLDOWN_UNTIL = 0.0
_EL_TTS_COOLDOWN_UNTIL = 0.0
_DAEMON_LOCK_PORT = 48791
_DAEMON_TRIGGER_PORT = 48792

# Reusable persistent HTTP client (saves TCP/TLS handshakes on every turn)
_HTTP_CLIENT = httpx.Client(timeout=httpx.Timeout(25.0, connect=5.0))

# Small LRU cache for recurring confirmations ("Yes, boss.", "Done, boss.", etc.)
_TTS_CACHE: OrderedDict[tuple[str, str, float], tuple[bytes, str]] = OrderedDict()
_TTS_CACHE_LOCK = threading.Lock()
_TTS_CACHE_MAX = 48

# Persistent PowerShell System.Speech worker (avoids 600ms PowerShell cold start)
_SAPI_LOCK = threading.Lock()
_SAPI_PROC: subprocess.Popen[str] | None = None


def _vlog(msg: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = f"[{ts}] [voice] {msg}"
    try:
        OJ_DIR.mkdir(parents=True, exist_ok=True)
        with open(OJ_DIR / "wake_engine.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def _get_whisper():
    global _WHISPER_MODEL
    with _WHISPER_LOCK:
        if _WHISPER_MODEL is None:
            from faster_whisper import WhisperModel

            _vlog("Loading faster-whisper small.en (cpu int8)...")
            _WHISPER_MODEL = WhisperModel("small.en", device="cpu", compute_type="int8")
            _vlog("faster-whisper ready.")
        return _WHISPER_MODEL


def preload_models() -> None:
    """Warm up local Whisper once at startup so the first voice turn is fast."""
    try:
        _get_whisper()
    except Exception as exc:
        _vlog(f"Whisper preload warning: {exc}")


def transcribe_array_16k(audio_16k: np.ndarray, language: str = "", initial_prompt: str = "") -> dict[str, Any]:
    """Fast direct transcription of 16 kHz mono float32 audio (zero PyAV/WAV overhead)."""
    t0 = time.monotonic()
    if audio_16k is None or len(audio_16k) < 1600:
        return {"ok": False, "text": "", "engine": "none", "error": "Empty audio recording.", "latency_ms": 0}
    arr = np.asarray(audio_16k, dtype=np.float32).reshape(-1)
    dur = len(arr) / 16000.0
    rms = float(np.sqrt(np.mean(arr * arr)))
    peak = float(np.max(np.abs(arr)))
    if peak < 0.002:
        return {"ok": True, "text": "", "engine": "whisper", "duration": round(dur, 2), "rms": round(rms, 5), "peak": round(peak, 5), "latency_ms": 0}

    cfg_lang = (language or str(load_settings().get("stt_language", "en"))).strip().lower()
    lang_arg = None if cfg_lang in ("", "auto") else cfg_lang

    try:
        wm = _get_whisper()
        # Note: small.en is English-optimized; ignore non-en lang flag safely
        kw: dict[str, Any] = {
            "beam_size": 1,
            "best_of": 1,
            "vad_filter": False,
            "without_timestamps": True,
            "condition_on_previous_text": False,
        }
        if lang_arg == "en":
            kw["language"] = "en"
        if initial_prompt:
            kw["initial_prompt"] = initial_prompt
        segments, _ = wm.transcribe(arr, **kw)
        text = " ".join(s.text.strip() for s in segments).strip()
        if text.lower().strip(" .!?") in ("you", "thank you", "thanks for watching", ""):
            if peak < 0.015:
                text = ""
        ms = round((time.monotonic() - t0) * 1000)
        _vlog(f"STT DIRECT engine=whisper dt={ms}ms dur={dur:.2f}s peak={peak:.4f} text={text!r}")
        return {
            "ok": True,
            "text": text,
            "engine": "whisper",
            "duration": round(dur, 2),
            "rms": round(rms, 5),
            "peak": round(peak, 5),
            "latency_ms": ms,
        }
    except Exception as e:
        ms = round((time.monotonic() - t0) * 1000)
        _vlog(f"STT DIRECT ERROR dt={ms}ms: {e}")
        return {"ok": False, "text": "", "engine": "none", "error": str(e), "latency_ms": ms}


def transcribe_audio_bytes(audio_bytes: bytes, filename: str = "audio.webm", content_type: str = "audio/webm") -> dict[str, Any]:
    global _EL_STT_COOLDOWN_UNTIL
    t0 = time.monotonic()
    _vlog(f"STT START file={filename} content_type={content_type} bytes={len(audio_bytes)}")
    if not audio_bytes or len(audio_bytes) < 200:
        _vlog("STT ABORT empty/too-small audio payload")
        return {"ok": False, "text": "", "engine": "none", "error": "Empty audio recording."}

    el_key = get_secret("ELEVENLABS_API_KEY")
    if el_key and time.monotonic() >= _EL_STT_COOLDOWN_UNTIL:
        try:
            r = _HTTP_CLIENT.post(
                "https://api.elevenlabs.io/v1/speech-to-text",
                headers={"xi-api-key": el_key},
                data={"model_id": "scribe_v1", "language_code": "eng", "tag_audio_events": "false"},
                files={"file": (filename, audio_bytes, content_type)},
                timeout=12.0,
            )
            if r.status_code == 200:
                text = (r.json().get("text") or "").strip()
                text = re.sub(r"\[[^\]]+\]", "", text).strip()
                ms = round((time.monotonic() - t0) * 1000)
                _vlog(f"STT DONE engine=elevenlabs dt={ms}ms text={text!r}")
                return {"ok": True, "text": text, "engine": "elevenlabs", "latency_ms": ms}
            _vlog(f"STT ElevenLabs HTTP {r.status_code}: {r.text[:140]}")
            if r.status_code in (401, 402, 429):
                _EL_STT_COOLDOWN_UNTIL = time.monotonic() + 600.0
                _vlog("STT ElevenLabs cooldown enabled for 600s -> using local Whisper.")
        except Exception as exc:
            _vlog(f"STT ElevenLabs error: {exc}")

    # Local offline fallback via PyAV decode -> fast direct Whisper
    try:
        import av

        container = av.open(io.BytesIO(audio_bytes))
        if not container.streams.audio:
            container.close()
            return {"ok": False, "text": "", "engine": "none", "error": "No audio stream found."}
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
        chunks = []
        for frame in container.decode(stream):
            for rf in resampler.resample(frame):
                chunks.append(rf.to_ndarray().reshape(-1))
        container.close()
        if not chunks:
            return {"ok": True, "text": "", "engine": "whisper"}
        audio_16k = np.concatenate(chunks).astype(np.float32)
        return transcribe_array_16k(audio_16k)
    except Exception as e:
        _vlog(f"STT ERROR decode: {type(e).__name__}: {e}")
        return {"ok": False, "text": "", "engine": "none", "error": str(e)}


def _ensure_sapi_worker() -> subprocess.Popen[str] | None:
    global _SAPI_PROC
    if sys.platform != "win32":
        return None
    if _SAPI_PROC is not None and _SAPI_PROC.poll() is None:
        return _SAPI_PROC
    ps_script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Name -match 'George|Ryan|Mark|David' } | Select-Object -First 1; "
        "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }; "
        "while (($line = [Console]::In.ReadLine()) -ne $null) { "
        "  try { "
        "    $parts = $line.Split('|', 2); "
        "    $rate = [int]$parts[0]; "
        "    $b64 = $parts[1]; "
        "    $txt = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64)); "
        "    $ms = New-Object System.IO.MemoryStream; "
        "    $s.Rate = $rate; "
        "    $s.SetOutputToWaveStream($ms); "
        "    $s.Speak($txt); "
        "    $s.SetOutputToNull(); "
        "    $out = [Convert]::ToBase64String($ms.ToArray()); "
        "    $ms.Dispose(); "
        "    [Console]::Out.WriteLine('OK:' + $out); "
        "    [Console]::Out.Flush(); "
        "  } catch { "
        "    [Console]::Out.WriteLine('ERR:' + $_.Exception.Message); "
        "    [Console]::Out.Flush(); "
        "  } "
        "}"
    )
    try:
        _SAPI_PROC = subprocess.Popen(
            ["powershell", "-NoProfile", "-Command", ps_script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return _SAPI_PROC
    except Exception as exc:
        _vlog(f"SAPI worker launch error: {exc}")
        return None


def _synthesize_windows_sapi(text: str, speed: float = 1.08) -> tuple[bytes, str] | None:
    """Fast persistent in-memory Windows System.Speech WAV synthesis (~120ms)."""
    if sys.platform != "win32":
        return None
    rate = max(-4, min(6, round((float(speed) - 1.0) * 6.0)))
    b64_txt = base64.b64encode(text[:1200].encode("utf-8")).decode("ascii")
    with _SAPI_LOCK:
        for _attempt in range(2):
            proc = _ensure_sapi_worker()
            if proc is None or proc.stdin is None or proc.stdout is None:
                break
            try:
                proc.stdin.write(f"{rate}|{b64_txt}\n")
                proc.stdin.flush()
                resp = proc.stdout.readline().strip()
                if resp.startswith("OK:"):
                    wav_bytes = base64.b64decode(resp[3:])
                    if len(wav_bytes) > 500:
                        return wav_bytes, "audio/wav"
                _vlog(f"SAPI worker unexpected reply: {resp[:120]}")
            except Exception as exc:
                _vlog(f"SAPI worker retry after error: {exc}")
                try:
                    proc.kill()
                except Exception:
                    pass
                global _SAPI_PROC
                _SAPI_PROC = None
    return None


def synthesize_speech(text: str, voice_id: str = "", speed: float | None = None) -> tuple[bytes, str] | None:
    """Low-latency cached TTS: ElevenLabs flash streaming first -> persistent SAPI WAV."""
    global _EL_TTS_COOLDOWN_UNTIL
    clean = re.sub(r"[*_`#>]+", "", text).strip()
    clean = re.sub(r"[\U00010000-\U0010ffff\u2600-\u27bf]+", "", clean).strip()
    if not clean:
        return None
    settings = load_settings()
    vid = voice_id or settings.get("voice_id") or "nPczCjzI2devNBz1zQrb"
    spd = float(speed if speed is not None else settings.get("tts_speed", 1.08))
    spd = max(0.7, min(1.5, spd))

    # Fast cache hit (0 ms!) for common short replies
    cache_key = (clean.lower(), vid, round(spd, 2))
    if len(clean) <= 64:
        with _TTS_CACHE_LOCK:
            if cache_key in _TTS_CACHE:
                _TTS_CACHE.move_to_end(cache_key)
                return _TTS_CACHE[cache_key]

    t0 = time.monotonic()
    result: tuple[bytes, str] | None = None
    el_key = get_secret("ELEVENLABS_API_KEY")
    if el_key and time.monotonic() >= _EL_TTS_COOLDOWN_UNTIL:
        try:
            r = _HTTP_CLIENT.post(
                f"https://api.elevenlabs.io/v1/text-to-speech/{vid}/stream",
                params={"output_format": "mp3_44100_128", "optimize_streaming_latency": 3},
                headers={"xi-api-key": el_key, "Content-Type": "application/json"},
                json={
                    "text": clean[:1200],
                    "model_id": "eleven_flash_v2_5",
                    "voice_settings": {"stability": 0.45, "similarity_boost": 0.78, "speed": spd},
                },
                timeout=18.0,
            )
            if r.status_code == 200 and r.content:
                result = (r.content, "audio/mpeg")
                _vlog(f"TTS DONE engine=elevenlabs_flash dt={round((time.monotonic()-t0)*1000)}ms bytes={len(r.content)}")
            else:
                _vlog(f"TTS ElevenLabs HTTP {r.status_code}: {r.text[:140]}")
                if r.status_code in (401, 402, 429):
                    _EL_TTS_COOLDOWN_UNTIL = time.monotonic() + 600.0
                    _vlog("TTS ElevenLabs cooldown enabled for 600s -> using persistent Windows SAPI.")
        except Exception as exc:
            _vlog(f"TTS ElevenLabs error: {exc}")

    if result is None:
        result = _synthesize_windows_sapi(clean, speed=spd)
        if result is not None:
            _vlog(f"TTS DONE engine=sapi_fast dt={round((time.monotonic()-t0)*1000)}ms bytes={len(result[0])}")

    if result is not None and len(clean) <= 64:
        with _TTS_CACHE_LOCK:
            _TTS_CACHE[cache_key] = result
            while len(_TTS_CACHE) > _TTS_CACHE_MAX:
                _TTS_CACHE.popitem(last=False)
    return result


def voice_daemon_status() -> dict[str, Any]:
    running = False
    try:
        import psutil

        for proc in psutil.process_iter(["cmdline"]):
            cmdline = " ".join(proc.info.get("cmdline") or []).lower()
            if "jarvis_voice_daemon.py" in cmdline:
                running = True
                break
    except Exception:
        running = False
    return {
        "daemon_running": running,
        "elevenlabs_configured": bool(get_secret("ELEVENLABS_API_KEY")),
        "whisper_available": True,
        "hotkey": "Ctrl + Alt + J",
    }


def trigger_voice_daemon() -> dict[str, Any]:
    try:
        s = socket.create_connection(("127.0.0.1", _DAEMON_TRIGGER_PORT), timeout=1.0)
        s.close()
        return {"ok": True, "message": "Voice daemon triggered!"}
    except OSError:
        return {"ok": False, "message": "Desktop voice daemon is not running."}
