export interface SystemMetrics {
  os: string;
  cpu_percent: number;
  cpu_cores: number;
  ram_percent: number;
  ram_used_gb: number;
  ram_total_gb: number;
  disk_percent: number;
  disk_free_gb: number;
  disk_total_gb: number;
  uptime: string;
  battery: { percent: number; plugged: boolean } | null;
  gpu: { name: string; util_percent: number; mem_used_mb: number; mem_total_mb: number } | null;
  volume: { level: number | null; muted: boolean | null };
  local_time: string;
}

export interface JarvisSettings {
  owner_title: string;
  provider: string;
  ollama_model: string;
  openai_model: string;
  gemini_model: string;
  vision_model: string;
  voice_id: string;
  tts_enabled: boolean;
  tts_speed?: number;
  continuous_listening: boolean;
  conversation_mode_enabled?: boolean;
  inactivity_timeout_sec?: number;
  wake_sensitivity?: number;
  vad_sensitivity?: number;
  silence_end_sec?: number;
  stt_language?: string;
  voice_interrupt_enabled?: boolean;
  wake_mic?: string;
  speak_replies: boolean;
  authorized_dirs: string[];
}

export interface PendingConfirmation {
  token: string;
  action: string;
  description: string;
  created_at: string;
}

export interface WebSource {
  title: string;
  url: string;
  snippet: string;
}

export interface JarvisMessage {
  id: number;
  session_id: string;
  role: 'user' | 'assistant' | string;
  content: string;
  provider: string;
  sources: WebSource[];
  created_at: string;
}

export interface MemoryItem {
  id: number;
  category: string;
  title: string;
  content: string;
  importance: number;
  created_at: string;
  updated_at: string;
}

export interface ActivityItem {
  id: number;
  action: string;
  target: string;
  status: string;
  details: string;
  created_at: string;
}

export interface StatusResponse {
  ok: boolean;
  system: SystemMetrics;
  settings: JarvisSettings;
  keys: { elevenlabs: boolean; openai: boolean; gemini: boolean; google_oauth: boolean };
  voice: { daemon_running: boolean; elevenlabs_configured: boolean; whisper_available: boolean; hotkey: string };
  web: { engine: string; available: boolean; requires_key: boolean };
  allowed_commands: string[];
  known_apps: string[];
  known_websites: string[];
  pending_confirmations: PendingConfirmation[];
}

async function reqJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  if (!res.ok) {
    const detail = await res.text().catch(() => '');
    throw new Error(detail || `HTTP ${res.status}`);
  }
  return res.json() as Promise<T>;
}

