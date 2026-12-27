import { Capacitor } from '@capacitor/core'

const TOKEN_KEY = 'cc_token'

export const getToken = () => localStorage.getItem(TOKEN_KEY)

export const setToken = (t: string | null) =>
  t
    ? localStorage.setItem(TOKEN_KEY, t)
    : localStorage.removeItem(TOKEN_KEY)

// Server-side step-up secret for sensitive areas.
// It is never hardcoded or persisted.
let stepUpSecret = ''

export const setStepUp = (s: string) => {
  stepUpSecret = (s || '').trim()
}

export const hasStepUp = () => !!stepUpSecret

const stepUpHeaders = (): Record<string, string> =>
  stepUpSecret ? { 'X-Step-Up': stepUpSecret } : {}

// Investigations session (issued after a correct personal PIN). Memory-only.
let invSession = ''
export const setInvSession = (t: string) => { invSession = t || '' }
export const hasInvSession = () => !!invSession
const invHeaders = (): Record<string, string> => (invSession ? { 'X-Inv-Session': invSession } : {})
const invReq = (path: string, opts: RequestInit = {}) =>
  req(`/admin/investigations${path}`, { ...opts, headers: { ...(opts.headers as any), ...invHeaders() } })

// Render backend fallback for the native app.
const NATIVE_API_FALLBACK =
  'https://clanchatapp-backend.onrender.com'

function computeApiBase(): string {
  const fromEnv = (
    ((import.meta as any).env.REACT_APP_BACKEND_URL || '') as string
  ).replace(/\/$/, '')

  if (fromEnv) return fromEnv

  // Production web builds (skaliapp.com / Render) always talk to the Render backend.
  if (!(import.meta as any).env.DEV) return NATIVE_API_FALLBACK

  try {
    if (Capacitor.isNativePlatform()) {
      return NATIVE_API_FALLBACK
    }
  } catch {
    // Not running natively.
  }

  return ''
}

export const API_BASE = computeApiBase()

async function req(path: string, opts: RequestInit = {}) {
  const token = getToken()
  const headers: Record<string, string> = {
    ...(opts.headers as any),
  }

  if (token) {
    headers['Authorization'] = `Bearer ${token}`
  }

  if (opts.body && !(opts.body instanceof FormData)) {
    headers['Content-Type'] = 'application/json'
  }

  // Tell the backend when we're the native mobile app so it can withhold NSFW
  // content (NSFW is web-only). Web browsers omit this header.
  try {
    if (Capacitor.isNativePlatform()) {
      headers['X-Client-Platform'] = 'native'
    }
  } catch {
    // Not running natively.
  }

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 60000)

  let res: Response

  try {
    res = await fetch(`${API_BASE}/api${path}`, {
      ...opts,
      headers,
      signal: controller.signal,
    })
  } catch (e: any) {
    if (e?.name === 'AbortError') {
      const err: any = new Error(
        'The server is taking too long to respond. It may be waking up. Please try again in a moment.'
      )
      err.retryable = true
      throw err
    }

    const err: any = new Error(
      'Could not reach the server. Check your connection and try again.'
    )
    err.retryable = true
    throw err
  } finally {
    clearTimeout(timer)
  }

  if (!res.ok) {
    let d = res.statusText

    try {
      d = (await res.json()).detail || d
    } catch {
      // Keep the status text.
    }

    const err: any = new Error(d)
    err.status = res.status
    err.retryable = res.status >= 500 || res.status === 429

    throw err
  }

  return res.status === 204 ? null : res.json()
}

const j = (b: any) => JSON.stringify(b)

export async function warmup(): Promise<void> {
  try {
    const c = new AbortController()
    const t = setTimeout(() => c.abort(), 60000)

    await fetch(`${API_BASE}/api/`, {
      signal: c.signal,
    }).catch(() => {})

    clearTimeout(t)
  } catch {
    // Ignore warmup errors.
  }
}

export async function withRetry<T>(
  fn: () => Promise<T>,
  onProgress?: (attempt: number) => void
): Promise<T> {
  const backoff = [1200, 2500, 4000, 6000]
  let lastErr: any

  for (let i = 0; i <= backoff.length; i++) {
    try {
      return await fn()
    } catch (e: any) {
      lastErr = e

      if (!e?.retryable) throw e
      if (i === backoff.length) break

      onProgress?.(i + 1)

      await new Promise((r) => setTimeout(r, backoff[i]))
    }
  }

  throw lastErr
}

