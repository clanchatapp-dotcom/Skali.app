import { useEffect, useState } from 'react'
import { api } from '../../lib/api'

// Interest communities ("groups" in the web redesign) with optimistic join/leave.
export function useCommunities() {
  const [list, setList] = useState<any[] | null>(null)
  useEffect(() => { api.discoverInterests().then(setList).catch(() => setList([])) }, [])
  const toggle = async (c: any) => {
    const on = !c.following
    setList(l => (l || []).map(x => x.key === c.key ? { ...x, following: on, people: x.people + (on ? 1 : -1) } : x))
    try { on ? await api.followInterest(c.name) : await api.unfollowInterest(c.name) }
    catch { setList(l => (l || []).map(x => x.key === c.key ? c : x)) }
  }
  return { list, toggle }
}
