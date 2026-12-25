export type CoreState = 'idle' | 'listening' | 'thinking' | 'speaking';

interface ArcCoreProps {
  state: CoreState;
  onClick?: () => void;
  sublabel?: string;
}

const STATE_META: Record<CoreState, { label: string; color: string; glow: string; speed: string }> = {
  idle: { label: 'STANDBY', color: '#00d4ff', glow: 'rgba(0, 212, 255, 0.35)', speed: '22s' },
  listening: { label: 'LISTENING', color: '#22d3ee', glow: 'rgba(34, 211, 238, 0.65)', speed: '6s' },
  thinking: { label: 'PROCESSING', color: '#38bdf8', glow: 'rgba(56, 189, 248, 0.6)', speed: '3s' },
  speaking: { label: 'SPEAKING', color: '#67e8f9', glow: 'rgba(103, 232, 249, 0.75)', speed: '5s' },
};

export function ArcCore({ state, onClick, sublabel }: ArcCoreProps) {
  const meta = STATE_META[state];
  const isActive = state !== 'idle';

  return (
    <button
      type="button"
      onClick={onClick}
      className="relative flex items-center justify-center w-56 h-56 mx-auto cursor-pointer select-none focus:outline-none group"
      aria-label={`JARVIS Core — ${meta.label}. Click to activate voice.`}
    >
      {/* Radial ambient halo */}
      <div
        className="absolute inset-0 rounded-full transition-all duration-500"
        style={{
          background: `radial-gradient(circle, ${meta.glow} 0%, rgba(0,212,255,0.06) 46%, transparent 72%)`,
          transform: isActive ? 'scale(1.1)' : 'scale(0.95)',
        }}
      />

      <svg viewBox="0 0 240 240" className="relative w-full h-full overflow-visible">
        <defs>
          <radialGradient id="jarvisCoreCenter" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#e0faff" stopOpacity="0.95" />
            <stop offset="40%" stopColor={meta.color} stopOpacity="0.65" />
            <stop offset="100%" stopColor="#0284c7" stopOpacity="0.08" />
          </radialGradient>
        </defs>

        {/* Outer calibrated ring */}
        <circle
          cx="120"
          cy="120"
          r="106"
          fill="none"
          stroke={meta.color}
          strokeOpacity="0.22"
          strokeWidth="1.5"
        />

        {/* Rotating segmented outer arc */}
        <g style={{ transformOrigin: '120px 120px', animation: `jarvis-spin ${meta.speed} linear infinite` }}>
          <circle
            cx="120"
            cy="120"
            r="96"
            fill="none"
            stroke={meta.color}
            strokeWidth="3"
            strokeDasharray="44 18 12 18"
            strokeLinecap="round"
            strokeOpacity="0.85"
          />
          <circle
            cx="120"
            cy="120"
            r="84"
            fill="none"
            stroke="#38bdf8"
            strokeWidth="1.2"
            strokeDasharray="6 10"
            strokeOpacity="0.55"
          />
        </g>

        {/* Counter-rotating inner precision ring */}
        <g
          style={{
            transformOrigin: '120px 120px',
            animation: `jarvis-spin-rev ${isActive ? '4s' : '16s'} linear infinite`,
          }}
        >
          <circle
            cx="120"
            cy="120"
            r="68"
            fill="none"
            stroke={meta.color}
            strokeWidth="4"
            strokeDasharray="24 22"
            strokeOpacity="0.9"
          />
          <circle
            cx="120"
            cy="120"
            r="56"
            fill="none"
            stroke="#7dd3fc"
            strokeWidth="1"
            strokeDasharray="2 6"
            strokeOpacity="0.7"
          />
        </g>

        {/* Glowing reactor core */}
        <circle
          cx="120"
          cy="120"
          r={isActive ? 42 : 36}
          fill="url(#jarvisCoreCenter)"
          style={{
            transition: 'all 0.35s ease',
            filter: `drop-shadow(0 0 ${isActive ? 18 : 10}px ${meta.color})`,
          }}
        />
        <circle cx="120" cy="120" r="28" fill="#030a18" fillOpacity="0.82" stroke={meta.color} strokeWidth="1.5" />
      </svg>

      {/* Center readout */}
      <div className="absolute inset-0 flex flex-col items-center justify-center pointer-events-none">
        <span
          className="text-[11px] font-bold tracking-[0.22em]"
          style={{ color: '#e0faff', fontFamily: 'var(--font-display)' }}
        >
          JARVIS
        </span>
        <span
          className="text-[8.5px] tracking-[0.14em] mt-0.5 text-center px-2 leading-tight max-w-[100px]"
          style={{ color: meta.color, fontFamily: 'var(--font-hud)' }}
        >
          {sublabel || meta.label}
        </span>
      </div>

      <style>{`
        @keyframes jarvis-spin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }
        @keyframes jarvis-spin-rev { from { transform: rotate(360deg); } to { transform: rotate(0deg); } }
      `}</style>
    </button>
  );
}
