import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Plus, Check, ChevronRight } from 'lucide-react'
import { api } from '../../lib/api'
import { Avatar } from '../../lib/ui'
import { useCommunities } from './useCommunities'
import { interestArt, interestGrad, fmtCount } from './interestArt'

function PopularInterests() {
  const { list, toggle } = useCommunities()
  if (!list?.length) return null
  return (
    <section data-testid="web-popular-interests">
      <div className="flex items-center mb-3"><h2 className="font-semibold text-lg flex-1">Popular Interests</h2></div>
      <div className="grid grid-cols-4 lg:grid-cols-3 xl:grid-cols-6 gap-2 lg:gap-3">
        {list.slice(0, 6).map(c => {
          const art = interestArt(c.key)
          return (
            <div key={c.key} className={`group relative h-24 lg:h-36 rounded-2xl overflow-hidden ring-1 ring-brand/30 bg-gradient-to-br ${interestGrad(c.key)}`} data-testid={`web-interest-tile-${c.key}`}>
              {art && <img src={art} alt="" className="absolute inset-0 h-full w-full object-cover transition-transform duration-500 group-hover:scale-105" />}
              <div className="absolute inset-0 bg-gradient-to-t from-[#0b0a24] via-[#0b0a24]/30 to-transparent" />
              <Link to={`/interest/${encodeURIComponent(c.name)}`} className="absolute inset-0" aria-label={c.name} />
              <div className="absolute left-2 lg:left-3 bottom-2 lg:bottom-2.5 right-2 lg:right-12 pointer-events-none !text-white">
                <div className="text-[11px] leading-tight lg:text-base font-semibold capitalize line-clamp-2 [overflow-wrap:anywhere] lg:line-clamp-1 !text-white">{c.name}</div>
                <div className="text-[11px] !text-slate-200">{fmtCount(c.people)} {c.people === 1 ? "person" : "people"}</div>
              </div>
              <button onClick={() => toggle(c)} data-testid={`web-interest-join-${c.key}`} aria-label={c.following ? 'Leave' : 'Join'}
                className={`absolute right-1.5 top-1.5 lg:top-auto lg:right-2 lg:bottom-2 h-6 w-6 lg:h-7 lg:w-7 rounded-full grid place-items-center ${c.following ? 'bg-white/20 text-white' : 'bg-brand text-white'}`}>
                {c.following ? <Check className="h-4 w-4" /> : <Plus className="h-4 w-4" />}
              </button>
            </div>
          )
        })}
      </div>
    </section>
  )
}

function SuggestedPeople() {
  const [people, setPeople] = useState<any[]>([])
  const [done, setDone] = useState<Record<string, boolean>>({})
  useEffect(() => { api.discoverPeople().then(setPeople).catch(() => setPeople([])) }, [])
  if (!people.length) return null
  const follow = async (h: string) => { setDone(d => ({ ...d, [h]: true })); try { await api.follow(h) } catch { setDone(d => ({ ...d, [h]: false })) } }
  return (
    <section data-testid="web-suggested-people">
      <div className="flex items-center mb-3">
        <h2 className="font-semibold text-lg flex-1">People You May Know</h2>
        <Link to="/connections" className="text-xs text-slate-400 hover:text-white flex items-center">See all<ChevronRight className="h-3.5 w-3.5" /></Link>
      </div>
      <div className="flex gap-3 overflow-x-auto no-scrollbar pb-1">
        {people.map(p => (
          <div key={p.id} className="shrink-0 w-32 webd-card p-3 text-center" data-testid={`web-suggested-${p.handle}`}>
            <Link to={`/u/${p.handle}`} className="inline-block rounded-full ring-2 ring-brand/50"><Avatar id={p.id} name={p.display_name} url={p.avatar_url} size={72} /></Link>
            <div className="mt-2 text-sm font-semibold truncate">{p.display_name}</div>
            <div className="text-[11px] text-slate-500 truncate">#{p.handle}</div>
            <button onClick={() => follow(p.handle)} disabled={done[p.handle]} data-testid={`web-suggested-follow-${p.handle}`}
              className="mt-2.5 w-full py-1.5 rounded-lg bg-brand text-white text-xs font-semibold flex items-center justify-center gap-1 disabled:bg-emerald-600">
              {done[p.handle] ? <><Check className="h-3.5 w-3.5" />Following</> : 'Add Friend'}
            </button>
          </div>
        ))}
      </div>
    </section>
  )
}

// Web desktop Find page extras (Popular Interests + Suggested People).
export default function DiscoverPanels() {
  return (
    <div className="space-y-7 px-4 pt-5 pb-6" data-testid="web-discover-panels">
      <SuggestedPeople />
      <PopularInterests />
    </div>
  )
}
