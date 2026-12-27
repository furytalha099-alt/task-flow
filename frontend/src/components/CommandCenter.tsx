type DashboardTab = 'overview' | 'groups' | 'projects' | 'tasks' | 'ai' | 'users' | 'settings' | 'guide'

interface CommandCenterProps {
  groups: any[]
  projects: any[]
  tasks: any[]
  users: any[]
  onNavigate?: (tab: DashboardTab) => void
}

function SpeedometerGauge({
  label,
  value,
  max,
  accent,
  glow,
  badge,
  onClick,
}: {
  label: string
  value: number
  max: number
  accent: string
  glow: string
  badge: string
  onClick?: () => void
}) {
  const ratio = Math.min(1, Math.max(0, value / Math.max(max, 1)))
  const radius = 54
  const circumference = Math.PI * radius
  const dashOffset = circumference * (1 - ratio)
  const needleAngle = -90 + ratio * 180

  return (
    <button
      type="button"
      onClick={onClick}
      style={{
        background: 'linear-gradient(180deg, #111d36 0%, #090f1d 100%)',
        border: `1px solid ${accent}66`,
        boxShadow: `0 14px 30px -10px ${glow}, inset 0 1px 0 rgba(255,255,255,0.08)`,
        borderRadius: '18px',
        padding: '16px 14px 14px',
        display: 'flex',
        flexDirection: 'column',
        alignItems: 'center',
        cursor: 'pointer',
        color: '#f8fafc',
        transition: 'transform 150ms ease, border-color 150ms ease',
      }}
      onMouseEnter={(e) => {
        e.currentTarget.style.transform = 'translateY(-3px)'
        e.currentTarget.style.borderColor = accent
      }}
      onMouseLeave={(e) => {
        e.currentTarget.style.transform = 'translateY(0)'
        e.currentTarget.style.borderColor = `${accent}66`
      }}
    >
      <div style={{ width: '100%', display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '4px' }}>
        <span style={{ fontSize: '11px', fontWeight: 800, letterSpacing: '0.06em', textTransform: 'uppercase', color: '#e2e8f0' }}>
          {label}
        </span>
        <span style={{ fontSize: '10px', fontWeight: 800, color: accent, background: `${accent}22`, padding: '2px 7px', borderRadius: '999px' }}>
          {badge}
        </span>
      </div>

      <svg width="136" height="78" viewBox="0 0 136 78" aria-hidden="true">
        <path d="M 14 68 A 54 54 0 0 1 122 68" fill="none" stroke="#1e293b" strokeWidth="12" strokeLinecap="round" />
        <path
          d="M 14 68 A 54 54 0 0 1 122 68"
          fill="none"
          stroke={accent}
          strokeWidth="12"
          strokeLinecap="round"
          strokeDasharray={circumference}
          strokeDashoffset={dashOffset}
          style={{ filter: `drop-shadow(0 0 8px ${glow})`, transition: 'stroke-dashoffset 450ms ease' }}
        />
        <g transform={`translate(68, 68) rotate(${needleAngle})`}>
          <line x1="0" y1="4" x2="0" y2="-44" stroke="#f8fafc" strokeWidth="3" strokeLinecap="round" />
          <circle cx="0" cy="0" r="6" fill={accent} stroke="#090f1d" strokeWidth="2" />
        </g>
      </svg>

      <div style={{ fontSize: '24px', fontWeight: 900, lineHeight: 1.1, marginTop: '2px', color: '#ffffff' }}>
        {value}
      </div>
      <div style={{ fontSize: '11px', color: '#94a3b8', marginTop: '4px', fontWeight: 600 }}>
        Open {label} →
      </div>
    </button>
  )
}

export default function CommandCenter({ groups, projects, tasks, users, onNavigate }: CommandCenterProps) {
  const completedTasks = tasks.filter((t: any) => {
    const s = String(t?.status || '').toLowerCase()
    return s === 'done' || s === 'completed'
  }).length

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: '24px' }}>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(185px, 1fr))', gap: '14px' }}>
        <SpeedometerGauge label="Groups" value={groups.length} max={Math.max(groups.length, 5)} accent="#38bdf8" glow="rgba(56, 189, 248, 0.45)" badge="UNITS" onClick={() => onNavigate?.('groups')} />
        <SpeedometerGauge label="Projects" value={projects.length} max={Math.max(projects.length, 5)} accent="#818cf8" glow="rgba(129, 140, 248, 0.45)" badge="PORTFOLIO" onClick={() => onNavigate?.('projects')} />
        <SpeedometerGauge label="Tasks" value={tasks.length} max={Math.max(tasks.length, 10)} accent="#a855f7" glow="rgba(168, 85, 247, 0.45)" badge={`${completedTasks} DONE`} onClick={() => onNavigate?.('tasks')} />
        <SpeedometerGauge label="Personnel" value={users.length} max={Math.max(users.length, 5)} accent="#22c55e" glow="rgba(34, 197, 94, 0.45)" badge="TEAM" onClick={() => onNavigate?.('users')} />
        <SpeedometerGauge label="AI & RAG" value={100} max={100} accent="#ec4899" glow="rgba(236, 72, 153, 0.45)" badge="LIVE" onClick={() => onNavigate?.('ai')} />
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: '16px' }}>
        <div style={cardStyle}>
          <div style={{ fontSize: '11px', color: '#64748b', fontWeight: 700 }}>DEPARTMENT GROUPS</div>
          <div style={{ fontSize: '26px', fontWeight: 800, color: '#38bdf8', marginTop: '6px' }}>{groups.length}</div>
        </div>
        <div style={cardStyle}>
          <div style={{ fontSize: '11px', color: '#64748b', fontWeight: 700 }}>PROJECTS</div>
          <div style={{ fontSize: '26px', fontWeight: 800, color: '#818cf8', marginTop: '6px' }}>{projects.length}</div>
        </div>
        <div style={cardStyle}>
          <div style={{ fontSize: '11px', color: '#64748b', fontWeight: 700 }}>DISPATCHED TASKS</div>
          <div style={{ fontSize: '26px', fontWeight: 800, color: '#a855f7', marginTop: '6px' }}>{tasks.length}</div>
        </div>
        <div style={cardStyle}>
          <div style={{ fontSize: '11px', color: '#64748b', fontWeight: 700 }}>TEAM PERSONNEL</div>
          <div style={{ fontSize: '26px', fontWeight: 800, color: '#22c55e', marginTop: '6px' }}>{users.length}</div>
        </div>
      </div>
    </div>
  )
}
const cardStyle = { background: '#0c1322', border: '1px solid #1e293b', borderRadius: '16px', padding: '22px', display: 'flex', flexDirection: 'column' as const }