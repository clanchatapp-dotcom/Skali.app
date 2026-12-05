import { useEffect, useState } from 'react'
import { NavLink, useNavigate } from 'react-router-dom'
import { Bell, Search } from 'lucide-react'
import { api } from '../../lib/api'
import { Avatar } from '../../lib/ui'

const TABS = [
  { to: '/', label: 'Home', end: true },
  { to: '/search', label: 'Find' },
  { to: '/connections', label: 'Friends' },
  { to: '/reels', label: 'Reels' },
  { to: '/groups', label: 'Groups' },
]

// Web-only desktop header from the redesign: section tabs, search, notifications, avatar.
export default function DesktopTopBar({ user }: { user: any }) {
  const nav = useNavigate()
  const [q, setQ] = useState('')
  const [bell, setBell] = useState(0)
  useEffect(() => {
    const load = () => api.unread().then((u: any) => setBell(Number(u?.activity || 0))).catch(() => {})
    load(); const t = setInterval(load, 30000); return () => clearInterval(t)
  }, [])
  return (
    <header className="hidden webd:lg:flex items-center gap-2 h-16 px-5 border-b border-edge/70" data-testid="web-topbar">
      <nav className="flex items-center gap-1">
        {TABS.map(t => (
          <NavLink key={t.to} to={t.to} end={t.end} data-testid={`web-topbar-tab-${t.label.toLowerCase()}`}
            className={({ isActive }) => `relative px-4 py-2 rounded-xl text-sm font-medium transition-colors ${isActive ? 'text-white bg-brand/15' : 'text-slate-400 hover:text-white'}`}>
            {({ isActive }) => <>{t.label}{isActive && <span className="absolute left-3 right-3 -bottom-[13px] h-0.5 rounded-full bg-brand shadow-[0_0_12px_rgb(var(--brand))]" />}</>}
          </NavLink>
        ))}
      </nav>
      <form onSubmit={e => { e.preventDefault(); nav(q.trim() ? `/search?q=${encodeURIComponent(q.trim())}` : '/search') }} className="ml-auto w-72 relative">
        <input value={q} onChange={e => setQ(e.target.value)} placeholder="Search Skali..." data-testid="web-topbar-search"
          className="w-full h-10 rounded-full bg-panel/80 border border-edge pl-4 pr-10 text-sm outline-none focus:border-brand/70 placeholder:text-slate-500" />
        <Search className="h-4 w-4 text-slate-500 absolute right-3.5 top-3" />
      </form>
      <button onClick={() => nav('/activity')} data-testid="web-topbar-bell" aria-label="Notifications" className="relative h-10 w-10 grid place-items-center rounded-full hover:bg-white/5">
        <Bell className="h-5 w-5 text-slate-300" />
        {bell > 0 && <span className="absolute top-1 right-1 min-w-[18px] h-[18px] px-1 rounded-full bg-rose-500 text-[10px] font-bold grid place-items-center" data-testid="web-topbar-bell-count">{bell > 99 ? '99+' : bell}</span>}
      </button>
      <button onClick={() => nav(`/u/${user?.handle}`)} data-testid="web-topbar-avatar" className="rounded-full ring-2 ring-brand/60">
        <Avatar id={user?.id || ''} name={user?.display_name || ''} url={user?.avatar_url} size={36} />
      </button>
    </header>
  )
}
