// Cover art for interest communities on the web redesign; unknown interests get a gradient.
const U = (id: string) => `https://images.unsplash.com/${id}?auto=format&fit=crop&w=480&q=70`
const ART: Record<string, string> = {
  gaming: U('photo-1586182987320-4f376d39d787'),
  music: U('photo-1741745978060-9add161ba2c2'),
  art: U('photo-1605721911519-3dfeb3be25e7'),
  photography: U('photo-1516035069371-29a1b244cc32'),
  sport: U('photo-1679391029864-d46f366a456b'),
  sports: U('photo-1679391029864-d46f366a456b'),
  tech: U('photo-1562408590-e32931084e23'),
  food: U('photo-1690983322857-0811d47fedfc'),
  fashion: U('photo-1655373325205-bbae7ede0e21'),
  travel: U('photo-1545132147-d037e6c54cfd'),
  comedy: U('photo-1511671782779-c97d3d27a1d4'),
}
const GRADS = ['from-violet-600 to-indigo-900', 'from-fuchsia-600 to-purple-900', 'from-sky-500 to-indigo-900', 'from-rose-500 to-violet-900']

export const interestArt = (key: string): string | null => ART[(key || '').toLowerCase()] || null
export const interestGrad = (key: string) => GRADS[[...(key || 'x')].reduce((a, c) => a + c.charCodeAt(0), 0) % GRADS.length]
export const COVER_ART = 'https://static.prod-images.emergentagent.com/jobs/2b451bcb-94df-415a-b9f5-b728d4733c75/images/f3ec37202cfab594ac9d075f2ab9e9fea2545e719e288391a11732932d8d5f88.jpeg'
export const fmtCount = (n: number) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${(n / 1e3).toFixed(1)}K` : `${n}`)
