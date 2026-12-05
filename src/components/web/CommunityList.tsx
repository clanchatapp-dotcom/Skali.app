import { Link } from 'react-router-dom'
import { Users, ChevronRight } from 'lucide-react'
import { useCommunities } from './useCommunities'
import { interestArt, interestGrad, fmtCount } from './interestArt'

// "Suggested Groups" / "Trending Groups" card: interest communities with Join.
export default function CommunityList({ title, limit = 4, testId }: { title: string; limit?: number; testId: string }) {
  const { list, toggle } = useCommunities()
  return (
    <div className="webd-card p-4" data-testid={testId}>
      <div className="flex items-center gap-2 mb-3">
        <Users className="h-4 w-4 text-brand" />
        <span className="font-semibold flex-1">{title}</span>
        <Link to="/search?tab=discover" className="text-xs text-slate-400 hover:text-white flex items-center">See all<ChevronRight className="h-3.5 w-3.5" /></Link>
      </div>
      {list === null ? <div className="h-16 rounded-xl bg-white/5 animate-pulse" /> : list.length === 0 ? (
        <p className="text-sm text-slate-500">No groups yet. Follow an interest to start one.</p>
      ) : (
        <div className="space-y-2.5">
          {list.slice(0, limit).map(c => {
            const art = interestArt(c.key)
            return (
              <div key={c.key} className="flex items-center gap-3" data-testid={`${testId}-item-${c.key}`}>
                <Link to={`/interest/${encodeURIComponent(c.name)}`} className={`h-11 w-11 rounded-full shrink-0 overflow-hidden ring-1 ring-brand/40 bg-gradient-to-br ${interestGrad(c.key)}`}>
                  {art && <img src={art} alt="" className="h-full w-full object-cover" />}
                </Link>
                <Link to={`/interest/${encodeURIComponent(c.name)}`} className="min-w-0 flex-1">
                  <div className="font-medium text-sm truncate capitalize">{c.name}</div>
                  <div className="text-xs text-slate-500">{fmtCount(c.people)} {c.people === 1 ? "member" : "members"}</div>
                </Link>
                <button onClick={() => toggle(c)} data-testid={`${testId}-join-${c.key}`}
                  className={`px-3 py-1 rounded-lg text-xs font-semibold transition-colors ${c.following ? 'border border-brand/50 text-slate-200 hover:bg-white/5' : 'bg-brand text-white hover:bg-brand-600'}`}>
                  {c.following ? 'Joined' : 'Join'}
                </button>
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
