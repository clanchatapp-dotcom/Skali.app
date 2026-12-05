import { useEffect, useState } from 'react'
import { api } from '../../lib/api'

// Interest communities ("groups" in the web redesign), shared across every panel on the page.
let store: any[] | null = null
let loading: Promise<void> | null = null
const subs = new Set<(l: any[] | null) => void>()
const emit = (l: any[] | null) => { store = l; subs.forEach(f => f(l)) }

export function useCommunities() {
  const [list, setList] = useState<any[] | null>(store)
  useEffect(() => {
    subs.add(setList)
    if (!store && !loading) loading = api.discoverInterests().then(emit).catch(() => emit([])).finally(() => { loading = null })
    return () => { subs.delete(setList) }
  }, [])
  const toggle = async (c: any) => {
    const on = !c.following
    emit((store || []).map(x => x.key === c.key ? { ...x, following: on, people: x.people + (on ? 1 : -1) } : x))
    try { on ? await api.followInterest(c.name) : await api.unfollowInterest(c.name) }
    catch { emit((store || []).map(x => x.key === c.key ? c : x)) }
  }
  return { list, toggle }
}