export const api = {
  devLogin: (name: string) =>
    req('/dev/token', {
      method: 'POST',
      body: j({ name }),
    }),

  authRegister: (
    email: string,
    password: string,
    name: string,
    dob?: string
  ) =>
    req('/auth/register', {
      method: 'POST',
      body: j({ email, password, name, dob }),
    }),

  setDob: (dob: string) =>
    req('/auth/dob', {
      method: 'POST',
      body: j({ dob }),
    }),

  authLogin: (email: string, password: string) =>
    req('/auth/login', {
      method: 'POST',
      body: j({ email, password }),
    }),

  me: () => req('/me'),

  // Admin — manual creator access (restored) + adult-content-creator designation
  adminCreators: () => req('/admin/creators'),
  adminGrantCreator: (handle: string) =>
    req(`/admin/users/${handle}/creator`, { method: 'POST' }),
  adminRevokeCreator: (handle: string) =>
    req(`/admin/users/${handle}/creator`, { method: 'DELETE' }),
  adminGrantAdultCreator: (handle: string) =>
    req(`/admin/users/${handle}/adult-creator`, { method: 'POST' }),
  adminRevokeAdultCreator: (handle: string) =>
    req(`/admin/users/${handle}/adult-creator`, { method: 'DELETE' }),

  // Admin — Skali Team support inbox (restored)
  supportThreads: () => req('/admin/support/threads'),
  supportUnread: () => req('/admin/support/unread'),
  supportClaim: (handle: string, claim: boolean) =>
    req(`/admin/support/claim/${handle}`, { method: 'POST', body: j({ claim }) }),
  supportSolve: (handle: string, solved: boolean) =>
    req(`/admin/support/solve/${handle}`, { method: 'POST', body: j({ solved }) }),
  liveAlertedNow: () => req('/live/alerted-now'),
  supportThread: (handle: string) => req(`/admin/support/threads/${handle}`),
  supportReply: (handle: string, text: string) =>
    req(`/admin/support/reply/${handle}`, { method: 'POST', body: j({ text }) }),

  // Live streaming — Twitch-style public discovery + private tiers
  liveStart: (b: { audience: string; category?: string; save: boolean; title?: string; group_id?: string; kind?: 'story' | 'stream' }) =>
    req('/live/start', { method: 'POST', body: j(b) }),
  streamers: (q?: string) => req(`/streamers${q ? `?q=${encodeURIComponent(q)}` : ''}`),
  liveList: (category?: string) => req(`/live${category ? `?category=${encodeURIComponent(category)}` : ''}`),
  liveCategories: () => req('/live/categories'),
  livePast: (handle: string) => req(`/live/past/${handle}`),

  liveReplays: (handle?: string) => req(`/live/replays${handle ? `?handle=${encodeURIComponent(handle)}` : ''}`),

  getLiveAlert: (handle: string) => req(`/live-alerts/${handle}`),

  setLiveAlert: (handle: string, enabled: boolean) =>
    req(`/live-alerts/${handle}`, { method: 'PUT', body: j({ enabled }) }),
  liveJoin: (id: string) => req(`/live/${id}/join`, { method: 'POST' }),
  liveEnd: (id: string) => req(`/live/${id}/end`, { method: 'POST' }),

  // Phase 2 (web): OBS streaming via LiveKit Ingress, live-chat moderation, 24h VODs
  streamIngress: () => req('/stream/ingress'),
  streamCreateIngress: () => req('/stream/ingress', { method: 'POST' }),
  streamResetIngress: () => req('/stream/ingress/reset', { method: 'POST' }),
  streamObsConnect: () => req('/stream/obs-connect'),
  streamStart: (b: { title?: string; category?: string; audience?: string }) =>
    req('/stream/start', { method: 'POST', body: j(b) }),
  streamEnd: () => req('/stream/end', { method: 'POST' }),
  streamInfo: (id: string) => req(`/stream/${id}`),
  streamJoin: (id: string) => req(`/stream/${id}/join`, { method: 'POST' }),
  streamDeleteMsg: (id: string, msg_id: string) =>
    req(`/stream/${id}/chat/delete`, { method: 'POST', body: j({ msg_id }) }),
  streamTimeout: (id: string, user_id: string, minutes = 5) =>
    req(`/stream/${id}/timeout`, { method: 'POST', body: j({ user_id, minutes }) }),
  streamMods: () => req('/stream/mods'),
  streamAddMod: (handle: string) => req('/stream/mods', { method: 'POST', body: j({ handle }) }),
  streamRemoveMod: (handle: string) => req(`/stream/mods/${handle}`, { method: 'DELETE' }),
  streamVods: () => req('/stream/vods'),
  streamVodDownload: (id: string) => req(`/stream/vods/${id}/download`),

  // Verification
  verificationStatus: () => req('/verification/status'),

  verificationStart: (
    type: 'identity' | 'age',
    provider: 'yoti' | 'oneid'
  ) =>
    req('/verification/start', {
      method: 'POST',
      body: j({ type, provider }),
    }),

  // Entitlements and creator finance
  entitlements: () => req('/entitlements'),

  creatorFinance: () => req('/creator/finance'),

  // Creator Hub
  creatorOverview: () => req('/creator/overview'),

  creatorSubscribers: () => req('/creator/subscribers'),

  creatorShop: () => req('/creator/shop'),

  shopCreateProduct: (b: any) =>
    req('/creator/shop/products', {
      method: 'POST',
      body: j(b),
    }),

  shopDeleteProduct: (id: string) =>
    req(`/creator/shop/products/${id}`, {
      method: 'DELETE',
    }),

  creatorTaxDocs: () => req('/creator/finance/tax-docs'),

  creatorPayouts: () => req('/creator/payouts'),

  setPayoutSettings: (b: any) =>
    req('/creator/payout-settings', {
      method: 'PUT',
      body: j(b),
    }),

  requestPayout: () =>
    req('/creator/payouts/request', {
      method: 'POST',
    }),

  financeCsvUrl: () =>
    `${API_BASE}/api/creator/finance/export.csv`,

  financePdfUrl: () =>
    `${API_BASE}/api/creator/finance/export.pdf`,

  // Creator Hub v2 — creator account status, enable/type, wellbeing analytics
  creatorMe: () => req('/creator/me'),

  creatorEnable: (b: { enabled?: boolean; creator_type?: string }) =>
    req('/creator/enable', {
      method: 'POST',
      body: j(b),
    }),

  creatorHealth: () => req('/creator/health'),

  // Creator Studio > Analytics (real data + flagged sample data)
  creatorAnalytics: (range = 'month') => req(`/creator/analytics?range=${range}`),

  analyticsCsvUrl: (range = 'all') => `${API_BASE}/api/creator/analytics/export.csv?range=${range}`,

  analyticsPdfUrl: (range = 'all') => `${API_BASE}/api/creator/analytics/export.pdf?range=${range}`,

  createPromo: (b: { code: string; percent_off: number; label?: string; max_uses?: number | null; expires_on?: string | null }) =>
    req('/creator/analytics/promos', { method: 'POST', body: j(b) }),

  endPromo: (id: string) => req(`/creator/analytics/promos/${id}/end`, { method: 'POST' }),

  dismissMilestone: (kind: string, value: number) =>
    req('/creator/analytics/milestones/dismiss', { method: 'POST', body: j({ kind, value }) }),

  watchHeartbeat: (liveId: string) => req(`/watch/${liveId}/heartbeat`, { method: 'POST' }),

  adminStreamers: () => req('/admin/streamers'),

  adminAssignStreamer: (handle: string) =>
    req('/admin/streamers/assign', { method: 'POST', body: j({ handle }) }),

  adminRemoveStreamer: (handle: string) =>
    req('/admin/streamers/remove', { method: 'POST', body: j({ handle }) }),

  setHealthSettings: (b: {
    collection_enabled?: boolean
    hidden?: boolean
  }) =>
    req('/creator/health/settings', {
      method: 'PUT',
      body: j(b),
    }),

  accountNsfwFlip: () =>
    req('/account/nsfw-flip', {
      method: 'POST',
    }),

  // Discovery, offers, storefront, subscriptions and tips
  choices: () => req('/choices'),

  choicesOptIn: () =>
    req('/choices/opt-in', {
      method: 'POST',
    }),

  tagsSimilar: (q: string) =>
    req(`/tags/similar?q=${encodeURIComponent(q)}`),

  tagsTrending: () => req('/tags/trending'),

  nsfwTags: () => req('/nsfw-tags'),

  createSponsored: (post_id: string, topics?: string[]) =>
    req('/sponsored', {
      method: 'POST',
      body: j({ post_id, topics }),
    }),

  creatorOffers: (handle: string) =>
    req(`/creators/${handle}/offers`),

  setCreatorOffers: (b: any) =>
    req('/creator/offers', {
      method: 'PUT',
      body: j(b),
    }),

  creatorPublicShop: (handle: string) =>
    req(`/creators/${handle}/shop`),

  checkoutSession: (b: any) =>
    req('/checkout/session', {
      method: 'POST',
      body: j(b),
    }),

  shopOrder: (productId: string) =>
    req(`/shop/order/${productId}`, {
      method: 'POST',
    }),

  updateProfile: (b: any) =>
    req('/profile', {
      method: 'PUT',
      body: j(b),
    }),

  changeHandle: (handle: string) =>
    req('/profile/handle', {
      method: 'POST',
      body: j({ handle }),
    }),

  setNickname: (handle: string, nickname: string) =>
    req(`/inner/${handle}/nickname`, {
      method: 'PUT',
      body: j({ nickname }),
    }),

  listStickers: () => req('/stickers'),

  addSticker: (url: string) =>
    req('/stickers', {
      method: 'POST',
      body: j({ url }),
    }),

  deleteSticker: (id: string) =>
    req(`/stickers/${id}`, {
      method: 'DELETE',
    }),

  deleteAccount: () =>
    req('/account', {
      method: 'DELETE',
    }),

  changePassword: (
    current_password: string,
    new_password: string
  ) =>
    req('/auth/change-password', {
      method: 'POST',
      body: j({ current_password, new_password }),
    }),

  getUser: (h: string) => req(`/users/${h}`),

  getUserPosts: (h: string) => req(`/users/${h}/posts`),

  follow: (h: string) =>
    req(`/follow/${h}`, {
      method: 'POST',
    }),

  unfollow: (h: string) =>
    req(`/follow/${h}`, {
      method: 'DELETE',
    }),

  acceptFollow: (h: string) =>
    req(`/follow-requests/${h}/accept`, {
      method: 'POST',
    }),

  followRequests: () => req('/follow-requests'),

  inviteInner: (h: string) =>
    req(`/inner/invite/${h}`, {
      method: 'POST',
    }),

  acceptInner: (h: string) =>
    req(`/inner/accept/${h}`, {
      method: 'POST',
    }),

  getInner: () => req('/inner'),

  setRelation: (handle: string, kind: string) =>
    req(`/relations/${handle}`, {
      method: 'POST',
      body: j({ kind }),
    }),

  clearRelation: (handle: string) =>
    req(`/relations/${handle}`, {
      method: 'DELETE',
    }),

  listRelations: () => req('/relations'),

  connections: () => req('/connections'),

  removeFollower: (handle: string) =>
    req(`/followers/${handle}/remove`, {
      method: 'POST',
    }),

  removeInner: (handle: string) =>
    req(`/inner/${handle}`, {
      method: 'DELETE',
    }),

  feed: (scope: string) =>
    req(`/feed?scope=${scope}`),

  createPost: (b: any) =>
    req('/posts', {
      method: 'POST',
      body: j(b),
    }),

  decideTag: (
    postId: string,
    decision: 'approve' | 'reject'
  ) =>
    req(`/posts/${postId}/tag/${decision}`, {
      method: 'POST',
    }),

  editPost: (id: string, text: string) =>
    req(`/posts/${id}`, {
      method: 'PUT',
      body: j({ text }),
    }),

  editWall: (id: string, text: string) =>
    req(`/wall/${id}`, {
      method: 'PUT',
      body: j({ text }),
    }),

  postHistory: (id: string) =>
    req(`/posts/${id}/history`),

  wallHistory: (id: string) =>
    req(`/wall/${id}/history`),

  pinPost: (id: string) =>
    req(`/posts/${id}/pin`, {
      method: 'POST',
    }),

  setInnerPerms: (handle: string, perms: any) =>
    req(`/inner/${handle}/perms`, {
      method: 'PUT',
      body: j(perms),
    }),

  boards: (handle: string) =>
    req(`/boards/${handle}`),

  createBoard: (b: any) =>
    req('/boards', {
      method: 'POST',
      body: j(b),
    }),

  board: (id: string) =>
    req(`/board/${id}`),

  boardPost: (
    id: string,
    text: string,
    parent_id?: string
  ) =>
    req(`/board/${id}/posts`, {
      method: 'POST',
      body: j({ text, parent_id }),
    }),

  deleteBoardPost: (id: string) =>
    req(`/board-posts/${id}`, {
      method: 'DELETE',
    }),

  reactBoardPost: (id: string, emoji: string) =>
    req(`/board-posts/${id}/react`, {
      method: 'POST',
      body: j({ emoji }),
    }),

  deleteBoard: (id: string) =>
    req(`/boards/${id}`, {
      method: 'DELETE',
    }),

  deletePost: (id: string) =>
    req(`/posts/${id}`, {
      method: 'DELETE',
    }),

  likePost: (id: string) =>
    req(`/posts/${id}/like`, {
      method: 'POST',
    }),

  reactPost: (id: string, emoji: string) =>
    req(`/posts/${id}/react`, {
      method: 'POST',
      body: j({ emoji }),
    }),

  reels: () => req('/reels'),

  getWall: (handle: string) =>
    req(`/wall/${handle}`),

  postWall: (handle: string, text: string) =>
    req(`/wall/${handle}`, {
      method: 'POST',
      body: j({ text }),
    }),

  deleteWall: (id: string) =>
    req(`/wall/${id}`, {
      method: 'DELETE',
    }),

  listComments: (id: string) =>
    req(`/posts/${id}/comments`),

  addComment: (
    id: string,
    text: string,
    parent_id?: string
  ) =>
    req(`/posts/${id}/comments`, {
      method: 'POST',
      body: j({ text, parent_id }),
    }),

  deleteComment: (id: string) =>
    req(`/comments/${id}`, {
      method: 'DELETE',
    }),

  deleteDmConversation: (handle: string) =>
    req(`/dms/${handle}`, { method: "DELETE" }),
  deleteDm: (handle: string, id: string) =>
    req(`/dms/${handle}/${id}`, {
      method: 'DELETE',
    }),

  pinDm: (handle: string, id: string) =>
    req(`/dms/${handle}/${id}/pin`, {
      method: 'POST',
    }),

  giphySearch: (q: string) =>
    req(`/giphy/search?q=${encodeURIComponent(q)}`),

  sendDmMedia: (
    handle: string,
    media_url: string,
    media_type: string,
    duration?: number,
    text?: string,
    view_once?: boolean,
    allow_save?: boolean,
    spoiler?: boolean
  ) =>
    req(`/dms/${handle}${dmQ()}`, {
      method: 'POST',
      body: j({
        media_url,
        media_type,
        duration,
        text,
        view_once,
        allow_save,
        spoiler,
      }),
    }),

  viewOnceDm: (handle: string, id: string) =>
    req(`/dms/${handle}/${id}/view`, {
      method: 'POST',
    }),

  trending: () => req('/trending'),

  search: (q: string) =>
    req(`/search?q=${encodeURIComponent(q)}`),

  myInterests: () => req('/interests'),
  discoverInterests: () => req('/discover/interests'),
  discoverPeople: () => req('/discover/people'),
  userAbout: (h: string) => req(`/users/${encodeURIComponent(h)}/about`),

  interestsFeed: () => req('/interests/feed'),

  followInterest: (name: string) =>
    req(`/interests/${encodeURIComponent(name)}`, {
      method: 'POST',
    }),

  unfollowInterest: (name: string) =>
    req(`/interests/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),

  interestPeople: (name: string) =>
    req(`/interests/${encodeURIComponent(name)}/people`),

  dmThreads: () => req('/dms'),

  dmHistory: (h: string) =>
    req(`/dms/${h}${dmQ()}`),

  dmSecret: (h: string) => req(`/dms/${h}/secret`),
  nsfwStatus: () => req('/nsfw/status'),
  nsfwSetPin: (pin: string, current_pin?: string) =>
    req('/nsfw/pin', { method: 'POST', body: j({ pin, current_pin }) }),
  nsfwUnlock: (pin: string) => req('/nsfw/unlock', { method: 'POST', body: j({ pin }) }),
  nsfwResetRequest: () => req('/nsfw/reset-request', { method: 'POST' }),
  adminNsfwResets: () => req('/admin/nsfw-resets'),
  adminNsfwReset: (handle: string) => req(`/admin/nsfw-resets/${encodeURIComponent(handle)}/reset`, { method: 'POST' }),
  nsfwFeed: (session: string) => req('/nsfw/feed', { headers: { 'X-NSFW-Session': session } }),
  nsfwCreators: (session: string) => req('/nsfw/creators', { headers: { 'X-NSFW-Session': session } }),
  dmSetSecret: (h: string, secret: boolean) =>
    req(`/dms/${h}/secret`, { method: 'POST', body: j({ secret }) }),

  dmSend: (h: string, text: string, opts?: { silent?: boolean; scheduled_at?: string }) =>
    req(`/dms/${h}${dmQ()}`, {
      method: 'POST',
      body: j({ text, silent: opts?.silent, scheduled_at: opts?.scheduled_at }),
    }),

  scheduledDms: (handle?: string) =>
    req(`/scheduled-dms${handle ? `?handle=${encodeURIComponent(handle)}` : ''}`),

  editScheduledDm: (id: string, patch: { text?: string; scheduled_at?: string }) =>
    req(`/scheduled-dms/${id}`, { method: 'PATCH', body: j(patch) }),

  cancelScheduledDm: (id: string) =>
    req(`/scheduled-dms/${id}`, { method: 'DELETE' }),

  activity: () => req('/activity'),

  deleteActivity: (id: string) =>
    req(`/activity/${id}`, {
      method: 'DELETE',
    }),

  clearActivity: () =>
    req('/activity', {
      method: 'DELETE',
    }),

  unread: () => req('/unread'),

  groups: () => req('/groups'),

  createGroup: (name: string, members: string[]) =>
    req('/groups', {
      method: 'POST',
      body: j({ name, members }),
    }),

  group: (id: string) =>
    req(`/groups/${id}`),

  groupSend: (id: string, body: any) =>
    req(`/groups/${id}/messages`, {
      method: 'POST',
      body: j(body),
    }),

  renameGroup: (id: string, name: string) =>
    req(`/groups/${id}`, {
      method: 'PUT',
      body: j({ name }),
    }),

  addGroupMembers: (id: string, handles: string[]) =>
    req(`/groups/${id}/members`, {
      method: 'POST',
      body: j({ handles }),
    }),

  removeGroupMember: (id: string, handle: string) =>
    req(`/groups/${id}/members/${handle}`, {
      method: 'DELETE',
    }),

  deleteGroup: (id: string) =>
    req(`/groups/${id}`, {
      method: 'DELETE',
    }),

  // IMPORTANT: This line is syntactically correct.
  livekitToken: (room: string, peer?: string) =>
    req('/livekit/token', {
      method: 'POST',
      body: j(peer ? { room, peer } : { room }),
    }),

  callRing: (
    peer: string,
    room: string,
    media: 'audio' | 'video' = 'video'
  ) =>
    req('/call/ring', {
      method: 'POST',
      body: j({ peer, room, media }),
    }),

  callCancel: (peer: string, room: string) =>
    req('/call/cancel', {
      method: 'POST',
      body: j({ peer, room }),
    }),

  callDecline: (peer: string, room: string) =>
    req('/call/decline', {
      method: 'POST',
      body: j({ peer, room }),
    }),

  callAccept: (peer: string, room: string) =>
    req('/call/accept', {
      method: 'POST',
      body: j({ peer, room }),
    }),

  registerPush: (
    token: string,
    platform = 'android'
  ) =>
    req('/push/register', {
      method: 'POST',
      body: j({ token, platform }),
    }),

  registerVoip: (token: string) =>
    req('/push/voip-register', { method: 'POST', body: j({ token }) }) as Promise<{ ok: boolean; enabled: boolean }>,

  pushClientError: (platform: string, error: string) =>
    req('/push/client-error', { method: 'POST', body: j({ platform, error }) }),
  pushTest: () => req('/push/test', { method: 'POST' }),
  pushTestCall: () => req('/push/test-call', { method: 'POST' }),
  pushTestCallResult: () => req('/push/test-call') as Promise<{ report: { channel: string; ok: boolean; error?: string }[] | null; at?: string }>,
  unregisterPush: (token: string) =>
    req(`/push/register/${encodeURIComponent(token)}`, {
      method: 'DELETE',
    }),

  upload: (file: File) => {
    const fd = new FormData()
    fd.append('file', file)

    return req('/upload', {
      method: 'POST',
      body: fd,
    })
  },

  report: (
    target_type: string,
    target_id: string,
    category: string,
    note = ''
  ) =>
    req('/report', {
      method: 'POST',
      body: j({ target_type, target_id, category, note }),
    }),

  adminStats: () => req('/admin/stats'),

  adminReports: (status = 'open') =>
    req(`/admin/reports?status=${status}`),

  adminAction: (
    id: string,
    action: string,
    reason = '',
    severe = false
  ) =>
    req(`/admin/reports/${id}/action`, {
      method: 'POST',
      body: j({ action, reason, severe }),
    }),

  adminClearStrikes: (handle: string) =>
    req(`/admin/users/${handle}/clear-strikes`, {
      method: 'POST',
    }),

  adminCsam: () =>
    req('/admin/csam', {
      headers: stepUpHeaders(),
    }),

  adminUsers: (q = '') =>
    req(`/admin/users?q=${encodeURIComponent(q)}`),

  adminStrike: (
    handle: string,
    reason: string,
    stage?: string
  ) =>
    req(`/admin/users/${handle}/strike`, {
      method: 'POST',
      body: j({ reason, stage }),
    }),

  adminUnsuspend: (handle: string) =>
    req(`/admin/users/${handle}/unsuspend`, {
      method: 'POST',
    }),

  adminFlag: (handle: string, reason: string) =>
    req(`/admin/users/${handle}/flag`, {
      method: 'POST',
      body: j({ reason }),
    }),

  adminUnflag: (handle: string) =>
    req(`/admin/users/${handle}/unflag`, {
      method: 'POST',
    }),

  adminAudit: (q = '', action = '', log = '') =>
    req(`/admin/audit?q=${encodeURIComponent(q)}&action=${encodeURIComponent(action)}&log=${encodeURIComponent(log)}`),
  auditAccess: () => req('/admin/audit/access'),
  auditAccessRequest: (log_role: string) =>
    req('/admin/audit/access/request', { method: 'POST', body: j({ log_role }) }),
  auditAccessDecide: (id: string, decision: 'approve' | 'decline') =>
    req(`/admin/audit/access/${id}/${decision}`, { method: 'POST' }),
  adminReportAssign: (id: string, assign: boolean) =>
    req(`/admin/reports/${id}/assign`, { method: 'POST', body: j({ assign }) }),

  // Investigations (PIN-protected; Co-admin / Super admin only)
  invStatus: () => req('/admin/investigations/status'),
  invSetPin: (pin: string) => req('/admin/investigations/pin', { method: 'POST', body: j({ pin }) }),
  invUnlock: (pin: string) => req('/admin/investigations/unlock', { method: 'POST', body: j({ pin }) }),
  invLock: () => invReq('/lock', { method: 'POST' }),
  invResetPin: (handle: string) => req('/admin/investigations/pin/reset', { method: 'POST', body: j({ handle }) }),
  invSearch: (handle: string) => invReq(`/search?handle=${encodeURIComponent(handle)}`),
  invFeed: (handle: string, reason = '') => invReq(`/${encodeURIComponent(handle)}/feed?reason=${encodeURIComponent(reason)}`),
  invDms: (handle: string, reason = '') => invReq(`/${encodeURIComponent(handle)}/dms?reason=${encodeURIComponent(reason)}`),
  invCases: () => invReq('/cases'),
  invRequest: (caseId: string) => invReq(`/cases/${caseId}/request`, { method: 'POST' }),
  invDecide: (reqId: string, decision: 'approve' | 'decline') => invReq(`/requests/${reqId}/${decision}`, { method: 'POST' }),
  invRevoke: (caseId: string, admin_id: string) => invReq(`/cases/${caseId}/revoke`, { method: 'POST', body: j({ admin_id }) }),
  invClose: (caseId: string) => invReq(`/cases/${caseId}/close`, { method: 'POST' }),
  adminPromote: (email: string) =>
    req('/admin/promote', {
      method: 'POST',
      body: j({ email }),
    }),

  adminPurgeDemo: (include_admin: boolean) =>
    req('/admin/purge-demo', {
      method: 'POST',
      body: j({ include_admin }),
    }),

  adminListAdmins: () => req('/admin/admins'),

  adminRoles: () => req('/admin/roles'),

  adminAssignRole: (handle: string, role: string) =>
    req('/admin/roles/assign', {
      method: 'POST',
      body: j({ handle, role }),
    }),

  adminRemoveRole: (handle: string) =>
    req('/admin/roles/remove', {
      method: 'POST',
      body: j({ handle }),
    }),

  adminSetAccountType: (
    handle: string,
    account_type: string
  ) =>
    req(`/admin/users/${handle}/account-type`, {
      method: 'POST',
      body: j({ account_type }),
    }),

  adminAddAdmin: (email: string) =>
    req('/admin/admins', {
      method: 'POST',
      body: j({ email }),
    }),

  adminRemoveAdmin: (email: string) =>
    req('/admin/admins/remove', {
      method: 'POST',
      body: j({ email }),
    }),

  adminNsfw: (status = 'open') =>
    req(`/admin/nsfw?status=${status}`),

  adminNsfwResolve: (id: string, action: string) =>
    req(`/admin/nsfw/${id}/resolve`, {
      method: 'POST',
      body: j({ action }),
    }),

  adminWatchlist: () => req('/admin/watchlist'),

  adminWatch: (handle: string, reason: string) =>
    req(`/admin/users/${handle}/watch`, {
      method: 'POST',
      body: j({ reason }),
    }),

  adminUnwatch: (handle: string) =>
    req(`/admin/users/${handle}/unwatch`, {
      method: 'POST',
    }),

  adminNotes: (handle: string) =>
    req(`/admin/users/${handle}/notes`),

  adminAddNote: (handle: string, note: string) =>
    req(`/admin/users/${handle}/note`, {
      method: 'POST',
      body: j({ note }),
    }),

  adminCsamEscalate: (id: string) =>
    req(`/admin/csam/${id}/escalate`, {
      method: 'POST',
      headers: stepUpHeaders(),
    }),

  adminCsamResolve: (id: string) =>
    req(`/admin/csam/${id}/resolve`, {
      method: 'POST',
      headers: stepUpHeaders(),
    }),

  setPostWatermark: (id: string, enabled: boolean) =>
    req(`/posts/${id}/watermark`, { method: 'PUT', body: j({ enabled }) }),

  // Fetches a post's media through the backend (watermarked for non-authors when the creator turned it on).
  downloadPostMedia: async (id: string, index: number): Promise<Blob> => {
    const token = getToken()
    const headers: Record<string, string> = {}
    if (token) headers['Authorization'] = `Bearer ${token}`
    const r = await fetch(`${API_BASE}/api/posts/${id}/download/${index}`, { headers })
    if (!r.ok) {
      let m = 'Download failed'
      try { m = (await r.json()).detail || m } catch { /* keep default */ }
      throw new Error(m)
    }
    return r.blob()
  },

  adminCsamVote: (id: string, verdict: 'yes' | 'no') =>
    req(`/admin/csam/${id}/vote`, {
      method: 'POST',
      headers: stepUpHeaders(),
      body: j({ verdict }),
    }),

  // Stories — Instagram-style, 24h expiry
  stories: () => req('/stories'),

  storiesOfUser: (handle: string) =>
    req(`/stories/${handle}`),

  createStory: (
    media_url: string,
    media_type: 'image' | 'video' = 'image',
    caption = ''
  ) =>
    req('/stories', {
      method: 'POST',
      body: j({ media_url, media_type, caption }),
    }),

  viewStory: (id: string) =>
    req(`/stories/${id}/view`, {
      method: 'POST',
    }),

  storyViewers: (id: string) =>
    req(`/stories/${id}/viewers`),

  deleteStory: (id: string) =>
    req(`/stories/${id}`, {
      method: 'DELETE',
    }),
}

// Secret chat is a second conversation with the same person; Messages sets this while one is open.
let dmSecretScope = false
export const setDmSecretScope = (on: boolean) => { dmSecretScope = on }
const dmQ = () => (dmSecretScope ? '?secret=1' : '')

export function wsDmUrl(handle: string, token: string) {
  let host = window.location.host
  let secure = window.location.protocol === 'https:'

  if (API_BASE) {
    try {
      const u = new URL(API_BASE)
      host = u.host
      secure = u.protocol === 'https:'
    } catch {
      // Keep the current host.
    }
  }

  const proto = secure ? 'wss' : 'ws'

  return `${proto}://${host}/api/ws/dm/${handle}?token=${encodeURIComponent(token)}${dmSecretScope ? '&secret=1' : ''}`
}

export function wsGroupUrl(id: string, token: string) {
  let host = window.location.host
  let secure = window.location.protocol === 'https:'

  if (API_BASE) {
    try {
      const u = new URL(API_BASE)
      host = u.host
      secure = u.protocol === 'https:'
    } catch {
      // Keep the current host.
    }
  }

  const proto = secure ? 'wss' : 'ws'

  return `${proto}://${host}/api/ws/group/${id}?token=${encodeURIComponent(token)}`
}

export function wsUserUrl(token: string) {
  let host = window.location.host
  let secure = window.location.protocol === 'https:'

  if (API_BASE) {
    try {
      const u = new URL(API_BASE)
      host = u.host
      secure = u.protocol === 'https:'
    } catch {
      // Keep the current host.
    }
  }

  const proto = secure ? 'wss' : 'ws'

  return `${proto}://${host}/api/ws/user?token=${encodeURIComponent(token)}`
}

export function wsLiveUrl(id: string, token: string) {
  let host = window.location.host
  let secure = window.location.protocol === 'https:'

  if (API_BASE) {
    try {
      const u = new URL(API_BASE)
      host = u.host
      secure = u.protocol === 'https:'
    } catch {
      // Keep the current host.
    }
  }

  const proto = secure ? 'wss' : 'ws'

  return `${proto}://${host}/api/ws/live/${id}?token=${encodeURIComponent(token)}`
}
