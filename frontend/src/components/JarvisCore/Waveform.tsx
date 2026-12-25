import { useEffect, useRef } from 'react';
import type { CoreState } from './ArcCore';

interface WaveformProps {
  state: CoreState;
  analyser: AnalyserNode | null;
  micLevel?: number;
}

export function Waveform({ state, analyser, micLevel = 0 }: WaveformProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);

  const micLevelRef = useRef(micLevel);
  micLevelRef.current = micLevel;

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    let rafId = 0;
    const data = analyser ? new Uint8Array(analyser.frequencyBinCount) : null;
    let phase = 0;

    const render = () => {
      const w = canvas.width;
      const h = canvas.height;
      const mid = h / 2;
      ctx.clearRect(0, 0, w, h);

      ctx.strokeStyle = 'rgba(0, 212, 255, 0.14)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(0, mid);
      ctx.lineTo(w, mid);
      ctx.stroke();

      const bars = 42;
      const step = w / bars;
      const lv = Math.max(0, Math.min(1, micLevelRef.current));

      for (let i = 0; i < bars; i++) {
        let amp = 2;
        if (state === 'listening' && analyser && data) {
          analyser.getByteFrequencyData(data);
          const idx = Math.floor((i / bars) * (data.length * 0.6));
          amp = Math.max(3, (data[idx] / 255) * (h * 0.44));
        } else if (state === 'listening' && lv > 0.01) {
          const shape = 0.45 + 0.55 * Math.abs(Math.sin(phase * 1.9 + i * 0.42));
          amp = Math.max(3, shape * lv * (h * 0.46));
        } else if (state === 'speaking') {
          amp = Math.max(4, Math.abs(Math.sin(phase * 1.4 + i * 0.45) * Math.cos(phase * 0.7 + i * 0.2)) * (h * 0.42));
        } else if (state === 'thinking') {
          amp = Math.max(3, (0.35 + 0.65 * Math.abs(Math.sin(phase * 2.1 + i * 0.35))) * (h * 0.24));
        } else {
          amp = 2 + Math.abs(Math.sin(phase * 0.5 + i * 0.25)) * 4 + lv * 10 * Math.abs(Math.sin(phase + i * 0.35));
        }

        const x = i * step + step * 0.25;
        const bw = Math.max(2, step * 0.5);
        const grad = ctx.createLinearGradient(0, mid - amp, 0, mid + amp);
        grad.addColorStop(0, '#67e8f9');
        grad.addColorStop(0.5, '#00d4ff');
        grad.addColorStop(1, '#0284c7');
        ctx.fillStyle = grad;
        ctx.fillRect(x, mid - amp, bw, amp * 2);
      }

      phase += 0.08;
      rafId = requestAnimationFrame(render);
    };

    render();
    return () => cancelAnimationFrame(rafId);
  }, [state, analyser]);

  return (
    <canvas
      ref={canvasRef}
      width={320}
      height={52}
      className="w-full h-[52px] rounded-md"
      style={{ background: 'rgba(2, 10, 24, 0.7)', border: '1px solid rgba(0, 212, 255, 0.16)' }}
    />
  );
}
