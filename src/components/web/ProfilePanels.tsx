import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { CalendarDays, AtSign, Camera, Users, ChevronRight } from 'lucide-react'
import { api } from '../../lib/api'
import { Avatar } from '../../lib/ui'

// Web desktop profile side columns: About Me + Friends (left), Photos (right).
export function ProfileLeft({ p }: { p: any }) {
  const [about, setAbout] = useState<any>(null)
  useEffect(() => { api.userAbout(p.handle).then(setAbout).catch(() => setAbout(null)) }, [p.handle])
  const joined = about?.joined ? new Date(about.joined).toLocaleDateString(undefined, { month: 'long', year: 'numeric' }) : null
  return (
    <aside className="hidden webd:lg:block w-64 shrink-0 space-y-4" data-testid="web-profile-left">
      <div className="webd-card p-4" data-testid="web-profile-about">
        <h3 className="font-semibold mb-2.5">About Me</h3>
        {p.bio && <p className="text-sm text-slate-300 mb-3 whitespace-pre-line">{p.bio}</p>}
        <div className="space-y-2 text-sm text-slate-400">
          <div className="flex items-center gap-2"><AtSign className="h-4 w-4" />#{p.handle}</div>
          {joined && <div className="flex items-center gap-2"><CalendarDays className="h-4 w-4" />Joined {joined}</div>}
        </div>
        {(about?.interests || p.interests)?.length > 0 && (
          <>
            <h3 className="font-semibold mt-4 mb-2">Interests</h3>
            <div className="flex flex-wrap gap-1.5">
              {(about?.interests || p.interests).map((i: string) => (
                <Link key={i} to={`/interest/${encodeURIComponent(i)}`} className="px-2.5 py-1 rounded-lg text-xs border border-brand/40 bg-brand/10 hover:bg-brand/20 capitalize">{i}</Link>
              ))}
            </div>
          </>
        )}
      </div>
      <div className="webd-card p-4" data-testid="web-profile-friends">
        <div className="flex items-center mb-3">
          <Users className="h-4 w-4 text-brand mr-2" />
          <h3 className="font-semibold flex-1">Friends <span className="text-slate-500 font-normal">({about?.friends_count ?? 0})</span></h3>
          {p.is_self && <Link to="/connections" className="text-xs text-slate-400 hover:text-white flex items-center">See all<ChevronRight className="h-3.5 w-3.5" /></Link>}
        </div>
        {about?.friends?.length ? (
          <div className="grid grid-cols-4 gap-2">
            {about.friends.slice(0, 8).map((f: any) => (
              <Link key={f.id} to={`/u/${f.handle}`} title={f.display_name} className="rounded-full ring-1 ring-brand/40 justify-self-center"><Avatar id={f.id} name={f.display_name} url={f.avatar_url} size={44} /></Link>
            ))}
          </div>
        ) : <p className="text-xs text-slate-500">Friends are people who follow each other.</p>}
      </div>
    </aside>
  )
}

export function ProfileRight({ media }: { media: any[] }) {
  const photos = media.filter(m => m.media_type !== 'video').slice(0, 9)
  return (
    <aside className="hidden webd:xl:block w-72 shrink-0" data-testid="web-profile-photos">
      <div className="webd-card p-4">
        <div className="flex items-center mb-3"><Camera className="h-4 w-4 text-brand mr-2" /><h3 className="font-semibold">Photos</h3></div>
        {photos.length ? (
          <div className="grid grid-cols-3 gap-1.5">
            {photos.map(m => <img key={m.id} src={m.media_url} alt="" className="aspect-square w-full object-cover rounded-lg" />)}
          </div>
        ) : <p className="text-xs text-slate-500">No photos yet.</p>}
      </div>
    </aside>
  )
}
