import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Bell, Search } from 'lucide-react'
import { api } from '../lib/api'

// Phone/app top bar from the new look: logo, search, notifications (hidden on desktop).
export default function MobileAppBar() {
  const nav = useNavigate()
  const [bell, setBell] = useState(0)
  useEffect(() => { api.unread().then((u: any) => setBell(Number(u?.activity || 0))).catch(() => {}) }, [])
  return (
    <div className="md:hidden flex items-center gap-2 mb-3" data-testid="mobile-appbar">
      <img src="/logo_mark.png" alt="" className="h-8 w-auto" />
      <span className="font-extrabold text-xl tracking-tight">Skali</span>
      <button onClick={() => nav('/search')} aria-label="Search" data-testid="mobile-appbar-search" className="ml-auto h-10 w-10 grid place-items-center rounded-full bg-panel/70 border border-edge">
        <Search className="h-5 w-5" />
      </button>
      <button onClick={() => nav('/activity')} aria-label="Notifications" data-testid="mobile-appbar-bell" className="relative h-10 w-10 grid place-items-center rounded-full bg-panel/70 border border-edge">
        <Bell className="h-5 w-5" />
        {bell > 0 && <span className="absolute -top-0.5 -right-0.5 min-w-[18px] h-[18px] px-1 rounded-full bg-rose-500 text-[10px] font-bold grid place-items-center" data-testid="mobile-appbar-bell-count">{bell > 99 ? '99+' : bell}</span>}
      </button>
    </div>
  )
}
