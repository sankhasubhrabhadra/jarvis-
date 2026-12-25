# J.A.R.V.I.S. 2.0 — Personal AI Assistant

An Iron Man–inspired, local-first personal AI assistant built on top of **[OpenJarvis](https://github.com/open-jarvis/OpenJarvis)** for Windows 11.

Features **always-on hybrid wake-word detection**, **continuous conversation mode** (no repeated wake word), **low-latency streaming voice**, **LLM-based multi-step task planning (24 tools)**, **persistent Chrome automation** (YouTube, Netflix, WhatsApp Web), **SQLite long-term memory**, **read-only Gmail/Calendar grounding**, **web/news intelligence**, and **explicit computer vision**.

---

## Key Features

- **Continuous Conversation Mode:** Say `"Jarvis"` **once** → JARVIS replies `"Yes, boss."` and stays in a continuous loop:
  `STANDBY → WAKE_DETECTED → CONVERSATION_ACTIVE → LISTENING → TRANSCRIBING → PROCESSING → EXECUTING → RESPONDING → LISTENING`
  Returns to `STANDBY` only on `"Goodbye Jarvis"`, `"Go to sleep"`, toggling Conversation Mode OFF, or inactivity timeout (default `45s`).
- **Hybrid Local Wake Word ($0 cloud cost):**
  - Fast path: local `openWakeWord` (`hey_jarvis` ONNX) neural model.
  - Accent & Bluetooth fallback: energy-gated local `faster-whisper` (`small.en` int8) check on real speech bursts (0% CPU when quiet).
  - Supports one-shot commands (e.g., `"Jarvis, open Google Chrome"`).
- **Low-Latency Voice Pipeline:**
  - Direct 16 kHz NumPy `faster-whisper` STT (skips WAV/PyAV overhead).
  - Persistent `httpx.Client` + ElevenLabs `eleven_flash_v2_5` streaming TTS (with 600s cooldown on quota error).
  - Fast persistent in-memory Windows `System.Speech` (SAPI) WAV fallback (`~35 ms` warm, `<1 ms` LRU cached short replies).
  - **Voice interruption (barge-in):** Sustained speech while JARVIS speaks stops playback and captures your new command.
- **Intelligent Multi-Step Planning (24 Structured Tools):**
  - Uses local Ollama (`llama3.1:8b`, with optional OpenAI/Gemini fallback) in structured JSON mode + streaming sentence synthesis.
  - **YouTube (`yt-dlp` + CDP Chrome):** Latest creator videos, search, play, `pause`, `resume`, `fullscreen`, `next`, `mute`, subscriptions.
  - **Netflix:** Searches/plays in persistent Chrome while respecting logins & DRM (never bypasses auth or subscriptions).
  - **WhatsApp Web:** Searches contacts, drafts natural messages, fills the composer, and **always asks for confirmation** before sending (never guesses ambiguous contacts).
  - **Web & News Intelligence:** DuckDuckGo web & news search (with text→news fallback), BeautifulSoup webpage reader, and follow-up `open_search_result(index)` navigation.
  - **Windows 11 Automation:** Open approved apps & websites, open local projects in VS Code, CoreAudio volume control (`pycaw`), authorized-directory file operations, allow-listed read-only commands, and live CPU/RAM/GPU/Disk/Battery telemetry (`psutil` + `nvidia-smi`).
- **Voice Controls:** `"wake up"`, `"go to sleep"` / `"goodbye jarvis"`, `"pause listening"`, `"continue listening"`, `"stop talking"`, `"repeat that"`, `"clear conversation"`.
- **Long-Term Memory & Audit Log:** Persistent SQLite database (`~/.openjarvis/jarvis_memory.db`) with full CRUD UI, prompt recall, frequent commands, confirmations, and operations audit trail.
- **Computer Vision:** Explicit user-triggered screenshot capture (`mss`) and image upload analysis via local Ollama `moondream:latest` (no secret screen or camera monitoring).
- **Futuristic Web HUD (`/jarvis`):** React + TypeScript Arc Core dashboard with real-time WebSocket state/waveform, mic selector, live inactivity countdown, latency breakdown (`STT · Plan · First audio · Total`), confirmation banners, and 8 persisted conversation/latency settings.

---

## Architecture

```text
src/openjarvis/jarvis_core/
├── config.py          # Settings, authorized directories, env-var secret helpers
├── memory_db.py       # SQLite memories, messages, activity_log, confirmations
├── ai_brain.py        # Multi-provider router (Ollama / OpenAI / Gemini)
├── task_engine.py     # LLM JSON intent planner, streaming synthesis & verifier
├── tool_registry.py   # 24 structured tools with permissions & verified handlers
├── browser_ctrl.py    # Persistent visible Chrome automation over CDP (port 9222)
├── youtube_intel.py   # yt-dlp YouTube search & latest-video lookup
├── web_intel.py       # DuckDuckGo web/news search + BeautifulSoup page reader
├── automation.py      # Safe Windows apps, volume, files, telemetry & confirmations
├── vision.py          # Explicit screenshot & uploaded image analysis (moondream)
├── voice.py           # Direct 16kHz Whisper STT, ElevenLabs flash & persistent SAPI
├── wake_engine.py     # Hybrid wake word, continuous conversation FSM & barge-in
└── routes.py          # FastAPI REST endpoints + WS /api/jarvis/ws/wake

frontend/src/
├── lib/jarvisCoreApi.ts
├── components/JarvisCore/
│   ├── ArcCore.tsx    # Animated Arc Reactor core
│   └── Waveform.tsx   # Real-time audio waveform
└── pages/JarvisCorePage.tsx  # Iron Man HUD (/jarvis)
```

---

## Setup & Configuration

### Prerequisites (Windows 11)
- Python 3.11–3.13 + [`uv`](https://docs.astral.sh/uv/)
- Node.js 18+ (for building the frontend)
- [Ollama](https://ollama.com/) with `llama3.1:8b` (and `moondream:latest` for vision)
- Google Chrome installed (for persistent CDP browser automation on port `9222`)

### Environment Variables (Never commit secrets!)
Set securely in Windows User environment variables (PowerShell):

| Variable | Purpose | Required? |
|---|---|---|
| `ELEVENLABS_API_KEY` | ElevenLabs TTS (`eleven_flash_v2_5`) & Scribe STT | Optional (falls back to free SAPI + local Whisper) |
| `ELEVENLABS_VOICE_ID` | ElevenLabs voice ID (default Brian `nPczCjzI2devNBz1zQrb`) | Optional |
| `OPENAI_API_KEY` | OpenAI cloud LLM fallback (`gpt-4o-mini`) | Optional |
| `GEMINI_API_KEY` | Google Gemini cloud LLM fallback (`gemini-2.5-flash`) | Optional |
| `PYTHONUTF8` | Set to `1` to prevent Windows `cp1252` issues | Recommended |

```powershell
[Environment]::SetEnvironmentVariable('ELEVENLABS_API_KEY', 'YOUR_KEY', 'User')
[Environment]::SetEnvironmentVariable('PYTHONUTF8', '1', 'User')
```

### Install & Build
```powershell
uv sync --python 3.13 --extra desktop --extra channel-gmail --extra tools-search
uv pip install yt-dlp beautifulsoup4 playwright mss pycaw comtypes openwakeword scipy scikit-learn
cd frontend
npm install
npx vite build
cd ..
```

### Run
1. Ensure Ollama is running (`ollama serve`) and pull models: `ollama pull llama3.1:8b` and `ollama pull moondream:latest`.
2. Launch visible Chrome with persistent profile & debugging port `9222`:
   ```powershell
   start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="%USERPROFILE%\.openjarvis\browser_profile" "http://127.0.0.1:8000/jarvis" "https://www.netflix.com/browse" "https://web.whatsapp.com" "https://www.youtube.com"
   ```
3. Start the server:
   ```powershell
   jarvis serve --port 8000
   ```
4. Open **`http://127.0.0.1:8000/jarvis`**. Sign in once to Netflix & WhatsApp Web inside the persistent Chrome window.

---

## Security & Safety Rules
- **Confirmation required** before sending WhatsApp messages, closing apps, or deleting files (via HUD Approve/Cancel banner or explicit spoken yes/no).
- **Read-only Gmail & Google Calendar** OAuth scopes only.
- **No arbitrary AI shell execution** — only read-only allow-listed command IDs.
- **Authorized directories only** for file search/read/create/delete.
- **No secrets in git** — keys, OAuth files, WhatsApp auth, Chrome profile, SQLite DB, and logs live outside the repository.
- **Respects DRM & logins** — no bypassing authentication or subscriptions.
- **No secret screen or camera monitoring** — vision runs only on explicit user triggers.

---

## Measured Benchmarks (Local Hardware)
Measured on Windows 11, Ryzen 5 7235HS, 24 GB RAM, RTX 3050 A (4 GB VRAM), Ollama `llama3.1:8b`:
- **TTS (warm persistent SAPI):** `~35 ms` (`<1 ms` LRU cache hit; `~1.6 s` cold first boot)
- **Direct 16 kHz Whisper STT (`small.en`):** `~2.0–2.7 s`
- **Simple actions (`open_app`, `set_volume`, `youtube_control`):** `~3.7–5.3 s` total (`synth=0 ms`)
- **Latest creator YouTube video (`yt-dlp`):** `~6.5 s` total
- **News summary (`web_news` + streaming synth):** `~11.4 s` total
- **Conversation controls (`Goodbye Jarvis`):** `~24 ms`

---

## Credits
Built on top of **[OpenJarvis](https://github.com/open-jarvis/OpenJarvis)** (Apache 2.0 License).
