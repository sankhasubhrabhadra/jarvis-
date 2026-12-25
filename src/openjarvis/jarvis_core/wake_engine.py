"""JARVIS Continuous Conversation Mode + Low-Latency Wake Engine.

State Machine:
    STANDBY -> WAKE_DETECTED -> CONVERSATION_ACTIVE -> LISTENING ->
    TRANSCRIBING -> PROCESSING -> EXECUTING -> RESPONDING -> LISTENING ...
    (plus PAUSED / SLEEPING / STOPPED / ERROR)

Returns to STANDBY ONLY when:
- User says "Goodbye Jarvis" / "Go to sleep"
- User disables conversation mode or clicks Go to Sleep
- Configured ``inactivity_timeout_sec`` expires with no speech

Latency & Audio Optimizations:
- Hybrid local wake detector: openWakeWord (hey_jarvis ONNX) fast path +
  energy-gated local faster-whisper burst check (0 cloud cost).
- Direct ``voice.transcribe_array_16k()`` (zero WAV/PyAV overhead).
- Pre-cached crisp acknowledgement ("Yes, boss." ~0.75s vs 3.8s).
- Streaming LLM sentence synthesis + parallel TTS playback queue.
- Real barge-in voice interruption (sustained speech stops TTS & captures command).
- Background preload of Whisper + Ollama keep_alive warmup at startup.
- Exact per-stage millisecond ``PERFLOG`` emitted to logs & HUD WebSocket.
"""

from __future__ import annotations

import asyncio
import datetime
import io
import queue
import re
import threading
import time
import traceback
from typing import Any

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]
try:
    import sounddevice as sd
except (ImportError, OSError):
    sd = None  # type: ignore[assignment]
try:
    import soundfile as sf
except (ImportError, OSError):
    sf = None  # type: ignore[assignment]

from openjarvis.jarvis_core import ai_brain, memory_db, task_engine, voice
from openjarvis.jarvis_core.config import OJ_DIR, load_settings, save_settings

WAKE_LOG_PATH = OJ_DIR / "wake_engine.log"
WAKE_MODEL_NAME = "hey_jarvis"
TARGET_SR = 16000
FRAME_16K = 1280  # 80 ms per openWakeWord frame
ACK_PHRASE = "Yes, boss."

WAKE_WORD_RE = re.compile(
    r"\b(?:hey\s+|hi\s+|ok\s+|okay\s+|hello\s+)?(?:jarvis|jarvish|jarves|jarviz|charvis|garvis|jarviss|jervish)\b",
    re.IGNORECASE,
)
BURST_SILENCE_END_SEC = 0.45
BURST_MIN_SEC = 0.35
BURST_MAX_SEC = 4.0
MAX_CMD_SEC = 14.0
MIN_CMD_SEC = 0.38
MIN_SPEECH_PEAK = 0.0025
ECHO_COOLDOWN_SEC = 0.35
DEAD_MIC_RMS = 0.00006
DEAD_MIC_WARN_SEC = 8.0

MSG_STT_FAILED = "Sorry boss, didn't catch that."
MSG_AI_FAILED = "Boss, I'm having trouble connecting to my AI engine."

STATE_LABELS: dict[str, str] = {
    "STOPPED": "WAKE WORD OFF",
    "PAUSED": "PAUSED",
    "SLEEPING": "GOING TO SLEEP",
    "STANDBY": "JARVIS IS STANDING BY",
    "WAKE_DETECTED": "WAKE WORD DETECTED",
    "CONVERSATION_ACTIVE": "CONVERSATION ACTIVE",
    "LISTENING": "I'M LISTENING, BOSS",
    "TRANSCRIBING": "TRANSCRIBING",
    "PROCESSING": "PROCESSING",
    "EXECUTING": "EXECUTING ACTION",
    "RESPONDING": "RESPONDING",
    "ERROR": "MICROPHONE / ENGINE ERROR",
}


