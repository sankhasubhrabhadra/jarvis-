import { useState, useEffect, useRef, useCallback } from 'react';
import {
  Mic,
  MicOff,
  Square,
  Send,
  Globe,
  Camera,
  ImagePlus,
  Trash2,
  Volume2,
  VolumeX,
  Cpu,
  HardDrive,
  Activity,
  Terminal,
  ShieldAlert,
  Check,
  X,
  Plus,
  Edit3,
  Save,
  Sparkles,
  ExternalLink,
  RefreshCw,
} from 'lucide-react';
import { ArcCore, type CoreState } from '../components/JarvisCore/ArcCore';
import { Waveform } from '../components/JarvisCore/Waveform';
import {
  jarvisApi,
  type StatusResponse,
  type SystemMetrics,
  type JarvisMessage,
  type MemoryItem,
  type ActivityItem,
  type PendingConfirmation,
} from '../lib/jarvisCoreApi';

type Tab = 'command' | 'memory' | 'activity' | 'settings';

export function JarvisCorePage() {
  const [tab, setTab] = useState<Tab>('command');
  const [coreState, setCoreState] = useState<CoreState>('idle');
  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [system, setSystem] = useState<SystemMetrics | null>(null);
  const [clock, setClock] = useState(() => new Date());
  const [messages, setMessages] = useState<JarvisMessage[]>([]);
  const [input, setInput] = useState('');
  const [useWeb, setUseWeb] = useState(false);
  const [busy, setBusy] = useState(false);
  const [errorBanner, setErrorBanner] = useState('');
  const [pendingConf, setPendingConf] = useState<PendingConfirmation | null>(null);
  const [cmdOutput, setCmdOutput] = useState<{ id: string; text: string } | null>(null);

  // Voice & interruptible playback refs
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const mediaRecRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const [analyser, setAnalyser] = useState<AnalyserNode | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const chunksRef = useRef<BlobPart[]>([]);
  const continuousRef = useRef(false);
  const vadRafRef = useRef<number>(0);
  const [wakeState, setWakeState] = useState('STOPPED');
  const [wakeLabel, setWakeLabel] = useState('WAKE WORD OFF');
  const [wakeError, setWakeError] = useState('');
  const [wakeMicWarning, setWakeMicWarning] = useState('');
  const [wakeMicName, setWakeMicName] = useState('');
  const [wakeMicPref, setWakeMicPref] = useState('auto');
  const [wakeMics, setWakeMics] = useState<{ index: number; api: string; name: string; label: string; samplerate: number; channels: number }[]>([]);
  const [wakeTranscript, setWakeTranscript] = useState('');
  const [wakeMicLevel, setWakeMicLevel] = useState(0);
  const [wakeScore, setWakeScore] = useState(0);
  const [wakeThreshold, setWakeThreshold] = useState(0.35);
  const [convActive, setConvActive] = useState(false);
  const [inactivityRem, setInactivityRem] = useState(0);
  const [lastTimings, setLastTimings] = useState<{ stt_ms?: number; plan_ms?: number; tool_ms?: number; synth_ms?: number; tts_ms?: number; first_audio_ms?: number; total_ms?: number } | null>(null);
  const [wakeActivations, setWakeActivations] = useState(0);
  const [wakeConnected, setWakeConnected] = useState(false);
  const [tabHidden, setTabHidden] = useState(false);
  const wakeActiveRef = useRef(false);
  const manualPausedWakeRef = useRef(false);
  const awaitCmdRef = useRef(false);
  const coreStateRef = useRef<CoreState>('idle');

  // Memory state
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [topCmds, setTopCmds] = useState<{ command: string; count: number }[]>([]);
  const [memSearch, setMemSearch] = useState('');
  const [memForm, setMemForm] = useState({ title: '', category: 'fact', content: '', importance: 3 });
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editContent, setEditContent] = useState('');

  // Activity state
  const [activity, setActivity] = useState<ActivityItem[]>([]);

  // Vision upload ref
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const chatEndRef = useRef<HTMLDivElement | null>(null);

  const loadAll = useCallback(async () => {
    try {
      const [st, conv] = await Promise.all([jarvisApi.status(), jarvisApi.conversation('default')]);
      setStatus(st);
      setSystem(st.system);
      setMessages(conv.messages);
      continuousRef.current = st.settings.continuous_listening;
      if (st.pending_confirmations?.length > 0) {
        setPendingConf(st.pending_confirmations[0]);
      }
      setErrorBanner('');
    } catch (e) {
      setErrorBanner(`Cannot reach JARVIS backend: ${e instanceof Error ? e.message : String(e)}`);
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  // Live clock
  useEffect(() => {
    const t = setInterval(() => setClock(new Date()), 1000);
    return () => clearInterval(t);
  }, []);

  // Poll live telemetry every 4s
  useEffect(() => {
    const t = setInterval(() => {
      jarvisApi.system().then(setSystem).catch(() => {});
    }, 4000);
    return () => clearInterval(t);
  }, []);

  // Load tab data lazily
  useEffect(() => {
    if (tab === 'memory') {
      jarvisApi.memories(memSearch).then((r) => {
        setMemories(r.memories);
        setTopCmds(r.top_commands);
      }).catch(() => {});
    } else if (tab === 'activity') {
      jarvisApi.activity().then((r) => setActivity(r.activity)).catch(() => {});
    }
  }, [tab, memSearch]);

  useEffect(() => {
    coreStateRef.current = coreState;
  }, [coreState]);

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, busy]);

  // Track tab visibility honestly
  useEffect(() => {
    const onVis = () => setTabHidden(document.hidden);
    document.addEventListener('visibilitychange', onVis);
    return () => document.removeEventListener('visibilitychange', onVis);
  }, []);

  // Real-time WebSocket connection to local openWakeWord (hey_jarvis ONNX) engine
  useEffect(() => {
    let closed = false;
    let ws: WebSocket | null = null;
    let retryTimer = 0;

    const connect = () => {
      if (closed) return;
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      ws = new WebSocket(`${proto}//${window.location.host}/api/jarvis/ws/wake`);

      ws.onopen = () => {
        setWakeConnected(true);
        jarvisApi.wakeMics().then((r) => {
          setWakeMics(r.mics || []);
          setWakeMicPref(r.selected || 'auto');
          if (r.active) setWakeMicName(r.active);
        }).catch(() => {});
      };

      ws.onmessage = (ev) => {
        try {
          const data = JSON.parse(ev.data);
          if (data.type === 'level') {
            setWakeMicLevel(data.mic_level ?? 0);
            setWakeScore(data.last_score ?? 0);
            if (typeof data.mic_warning === 'string') setWakeMicWarning(data.mic_warning);
            return;
          }
          if (data.type === 'countdown') {
            setInactivityRem(data.inactivity_remaining ?? 0);
            return;
          }
          if (data.type === 'transcript') {
            setWakeTranscript(data.text || '');
            return;
          }
          if (data.type === 'error_notice') {
            setErrorBanner(data.message || 'Voice command error.');
            return;
          }
          if (data.type === 'turn') {
            setWakeTranscript('');
            if (data.timings) setLastTimings(data.timings);
            if (data.confirmation) {
              setPendingConf(data.confirmation);
            }
            const nowIso = new Date().toISOString();
            setMessages((prev) => [
              ...prev,
              {
                id: Date.now(),
                session_id: 'default',
                role: 'user',
                content: data.user,
                provider: 'openwakeword',
                sources: [],
                created_at: nowIso,
              },
              data.message || {
                id: Date.now() + 1,
                session_id: 'default',
                role: 'assistant',
                content: data.assistant,
                provider: 'ollama:llama3.1:8b',
                sources: [],
                created_at: nowIso,
              },
            ]);
            return;
          }
          if (data.type === 'state') {
            setWakeState(data.state);
            setWakeLabel(data.label || data.state);
            setConvActive(Boolean(data.conversation_active));
            setInactivityRem(data.inactivity_remaining ?? 0);
            if (typeof data.threshold === 'number') setWakeThreshold(data.threshold);
            if (data.last_timings && Object.keys(data.last_timings).length > 0) setLastTimings(data.last_timings);
            setWakeError(data.error || '');
            setWakeMicWarning(data.mic_warning || '');
            if (data.mic_name) setWakeMicName(data.mic_name);
            if (data.mic_preference) setWakeMicPref(data.mic_preference);
            setWakeMicLevel(data.mic_level ?? 0);
            setWakeScore(data.last_score ?? 0);
            setWakeActivations(data.activations ?? 0);
            if (data.state === 'STANDBY' || data.state === 'WAKE_DETECTED' || data.state === 'STOPPED' || data.state === 'SLEEPING') {
              setWakeTranscript('');
            }
            wakeActiveRef.current = ['STANDBY', 'WAKE_DETECTED', 'CONVERSATION_ACTIVE', 'LISTENING', 'TRANSCRIBING', 'PROCESSING', 'EXECUTING', 'RESPONDING', 'SLEEPING'].includes(data.state);

            // Drive Arc Core directly from real backend wake state
            if (data.state === 'LISTENING' || data.state === 'WAKE_DETECTED' || data.state === 'CONVERSATION_ACTIVE') {
              setCoreState('listening');
            } else if (data.state === 'TRANSCRIBING' || data.state === 'PROCESSING' || data.state === 'EXECUTING') {
              setCoreState('thinking');
            } else if (data.state === 'RESPONDING') {
              setCoreState('speaking');
            } else if (data.state === 'STANDBY' || data.state === 'STOPPED' || data.state === 'SLEEPING') {
              setCoreState('idle');
            }
          }
        } catch {
          // ignore malformed frame
        }
      };

      ws.onclose = () => {
        setWakeConnected(false);
        if (!closed) {
          retryTimer = window.setTimeout(connect, 2000);
        }
      };

      ws.onerror = () => {
        setWakeConnected(false);
      };
    };

    connect();
    return () => {
      closed = true;
      if (retryTimer) clearTimeout(retryTimer);
      ws?.close();
    };
  }, []);

  // Cleanup mic/audio on unmount
  useEffect(() => {
    return () => {
      audioRef.current?.pause();
      streamRef.current?.getTracks().forEach((tr) => tr.stop());
      audioCtxRef.current?.close().catch(() => {});
    };
  }, []);

  const resumeWakeIfNeeded = useCallback(() => {
    if (manualPausedWakeRef.current) {
      manualPausedWakeRef.current = false;
      void jarvisApi.wakeResume().catch(() => {});
    }
  }, []);

  const stopSpeech = useCallback(() => {
    if (vadRafRef.current) cancelAnimationFrame(vadRafRef.current);
    try {
      window.speechSynthesis?.cancel();
    } catch {
      // ignore
    }
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current = null;
    }
    if (mediaRecRef.current && mediaRecRef.current.state !== 'inactive') {
      mediaRecRef.current.stop();
    }
    streamRef.current?.getTracks().forEach((tr) => tr.stop());
    streamRef.current = null;
    setAnalyser(null);
    setCoreState('idle');
    resumeWakeIfNeeded();
  }, [resumeWakeIfNeeded]);

  const speakWithBrowser = useCallback((text: string) => {
    const synth = window.speechSynthesis;
    if (!synth) {
      setCoreState('idle');
      resumeWakeIfNeeded();
      return;
    }
    try {
      synth.cancel();
      const clean = text.replace(/[*_`#>]+/g, '').trim();
      const utter = new SpeechSynthesisUtterance(clean);
      const voices = synth.getVoices();
      const preferred =
        voices.find((v) => /google uk english male|microsoft george|microsoft ryan|microsoft mark|microsoft david/i.test(v.name)) ||
        voices.find((v) => /^en/i.test(v.lang)) ||
        voices[0];
      if (preferred) utter.voice = preferred;
      utter.rate = 1.02;
      utter.pitch = 0.95;
      utter.onend = () => {
        setCoreState(awaitCmdRef.current ? 'listening' : 'idle');
        if (manualPausedWakeRef.current) {
          resumeWakeIfNeeded();
          return;
        }
        if (!awaitCmdRef.current && continuousRef.current && !wakeActiveRef.current) {
          void startListening();
        }
      };
      utter.onerror = () => {
        setCoreState('idle');
        resumeWakeIfNeeded();
      };
      synth.speak(utter);
    } catch {
      setCoreState('idle');
      resumeWakeIfNeeded();
    }
  }, [resumeWakeIfNeeded]); // eslint-disable-line react-hooks/exhaustive-deps

  const speakText = useCallback(async (text: string) => {
    if (!status?.settings.speak_replies && !awaitCmdRef.current) {
      setCoreState('idle');
      resumeWakeIfNeeded();
      return;
    }
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current = null;
    }
    setCoreState('speaking');
    try {
      const blob = await jarvisApi.tts(text, status?.settings.voice_id);
      if (!blob) {
        // Server TTS unavailable -> fallback to browser voice
        speakWithBrowser(text);
        return;
      }
      const url = URL.createObjectURL(blob);
      const audio = new Audio(url);
      audioRef.current = audio;
      audio.onended = () => {
        URL.revokeObjectURL(url);
        audioRef.current = null;
        setCoreState(awaitCmdRef.current ? 'listening' : 'idle');
        if (manualPausedWakeRef.current) {
          resumeWakeIfNeeded();
          return;
        }
        if (!awaitCmdRef.current && continuousRef.current && !wakeActiveRef.current) {
          void startListening();
        }
      };
      audio.onerror = () => {
        URL.revokeObjectURL(url);
        audioRef.current = null;
        speakWithBrowser(text);
      };
      await audio.play();
    } catch {
      speakWithBrowser(text);
    }
  }, [status?.settings.speak_replies, status?.settings.voice_id, speakWithBrowser, resumeWakeIfNeeded]); // eslint-disable-line react-hooks/exhaustive-deps

  const sendMessage = useCallback(async (textOverride?: string) => {
    const text = (textOverride ?? input).trim();
    if (!text || busy) return;
    setInput('');
    setBusy(true);
    setCoreState('thinking');
    setErrorBanner('');

    // Optimistic user turn
    const tempUser: JarvisMessage = {
      id: Date.now(),
      session_id: 'default',
      role: 'user',
      content: text,
      provider: '',
      sources: [],
      created_at: new Date().toISOString(),
    };
    setMessages((prev) => [...prev, tempUser]);

    try {
      const res = await jarvisApi.chat(text, { use_web: useWeb ? true : null });
      setMessages((prev) => [...prev, res.message]);
      if (res.confirmation) {
        setPendingConf(res.confirmation);
      }
      void speakText(res.reply);
    } catch (e) {
      setErrorBanner(`Request failed: ${e instanceof Error ? e.message : String(e)}`);
      setCoreState('idle');
      resumeWakeIfNeeded();
    } finally {
      setBusy(false);
    }
  }, [input, busy, useWeb, speakText, resumeWakeIfNeeded]);

  const startListening = useCallback(async () => {
    if (coreState === 'listening') {
      if (vadRafRef.current) cancelAnimationFrame(vadRafRef.current);
      if (mediaRecRef.current && mediaRecRef.current.state !== 'inactive') {
        mediaRecRef.current.stop();
      }
      return;
    }
    const wasWakeActive = wakeActiveRef.current;
    stopSpeech();
    if (wasWakeActive) {
      manualPausedWakeRef.current = true;
      try {
        await jarvisApi.wakePause();
      } catch {
        // continue even if backend wake endpoint is unreachable
      }
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      streamRef.current = stream;
      const ctx = new AudioContext();
      audioCtxRef.current = ctx;
      const src = ctx.createMediaStreamSource(stream);
      const node = ctx.createAnalyser();
      node.fftSize = 512;
      src.connect(node);
      setAnalyser(node);

      const rec = new MediaRecorder(stream);
      mediaRecRef.current = rec;
      chunksRef.current = [];
      setCoreState('listening');

      // Adaptive silence detection:
      // 1) Measure room background noise for 0.4s
      // 2) Set dynamic speech threshold above background noise
      // 3) Auto-stop 1.1s after voice drops back to background level
      const timeData = new Uint8Array(node.fftSize);
      const startTs = performance.now();
      const calSamples: number[] = [];
      let threshold = 0.04;
      let calibrated = false;
      let spokeAt = 0;
      let lastLoudAt = 0;
      let stopping = false;

      const finish = () => {
        if (stopping) return;
        stopping = true;
        if (vadRafRef.current) cancelAnimationFrame(vadRafRef.current);
        if (rec.state !== 'inactive') rec.stop();
      };

      const checkSilence = () => {
        if (stopping || rec.state === 'inactive') return;
        node.getByteTimeDomainData(timeData);
        let sum = 0;
        for (let i = 0; i < timeData.length; i++) {
          const v = (timeData[i] - 128) / 128;
          sum += v * v;
        }
        const rms = Math.sqrt(sum / timeData.length);
        const now = performance.now();
        const elapsed = now - startTs;

        if (!calibrated) {
          calSamples.push(rms);
          if (elapsed >= 400) {
            calSamples.sort((a, b) => a - b);
            const floor = calSamples[Math.floor(calSamples.length / 2)] || 0.005;
            threshold = Math.max(0.035, Math.min(0.18, floor * 2.8));
            calibrated = true;
          }
          vadRafRef.current = requestAnimationFrame(checkSilence);
          return;
        }

        // Only count as speech if clearly above calibrated background noise
        if (!spokeAt) {
          if (rms >= threshold) {
            spokeAt = now;
            lastLoudAt = now;
          } else if (elapsed > 7000) {
            finish();
            return;
          }
        } else {
          if (rms >= threshold * 0.85) {
            lastLoudAt = now;
          }
          // Stop 1.1s after user stops talking
          if (now - lastLoudAt > 1100) {
            finish();
            return;
          }
          // Max 8s per spoken command even in a noisy room
          if (now - spokeAt > 8000) {
            finish();
            return;
          }
        }
        if (elapsed > 12000) {
          finish();
          return;
        }
        vadRafRef.current = requestAnimationFrame(checkSilence);
      };

      rec.ondataavailable = (ev) => {
        if (ev.data.size > 0) chunksRef.current.push(ev.data);
      };
      rec.onstop = async () => {
        if (vadRafRef.current) cancelAnimationFrame(vadRafRef.current);
        stream.getTracks().forEach((tr) => tr.stop());
        streamRef.current = null;
        setAnalyser(null);
        ctx.close().catch(() => {});
        const blob = new Blob(chunksRef.current, { type: rec.mimeType || 'audio/webm' });
        if (!spokeAt || blob.size < 1000) {
          setErrorBanner("Sorry boss, I couldn't understand that. Please try again.");
          setCoreState('idle');
          resumeWakeIfNeeded();
          return;
        }
        setCoreState('thinking');
        try {
          const sttRes = await jarvisApi.stt(blob);
          if (sttRes.ok && sttRes.text.trim()) {
            await sendMessage(sttRes.text.trim());
          } else {
            setErrorBanner("Sorry boss, I couldn't understand that. Please try again.");
            setCoreState('idle');
            resumeWakeIfNeeded();
          }
        } catch (e) {
          setErrorBanner(`Sorry boss, I couldn't understand that. (${e instanceof Error ? e.message : String(e)})`);
          setCoreState('idle');
          resumeWakeIfNeeded();
        }
      };

      rec.start();
      vadRafRef.current = requestAnimationFrame(checkSilence);
    } catch (e) {
      setErrorBanner(`Microphone unavailable: ${e instanceof Error ? e.message : String(e)}`);
      setCoreState('idle');
      resumeWakeIfNeeded();
    }
  }, [coreState, stopSpeech, sendMessage, resumeWakeIfNeeded]);

  const handleScreenshot = async () => {
    setBusy(true);
    setCoreState('thinking');
    try {
      const res = await jarvisApi.screenshotVision(
        input.trim() || 'Describe clearly what is currently on my screen and summarize key apps or text.',
      );
      setMessages((prev) => [
        ...prev,
        {
          id: Date.now(),
          session_id: 'default',
          role: 'user',
          content: '[Screenshot Vision Analysis]',
          provider: '',
          sources: [],
          created_at: new Date().toISOString(),
        },
        {
          id: Date.now() + 1,
          session_id: 'default',
          role: 'assistant',
          content: res.analysis,
          provider: `vision:${res.model}`,
          sources: [],
          created_at: new Date().toISOString(),
        },
      ]);
      void speakText(res.analysis);
    } catch (e) {
      setErrorBanner(`Screenshot failed: ${e instanceof Error ? e.message : String(e)}`);
      setCoreState('idle');
    } finally {
      setBusy(false);
    }
  };

  const handleImageUpload = async (file: File) => {
    setBusy(true);
    setCoreState('thinking');
    try {
      const res = await jarvisApi.uploadVision(file, input.trim() || 'Describe clearly what you see in this image.');
      setMessages((prev) => [
        ...prev,
        {
          id: Date.now(),
          session_id: 'default',
          role: 'user',
          content: `[Image: ${file.name}]`,
          provider: '',
          sources: [],
          created_at: new Date().toISOString(),
        },
        {
          id: Date.now() + 1,
          session_id: 'default',
          role: 'assistant',
          content: res.analysis,
          provider: `vision:${res.model}`,
          sources: [],
          created_at: new Date().toISOString(),
        },
      ]);
      void speakText(res.analysis);
    } catch (e) {
      setErrorBanner(`Image analysis failed: ${e instanceof Error ? e.message : String(e)}`);
      setCoreState('idle');
    } finally {
      setBusy(false);
    }
  };

  const handleQuickApp = async (target: string) => {
    try {
      const res = await jarvisApi.openApp(target);
      setMessages((prev) => [
        ...prev,
        {
          id: Date.now(),
          session_id: 'default',
          role: 'assistant',
          content: res.message,
          provider: 'automation',
          sources: [],
          created_at: new Date().toISOString(),
        },
      ]);
      if (tab === 'activity') {
        jarvisApi.activity().then((r) => setActivity(r.activity)).catch(() => {});
      }
    } catch (e) {
      setErrorBanner(String(e));
    }
  };

  const handleVolume = async (payload: { level?: number; mute?: boolean }) => {
    try {
      const res = await jarvisApi.setVolume(payload);
      if (res.ok && system) {
        setSystem({ ...system, volume: { level: res.level ?? system.volume.level, muted: res.muted ?? system.volume.muted } });
      }
    } catch (e) {
      setErrorBanner(String(e));
    }
  };

  const handleConfirmDecision = async (approve: boolean) => {
    if (!pendingConf) return;
    try {
      const res = await jarvisApi.confirm(pendingConf.token, approve);
      setPendingConf(null);
      setMessages((prev) => [
        ...prev,
        {
          id: Date.now(),
          session_id: 'default',
          role: 'assistant',
          content: res.message || res.error || 'Done.',
          provider: 'security',
          sources: [],
          created_at: new Date().toISOString(),
        },
      ]);
    } catch (e) {
      setErrorBanner(String(e));
    }
  };

  const handleRunCommand = async (id: string) => {
    try {
      const res = await jarvisApi.runCommand(id);
      setCmdOutput({ id, text: res.output || res.error || 'No output.' });
    } catch (e) {
      setCmdOutput({ id, text: String(e) });
    }
  };

  const handleUpdateSetting = async (updates: Record<string, unknown>) => {
    try {
      const res = await jarvisApi.updateSettings(updates);
      setStatus((prev) => (prev ? { ...prev, settings: res.settings } : prev));
      continuousRef.current = res.settings.continuous_listening;
    } catch (e) {
      setErrorBanner(String(e));
    }
  };

  const handleAddMemory = async () => {
    if (!memForm.content.trim()) return;
    await jarvisApi.addMemory(memForm);
    setMemForm({ title: '', category: 'fact', content: '', importance: 3 });
    const r = await jarvisApi.memories(memSearch);
    setMemories(r.memories);
    setTopCmds(r.top_commands);
  };

  const handleSaveEdit = async (id: number) => {
    await jarvisApi.editMemory(id, { content: editContent });
    setEditingId(null);
    const r = await jarvisApi.memories(memSearch);
    setMemories(r.memories);
  };

  const handleDeleteMemory = async (id: number) => {
    await jarvisApi.deleteMemory(id);
    const r = await jarvisApi.memories(memSearch);
    setMemories(r.memories);
  };

  const quickApps = [
    { label: 'Netflix', id: 'netflix' },
    { label: 'Chrome', id: 'chrome' },
    { label: 'VS Code', id: 'vscode' },
    { label: 'Spotify', id: 'spotify' },
    { label: 'WhatsApp', id: 'whatsapp' },
    { label: 'YouTube', id: 'youtube' },
    { label: 'Gmail', id: 'gmail' },
    { label: 'Calendar', id: 'calendar' },
    { label: 'Calculator', id: 'calculator' },
    { label: 'Notepad', id: 'notepad' },
  ];

  const cardStyle = {
    background: 'rgba(6, 16, 32, 0.85)',
    border: '1px solid rgba(0, 212, 255, 0.2)',
    boxShadow: '0 0 24px rgba(0, 212, 255, 0.04)',
  };

  return (
    <div
      className="flex flex-col h-full w-full overflow-hidden text-cyan-50"
      style={{
        background:
          'radial-gradient(circle at 20% 0%, rgba(14, 165, 233, 0.14), transparent 40%), radial-gradient(circle at 85% 90%, rgba(0, 212, 255, 0.1), transparent 45%), #030812',
      }}
    >
      {/* Top HUD Bar */}
      <header
        className="flex flex-wrap items-center justify-between gap-3 px-5 py-3 shrink-0"
        style={{ borderBottom: '1px solid rgba(0, 212, 255, 0.18)', background: 'rgba(2, 8, 20, 0.9)' }}
      >
        <div className="flex items-center gap-3">
          <div
            className="w-2.5 h-2.5 rounded-full"
            style={{
              background: status?.ok ? '#22d3ee' : '#f59e0b',
              boxShadow: status?.ok ? '0 0 10px #22d3ee' : '0 0 10px #f59e0b',
            }}
          />
          <div>
            <h1 className="text-base font-bold tracking-[0.22em] text-cyan-200" style={{ fontFamily: 'var(--font-display)' }}>
              J.A.R.V.I.S. CORE
            </h1>
            <p className="text-[10px] tracking-[0.16em] text-cyan-400/70" style={{ fontFamily: 'var(--font-hud)' }}>
              {status ? `PROVIDER: ${status.settings.provider.toUpperCase()} (${status.settings.ollama_model})` : 'CONNECTING...'}
            </p>
          </div>
        </div>

        {/* Navigation Tabs */}
        <nav className="flex items-center gap-1">
          {(['command', 'memory', 'activity', 'settings'] as Tab[]).map((t) => (
            <button
              key={t}
              onClick={() => setTab(t)}
              className="px-3 py-1.5 rounded text-xs uppercase tracking-[0.14em] transition-colors cursor-pointer"
              style={{
                fontFamily: 'var(--font-hud)',
                background: tab === t ? 'rgba(0, 212, 255, 0.18)' : 'transparent',
                color: tab === t ? '#67e8f9' : 'rgba(186, 230, 253, 0.65)',
                border: tab === t ? '1px solid rgba(0, 212, 255, 0.45)' : '1px solid transparent',
              }}
            >
              {t}
            </button>
          ))}
        </nav>

        {/* Clock */}
        <div className="text-right" style={{ fontFamily: 'var(--font-hud)' }}>
          <div className="text-sm font-semibold text-cyan-200 tracking-wider">
            {clock.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}
          </div>
          <div className="text-[10px] text-cyan-400/70 uppercase tracking-widest">
            {clock.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' })}
          </div>
        </div>
      </header>

      {errorBanner && (
        <div className="px-5 py-2 text-xs flex items-center justify-between bg-red-950/70 border-b border-red-500/40 text-red-200">
          <span>{errorBanner}</span>
          <button onClick={() => setErrorBanner('')} className="cursor-pointer"><X size={14} /></button>
        </div>
      )}

      {/* Confirmation Banner (Security Rule!) */}
      {pendingConf && (
        <div className="px-5 py-2.5 flex items-center justify-between gap-4 bg-amber-950/80 border-b border-amber-400/50 text-amber-100 text-xs">
          <div className="flex items-center gap-2">
            <ShieldAlert size={16} className="text-amber-300 shrink-0" />
            <span><strong>Confirmation required:</strong> {pendingConf.description}</span>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <button
              onClick={() => void handleConfirmDecision(true)}
              className="flex items-center gap-1 px-3 py-1 rounded bg-emerald-600/80 hover:bg-emerald-500 text-white cursor-pointer"
            >
              <Check size={13} /> Approve
            </button>
            <button
              onClick={() => void handleConfirmDecision(false)}
              className="flex items-center gap-1 px-3 py-1 rounded bg-zinc-700 hover:bg-zinc-600 text-white cursor-pointer"
            >
              <X size={13} /> Cancel
            </button>
          </div>
        </div>
      )}

      {/* Main Content */}
      <div className="flex-1 min-h-0 overflow-y-auto p-4">
        {tab === 'command' && (
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 h-full min-h-[540px]">
            {/* Left: Arc Core + Voice */}
            <section className="lg:col-span-3 flex flex-col gap-3 rounded-xl p-4" style={cardStyle}>
              <ArcCore
                state={coreState}
                onClick={() => void startListening()}
                sublabel={
                  !wakeConnected
                    ? 'WS OFFLINE'
                    : wakeState === 'STANDBY'
                    ? 'STANDING BY'
                    : wakeState === 'WAKE_DETECTED'
                    ? 'DETECTED'
                    : wakeState === 'CONVERSATION_ACTIVE'
                    ? 'ACTIVE'
                    : wakeState === 'LISTENING'
                    ? 'LISTENING'
                    : wakeState === 'TRANSCRIBING'
                    ? 'TRANSCRIBING'
                    : wakeState === 'PROCESSING'
                    ? 'PROCESSING'
                    : wakeState === 'EXECUTING'
                    ? 'EXECUTING'
                    : wakeState === 'RESPONDING'
                    ? 'RESPONDING'
                    : wakeState === 'SLEEPING'
                    ? 'SLEEPING'
                    : wakeState === 'PAUSED'
                    ? 'PAUSED'
                    : wakeState === 'ERROR'
                    ? 'ERROR'
                    : undefined
                }
              />
              <Waveform state={coreState} analyser={analyser} micLevel={wakeMicLevel} />

              {/* Real-time Continuous Conversation & Wake status readout */}
              {(() => {
                const isRunning = ['STANDBY', 'WAKE_DETECTED', 'CONVERSATION_ACTIVE', 'LISTENING', 'TRANSCRIBING', 'PROCESSING', 'EXECUTING', 'RESPONDING', 'SLEEPING'].includes(wakeState);
                const badgeColor =
                  !wakeConnected || wakeState === 'ERROR'
                    ? '#f87171'
                    : convActive && (wakeState === 'LISTENING' || wakeState === 'CONVERSATION_ACTIVE')
                    ? '#10b981'
                    : wakeState === 'WAKE_DETECTED'
                    ? '#34d399'
                    : wakeState === 'TRANSCRIBING'
                    ? '#fbbf24'
                    : wakeState === 'PROCESSING' || wakeState === 'EXECUTING'
                    ? '#38bdf8'
                    : wakeState === 'RESPONDING'
                    ? '#a78bfa'
                    : wakeState === 'STANDBY'
                    ? '#22d3ee'
                    : '#94a3b8';
                return (
                  <div
                    className="rounded-lg p-2.5 flex flex-col gap-1.5"
                    style={{
                      background: 'rgba(2, 12, 28, 0.85)',
                      border: `1px solid ${badgeColor}66`,
                    }}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span
                        className="text-[10px] font-bold tracking-[0.14em] truncate"
                        style={{ color: badgeColor, fontFamily: 'var(--font-hud)' }}
                      >
                        {!wakeConnected ? 'BACKEND DISCONNECTED — NOT LISTENING' : wakeLabel}
                      </span>
                      <span
                        className="w-2 h-2 rounded-full shrink-0"
                        style={{
                          background: badgeColor,
                          boxShadow: isRunning && wakeConnected ? `0 0 8px ${badgeColor}` : 'none',
                        }}
                      />
                    </div>
                    {convActive && wakeConnected && (
                      <div className="flex items-center justify-between text-[9px] font-semibold px-2 py-0.5 rounded bg-emerald-950/60 border border-emerald-500/40 text-emerald-300" style={{ fontFamily: 'var(--font-hud)' }}>
                        <span>● CONVERSATION MODE ACTIVE</span>
                        {inactivityRem > 0 && <span>Sleep in {inactivityRem}s</span>}
                      </div>
                    )}
                    <div className="w-full h-1.5 rounded-full bg-slate-900 overflow-hidden">
                      <div
                        className="h-full transition-all duration-100 rounded-full"
                        style={{
                          width: `${Math.min(100, Math.round(wakeMicLevel * 100))}%`,
                          background: `linear-gradient(90deg, #0284c7, ${badgeColor})`,
                        }}
                      />
                    </div>
                    <div className="flex items-center justify-between text-[9px] text-cyan-300/70" style={{ fontFamily: 'var(--font-hud)' }}>
                      <span>Score: {wakeScore.toFixed(2)} / {wakeThreshold.toFixed(2)}</span>
                      <span>Wakes: {wakeActivations}</span>
                    </div>
                    {lastTimings && lastTimings.total_ms ? (
                      <div className="text-[8.5px] text-cyan-300/65 flex items-center justify-between" style={{ fontFamily: 'var(--font-hud)' }}>
                        <span>STT {(lastTimings.stt_ms ?? 0)}ms · Plan {(lastTimings.plan_ms ?? 0)}ms</span>
                        <span>First {(lastTimings.first_audio_ms ?? 0)}ms · Total {((lastTimings.total_ms ?? 0) / 1000).toFixed(1)}s</span>
                      </div>
                    ) : null}
                    {wakeTranscript && (
                      <div className="text-[10px] text-amber-200 bg-amber-950/40 border border-amber-500/30 rounded px-2 py-1 truncate">
                        Heard: &quot;{wakeTranscript}&quot;
                      </div>
                    )}
                    {wakeMicName && (
                      <div className="text-[9px] text-cyan-400/65 truncate" title={wakeMicName}>
                        Active mic: {wakeMicName}
                      </div>
                    )}
                  </div>
                );
              })()}

              {/* Conversation quick toggle */}
              <div className="grid grid-cols-2 gap-2">
                <button
                  onClick={() => void (convActive ? jarvisApi.wakeSleep() : jarvisApi.wakeConversation()).catch(() => {})}
                  className="py-1.5 rounded-lg text-[10px] font-semibold tracking-wider cursor-pointer transition-all"
                  style={{
                    fontFamily: 'var(--font-hud)',
                    background: convActive ? 'rgba(245, 158, 11, 0.2)' : 'rgba(16, 185, 129, 0.2)',
                    border: convActive ? '1px solid rgba(251, 191, 36, 0.6)' : '1px solid rgba(52, 211, 153, 0.6)',
                    color: convActive ? '#fde68a' : '#6ee7b7',
                  }}
                >
                  {convActive ? 'GO TO SLEEP' : 'WAKE / TALK'}
                </button>
                <button
                  onClick={() => void jarvisApi.wakeStopTalking().catch(() => {})}
                  className="py-1.5 rounded-lg text-[10px] font-semibold tracking-wider cursor-pointer transition-all"
                  style={{
                    fontFamily: 'var(--font-hud)',
                    background: 'rgba(15, 23, 42, 0.8)',
                    border: '1px solid rgba(148, 163, 184, 0.35)',
                    color: '#cbd5e1',
                  }}
                >
                  STOP TALKING
                </button>
              </div>

              {/* Mic selector (switch between Auto / Headset / Laptop array) */}
              <div className="flex flex-col gap-1">
                <label className="text-[9px] uppercase tracking-widest text-cyan-400/70" style={{ fontFamily: 'var(--font-hud)' }}>
                  Wake Microphone
                </label>
                <select
                  value={wakeMicPref}
                  onChange={async (e) => {
                    const val = e.target.value;
                    setWakeMicPref(val);
                    try {
                      await jarvisApi.wakeSetMic(val);
                    } catch (err) {
                      setErrorBanner(`Mic switch failed: ${err instanceof Error ? err.message : String(err)}`);
                    }
                  }}
                  className="w-full rounded-md px-2 py-1.5 text-[10px] bg-slate-950/90 border border-cyan-500/30 text-cyan-100 focus:outline-none focus:border-cyan-400"
                >
                  <option value="auto">Auto (Strongest Live Mic)</option>
                  {wakeMics.map((m) => (
                    <option key={m.label} value={m.label}>
                      {m.api}: {m.name} ({m.samplerate} Hz)
                    </option>
                  ))}
                </select>
              </div>

              {!wakeConnected && (
                <div className="rounded-md px-2.5 py-1.5 text-[10px] bg-red-950/70 border border-red-500/40 text-red-200">
                  WebSocket offline — JARVIS cannot report live wake-word state until reconnected.
                </div>
              )}
              {wakeConnected && wakeState === 'ERROR' && wakeError && (
                <div className="rounded-md px-2.5 py-1.5 text-[10px] bg-red-950/70 border border-red-500/40 text-red-200">
                  Mic error: {wakeError}
                </div>
              )}
              {wakeConnected && wakeMicWarning && wakeState !== 'ERROR' && (
                <div className="rounded-md px-2.5 py-1.5 text-[10px] bg-amber-950/70 border border-amber-500/40 text-amber-200">
                  {wakeMicWarning}
                </div>
              )}
              {tabHidden && wakeConnected && (
                <div className="rounded-md px-2.5 py-1.5 text-[10px] bg-amber-950/60 border border-amber-500/40 text-amber-200">
                  Tab is hidden — local Python wake-word service keeps listening on your laptop.
                </div>
              )}

              <button
                onClick={async () => {
                  const isActive = ['STANDBY', 'WAKE_DETECTED', 'CONVERSATION_ACTIVE', 'LISTENING', 'TRANSCRIBING', 'PROCESSING', 'EXECUTING', 'RESPONDING', 'SLEEPING', 'PAUSED'].includes(wakeState);
                  try {
                    if (isActive) {
                      manualPausedWakeRef.current = false;
                      await jarvisApi.wakeStop();
                    } else {
                      await jarvisApi.wakeStart();
                    }
                  } catch (e) {
                    setErrorBanner(`Wake-word control failed: ${e instanceof Error ? e.message : String(e)}`);
                  }
                }}
                className="w-full py-2 rounded-lg text-[11px] font-semibold tracking-wider cursor-pointer transition-all"
                style={{
                  fontFamily: 'var(--font-hud)',
                  background: ['STANDBY', 'WAKE_DETECTED', 'CONVERSATION_ACTIVE', 'LISTENING', 'TRANSCRIBING', 'PROCESSING', 'EXECUTING', 'RESPONDING', 'SLEEPING'].includes(wakeState)
                    ? 'rgba(16, 185, 129, 0.22)'
                    : 'rgba(0, 212, 255, 0.12)',
                  border: ['STANDBY', 'WAKE_DETECTED', 'CONVERSATION_ACTIVE', 'LISTENING', 'TRANSCRIBING', 'PROCESSING', 'EXECUTING', 'RESPONDING', 'SLEEPING'].includes(wakeState)
                    ? '1px solid rgba(52, 211, 153, 0.6)'
                    : '1px solid rgba(0, 212, 255, 0.35)',
                  color: ['STANDBY', 'WAKE_DETECTED', 'CONVERSATION_ACTIVE', 'LISTENING', 'TRANSCRIBING', 'PROCESSING', 'EXECUTING', 'RESPONDING', 'SLEEPING'].includes(wakeState)
                    ? '#6ee7b7'
                    : '#a5f3fc',
                }}
              >
                {['STANDBY', 'WAKE_DETECTED', 'CONVERSATION_ACTIVE', 'LISTENING', 'TRANSCRIBING', 'PROCESSING', 'EXECUTING', 'RESPONDING', 'SLEEPING', 'PAUSED'].includes(wakeState)
                  ? '● STOP WAKE WORD ("JARVIS")'
                  : '○ START WAKE WORD ("JARVIS")'}
              </button>

              <div className="grid grid-cols-2 gap-2 mt-1">
                <button
                  onClick={() => void startListening()}
                  className="flex items-center justify-center gap-1.5 py-2.5 rounded-lg text-xs font-semibold tracking-wider cursor-pointer transition-all"
                  style={{
                    background: coreState === 'listening' ? 'rgba(239, 68, 68, 0.25)' : 'rgba(0, 212, 255, 0.18)',
                    border: coreState === 'listening' ? '1px solid #ef4444' : '1px solid rgba(0, 212, 255, 0.5)',
                    color: coreState === 'listening' ? '#fecaca' : '#a5f3fc',
                  }}
                >
                  {coreState === 'listening' ? <MicOff size={15} /> : <Mic size={15} />}
                  {coreState === 'listening' ? 'STOP MIC' : 'SPEAK'}
                </button>
                <button
                  onClick={stopSpeech}
                  className="flex items-center justify-center gap-1.5 py-2.5 rounded-lg text-xs font-semibold tracking-wider cursor-pointer transition-all"
                  style={{
                    background: 'rgba(15, 23, 42, 0.8)',
                    border: '1px solid rgba(148, 163, 184, 0.3)',
                    color: '#cbd5e1',
                  }}
                >
                  <Square size={13} /> INTERRUPT
                </button>
              </div>
              <p className="text-[9.5px] text-center text-cyan-400/65 leading-snug" style={{ fontFamily: 'var(--font-hud)' }}>
                Hands-free: say &quot;Jarvis&quot; anytime (local openWakeWord). Manual SPEAK requires Chrome mic permission (localhost/HTTPS).
              </p>

              {/* Explicit toggles */}
              <div className="flex flex-col gap-2 pt-2 border-t border-cyan-500/15 text-xs">
                <label className="flex items-center justify-between cursor-pointer text-cyan-200/80">
                  <span>Speak replies (Brian)</span>
                  <input
                    type="checkbox"
                    checked={Boolean(status?.settings.speak_replies)}
                    onChange={(e) => void handleUpdateSetting({ speak_replies: e.target.checked })}
                    className="accent-cyan-400"
                  />
                </label>
                <label className="flex items-center justify-between cursor-pointer text-cyan-200/80">
                  <span>Continuous listen</span>
                  <input
                    type="checkbox"
                    checked={Boolean(status?.settings.continuous_listening)}
                    onChange={(e) => void handleUpdateSetting({ continuous_listening: e.target.checked })}
                    className="accent-cyan-400"
                  />
                </label>
              </div>

              <button
                onClick={() => void jarvisApi.triggerDaemon().then((r) => {
                  if (!r.ok) setErrorBanner(r.message);
                })}
                className="mt-auto py-2 rounded-lg text-[11px] tracking-wider cursor-pointer transition-colors"
                style={{
                  fontFamily: 'var(--font-hud)',
                  background: status?.voice.daemon_running ? 'rgba(16, 185, 129, 0.14)' : 'rgba(100, 116, 139, 0.15)',
                  border: status?.voice.daemon_running ? '1px solid rgba(52, 211, 153, 0.4)' : '1px solid rgba(148, 163, 184, 0.25)',
                  color: status?.voice.daemon_running ? '#6ee7b7' : '#94a3b8',
                }}
              >
                {status?.voice.daemon_running
                  ? `DESKTOP HOTKEY LIVE (${status.voice.hotkey})`
                  : 'DESKTOP DAEMON OFFLINE'}
              </button>
            </section>

            {/* Center: Conversation Panel */}
            <section className="lg:col-span-6 flex flex-col rounded-xl overflow-hidden" style={cardStyle}>
              <div className="flex items-center justify-between px-4 py-2.5 border-b border-cyan-500/15">
                <div className="flex items-center gap-2 text-xs tracking-[0.16em] text-cyan-300" style={{ fontFamily: 'var(--font-hud)' }}>
                  <Sparkles size={14} /> CONVERSATION LOG
                </div>
                <button
                  onClick={async () => {
                    await jarvisApi.clearConversation('default');
                    setMessages([]);
                  }}
                  className="flex items-center gap-1 text-[11px] text-cyan-300/70 hover:text-cyan-100 cursor-pointer"
                >
                  <Trash2 size={13} /> Clear
                </button>
              </div>

              <div className="flex-1 overflow-y-auto p-4 space-y-3 min-h-[280px] max-h-[520px]">
                {messages.length === 0 && (
                  <div className="text-center py-12 text-cyan-300/50 text-sm">
                    <p className="tracking-widest uppercase text-xs mb-2" style={{ fontFamily: 'var(--font-hud)' }}>
                      Systems Online
                    </p>
                    <p>Ask anything, say &quot;What is my day like?&quot;, &quot;Open Netflix&quot;, or analyze a screenshot.</p>
                  </div>
                )}
                {messages.map((m) => (
                  <div
                    key={m.id}
                    className={`flex flex-col ${m.role === 'user' ? 'items-end' : 'items-start'}`}
                  >
                    <div
                      className="max-w-[88%] rounded-xl px-3.5 py-2.5 text-sm leading-relaxed whitespace-pre-wrap"
                      style={{
                        background:
                          m.role === 'user' ? 'rgba(14, 165, 233, 0.22)' : 'rgba(8, 22, 44, 0.92)',
                        border:
                          m.role === 'user'
                            ? '1px solid rgba(56, 189, 248, 0.45)'
                            : '1px solid rgba(0, 212, 255, 0.18)',
                        color: m.role === 'user' ? '#e0f2fe' : '#cffafe',
                      }}
                    >
                      {m.content}
                    </div>
                    {m.sources && m.sources.length > 0 && (
                      <div className="flex flex-wrap gap-1.5 mt-1.5 max-w-[88%]">
                        {m.sources.map((s, idx) => (
                          <a
                            key={idx}
                            href={s.url}
                            target="_blank"
                            rel="noreferrer"
                            className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[10px] bg-cyan-950/70 border border-cyan-500/30 text-cyan-300 hover:text-cyan-100"
                          >
                            <ExternalLink size={10} /> {s.title.slice(0, 32)}
                          </a>
                        ))}
                      </div>
                    )}
                    {m.provider && (
                      <span className="text-[9px] text-cyan-400/50 mt-0.5 px-1" style={{ fontFamily: 'var(--font-hud)' }}>
                        {m.provider}
                      </span>
                    )}
                  </div>
                ))}
                {busy && (
                  <div className="text-xs text-cyan-300 animate-pulse px-2" style={{ fontFamily: 'var(--font-hud)' }}>
                    PROCESSING REQUEST...
                  </div>
                )}
                <div ref={chatEndRef} />
              </div>

              {/* Input bar */}
              <div className="p-3 border-t border-cyan-500/15 bg-slate-950/60">
                <div className="flex items-center gap-2">
                  <button
                    onClick={() => setUseWeb((v) => !v)}
                    title="Toggle web search grounding"
                    className="p-2 rounded-lg cursor-pointer transition-colors"
                    style={{
                      background: useWeb ? 'rgba(0, 212, 255, 0.22)' : 'rgba(15, 23, 42, 0.8)',
                      border: useWeb ? '1px solid #22d3ee' : '1px solid rgba(148, 163, 184, 0.25)',
                      color: useWeb ? '#67e8f9' : '#94a3b8',
                    }}
                  >
                    <Globe size={16} />
                  </button>
                  <button
                    onClick={() => void handleScreenshot()}
                    title="Capture & analyze screenshot (explicit action)"
                    className="p-2 rounded-lg cursor-pointer bg-slate-900/80 border border-slate-700/60 text-cyan-300 hover:border-cyan-400/60"
                  >
                    <Camera size={16} />
                  </button>
                  <button
                    onClick={() => fileInputRef.current?.click()}
                    title="Analyze an image file"
                    className="p-2 rounded-lg cursor-pointer bg-slate-900/80 border border-slate-700/60 text-cyan-300 hover:border-cyan-400/60"
                  >
                    <ImagePlus size={16} />
                  </button>
                  <input
                    ref={fileInputRef}
                    type="file"
                    accept="image/*"
                    className="hidden"
                    onChange={(e) => {
                      const f = e.target.files?.[0];
                      if (f) void handleImageUpload(f);
                      e.target.value = '';
                    }}
                  />
                  <input
                    value={input}
                    onChange={(e) => setInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !e.shiftKey) {
                        e.preventDefault();
                        void sendMessage();
                      }
                    }}
                    placeholder="Type a command or ask JARVIS..."
                    className="flex-1 px-3 py-2 rounded-lg text-sm bg-slate-950/90 border border-cyan-500/25 text-cyan-50 placeholder-cyan-400/40 focus:outline-none focus:border-cyan-400"
                  />
                  <button
                    onClick={() => void sendMessage()}
                    disabled={busy || !input.trim()}
                    className="px-3 py-2 rounded-lg cursor-pointer disabled:opacity-40 transition-colors"
                    style={{ background: 'rgba(0, 212, 255, 0.25)', border: '1px solid rgba(0, 212, 255, 0.6)', color: '#ecfeff' }}
                  >
                    <Send size={16} />
                  </button>
                </div>
              </div>
            </section>

            {/* Right: Telemetry + Quick Commands */}
            <section className="lg:col-span-3 flex flex-col gap-3 rounded-xl p-4" style={cardStyle}>
              <div className="flex items-center justify-between text-xs tracking-[0.16em] text-cyan-300" style={{ fontFamily: 'var(--font-hud)' }}>
                <span className="flex items-center gap-1.5"><Activity size={14} /> SYSTEM TELEMETRY</span>
                <button onClick={() => jarvisApi.system().then(setSystem).catch(() => {})} className="cursor-pointer hover:text-white">
                  <RefreshCw size={12} />
                </button>
              </div>

              <div className="space-y-2.5 text-xs" style={{ fontFamily: 'var(--font-hud)' }}>
                <Meter label="CPU" value={system?.cpu_percent ?? 0} detail={`${system?.cpu_cores ?? 0} threads`} icon={<Cpu size={12} />} />
                <Meter
                  label="RAM"
                  value={system?.ram_percent ?? 0}
                  detail={system ? `${system.ram_used_gb}/${system.ram_total_gb} GB` : '-'}
                  icon={<Activity size={12} />}
                />
                <Meter
                  label="DISK"
                  value={system?.disk_percent ?? 0}
                  detail={system ? `${system.disk_free_gb} GB free` : '-'}
                  icon={<HardDrive size={12} />}
                />
                {system?.gpu && (
                  <Meter
                    label="GPU"
                    value={system.gpu.util_percent}
                    detail={`${Math.round(system.gpu.mem_used_mb)}/${Math.round(system.gpu.mem_total_mb)} MB`}
                    icon={<Sparkles size={12} />}
                  />
                )}
              </div>

              <div className="grid grid-cols-2 gap-2 text-[10px] pt-1 text-cyan-200/80" style={{ fontFamily: 'var(--font-hud)' }}>
                <div className="rounded px-2 py-1.5 bg-slate-950/60 border border-cyan-500/15">
                  UPTIME: {system?.uptime ?? '-'}
                </div>
                <div className="rounded px-2 py-1.5 bg-slate-950/60 border border-cyan-500/15">
                  {system?.battery ? `BAT: ${system.battery.percent}%${system.battery.plugged ? ' ⚡' : ''}` : system?.os ?? 'WIN'}
                </div>
              </div>

              {/* Volume Control */}
              <div className="pt-2 border-t border-cyan-500/15">
                <div className="flex items-center justify-between text-[11px] mb-1 text-cyan-300" style={{ fontFamily: 'var(--font-hud)' }}>
                  <button
                    onClick={() => void handleVolume({ mute: !(system?.volume.muted ?? false) })}
                    className="flex items-center gap-1 cursor-pointer hover:text-white"
                  >
                    {system?.volume.muted ? <VolumeX size={13} /> : <Volume2 size={13} />}
                    VOLUME
                  </button>
                  <span>{system?.volume.level ?? 0}%</span>
                </div>
                <input
                  type="range"
                  min={0}
                  max={100}
                  value={system?.volume.level ?? 50}
                  onChange={(e) => void handleVolume({ level: Number(e.target.value) })}
                  className="w-full accent-cyan-400 cursor-pointer"
                />
              </div>

              {/* Quick App Controls */}
              <div className="pt-2 border-t border-cyan-500/15">
                <div className="text-[10px] tracking-[0.16em] text-cyan-300 mb-2" style={{ fontFamily: 'var(--font-hud)' }}>
                  QUICK LAUNCH
                </div>
                <div className="grid grid-cols-2 gap-1.5">
                  {quickApps.map((app) => (
                    <button
                      key={app.id}
                      onClick={() => void handleQuickApp(app.id)}
                      className="px-2 py-1.5 rounded text-[11px] text-cyan-100 bg-slate-950/70 border border-cyan-500/20 hover:border-cyan-400/70 hover:bg-cyan-950/60 transition-colors cursor-pointer"
                    >
                      {app.label}
                    </button>
                  ))}
                  <button
                    onClick={() => void sendMessage('Good morning Jarvis, what is my day like?')}
                    className="col-span-2 px-2 py-1.5 rounded text-[11px] font-semibold text-cyan-100 bg-cyan-900/35 border border-cyan-400/45 hover:bg-cyan-800/45 cursor-pointer"
                  >
                    Morning Briefing (Gmail + Calendar)
                  </button>
                </div>
              </div>
            </section>
          </div>
        )}

        {tab === 'memory' && (
          <div className="max-w-5xl mx-auto space-y-4">
            <div className="rounded-xl p-4 space-y-3" style={cardStyle}>
              <h2 className="text-sm font-bold tracking-[0.18em] text-cyan-200" style={{ fontFamily: 'var(--font-display)' }}>
                LONG-TERM MEMORY VAULT
              </h2>
              <div className="grid grid-cols-1 md:grid-cols-4 gap-2">
                <input
                  value={memForm.title}
                  onChange={(e) => setMemForm({ ...memForm, title: e.target.value })}
                  placeholder="Title (optional)"
                  className="px-3 py-2 rounded text-xs bg-slate-950 border border-cyan-500/25 text-cyan-50"
                />
                <select
                  value={memForm.category}
                  onChange={(e) => setMemForm({ ...memForm, category: e.target.value })}
                  className="px-3 py-2 rounded text-xs bg-slate-950 border border-cyan-500/25 text-cyan-50"
                >
                  <option value="fact">Fact</option>
                  <option value="preference">Preference</option>
                  <option value="project">Project</option>
                  <option value="task">Task</option>
                </select>
                <input
                  value={memForm.content}
                  onChange={(e) => setMemForm({ ...memForm, content: e.target.value })}
                  placeholder="What should JARVIS remember?"
                  className="px-3 py-2 rounded text-xs bg-slate-950 border border-cyan-500/25 text-cyan-50"
                />
                <button
                  onClick={() => void handleAddMemory()}
                  className="flex items-center justify-center gap-1.5 px-3 py-2 rounded text-xs font-semibold bg-cyan-600/30 border border-cyan-400/60 text-cyan-100 hover:bg-cyan-600/45 cursor-pointer"
                >
                  <Plus size={14} /> Store Memory
                </button>
              </div>
              <input
                value={memSearch}
                onChange={(e) => setMemSearch(e.target.value)}
                placeholder="Search memories..."
                className="w-full px-3 py-1.5 rounded text-xs bg-slate-950/70 border border-cyan-500/20 text-cyan-100"
              />
              <div className="space-y-2 max-h-[400px] overflow-y-auto">
                {memories.length === 0 && (
                  <p className="text-xs text-cyan-300/50 py-6 text-center">No stored memories yet. Add one above!</p>
                )}
                {memories.map((m) => (
                  <div key={m.id} className="p-3 rounded-lg bg-slate-950/75 border border-cyan-500/15 flex items-start justify-between gap-3">
                    <div className="flex-1 min-w-0">
                      <div className="flex items-center gap-2 mb-1">
                        <span className="text-[10px] uppercase px-1.5 py-0.5 rounded bg-cyan-950 text-cyan-300 border border-cyan-500/30">
                          {m.category}
                        </span>
                        {m.title && <span className="text-xs font-semibold text-cyan-100">{m.title}</span>}
                      </div>
                      {editingId === m.id ? (
                        <div className="flex gap-2 mt-1">
                          <input
                            value={editContent}
                            onChange={(e) => setEditContent(e.target.value)}
                            className="flex-1 px-2 py-1 rounded text-xs bg-slate-900 border border-cyan-400/50 text-cyan-50"
                          />
                          <button onClick={() => void handleSaveEdit(m.id)} className="px-2 py-1 rounded bg-emerald-600/80 text-white text-xs cursor-pointer">
                            <Save size={12} />
                          </button>
                        </div>
                      ) : (
                        <p className="text-xs text-cyan-100/85">{m.content}</p>
                      )}
                    </div>
                    <div className="flex items-center gap-1 shrink-0">
                      <button
                        onClick={() => {
                          setEditingId(m.id);
                          setEditContent(m.content);
                        }}
                        className="p-1.5 rounded text-cyan-300/70 hover:text-cyan-100 cursor-pointer"
                      >
                        <Edit3 size={13} />
                      </button>
                      <button onClick={() => void handleDeleteMemory(m.id)} className="p-1.5 rounded text-red-400/80 hover:text-red-200 cursor-pointer">
                        <Trash2 size={13} />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            </div>

            {topCmds.length > 0 && (
              <div className="rounded-xl p-4" style={cardStyle}>
                <h3 className="text-xs tracking-[0.16em] text-cyan-300 mb-2" style={{ fontFamily: 'var(--font-hud)' }}>
                  FREQUENT COMMANDS
                </h3>
                <div className="flex flex-wrap gap-2">
                  {topCmds.map((c) => (
                    <button
                      key={c.command}
                      onClick={() => {
                        setTab('command');
                        void sendMessage(c.command);
                      }}
                      className="px-2.5 py-1 rounded text-xs bg-slate-950 border border-cyan-500/25 text-cyan-200 hover:border-cyan-400 cursor-pointer"
                    >
                      {c.command} <span className="text-cyan-400/60">×{c.count}</span>
                    </button>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}

        {tab === 'activity' && (
          <div className="max-w-5xl mx-auto rounded-xl p-4 space-y-3" style={cardStyle}>
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-bold tracking-[0.18em] text-cyan-200" style={{ fontFamily: 'var(--font-display)' }}>
                COMPUTER OPERATIONS AUDIT LOG
              </h2>
              <button
                onClick={() => jarvisApi.activity().then((r) => setActivity(r.activity)).catch(() => {})}
                className="flex items-center gap-1 text-xs text-cyan-300 hover:text-white cursor-pointer"
              >
                <RefreshCw size={13} /> Refresh
              </button>
            </div>
            <div className="space-y-1.5 max-h-[500px] overflow-y-auto text-xs" style={{ fontFamily: 'var(--font-hud)' }}>
              {activity.length === 0 && <p className="text-cyan-300/50 py-6 text-center">No operations logged yet.</p>}
              {activity.map((a) => (
                <div key={a.id} className="grid grid-cols-12 gap-2 px-3 py-2 rounded bg-slate-950/75 border border-cyan-500/15 items-center">
                  <span className="col-span-3 text-cyan-400/70 truncate">{a.created_at.replace('T', ' ')}</span>
                  <span className="col-span-2 text-cyan-200 font-semibold truncate">{a.action}</span>
                  <span className="col-span-5 text-cyan-100/80 truncate">{a.target || a.details}</span>
                  <span
                    className={`col-span-2 text-right uppercase text-[10px] ${
                      a.status === 'ok' ? 'text-emerald-400' : a.status === 'denied' ? 'text-amber-400' : 'text-red-400'
                    }`}
                  >
                    {a.status}
                  </span>
                </div>
              ))}
            </div>
          </div>
        )}

        {tab === 'settings' && status && (
          <div className="max-w-5xl mx-auto grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="rounded-xl p-4 space-y-3" style={cardStyle}>
              <h2 className="text-sm font-bold tracking-[0.18em] text-cyan-200" style={{ fontFamily: 'var(--font-display)' }}>
                AI BRAIN & VOICE SETTINGS
              </h2>
              <div className="space-y-2.5 text-xs">
                <label className="block">
                  <span className="text-cyan-300/80 block mb-1">Owner Title</span>
                  <input
                    value={status.settings.owner_title}
                    onChange={(e) => void handleUpdateSetting({ owner_title: e.target.value })}
                    className="w-full px-3 py-2 rounded bg-slate-950 border border-cyan-500/25 text-cyan-50"
                  />
                </label>
                <label className="block">
                  <span className="text-cyan-300/80 block mb-1">LLM Provider (with auto fallback)</span>
                  <select
                    value={status.settings.provider}
                    onChange={(e) => void handleUpdateSetting({ provider: e.target.value })}
                    className="w-full px-3 py-2 rounded bg-slate-950 border border-cyan-500/25 text-cyan-50"
                  >
                    <option value="auto">Auto (Local Ollama first, cloud fallback)</option>
                    <option value="ollama">Local Ollama (Free & Private)</option>
                    <option value="gemini">Google Gemini (requires GEMINI_API_KEY)</option>
                    <option value="openai">OpenAI (requires OPENAI_API_KEY)</option>
                  </select>
                </label>
                <label className="block">
                  <span className="text-cyan-300/80 block mb-1">Local Ollama Model</span>
                  <select
                    value={status.settings.ollama_model}
                    onChange={(e) => void handleUpdateSetting({ ollama_model: e.target.value })}
                    className="w-full px-3 py-2 rounded bg-slate-950 border border-cyan-500/25 text-cyan-50"
                  >
                    <option value="qwen3.5:2b">qwen3.5:2b (Fast)</option>
                    <option value="llama3.1:8b">llama3.1:8b (Smarter)</option>
                    <option value="qwen2.5:1.5b">qwen2.5:1.5b (Ultra-light)</option>
                  </select>
                </label>

                <div className="pt-2 border-t border-cyan-500/15 space-y-2.5">
                  <div className="text-[10px] tracking-[0.16em] text-cyan-300" style={{ fontFamily: 'var(--font-hud)' }}>
                    CONTINUOUS CONVERSATION &amp; LATENCY
                  </div>
                  <label className="flex items-center justify-between cursor-pointer text-cyan-100">
                    <span>Conversation Mode (no repeated wake word)</span>
                    <input
                      type="checkbox"
                      checked={Boolean(status.settings.conversation_mode_enabled ?? true)}
                      onChange={(e) => void handleUpdateSetting({ conversation_mode_enabled: e.target.checked })}
                      className="accent-cyan-400"
                    />
                  </label>
                  <label className="flex items-center justify-between cursor-pointer text-cyan-100">
                    <span>Voice Interruption (barge-in while speaking)</span>
                    <input
                      type="checkbox"
                      checked={Boolean(status.settings.voice_interrupt_enabled ?? true)}
                      onChange={(e) => void handleUpdateSetting({ voice_interrupt_enabled: e.target.checked })}
                      className="accent-cyan-400"
                    />
                  </label>
                  <div className="grid grid-cols-2 gap-2">
                    <label className="block">
                      <span className="text-cyan-300/80 block mb-1">Inactivity Timeout ({status.settings.inactivity_timeout_sec ?? 45}s)</span>
                      <input
                        type="range"
                        min={15}
                        max={180}
                        step={5}
                        value={status.settings.inactivity_timeout_sec ?? 45}
                        onChange={(e) => void handleUpdateSetting({ inactivity_timeout_sec: Number(e.target.value) })}
                        className="w-full accent-cyan-400"
                      />
                    </label>
                    <label className="block">
                      <span className="text-cyan-300/80 block mb-1">Silence Cutoff ({(status.settings.silence_end_sec ?? 0.85).toFixed(2)}s)</span>
                      <input
                        type="range"
                        min={0.5}
                        max={2.2}
                        step={0.05}
                        value={status.settings.silence_end_sec ?? 0.85}
                        onChange={(e) => void handleUpdateSetting({ silence_end_sec: Number(e.target.value) })}
                        className="w-full accent-cyan-400"
                      />
                    </label>
                    <label className="block">
                      <span className="text-cyan-300/80 block mb-1">Wake Sensitivity ({(status.settings.wake_sensitivity ?? 0.35).toFixed(2)})</span>
                      <input
                        type="range"
                        min={0.15}
                        max={0.85}
                        step={0.05}
                        value={status.settings.wake_sensitivity ?? 0.35}
                        onChange={(e) => void handleUpdateSetting({ wake_sensitivity: Number(e.target.value) })}
                        className="w-full accent-cyan-400"
                      />
                    </label>
                    <label className="block">
                      <span className="text-cyan-300/80 block mb-1">VAD Sensitivity ({(status.settings.vad_sensitivity ?? 1.0).toFixed(1)}×)</span>
                      <input
                        type="range"
                        min={0.5}
                        max={2.0}
                        step={0.1}
                        value={status.settings.vad_sensitivity ?? 1.0}
                        onChange={(e) => void handleUpdateSetting({ vad_sensitivity: Number(e.target.value) })}
                        className="w-full accent-cyan-400"
                      />
                    </label>
                    <label className="block">
                      <span className="text-cyan-300/80 block mb-1">TTS Speed ({(status.settings.tts_speed ?? 1.08).toFixed(2)}×)</span>
                      <input
                        type="range"
                        min={0.75}
                        max={1.45}
                        step={0.05}
                        value={status.settings.tts_speed ?? 1.08}
                        onChange={(e) => void handleUpdateSetting({ tts_speed: Number(e.target.value) })}
                        className="w-full accent-cyan-400"
                      />
                    </label>
                    <label className="block">
                      <span className="text-cyan-300/80 block mb-1">STT Language</span>
                      <select
                        value={status.settings.stt_language ?? 'en'}
                        onChange={(e) => void handleUpdateSetting({ stt_language: e.target.value })}
                        className="w-full px-2 py-1.5 rounded bg-slate-950 border border-cyan-500/25 text-cyan-50"
                      >
                        <option value="en">English</option>
                        <option value="hi">Hindi</option>
                        <option value="auto">Auto-detect</option>
                      </select>
                    </label>
                  </div>
                </div>
              </div>

              <div className="pt-3 border-t border-cyan-500/15">
                <div className="text-[10px] tracking-[0.16em] text-cyan-300 mb-2" style={{ fontFamily: 'var(--font-hud)' }}>
                  API CREDENTIAL STATUS (ENV VARS — NEVER EXPOSED)
                </div>
                <div className="grid grid-cols-2 gap-2 text-xs">
                  {Object.entries(status.keys).map(([k, ok]) => (
                    <div key={k} className="flex items-center justify-between px-2.5 py-1.5 rounded bg-slate-950 border border-cyan-500/15">
                      <span className="uppercase text-[10px] text-cyan-200">{k}</span>
                      <span className={ok ? 'text-emerald-400 text-[10px]' : 'text-zinc-500 text-[10px]'}>
                        {ok ? 'CONFIGURED' : 'NOT SET'}
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            </div>

            <div className="rounded-xl p-4 space-y-3" style={cardStyle}>
              <h2 className="text-sm font-bold tracking-[0.18em] text-cyan-200 flex items-center gap-2" style={{ fontFamily: 'var(--font-display)' }}>
                <Terminal size={15} /> SAFE DIAGNOSTIC COMMANDS
              </h2>
              <p className="text-xs text-cyan-300/70">
                Allow-listed read-only Windows commands only. Arbitrary shell execution is blocked by policy.
              </p>
              <div className="flex flex-wrap gap-1.5">
                {status.allowed_commands.map((cid) => (
                  <button
                    key={cid}
                    onClick={() => void handleRunCommand(cid)}
                    className="px-2.5 py-1.5 rounded text-[11px] bg-slate-950 border border-cyan-500/25 text-cyan-200 hover:border-cyan-400 cursor-pointer"
                  >
                    {cid}
                  </button>
                ))}
              </div>
              {cmdOutput && (
                <pre className="p-3 rounded bg-black/80 border border-cyan-500/20 text-[10px] text-cyan-200 max-h-48 overflow-auto whitespace-pre-wrap" style={{ fontFamily: 'var(--font-hud)' }}>
                  {cmdOutput.text}
                </pre>
              )}
              <div className="pt-2 border-t border-cyan-500/15">
                <div className="text-[10px] tracking-[0.16em] text-cyan-300 mb-1" style={{ fontFamily: 'var(--font-hud)' }}>
                  AUTHORIZED DIRECTORIES
                </div>
                <div className="space-y-1 text-[10px] text-cyan-200/70 max-h-28 overflow-y-auto" style={{ fontFamily: 'var(--font-hud)' }}>
                  {status.settings.authorized_dirs.map((d) => (
                    <div key={d} className="truncate">{d}</div>
                  ))}
                </div>
              </div>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

function Meter({ label, value, detail, icon }: { label: string; value: number; detail: string; icon: React.ReactNode }) {
  const clamped = Math.max(0, Math.min(100, value));
  const barColor = clamped > 85 ? '#f87171' : clamped > 65 ? '#fbbf24' : '#00d4ff';
  return (
    <div>
      <div className="flex items-center justify-between text-[10px] mb-1">
        <span className="flex items-center gap-1 text-cyan-300">{icon} {label}</span>
        <span className="text-cyan-100">{clamped.toFixed(0)}% <span className="text-cyan-400/60">({detail})</span></span>
      </div>
      <div className="h-1.5 w-full rounded-full bg-slate-900 overflow-hidden border border-cyan-500/15">
        <div
          className="h-full rounded-full transition-all duration-500"
          style={{ width: `${clamped}%`, background: barColor, boxShadow: `0 0 8px ${barColor}` }}
        />
      </div>
    </div>
  );
}