export const jarvisApi = {
  status: () => reqJson<StatusResponse>('/api/jarvis/status'),
  system: () => reqJson<SystemMetrics>('/api/jarvis/system'),
  conversation: (sessionId = 'default') =>
    reqJson<{ session_id: string; messages: JarvisMessage[] }>(`/api/jarvis/conversations/${sessionId}`),
  clearConversation: (sessionId = 'default') =>
    reqJson<{ ok: boolean }>(`/api/jarvis/conversations/${sessionId}`, { method: 'DELETE' }),
  chat: (message: string, opts?: { session_id?: string; use_web?: boolean | null; provider?: string }) =>
    reqJson<{
      reply: string;
      provider: string;
      sources: WebSource[];
      message: JarvisMessage;
      confirmation?: PendingConfirmation;
    }>('/api/jarvis/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message, session_id: opts?.session_id ?? 'default', use_web: opts?.use_web ?? null, provider: opts?.provider ?? '' }),
    }),
  updateSettings: (updates: Partial<JarvisSettings>) =>
    reqJson<{ ok: boolean; settings: JarvisSettings }>('/api/jarvis/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ updates }),
    }),
  memories: (q = '', category = '') => {
    const p = new URLSearchParams();
    if (q) p.set('q', q);
    if (category) p.set('category', category);
    return reqJson<{ memories: MemoryItem[]; top_commands: { command: string; count: number; last_used: string }[] }>(
      `/api/jarvis/memories?${p.toString()}`,
    );
  },
  addMemory: (payload: { content: string; category: string; title: string; importance: number }) =>
    reqJson<{ ok: boolean; memory: MemoryItem }>('/api/jarvis/memories', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  editMemory: (id: number, payload: { content?: string; category?: string; title?: string; importance?: number }) =>
    reqJson<{ ok: boolean; memory: MemoryItem }>(`/api/jarvis/memories/${id}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  deleteMemory: (id: number) =>
    reqJson<{ ok: boolean }>(`/api/jarvis/memories/${id}`, { method: 'DELETE' }),
  openApp: (target: string) =>
    reqJson<{ ok: boolean; message: string }>('/api/jarvis/automation/open', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target }),
    }),
  closeApp: (target: string) =>
    reqJson<{ ok: boolean; needs_confirmation?: boolean; confirmation?: PendingConfirmation; message?: string }>(
      '/api/jarvis/automation/close',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target }),
      },
    ),
  setVolume: (payload: { level?: number; delta?: number; mute?: boolean }) =>
    reqJson<{ ok: boolean; level?: number; muted?: boolean }>('/api/jarvis/automation/volume', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  runCommand: (command_id: string) =>
    reqJson<{ ok: boolean; output?: string; error?: string }>('/api/jarvis/automation/command', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ command_id }),
    }),
  activity: () => reqJson<{ activity: ActivityItem[] }>('/api/jarvis/activity'),
  confirm: (token: string, approve: boolean) =>
    reqJson<{ ok: boolean; approved?: boolean; message?: string; error?: string }>('/api/jarvis/confirm', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token, approve }),
    }),
  screenshotVision: (prompt = 'Describe what is on my screen and summarize key apps or text.') =>
    reqJson<{ ok: boolean; analysis: string; model: string; image_base64?: string; screenshot_path?: string }>(
      '/api/jarvis/vision/screenshot',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt }),
      },
    ),
  uploadVision: async (file: File, prompt = 'Describe clearly what you see in this image.') => {
    const fd = new FormData();
    fd.append('file', file);
    fd.append('prompt', prompt);
    return reqJson<{ ok: boolean; analysis: string; model: string; image_base64?: string }>(
      '/api/jarvis/vision/analyze',
      { method: 'POST', body: fd },
    );
  },
  stt: async (blob: Blob) => {
    const fd = new FormData();
    fd.append('file', blob, 'voice.webm');
    return reqJson<{ ok: boolean; text: string; engine: string }>('/api/jarvis/voice/stt', {
      method: 'POST',
      body: fd,
    });
  },
  tts: async (text: string, voice_id = ''): Promise<Blob | null> => {
    const res = await fetch('/api/jarvis/voice/tts', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, voice_id }),
    });
    if (!res.ok) return null;
    return res.blob();
  },
  triggerDaemon: () =>
    reqJson<{ ok: boolean; message: string }>('/api/jarvis/voice/trigger-daemon', { method: 'POST' }),
  webSearch: (query: string) =>
    reqJson<{ ok: boolean; query: string; sources: WebSource[] }>('/api/jarvis/web/search', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query, max_results: 5 }),
    }),
  wakeStatus: () => reqJson<WakeSnapshot>('/api/jarvis/wake/status'),
  wakeStart: () => reqJson<WakeSnapshot>('/api/jarvis/wake/start', { method: 'POST' }),
  wakeStop: () => reqJson<WakeSnapshot>('/api/jarvis/wake/stop', { method: 'POST' }),
  wakePause: () => reqJson<WakeSnapshot>('/api/jarvis/wake/pause', { method: 'POST' }),
  wakeResume: () => reqJson<WakeSnapshot>('/api/jarvis/wake/resume', { method: 'POST' }),
  wakeConversation: () => reqJson<WakeSnapshot>('/api/jarvis/wake/conversation', { method: 'POST' }),
  wakeSleep: () => reqJson<WakeSnapshot>('/api/jarvis/wake/sleep', { method: 'POST' }),
  wakeStopTalking: () => reqJson<WakeSnapshot>('/api/jarvis/wake/stop-talking', { method: 'POST' }),
  wakeMics: () =>
    reqJson<{ mics: { index: number; api: string; name: string; label: string; samplerate: number; channels: number }[]; selected: string; active: string }>(
      '/api/jarvis/wake/mics',
    ),
  wakeSetMic: (mic: string) =>
    reqJson<WakeSnapshot>('/api/jarvis/wake/mic', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mic }),
    }),
};

export interface WakeSnapshot {
  type: 'state' | 'level' | 'turn' | 'transcript' | 'error_notice' | 'countdown';
  state: string;
  label: string;
  conversation_active?: boolean;
  inactivity_remaining?: number;
  error: string;
  mic_warning?: string;
  mic_name: string;
  mic_preference?: string;
  mic_level: number;
  last_rms?: number;
  last_score: number;
  threshold: number;
  last_transcript: string;
  last_reply: string;
  last_timings?: { stt_ms?: number; plan_ms?: number; tool_ms?: number; synth_ms?: number; tts_ms?: number; first_audio_ms?: number; total_ms?: number };
  activations: number;
  frames_received?: number;
  model: string;
}