def _wlog(msg: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = f"[{ts}] [wake] {msg}"
    try:
        OJ_DIR.mkdir(parents=True, exist_ok=True)
        with open(WAKE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def list_input_mics() -> list[dict[str, Any]]:
    if sd is None:
        return []
    apis = sd.query_hostapis()
    devs = sd.query_devices()
    items: list[dict[str, Any]] = []
    for i, d in enumerate(devs):
        api = apis[d["hostapi"]]["name"]
        if d["max_input_channels"] <= 0 or api not in ("Windows WASAPI", "MME"):
            continue
        if "Mapper" in d["name"] or "Primary Sound" in d["name"]:
            continue
        items.append({
            "index": i,
            "api": api,
            "name": d["name"],
            "label": f"{api}:{d['name']}",
            "samplerate": int(d["default_samplerate"]),
            "channels": int(d["max_input_channels"]),
        })
    return items


def _probe_mic_rms(dev_idx: int, sr: int, sec: float = 0.28) -> float | None:
    frames: list[np.ndarray] = []

    def _cb(indata, f, ti, st):
        frames.append(indata[:, 0].copy())

    try:
        with sd.InputStream(
            device=dev_idx,
            samplerate=sr,
            channels=1,
            dtype="float32",
            blocksize=max(256, int(sr * 0.08)),
            callback=_cb,
        ):
            time.sleep(sec)
        if not frames:
            return None
        arr = np.concatenate(frames)
        return float(np.sqrt(np.mean(arr * arr)))
    except Exception:
        return None


def _candidate_mics(preference: str = "auto") -> list[tuple[int | None, int, str]]:
    apis = sd.query_hostapis()
    devs = sd.query_devices()
    out: list[tuple[int | None, int, str]] = []
    seen: set[int | None] = set()

    def _add(idx: int | None, label: str) -> None:
        if idx in seen:
            return
        seen.add(idx)
        if idx is None:
            out.append((None, 16000, label))
            return
        d = devs[idx]
        if d["max_input_channels"] > 0:
            out.append((idx, int(d["default_samplerate"]), label))

    pref = (preference or "auto").strip()
    if pref and pref.lower() != "auto":
        pref_l = pref.lower()
        for target_api in ("Windows WASAPI", "MME", "Windows DirectSound"):
            for i, d in enumerate(devs):
                api = apis[d["hostapi"]]["name"]
                if d["max_input_channels"] > 0 and api == target_api:
                    full = f"{api}:{d['name']}"
                    if pref_l == full.lower() or pref_l in d["name"].lower():
                        _add(i, full)

    if not pref or pref.lower() == "auto":
        wasapi_cands = [
            (i, int(d["default_samplerate"]), f"WASAPI:{d['name']}")
            for i, d in enumerate(devs)
            if d["max_input_channels"] > 0 and apis[d["hostapi"]]["name"] == "Windows WASAPI"
        ]
        if len(wasapi_cands) > 1:
            scored: list[tuple[float, int, int, str]] = []
            for idx, sr, label in wasapi_cands:
                rms = _probe_mic_rms(idx, sr, sec=0.28)
                rv = -1.0 if rms is None else rms
                _wlog(f"Mic probe [{idx}] {label} @ {sr}Hz -> rms={rv:.6f}")
                scored.append((rv, idx, sr, label))
            scored.sort(key=lambda t: (t[0] >= DEAD_MIC_RMS, t[0]), reverse=True)
            for rv, idx, sr, label in scored:
                if rv >= 0:
                    _add(idx, label)
        else:
            for idx, sr, label in wasapi_cands:
                _add(idx, label)

    default_in = sd.default.device[0]
    if default_in is not None and default_in >= 0:
        d = devs[int(default_in)]
        api = apis[d["hostapi"]]["name"]
        if api != "Windows WDM-KS":
            _add(int(default_in), f"{api}:{d['name']}")

    for target_api in ("MME", "Windows DirectSound"):
        for i, d in enumerate(devs):
            api = apis[d["hostapi"]]["name"]
            if d["max_input_channels"] > 0 and api == target_api:
                _add(i, f"{api}:{d['name']}")

    _add(None, "system-default")
    return out


def _to_16k_float(audio_1d: np.ndarray, src_sr: int) -> np.ndarray:
    if src_sr == 48000:
        n = (len(audio_1d) // 3) * 3
        return audio_1d[:n].reshape(-1, 3).mean(axis=1).astype(np.float32)
    if src_sr == 16000:
        return audio_1d.astype(np.float32)
    n_out = int(len(audio_1d) * 16000 / src_sr)
    if n_out <= 0:
        return np.zeros(0, dtype=np.float32)
    return np.interp(np.linspace(0.0, 1.0, n_out), np.linspace(0.0, 1.0, len(audio_1d)), audio_1d).astype(np.float32)


class WakeWordManager:
    """Thread-safe singleton managing continuous conversation, wake word & barge-in."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_evt = threading.Event()
        self._pause_evt = threading.Event()
        self._restart_mic_evt = threading.Event()
        self._abort_tts_evt = threading.Event()
        self._enter_conv_evt = threading.Event()
        self._sleep_evt = threading.Event()
        self._listeners: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = set()

        s = load_settings()
        self.state: str = "STOPPED"
        self.conversation_active: bool = False
        self.inactivity_remaining: int = 0
        self.error: str = ""
        self.mic_warning: str = ""
        self.mic_name: str = ""
        self.mic_preference: str = str(s.get("wake_mic", "auto") or "auto")
        self.last_score: float = 0.0
        self.mic_level: float = 0.0
        self.last_rms: float = 0.0
        self.last_transcript: str = ""
        self.last_reply: str = ""
        self.last_timings: dict[str, int] = {}
        self.activations: int = 0
        self.frames_received: int = 0
        self._model = None
        self._ack_wav: bytes | None = None

    # ------------------------------------------------------------------
    # WebSocket pub/sub
    # ------------------------------------------------------------------
    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        with self._lock:
            self._listeners.add((loop, q))
        return q

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._listeners.discard((loop, q))

    def snapshot(self) -> dict[str, Any]:
        s = load_settings()
        return {
            "type": "state",
            "state": self.state,
            "label": STATE_LABELS.get(self.state, self.state),
            "conversation_active": self.conversation_active,
            "inactivity_remaining": self.inactivity_remaining,
            "error": self.error,
            "mic_warning": self.mic_warning,
            "mic_name": self.mic_name,
            "mic_preference": self.mic_preference,
            "mic_level": round(self.mic_level, 4),
            "last_rms": round(self.last_rms, 6),
            "last_score": round(self.last_score, 4),
            "threshold": float(s.get("wake_sensitivity", 0.35)),
            "last_transcript": self.last_transcript,
            "last_reply": self.last_reply,
            "last_timings": self.last_timings,
            "activations": self.activations,
            "frames_received": self.frames_received,
            "model": WAKE_MODEL_NAME,
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        }

    def _emit(self, payload: dict[str, Any]) -> None:
        with self._lock:
            targets = list(self._listeners)
        for loop, q in targets:
            try:
                def _put(qr=q, item=payload):
                    if qr.full():
                        try:
                            qr.get_nowait()
                        except Exception:
                            pass
                    qr.put_nowait(item)
                loop.call_soon_threadsafe(_put)
            except Exception:
                pass

    def _set_state(self, new_state: str, *, error: str = "") -> None:
        if new_state == self.state and error == self.error and new_state == "STOPPED":
            return
        self.state = new_state
        self.error = error
        _wlog(f"STATE -> {new_state}" + (f" ({error})" if error else ""))
        self._emit(self.snapshot())

    # ------------------------------------------------------------------
    # Public Controls
    # ------------------------------------------------------------------
    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._pause_evt.clear()
                return self.snapshot()
            self._stop_evt.clear()
            self._pause_evt.clear()
            self._restart_mic_evt.clear()
            self._sleep_evt.clear()
            self._thread = threading.Thread(target=self._run_loop, name="jarvis-wake-engine", daemon=True)
            self._thread.start()
        return self.snapshot()

    def stop(self) -> dict[str, Any]:
        self._stop_evt.set()
        self._abort_tts_evt.set()
        self._pause_evt.clear()
        self._restart_mic_evt.clear()
        self.conversation_active = False
        self.inactivity_remaining = 0
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=4.0)
        self.mic_level = 0.0
        if self.state != "STOPPED":
            self._set_state("STOPPED")
        return self.snapshot()

    def pause(self) -> dict[str, Any]:
        self._pause_evt.set()
        self._abort_tts_evt.set()
        deadline = time.monotonic() + 1.5
        while self._thread is not None and self._thread.is_alive() and self.state not in ("PAUSED", "STOPPED", "ERROR") and time.monotonic() < deadline:
            time.sleep(0.03)
        return self.snapshot()

    def resume(self) -> dict[str, Any]:
        self._pause_evt.clear()
        return self.snapshot()

    def enter_conversation(self) -> dict[str, Any]:
        if self._thread is None or not self._thread.is_alive():
            self.start()
        self._pause_evt.clear()
        self._sleep_evt.clear()
        self._enter_conv_evt.set()
        return self.snapshot()

    def sleep_to_standby(self) -> dict[str, Any]:
        self._sleep_evt.set()
        self._abort_tts_evt.set()
        self.conversation_active = False
        self.inactivity_remaining = 0
        return self.snapshot()

    def stop_talking(self) -> dict[str, Any]:
        self._abort_tts_evt.set()
        try:
            sd.stop()
        except Exception:
            pass
        return self.snapshot()

    def set_mic_preference(self, mic_pref: str) -> dict[str, Any]:
        pref = (mic_pref or "auto").strip()
        self.mic_preference = pref
        save_settings({"wake_mic": pref})
        _wlog(f"Mic preference updated -> {pref!r}")
        self._restart_mic_evt.set()
        return self.snapshot()

    def _ensure_model(self):
        if self._model is None:
            from openwakeword.model import Model

            _wlog("STAGE 0: Loading openWakeWord hey_jarvis ONNX model...")
            self._model = Model(wakeword_models=[WAKE_MODEL_NAME], inference_framework="onnx")
            _wlog("STAGE 0: openWakeWord model ready.")
        if self._ack_wav is None:
            out = voice.synthesize_speech(ACK_PHRASE)
            if out is not None:
                self._ack_wav = out[0]
                _wlog(f"Cached crisp acknowledgement WAV '{ACK_PHRASE}' ({len(self._ack_wav)} bytes).")
        return self._model

    def _drain_queue(self, audio_q: queue.Queue[np.ndarray]) -> int:
        dropped = 0
        while not audio_q.empty():
            try:
                audio_q.get_nowait()
                dropped += 1
            except queue.Empty:
                break
        return dropped

    def _play_interruptible(
        self,
        audio_bytes: bytes,
        audio_q: queue.Queue[np.ndarray],
        ambient_rms: float,
        allow_interrupt: bool,
    ) -> list[np.ndarray]:
        """Play audio non-blockingly while watching for barge-in speech.

        Returns interrupted speech frames (empty list if playback finished normally).
        """
        arr, sr = sf.read(io.BytesIO(audio_bytes), dtype="float32")
        dur = len(arr) / float(max(1, sr))
        max_wait = min(25.0, max(2.0, dur + 2.0))
        barge_thresh = max(0.045, min(0.18, ambient_rms * 5.0))
        # Ignore first 0.35s to avoid self-echo transient trigger
        grace_until = time.monotonic() + 0.35
        loud_streak = 0
        captured: list[np.ndarray] = []

        self._abort_tts_evt.clear()
        sd.play(arr, samplerate=sr)
        t0 = time.monotonic()
        while time.monotonic() - t0 < max_wait:
            if self._stop_evt.is_set() or self._pause_evt.is_set() or self._abort_tts_evt.is_set() or self._sleep_evt.is_set():
                try:
                    sd.stop()
                except Exception:
                    pass
                return []
            try:
                st = sd.get_stream()
                if st is None or not st.active:
                    break
            except Exception:
                break
            # Drain mic frames while speaking and detect genuine user barge-in
            try:
                chunk = audio_q.get(timeout=0.04)
                if allow_interrupt and time.monotonic() >= grace_until:
                    rms = float(np.sqrt(np.mean(chunk * chunk)))
                    if rms >= barge_thresh:
                        loud_streak += 1
                        captured.append(chunk)
                        if loud_streak >= 3:
                            _wlog(f"BARGE-IN detected (rms={rms:.4f} >= {barge_thresh:.4f}) — stopping TTS!")
                            try:
                                sd.stop()
                            except Exception:
                                pass
                            return captured
                    else:
                        loud_streak = 0
                        captured.clear()
            except queue.Empty:
                pass
        else:
            try:
                sd.stop()
            except Exception:
                pass
        return []

    def _speak_streamed(
        self,
        sentence_q: queue.Queue[str | None],
        audio_q: queue.Queue[np.ndarray],
        ambient_rms: float,
        t_turn_start: float,
    ) -> tuple[int, int, list[np.ndarray]]:
        """Synthesize & play streamed sentences concurrently with barge-in support.

        Returns (tts_ms, first_audio_ms, interrupted_frames).
        """
        s = load_settings()
        allow_int = bool(s.get("voice_interrupt_enabled", True))
        synth_ms_total = 0
        first_audio_ms = 0
        pre_frames: list[np.ndarray] = []

        while True:
            try:
                sent = sentence_q.get(timeout=20.0)
            except queue.Empty:
                break
            if sent is None:
                break
            if self._stop_evt.is_set() or self._pause_evt.is_set() or self._abort_tts_evt.is_set() or self._sleep_evt.is_set():
                break
            t_s = time.monotonic()
            out = voice.synthesize_speech(sent)
            synth_ms_total += round((time.monotonic() - t_s) * 1000)
            if not out:
                continue
            if first_audio_ms == 0:
                first_audio_ms = round((time.monotonic() - t_turn_start) * 1000)
            self._set_state("RESPONDING")
            self._drain_queue(audio_q)
            pre_frames = self._play_interruptible(out[0], audio_q, ambient_rms, allow_interrupt=allow_int)
            if pre_frames or self._abort_tts_evt.is_set():
                break
        return synth_ms_total, first_audio_ms, pre_frames

    # ------------------------------------------------------------------
    # Single-microphone main loop & continuous conversation FSM
    # ------------------------------------------------------------------
    def _run_loop(self) -> None:
        if sd is None or sf is None or np is None:
            self._set_state("ERROR", error="Audio libraries (numpy/sounddevice/soundfile) are not installed.")
            return
        try:
            import comtypes
            comtypes.CoInitialize()
        except Exception:
            pass
        # Preload Whisper & keep Ollama pinned in RAM on background thread
        threading.Thread(target=voice.preload_models, daemon=True).start()
        threading.Thread(target=task_engine.warmup_ollama, daemon=True).start()

        try:
            model = self._ensure_model()
        except Exception as e:
            _wlog(f"Model load error: {e}")
            self._set_state("ERROR", error=f"Failed to load wake-word model: {e}")
            return

        while not self._stop_evt.is_set():
            if self._pause_evt.is_set():
                self.conversation_active = False
                self.inactivity_remaining = 0
                if self.state != "PAUSED":
                    self.mic_level = 0.0
                    self._set_state("PAUSED")
                time.sleep(0.15)
                continue

            self._restart_mic_evt.clear()
            audio_q: queue.Queue[np.ndarray] = queue.Queue(maxsize=300)
            stream = None
            try:
                def _cb(indata, frames, time_info, status):
                    self.frames_received += 1
                    try:
                        audio_q.put_nowait(indata[:, 0].copy())
                    except queue.Full:
                        try:
                            audio_q.get_nowait()
                        except Exception:
                            pass
                        try:
                            audio_q.put_nowait(indata[:, 0].copy())
                        except Exception:
                            pass

                dev_idx, src_sr, mic_name = None, 16000, ""
                last_open_err: Exception | None = None
                for cand_idx, cand_sr, cand_name in _candidate_mics(self.mic_preference):
                    cand_stream = None
                    try:
                        cand_stream = sd.InputStream(
                            samplerate=cand_sr,
                            channels=1,
                            dtype="float32",
                            device=cand_idx,
                            blocksize=max(256, int(cand_sr * 0.08)),
                            callback=_cb,
                        )
                        cand_stream.start()
                        stream = cand_stream
                        dev_idx, src_sr, mic_name = cand_idx, cand_sr, cand_name
                        break
                    except Exception as open_exc:
                        last_open_err = open_exc
                        _wlog(f"Mic candidate failed [{cand_idx}] {cand_name}: {open_exc}")
                        if cand_stream is not None:
                            try:
                                cand_stream.close()
                            except Exception:
                                pass

                if stream is None:
                    raise RuntimeError(f"No working microphone stream available: {last_open_err}")

                self.mic_name = mic_name
                self.mic_warning = ""
                self.last_score = 0.0
                model.reset()
                _wlog(f"STAGE 1: Microphone initialised [{dev_idx}] {mic_name} @ {src_sr} Hz (pref={self.mic_preference!r})")
                self._set_state("STANDBY")

                pcm_buf = np.zeros(0, dtype=np.int16)
                recent_rms: list[float] = []
                last_level_emit = 0.0
                last_frame_log = time.monotonic()
                frames_in_window = 0
                max_rms_window = 0.0
                max_score_window = 0.0
                dead_mic_since = time.monotonic()
                burst_pre: list[np.ndarray] = []
                burst_blocks: list[np.ndarray] = []
                burst_active = False
                burst_started_at = 0.0
                burst_last_loud = 0.0

                while not self._stop_evt.is_set() and not self._pause_evt.is_set() and not self._restart_mic_evt.is_set():
                    settings = load_settings()
                    wake_thresh = float(settings.get("wake_sensitivity", 0.35))
                    vad_sens = max(0.5, min(2.0, float(settings.get("vad_sensitivity", 1.0))))

                    # Check manual button trigger to enter conversation mode
                    if self._enter_conv_evt.is_set():
                        self._enter_conv_evt.clear()
                        self._run_conversation_session(audio_q, src_sr, recent_rms, model, oneshot_cmd="")
                        pcm_buf = np.zeros(0, dtype=np.int16)
                        dead_mic_since = last_frame_log = time.monotonic()
                        max_score_window = 0.0
                        continue

                    try:
                        chunk = audio_q.get(timeout=0.2)
                    except queue.Empty:
                        continue

                    rms = float(np.sqrt(np.mean(chunk * chunk)))
                    self.last_rms = rms
                    self.mic_level = min(1.0, rms * 22.0)
                    recent_rms.append(rms)
                    if len(recent_rms) > 30:
                        recent_rms.pop(0)
                    frames_in_window += 1
                    if rms > max_rms_window:
                        max_rms_window = rms

                    now = time.monotonic()
                    if rms >= DEAD_MIC_RMS:
                        dead_mic_since = now
                        if self.mic_warning:
                            self.mic_warning = ""
                            self._emit(self.snapshot())
                    elif now - dead_mic_since >= DEAD_MIC_WARN_SEC and not self.mic_warning:
                        self.mic_warning = f"Mic ({mic_name}) signal is near zero — check mute key or switch mic."
                        _wlog(f"WARNING: {self.mic_warning}")
                        self._emit(self.snapshot())

                    if now - last_frame_log >= 10.0:
                        _wlog(f"STAGE 2: frames={frames_in_window}/10s max_rms={max_rms_window:.5f} max_score={max_score_window:.4f} mic={mic_name}")
                        frames_in_window = 0
                        max_rms_window = 0.0
                        max_score_window = 0.0
                        last_frame_log = now

                    if now - last_level_emit > 0.12:
                        last_level_emit = now
                        self._emit({"type": "level", "mic_level": round(self.mic_level, 4), "last_rms": round(rms, 6), "last_score": round(self.last_score, 4), "mic_warning": self.mic_warning})

                    chunk_16k = _to_16k_float(chunk, src_sr)
                    pcm_i16 = np.clip(chunk_16k * 32767.0, -32768, 32767).astype(np.int16)
                    pcm_buf = np.concatenate([pcm_buf, pcm_i16])

                    triggered = False
                    wake_source = WAKE_MODEL_NAME
                    oneshot_cmd = ""
                    while len(pcm_buf) >= FRAME_16K:
                        frame = pcm_buf[:FRAME_16K]
                        pcm_buf = pcm_buf[FRAME_16K:]
                        preds = model.predict(frame)
                        score = float(preds.get(WAKE_MODEL_NAME, 0.0))
                        self.last_score = score
                        if score > max_score_window:
                            max_score_window = score
                        if score >= wake_thresh:
                            triggered = True
                            break

                    # Accent & Bluetooth fallback via local energy-gated Whisper
                    if not triggered and len(chunk_16k) > 0:
                        ambient_now = float(np.median(recent_rms)) if recent_rms else 0.001
                        burst_thresh = max(0.008 / vad_sens, min(0.04, ambient_now * (4.0 / vad_sens)))
                        if not burst_active:
                            burst_pre.append(chunk_16k)
                            if len(burst_pre) > 6:
                                burst_pre.pop(0)
                            if rms >= burst_thresh:
                                burst_active = True
                                burst_started_at = now
                                burst_last_loud = now
                                burst_blocks.extend(burst_pre)
                                burst_pre.clear()
                        else:
                            burst_blocks.append(chunk_16k)
                            if rms >= burst_thresh * 0.7:
                                burst_last_loud = now
                            if (now - burst_last_loud >= BURST_SILENCE_END_SEC) or (now - burst_started_at >= BURST_MAX_SEC):
                                burst_audio = np.concatenate(burst_blocks)
                                burst_blocks.clear()
                                burst_active = False
                                b_sec = len(burst_audio) / float(TARGET_SR)
                                b_peak = float(np.max(np.abs(burst_audio)))
                                if b_sec >= BURST_MIN_SEC and b_peak >= 0.022:
                                    res_w = voice.transcribe_array_16k(burst_audio, initial_prompt="Jarvis. Hey Jarvis. Open YouTube. Go to sleep.")
                                    heard = (res_w.get("text") or "").strip()
                                    if heard:
                                        _wlog(f"LOCAL_WAKE_CHECK dur={b_sec:.2f}s peak={b_peak:.3f} heard={heard!r}")
                                    m_w = WAKE_WORD_RE.search(heard) if heard else None
                                    if m_w:
                                        triggered = True
                                        wake_source = "whisper-local"
                                        self.last_score = max(self.last_score, 0.99)
                                        tail = heard[m_w.end():].strip(" ,.:!?-")
                                        if len(tail.split()) >= 2:
                                            oneshot_cmd = tail
                                        self._drain_queue(audio_q)
                                        pcm_buf = np.zeros(0, dtype=np.int16)

                    if not triggered:
                        continue

                    burst_blocks.clear()
                    burst_pre.clear()
                    burst_active = False
                    self.activations += 1
                    _wlog(f"WAKE_DETECTED source={wake_source} score={self.last_score:.4f} (#{self.activations}) oneshot={oneshot_cmd!r}")
                    self._set_state("WAKE_DETECTED")
                    memory_db.log_activity("wake_detected", wake_source, "ok", f"score={self.last_score:.3f}")

                    # Enter persistent CONVERSATION_ACTIVE loop!
                    self._run_conversation_session(audio_q, src_sr, recent_rms, model, oneshot_cmd=oneshot_cmd)
                    pcm_buf = np.zeros(0, dtype=np.int16)
                    dead_mic_since = last_frame_log = time.monotonic()
                    max_score_window = 0.0

            except Exception as e:
                _wlog("Mic/loop error:\n" + traceback.format_exc())
                self.conversation_active = False
                self._set_state("ERROR", error=f"Microphone error: {e}")
                time.sleep(2.0)
            finally:
                if stream is not None:
                    try:
                        stream.stop()
                        stream.close()
                    except Exception:
                        pass

        self.conversation_active = False
        self.mic_level = 0.0
        if self.state != "STOPPED":
            self._set_state("STOPPED")

    def _run_conversation_session(
        self,
        audio_q: queue.Queue[np.ndarray],
        src_sr: int,
        recent_rms: list[float],
        model: Any,
        oneshot_cmd: str = "",
    ) -> None:
        """Stay in continuous LISTENING -> PROCESS -> RESPOND -> LISTENING loop."""
        self._sleep_evt.clear()
        self.conversation_active = True
        ambient = float(np.median(recent_rms)) if recent_rms else 0.001
        self._set_state("CONVERSATION_ACTIVE")

        pending_oneshot = oneshot_cmd
        pre_frames: list[np.ndarray] = []

        # Fast crisp acknowledgement ("Yes, boss." ~0.75s) when no one-shot command was spoken
        if not pending_oneshot:
            self._drain_queue(audio_q)
            if self._ack_wav:
                pre_frames = self._play_interruptible(self._ack_wav, audio_q, ambient, allow_interrupt=False)
            self._drain_queue(audio_q)

        while not self._stop_evt.is_set() and not self._pause_evt.is_set() and not self._restart_mic_evt.is_set() and not self._sleep_evt.is_set():
            settings = load_settings()
            conv_enabled = bool(settings.get("conversation_mode_enabled", True))
            inactivity_sec = max(10, int(settings.get("inactivity_timeout_sec", 45)))
            silence_end_sec = max(0.45, min(2.5, float(settings.get("silence_end_sec", 0.85))))
            vad_sens = max(0.5, min(2.0, float(settings.get("vad_sensitivity", 1.0))))
            cmd_thresh = max(0.0018, min(0.025, (ambient * 2.8) / vad_sens))

            t_turn_start = time.monotonic()
            stt_ms = 0
            clean_text = ""

            if pending_oneshot:
                clean_text = ai_brain.strip_wake_prefix(pending_oneshot)
                pending_oneshot = ""
                self.last_transcript = clean_text
                self._emit({"type": "transcript", "text": clean_text, "raw": clean_text, "engine": "whisper-local"})
            else:
                self._set_state("LISTENING")
                cmd_audio, vad_ms = self._capture_command(audio_q, src_sr, cmd_thresh, inactivity_sec, silence_end_sec, pre_frames)
                pre_frames = []
                if self._stop_evt.is_set() or self._pause_evt.is_set() or self._restart_mic_evt.is_set() or self._sleep_evt.is_set():
                    break
                if cmd_audio is None:
                    # Inactivity timeout expired -> gracefully return to STANDBY
                    _wlog(f"Inactivity timeout ({inactivity_sec}s) reached -> SLEEPING -> STANDBY.")
                    break
                dur_src = len(cmd_audio) / float(src_sr)
                peak = float(np.max(np.abs(cmd_audio)))
                if dur_src < MIN_CMD_SEC or peak < MIN_SPEECH_PEAK:
                    continue

                # ---- TRANSCRIBING (direct 16kHz numpy array, ZERO WAV/PyAV overhead!) ----
                self._set_state("TRANSCRIBING")
                cmd_16k = _to_16k_float(cmd_audio, src_sr)
                t_turn_start = time.monotonic()
                stt = voice.transcribe_array_16k(cmd_16k)
                stt_ms = int(stt.get("latency_ms", 0))
                raw_text = (stt.get("text") or "").strip()
                clean_text = ai_brain.strip_wake_prefix(raw_text) if raw_text else ""
                self.last_transcript = clean_text
                if not stt.get("ok") or not clean_text:
                    self._emit({"type": "error_notice", "message": MSG_STT_FAILED})
                    continue
                self._emit({"type": "transcript", "text": clean_text, "raw": raw_text, "engine": stt.get("engine", "")})
                _wlog(f"HEARD ({stt_ms}ms): {clean_text!r}")

            # ---- PROCESSING -> EXECUTING -> STREAMED RESPONDING ----
            self._set_state("PROCESSING")
            sentence_q: queue.Queue[str | None] = queue.Queue()
            turn_result: dict[str, Any] = {}
            turn_error: list[str] = []

            def _run_brain():
                try:
                    res = task_engine.run_intelligent_turn(
                        clean_text,
                        session_id="default",
                        on_stage=lambda st: self._set_state(st),
                        on_sentence=lambda sent: sentence_q.put(sent),
                    )
                    turn_result.update(res)
                except Exception as exc:
                    turn_error.append(str(exc))
                    sentence_q.put(MSG_AI_FAILED)
                finally:
                    sentence_q.put(None)

            brain_thread = threading.Thread(target=_run_brain, daemon=True)
            brain_thread.start()

            tts_ms, first_audio_ms, pre_frames = self._speak_streamed(sentence_q, audio_q, ambient, t_turn_start)
            brain_thread.join(timeout=5.0)

            reply = str(turn_result.get("reply") or (MSG_AI_FAILED if turn_error else ""))
            ctrl = turn_result.get("control")
            timings = dict(turn_result.get("timings") or {})
            timings.update({"stt_ms": stt_ms, "tts_ms": tts_ms, "first_audio_ms": first_audio_ms, "total_ms": round((time.monotonic() - t_turn_start) * 1000)})
            self.last_timings = timings
            if reply:
                self.last_reply = reply
                self._emit({
                    "type": "turn",
                    "user": clean_text,
                    "assistant": reply,
                    "message": turn_result.get("message"),
                    "confirmation": turn_result.get("confirmation"),
                    "timings": timings,
                })
            _wlog(f"PERFLOG stt={timings.get('stt_ms',0)}ms plan={timings.get('plan_ms',0)}ms tool={timings.get('tool_ms',0)}ms synth={timings.get('synth_ms',0)}ms tts={tts_ms}ms first_audio={first_audio_ms}ms total={timings.get('total_ms',0)}ms ctrl={ctrl}")

            if ctrl == "sleep":
                break
            if ctrl == "pause_listening":
                self.pause()
                break
            if ctrl == "stop_talking":
                self.stop_talking()
            if not conv_enabled:
                # Single-turn mode if user turned conversation mode OFF
                break

            # Automatically return to LISTENING after responding!
            if not pre_frames:
                time.sleep(ECHO_COOLDOWN_SEC)
                self._drain_queue(audio_q)

        # Clean exit back to STANDBY
        self.conversation_active = False
        self.inactivity_remaining = 0
        if not self._stop_evt.is_set() and not self._pause_evt.is_set():
            self._set_state("SLEEPING")
            time.sleep(0.25)
            self._drain_queue(audio_q)
            model.reset()
            self.last_score = 0.0
            self._set_state("STANDBY")

    def _capture_command(
        self,
        audio_q: queue.Queue[np.ndarray],
        src_sr: int,
        threshold: float,
        wait_timeout: float,
        silence_end: float,
        initial_frames: list[np.ndarray],
    ) -> tuple[np.ndarray | None, int]:
        pre: list[np.ndarray] = list(initial_frames[-8:])
        blocks: list[np.ndarray] = []
        speaking = bool(initial_frames)
        started_wait = time.monotonic()
        spoke_at = started_wait if speaking else 0.0
        last_loud = started_wait if speaking else 0.0
        last_emit = 0.0
        if speaking:
            blocks.extend(pre)
            pre.clear()

        while not self._stop_evt.is_set() and not self._pause_evt.is_set() and not self._restart_mic_evt.is_set() and not self._sleep_evt.is_set():
            now = time.monotonic()
            if not speaking:
                rem = max(0, int(round(wait_timeout - (now - started_wait))))
                if rem != self.inactivity_remaining:
                    self.inactivity_remaining = rem
                    self._emit({"type": "countdown", "inactivity_remaining": rem})
                if now - started_wait >= wait_timeout:
                    return None, round((now - started_wait) * 1000)

            try:
                c = audio_q.get(timeout=0.15)
            except queue.Empty:
                continue

            rms = float(np.sqrt(np.mean(c * c)))
            self.last_rms = rms
            self.mic_level = min(1.0, rms * 22.0)
            now = time.monotonic()
            if now - last_emit > 0.10:
                last_emit = now
                self._emit({"type": "level", "mic_level": round(self.mic_level, 4), "last_rms": round(rms, 6), "last_score": round(self.last_score, 4)})

            if not speaking:
                pre.append(c)
                if len(pre) > 7:
                    pre.pop(0)
                if rms >= threshold:
                    speaking = True
                    spoke_at = now
                    last_loud = now
                    self.inactivity_remaining = 0
                    blocks.extend(pre)
                    pre.clear()
                    _wlog(f"Speech started (rms={rms:.4f} >= {threshold:.4f})")
            else:
                blocks.append(c)
                if rms >= threshold * 0.75:
                    last_loud = now
                if now - last_loud >= silence_end:
                    _wlog(f"Speech ended (silence={silence_end:.2f}s, dur={now-spoke_at:.2f}s)")
                    return np.concatenate(blocks), round((now - spoke_at) * 1000)
                if now - spoke_at >= MAX_CMD_SEC:
                    _wlog(f"Max command duration ({MAX_CMD_SEC}s) reached.")
                    return np.concatenate(blocks), round((now - spoke_at) * 1000)

        return None, 0


# Singleton instance shared by FastAPI routes & WebSocket
wake_manager = WakeWordManager()
