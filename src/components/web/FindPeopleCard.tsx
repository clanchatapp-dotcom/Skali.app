import { useNavigate } from 'react-router-dom'
import { UserPlus } from 'lucide-react'

// Connections page side card on web desktop.
export default function FindPeopleCard() {
  const nav = useNavigate()
  return (
    <aside className="hidden webd:lg:block w-72 shrink-0 p-4" data-testid="web-find-people-card">
      <div className="webd-card p-5 text-center sticky top-4">
        <h3 className="font-semibold text-left">Find People</h3>
        <p className="text-sm text-slate-400 text-left mt-1">Discover new people on Skali</p>
        <div className="my-6 mx-auto h-16 w-16 rounded-2xl bg-brand/15 border border-brand/40 grid place-items-center shadow-[0_0_30px_-8px_rgb(var(--brand))]"><UserPlus className="h-8 w-8 text-brand" /></div>
        <button onClick={() => nav('/search')} data-testid="web-find-people-btn" className="px-5 py-2 rounded-xl bg-brand hover:bg-brand-600 font-semibold text-sm">Find People</button>
      </div>
    </aside>
  )
}
