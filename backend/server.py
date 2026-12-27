import io
import os
import re
import uuid
import time
import base64
import hashlib
import json
import hmac
import secrets
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional

import jwt
import httpx
from dotenv import load_dotenv
from fastapi import (
    FastAPI, Depends, HTTPException, UploadFile, File, Header, Request, Query,
    WebSocket, WebSocketDisconnect,
)
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from motor.motor_asyncio import AsyncIOMotorClient
import asyncio
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from livekit import api as lk_api
from pathlib import Path

# Optional AI image moderation (Emergent LLM key -> Gemini vision). Import guarded
# so the server still boots if the package/key is missing (scanner just no-ops).
try:
    from emergentintegrations.llm.chat import LlmChat, UserMessage, ImageContent
    _HAS_EI = True
except Exception:
    _HAS_EI = False

# Load .env for local/sandbox; on Render (and other hosts) real env vars are already
# present in os.environ and load_dotenv does NOT override them.
for _p in ('/app/.env', str(Path(__file__).resolve().parent.parent / '.env'), '.env'):
    load_dotenv(_p)
logging.basicConfig(level=logging.INFO)
log = logging.getLogger('skali')

MONGO_URL = os.environ.get('MONGO_URL', 'mongodb://localhost:27017')
DB_NAME = os.environ.get('DB_NAME', 'skali')
JWT_SECRET = os.environ.get('SUPABASE_JWT_SECRET', '')
SUPABASE_URL = os.environ.get('SUPABASE_URL', '').rstrip('/')
SERVICE_ROLE_KEY = os.environ.get('SUPABASE_SERVICE_ROLE_KEY', '')
BUCKET = os.environ.get('SUPABASE_BUCKET', 'skali-media')
def _load_dm_key() -> bytes:
    """Parse DM_ENC_KEY safely. A bad/missing value must NOT crash startup
    (that would 502 the whole service on Render)."""
    raw = os.environ.get('DM_ENC_KEY', '')
    if not raw:
        return b''
    try:
        return base64.b64decode(raw)
    except Exception:
        logging.getLogger('skali').warning('DM_ENC_KEY is not valid base64 — DM encryption disabled until fixed')
        return b''

DM_KEY = _load_dm_key()
LIVEKIT_URL = os.environ.get('LIVEKIT_URL', '')
LIVEKIT_API_KEY = os.environ.get('LIVEKIT_API_KEY', '')
LIVEKIT_API_SECRET = os.environ.get('LIVEKIT_API_SECRET', '')
# Built-in super-admins are ALWAYS admins on every deploy (owner accounts), even if the
# ADMIN_EMAILS env var isn't set. Env-provided emails are added on top.
_BUILTIN_ADMIN_EMAILS = {'admin@skaliapp.com', 'thomasgallacher92@gmail.com', 'admin@sandbox.skali'}
ADMIN_EMAILS = _BUILTIN_ADMIN_EMAILS | {e.strip().lower() for e in os.environ.get('ADMIN_EMAILS', '').split(',') if e.strip()}
EMERGENT_LLM_KEY = os.environ.get('EMERGENT_LLM_KEY', '')

# ----------------------------- Block 1: sensitive-access hardening -----------------------------
# Server-side step-up secret for CSAM / DM-review / silent-investigation areas.
# We store ONLY the SHA-256 hash (env-configured). The raw secret is never in code
# or in the frontend; owner + co-admins receive it out-of-band and pass it in the
# `X-Step-Up` header on each sensitive request. Fail-closed: if unset, the area is
# inaccessible.
CSAM_STEPUP_SECRET_HASH = os.environ.get('CSAM_STEPUP_SECRET_HASH', '').strip().lower()

# ----------------------------- Staff roles -----------------------------
# Coloured shield roles. All role-holders are treated as "verified" accounts.
#   super_admin (green)  — the owner(s); reserved for built-in admin emails, not assignable via API
#   co_admin    (pink)   — full admin access (same as super admin)
#   moderator   (red)    — content moderation only (reports/strikes/flags/watchlist/nsfw)
#   first_tester(blue)   — cosmetic verified badge only, no powers
ROLES_VALID = {'super_admin', 'co_admin', 'moderator', 'first_tester'}
# Roles that can be assigned/removed through the admin API (super_admin is reserved).
ROLES_ASSIGNABLE = {'co_admin', 'moderator', 'first_tester'}
# Roles that grant full admin access (require_admin).
FULL_ADMIN_ROLES = {'super_admin', 'co_admin'}
# Roles that can moderate content (require_mod).
MOD_ROLES = {'super_admin', 'co_admin', 'moderator'}


def effective_role(prof: dict) -> Optional[str]:
    """The canonical role for a profile. Built-in admin emails are always super_admin;
    legacy is_admin accounts map to co_admin; otherwise use the stored role field."""
    if not prof:
        return None
    if (prof.get('email') or '').lower() in ADMIN_EMAILS:
        return 'super_admin'
    r = prof.get('role')
    if r in ROLES_VALID:
        return r
    if prof.get('is_admin'):
        return 'co_admin'
    return None


# Account tiers. 'standard' is the legacy default and is treated as 'free'.
ACCOUNT_TYPES = {'free', 'premium', 'verified'}

def acct_type(prof: dict) -> str:
    t = (prof or {}).get('account_type') or 'free'
    return 'free' if t == 'standard' else t


def is_adult_account(prof: dict) -> bool:
    """An adult-content creator: either they've flipped their account to Adult/NSFW,
    or they picked the 'adult' creator category. Flagged EVERYWHERE they appear (like a
    staff badge) even in tier 1 & 2 where no NSFW content is shown."""
    p = prof or {}
    return bool(p.get('account_nsfw')) or (p.get('creator_type') == 'adult')

MB = 1024 * 1024
# Per-tier perks from the product spec (§15). Upload caps are practical ceilings
# ("unlimited" tiers still bounded by storage limits at the infra layer).
TIER_LIMITS = {
    'free':     {'pinned': 3, 'bio': 150, 'links': 3, 'tags': 3,
                 'image': 50 * MB, 'video': 500 * MB, 'audio': 100 * MB, 'doc': 100 * MB},
    'premium':  {'pinned': 6, 'bio': 300, 'links': 8, 'tags': 6,
                 'image': 500 * MB, 'video': 2048 * MB, 'audio': 1024 * MB, 'doc': 2048 * MB},
    'verified': {'pinned': 6, 'bio': 300, 'links': 9999, 'tags': 9,
                 'image': 500 * MB, 'video': 4096 * MB, 'audio': 4096 * MB, 'doc': 2048 * MB},
}

def tier_limits(prof: dict) -> dict:
    return TIER_LIMITS.get(acct_type(prof), TIER_LIMITS['free'])

def media_kind(content_type: str) -> str:
    ct = (content_type or '').lower()
    if ct.startswith('image/'):
        return 'image'
    if ct.startswith('video/'):
        return 'video'
    if ct.startswith('audio/'):
        return 'audio'
    return 'doc'



# NSFW threshold: any label >= this (or safe=false) queues media for admin review.
NSFW_THRESHOLD = 0.70
_NSFW_SYS = (
    "You are a conservative image-safety classifier. Return ONLY one valid JSON object, no markdown: "
    '{"safe": boolean, "confidence": number, '
    '"labels": {"nudity": number, "sexual_content": number, "violence": number, '
    '"graphic": number, "self_harm": number, "drugs": number}, "reason": string}. '
    "Scores are 0..1. Use safe=false when clearly unsafe or any category >= 0.70. "
    "Keep reason under 160 characters."
)


async def moderate_image(data: bytes, content_type: str) -> Optional[dict]:
    """Scan image bytes with Gemini vision. Returns a verdict dict, or None if the
    scanner is unavailable/errored (fail-open for the UPLOAD, but never fabricates 'safe')."""
    if not (_HAS_EI and EMERGENT_LLM_KEY) or not (content_type or '').startswith('image/'):
        return None
    import json as _json
    try:
        b64 = base64.b64encode(data).decode('ascii')
        chat = LlmChat(api_key=EMERGENT_LLM_KEY, session_id=str(uuid.uuid4()),
                       system_message=_NSFW_SYS).with_model('gemini', 'gemini-2.5-flash')
        msg = UserMessage(text='Moderate this image and return the required JSON object.',
                          file_contents=[ImageContent(image_base64=b64)])
        resp = await chat.send_message(msg)
        raw = resp if isinstance(resp, str) else getattr(resp, 'text', str(resp))
        raw = str(raw).strip().replace('```json', '').replace('```', '').strip()
        s, e = raw.find('{'), raw.rfind('}')
        v = _json.loads(raw[s:e + 1])
        labels = {k: float(v.get('labels', {}).get(k, 0) or 0) for k in
                  ('nudity', 'sexual_content', 'violence', 'graphic', 'self_harm', 'drugs')}
        top = max(labels.values()) if labels else 0.0
        unsafe = (v.get('safe') is False) or top >= NSFW_THRESHOLD
        return {'safe': not unsafe, 'confidence': float(v.get('confidence', 0) or 0),
                'labels': labels, 'reason': str(v.get('reason', ''))[:200], 'top_score': top}
    except Exception as ex:
        log.warning('moderate_image failed: %s', ex)
        return None

# Comfort Zone — per-user content preferences (True = show in feed, False = soften/hide).
COMFORT_ZONE_KEYS = ['nsfw', 'ai', 'language', 'violence', 'drugs']
COMFORT_ZONE_DEFAULTS = {'nsfw': False, 'ai': True, 'language': True, 'violence': False, 'drugs': False}

# Phase 5 — Display / theme preferences.
THEME_VALUES = ('dark', 'light')
ACCENT_VALUES = ('violet', 'blue', 'emerald', 'rose', 'amber', 'cyan')
FONT_SIZE_VALUES = ('small', 'normal', 'large')
DISPLAY_DEFAULTS = {'theme': 'dark', 'accent': 'violet', 'font_size': 'normal'}

# Phase 5 — Granular notification preferences (True = show in Activity).
NOTIF_KEYS = ['follows', 'wall', 'reactions', 'comments', 'dms', 'inner', 'live']
NOTIF_DEFAULTS = {k: True for k in NOTIF_KEYS}
# Maps an activity 'type' to the notification pref key that gates it.
ACTIVITY_TYPE_TO_NOTIF = {
    'follow': 'follows', 'follow_request': 'follows', 'follow_accepted': 'follows',
    'inner_invite': 'inner', 'inner_accepted': 'inner',
    'wall': 'wall', 'like': 'reactions', 'react': 'reactions',
    'comment': 'comments', 'dm': 'dms', 'live': 'live',
}

# Phase 5 — Block / Mute / Restrict.
RELATION_KINDS = ('block', 'mute', 'restrict')

REPORT_CATEGORIES = {'csam', 'underage', 'harassment', 'hate', 'self_harm',
                     'inappropriate', 'unlabelled_ai', 'impersonation', 'spam', 'nsfw', 'other'}
# Report categories only Co-admins / Super admins may see or handle.
SENSITIVE_REPORT_CATS = {'csam', 'underage', 'nsfw'}
REPORT_TARGET_TYPES = {'post', 'user', 'message'}

# AI content labels — mandatory pick for AI media; permanent badge on the post.
AI_LABELS = {'none', 'generated', 'assisted', 'altered'}

# Hardcoded slur/handle blocklist (silent-fail on names, tags, wall & board titles).
# Kept deliberately small + leet-normalised; extend as needed.
BANNED_WORDS = {
    'nigger', 'nigga', 'faggot', 'fag', 'retard', 'retarded', 'kike', 'spic',
    'chink', 'coon', 'wetback', 'tranny', 'paki', 'gook', 'cunt', 'rapist',
    'pedophile', 'pedo', 'paedophile', 'childporn', 'cp',
}
_LEET = str.maketrans({'0': 'o', '1': 'i', '3': 'e', '4': 'a', '5': 's', '7': 't', '@': 'a', '$': 's'})


def contains_banned(text: Optional[str]) -> bool:
    if not text:
        return False
    norm = re.sub(r'[^a-z0-9]', '', str(text).lower().translate(_LEET))
    return any(w in norm for w in BANNED_WORDS)


def is_admin_user(prof: dict) -> bool:
    return bool(prof.get('is_admin')) or (prof.get('email') or '').lower() in ADMIN_EMAILS


async def email_is_allowlisted(email: Optional[str]) -> bool:
    """True if this email was added to the DB-backed admin allowlist (from the panel)."""
    if not email:
        return False
    return bool(await db.admin_allow.find_one({'email': email.strip().lower()}))

client = AsyncIOMotorClient(MONGO_URL, serverSelectionTimeoutMS=8000, connectTimeoutMS=8000)
db = client[DB_NAME]
if MONGO_URL.startswith('mongodb://localhost'):
    log.warning('MONGO_URL is not set — falling back to localhost. On Render this WILL fail; '
                'set MONGO_URL to your Atlas URI and allowlist 0.0.0.0/0 in Atlas Network Access.')

app = FastAPI(title='Skali API')
CORS_ORIGINS = sorted({o.strip().rstrip('/') for o in (
    ['https://skaliapp.com', 'https://www.skaliapp.com', 'https://clanchat-app.onrender.com',
     'https://localhost', 'capacitor://localhost', 'http://localhost', 'http://localhost:3000',
     os.environ.get('FRONTEND_ORIGIN', '')]
    + os.environ.get('CORS_ORIGINS', '').split(',')) if o.strip()})
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS,
                   allow_origin_regex=r'(https://[a-z0-9.-]+\.(onrender\.com|emergentagent\.com|emergent\.host))|(http://localhost(:\d+)?)',
                   allow_credentials=False, allow_methods=['*'], allow_headers=['*'])
security = HTTPBearer(auto_error=False)

TIERS = {'public', 'followers', 'inner'}


# ----------------------------- Encryption -----------------------------

def enc(text: str) -> str:
    n = os.urandom(12)
    ct = AESGCM(DM_KEY).encrypt(n, text.encode(), None)
    return base64.b64encode(n + ct).decode()

def dec(blob: str) -> str:
    try:
        raw = base64.b64decode(blob)
        return AESGCM(DM_KEY).decrypt(raw[:12], raw[12:], None).decode()
    except Exception:
        return ''


# ----------------------------- Auth -----------------------------

_jwk_client = None

def _get_jwk_client():
    global _jwk_client
    if _jwk_client is None and SUPABASE_URL:
        # cache_jwk_set + lifespan keep this to ~1 network fetch per 5 min,
        # not one per authenticated request.
        _jwk_client = jwt.PyJWKClient(f'{SUPABASE_URL}/auth/v1/.well-known/jwks.json',
                                      cache_jwk_set=True, lifespan=300, timeout=5)
    return _jwk_client


_SYMMETRIC_ALGS = ['HS256', 'HS384', 'HS512']
_ASYMMETRIC_ALGS = ['ES256', 'RS256', 'EdDSA']


def decode_jwt(token: str) -> dict:
    """Verify a bearer token, dispatching on the token's own `alg` header.

    Do NOT 'try HS256 first and fall through on failure': verifying an ES256
    token with algorithms=['HS256'] raises InvalidAlgorithmError, which is NOT a
    subclass of InvalidSignatureError. Catching only InvalidSignatureError means
    the JWKS branch is never reached, so every Google/OAuth login 401s on
    Supabase projects migrated to asymmetric JWT signing keys.
    """
    try:
        alg = (jwt.get_unverified_header(token) or {}).get('alg', '')
    except jwt.PyJWTError as e:
        raise jwt.InvalidTokenError(f'Malformed token header: {e}')

    # 1) Symmetric HS* -- our own email/password + dev tokens, and Supabase
    #    projects still on the shared (legacy) JWT secret.
    if alg in _SYMMETRIC_ALGS:
        if not JWT_SECRET:
            raise jwt.InvalidTokenError('HS* token but SUPABASE_JWT_SECRET is not configured')
        return jwt.decode(token, JWT_SECRET, algorithms=_SYMMETRIC_ALGS,
                          audience='authenticated',
                          options={'verify_signature': True, 'verify_exp': True,
                                   'verify_aud': True, 'require': ['exp', 'sub']})

    # 2) Asymmetric via Supabase JWKS -- real Google/OAuth tokens on projects
    #    migrated to JWT signing keys.
    if alg in _ASYMMETRIC_ALGS:
        client = _get_jwk_client()
        if client is None:
            raise jwt.InvalidTokenError(f'{alg} token but SUPABASE_URL is not configured')
        try:
            signing_key = client.get_signing_key_from_jwt(token)
        except jwt.PyJWKClientConnectionError as e:
            # JWKS endpoint unreachable. This is OUR outage, not a bad token --
            # surface 503 so the client keeps the session instead of signing out.
            raise HTTPException(503, f'Unable to reach identity provider: {e}')
        except jwt.PyJWKClientError as e:
            raise jwt.InvalidTokenError(f'No matching JWKS key: {e}')
        return jwt.decode(token, signing_key.key, algorithms=_ASYMMETRIC_ALGS,
                          audience='authenticated',
                          options={'verify_signature': True, 'verify_exp': True,
                                   'verify_aud': True, 'require': ['exp', 'sub']})

    raise jwt.InvalidTokenError(f'Unsupported token algorithm: {alg or "<none>"}')

def slugify_handle(name: str) -> str:
    base = re.sub(r'[^a-z0-9]', '', (name or 'member').lower())[:20] or 'member'
    return base

def calc_age(dob_str: Optional[str]) -> Optional[int]:
    """Age in years from a YYYY-MM-DD string, or None if unparseable."""
    try:
        parts = [int(x) for x in str(dob_str).split('T')[0].split('-')[:3]]
        y, m, d = parts[0], parts[1], parts[2]
        today = datetime.now(timezone.utc).date()
        return today.year - y - ((today.month, today.day) < (m, d))
    except Exception:
        return None


async def is_minor_user(uid: str) -> bool:
    p = await db.profiles.find_one({'id': uid}, {'is_minor': 1})
    return bool(p and p.get('is_minor'))


async def adult_minor_barrier(a: str, b: str) -> bool:
    """Hardcoded child-safety wall: True when exactly one of the two users is a minor
    (i.e. an adult ↔ minor pairing). Used to block follows, DMs, invites & discovery
    across the age boundary. Two minors or two adults are fine."""
    if a == b:
        return False
    pa = await db.profiles.find_one({'id': a}, {'is_minor': 1})
    pb = await db.profiles.find_one({'id': b}, {'is_minor': 1})
    if not pa or not pb:
        return False
    return bool(pa.get('is_minor')) != bool(pb.get('is_minor'))


async def ensure_profile(sub: str, email: Optional[str], name: Optional[str],
                         avatar: Optional[str], dob: Optional[str] = None) -> dict:
    # Resolve by the auth subject OR any previously linked subject, so the same
    # person signing in through different methods (email/password vs Google)
    # always lands on ONE profile.
    prof = await db.profiles.find_one(
        {'$or': [{'id': sub}, {'linked_ids': sub}]}, {'_id': 0})
    if prof:
        return prof

    email_l = (email or '').strip().lower()

    # Account linking: if a profile already exists for this email (created via a
    # different sign-in method), attach THIS auth identity to it instead of
    # creating a duplicate account — so one email == one account.
    # NOTE: the email/password signup is not email-verified, so this trusts email
    # ownership. Add email verification to fully close pre-account-hijacking.
    if email_l and sub != BOT_ID:
        existing = await db.profiles.find_one(
            {'email': {'$regex': f'^{re.escape(email_l)}$', '$options': 'i'}},
            {'_id': 0}, sort=[('created_at', 1)])
        if existing:
            await db.profiles.update_one(
                {'id': existing['id']}, {'$addToSet': {'linked_ids': sub}})
            links = list(existing.get('linked_ids') or [])
            if sub not in links:
                links.append(sub)
            existing['linked_ids'] = links
            return existing

    display = name or (email.split('@')[0] if email else 'Member')
    base = slugify_handle(display)
    handle = base
    i = 0
    while await db.profiles.find_one({'handle': handle}):
        i += 1
        handle = f'{base}{i}'
    grant_admin = email_l in ADMIN_EMAILS or await email_is_allowlisted(email_l)
    age = calc_age(dob) if dob else None
    prof = {
        'id': sub, 'linked_ids': [sub], 'handle': handle, 'display_name': display, 'real_name': None,
        'email': email, 'bio': '', 'links': [], 'avatar_url': avatar,
        'account_type': 'verified' if grant_admin else 'free', 'follow_mode': 'open', 'dm_open': True,
        'is_admin': grant_admin, 'role': 'admin' if grant_admin else 'user',
        'allow_coadmin_dms': False,
        'dob': dob, 'is_minor': (age is not None and age < 18),
        'created_at': datetime.now(timezone.utc).isoformat(),
    }
    await db.profiles.insert_one(dict(prof))
    # Send the automated welcome DM from the Skali support bot to genuinely new members.
    if sub != BOT_ID:
        try:
            asyncio.create_task(_send_welcome_dm(sub))
        except Exception:
            pass
    return prof

async def get_current_user(creds: Optional[HTTPAuthorizationCredentials] = Depends(security)) -> dict:
    if creds is None or (creds.scheme or '').lower() != 'bearer':
        raise HTTPException(401, 'Missing Bearer token')
    try:
        c = decode_jwt(creds.credentials)
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, 'Token expired')
    except jwt.InvalidTokenError as e:
        raise HTTPException(401, f'Invalid token: {e}')
    meta = c.get('user_metadata') or {}
    return await ensure_profile(c['sub'], c.get('email'),
                                c.get('name') or meta.get('name') or meta.get('full_name'),
                                c.get('avatar_url') or meta.get('avatar_url'))


# ----------------------------- Relationship helpers -----------------------------

async def is_follower(viewer: str, author: str) -> bool:
    return bool(await db.follows.find_one({'follower_id': viewer, 'target_id': author, 'status': 'approved'}))

async def in_inner(owner: str, member: str) -> bool:
    return bool(await db.inner.find_one({'owner_id': owner, 'member_id': member, 'status': 'accepted'}))


async def nickname_for(owner_id: str, target_id: str) -> Optional[str]:
    """The private nickname `owner` has set for `target` (Inner-Circle only). None if unset."""
    if not owner_id or not target_id or owner_id == target_id:
        return None
    doc = await db.inner.find_one({'owner_id': owner_id, 'member_id': target_id, 'status': 'accepted'})
    return ((doc or {}).get('nickname') or None)


async def inner_perm(owner: str, member: str, key: str) -> bool:
    """Whether `member` may do `key` (dm|voice|call) toward `owner`. Only applies when
    member is in owner's Inner Circle; otherwise defaults to allowed (other gates handle it)."""
    doc = await db.inner.find_one({'owner_id': owner, 'member_id': member, 'status': 'accepted'})
    if not doc:
        return True
    return (doc.get('perms') or {}).get(key, True) is not False


# --- Phase 5: block / mute / restrict relations ---

async def get_relation(user_id: str, target_id: str) -> Optional[str]:
    """Return the kind ('block'|'mute'|'restrict') user_id set toward target_id, else None."""
    r = await db.relations.find_one({'user_id': user_id, 'target_id': target_id})
    return r.get('kind') if r else None


async def is_blocked_between(a: str, b: str) -> bool:
    """True if either user has blocked the other (mutual invisibility)."""
    r = await db.relations.find_one({'kind': 'block', '$or': [
        {'user_id': a, 'target_id': b}, {'user_id': b, 'target_id': a}]})
    return bool(r)


async def hidden_author_ids(viewer: str) -> set:
    """Author ids the viewer should not see in their feed: anyone they muted OR
    anyone blocked in either direction."""
    ids = set()
    async for r in db.relations.find({'user_id': viewer, 'kind': {'$in': ['mute', 'block']}}):
        ids.add(r['target_id'])
    async for r in db.relations.find({'target_id': viewer, 'kind': 'block'}):
        ids.add(r['user_id'])
    return ids


async def relation_slim(prof: dict) -> dict:
    return {'id': prof['id'], 'handle': prof['handle'], 'display_name': prof['display_name'],
            'avatar_url': prof.get('avatar_url'), 'account_type': acct_type(prof),
            'verified': is_identity_verified(prof), 'account_nsfw': is_adult_account(prof),
            'role': effective_role(prof)}

async def can_view(viewer: str, post: dict) -> bool:
    if post.get('quarantined'):
        return False
    if post['author_id'] == viewer:
        return True
    if await is_blocked_between(viewer, post['author_id']):
        return False  # block = mutual invisibility
    t = post['tier']
    if t == 'public':
        return True
    if t == 'followers':
        return await is_follower(viewer, post['author_id'])
    if t == 'inner':
        return await in_inner(post['author_id'], viewer)
    return False

async def can_dm(viewer: str, target: str) -> bool:
    if viewer == target:
        return True  # "Me, Myself & I" — you can always message yourself (Saved Messages)
    if target == BOT_ID or viewer == BOT_ID:
        return True  # anyone can always message the Skali support bot (and it can reply)
    if await is_blocked_between(viewer, target):
        return False  # blocked either direction -> no DMs
    if await adult_minor_barrier(viewer, target):
        return False  # child-safety: no adult ↔ minor DMs
    if await get_relation(target, viewer) == 'restrict':
        return False  # target restricted the viewer -> viewer can't DM them
    # viewer is a MEMBER of target's inner circle -> target controls DM permission per member
    doc = await db.inner.find_one({'owner_id': target, 'member_id': viewer, 'status': 'accepted'})
    if doc and (doc.get('perms') or {}).get('dm', True):
        return True
    if await in_inner(viewer, target):
        return True  # viewer owns target as an inner member -> can always DM their member
    tp = await db.profiles.find_one({'id': target})
    if tp and tp.get('dm_open') and await is_follower(viewer, target):
        return True  # Tier 2 optional toggle
    return False

async def add_activity(user_id: str, typ: str, actor: dict, text: str, post_id=None):
    await db.activity.insert_one({
        'id': str(uuid.uuid4()), 'user_id': user_id, 'type': typ,
        'actor_handle': actor['handle'], 'actor_name': actor['display_name'],
        'actor_id': actor['id'], 'actor_role': effective_role(actor), 'actor_account_type': acct_type(actor), 'actor_nsfw': is_adult_account(actor), 'text': text, 'post_id': post_id,
        'created_at': datetime.now(timezone.utc).isoformat(), 'read': False,
    })


# ----------------------------- Serializers -----------------------------

async def public_profile(prof: dict, viewer_id: str) -> dict:
    is_self = prof['id'] == viewer_id
    following = await db.follows.find_one({'follower_id': viewer_id, 'target_id': prof['id']})
    inv = await db.inner.find_one({'owner_id': prof['id'], 'member_id': viewer_id})
    followers_count = await db.follows.count_documents({'target_id': prof['id'], 'status': 'approved'})
    following_count = await db.follows.count_documents({'follower_id': prof['id'], 'status': 'approved'})
    out = {
        'id': prof['id'], 'handle': prof['handle'], 'display_name': prof['display_name'],
        'bio': prof.get('bio', ''), 'links': prof.get('links', []),
        'avatar_url': prof.get('avatar_url'), 'banner_url': prof.get('banner_url'), 'account_type': acct_type(prof),
        'role': effective_role(prof),
        'account_nsfw': is_adult_account(prof),
        'verified': is_identity_verified(prof),
        'creator_safety_flag': bool(prof.get('creator_safety_flag')),
        'follow_mode': prof.get('follow_mode', 'open'), 'dm_open': prof.get('dm_open', True),
        'is_self': is_self,
        'follow_status': following['status'] if following else None,
        'inner_status': inv['status'] if inv else None,
        'in_inner': bool(inv and inv['status'] == 'accepted'),
        'can_dm': await can_dm(viewer_id, prof['id']) if not is_self else False,
        'is_creator': bool(prof.get('creator_override')) or monetisation_ok(prof),
        'creator_account': bool(prof.get('is_creator')) or bool(prof.get('creator_override')) or monetisation_ok(prof),
        'has_active_story': await _has_active_story(prof['id']),
    }
    if is_self:
        out['real_name'] = prof.get('real_name')
        out['real_name_visibility'] = prof.get('real_name_visibility', 'private')
        out['email'] = prof.get('email')
        out['has_password'] = bool(await db.auth.find_one({'user_id': prof['id']}))
        out['followers_count'] = followers_count  # private: owner only
        out['following_count'] = following_count  # private: owner only
        out['is_admin'] = is_admin_user(prof)
        out['can_moderate'] = effective_role(prof) in MOD_ROLES
        out['staff_role'] = effective_role(prof)
        out['is_support_bot'] = prof['id'] == BOT_ID
        out['allow_coadmin_dms'] = bool(prof.get('allow_coadmin_dms'))
        out['can_go_live'] = can_go_live(prof)
        # Username-change cooldown (once every 60 days)
        _hc = prof.get('handle_changed_at')
        out['handle_changed_at'] = _hc
        _next = None
        if _hc:
            try:
                _next_dt = datetime.fromisoformat(_hc) + timedelta(days=60)
                if datetime.now(timezone.utc) < _next_dt:
                    _next = _next_dt.isoformat()
            except Exception:
                _next = None
        out['handle_change_available_at'] = _next  # null = can change now
        out['limits'] = tier_limits(prof)
        out['strikes'] = prof.get('strikes', 0)
        _minor = bool(prof.get('is_minor'))
        _cz = {**COMFORT_ZONE_DEFAULTS, **(prof.get('comfort_zone') or {})}
        if _minor:
            _cz['nsfw'] = False  # hardcoded: minors can never enable adult content
        out['comfort_zone'] = _cz
        out['is_minor'] = _minor
        out['dob_set'] = bool(prof.get('dob'))
        out['nsfw_locked'] = _minor  # tells UI the NSFW toggle is locked off
        out['theme'] = prof.get('theme') or DISPLAY_DEFAULTS['theme']
        out['accent'] = prof.get('accent') or DISPLAY_DEFAULTS['accent']
        out['font_size'] = prof.get('font_size') or DISPLAY_DEFAULTS['font_size']
        out['notif_prefs'] = {**NOTIF_DEFAULTS, **(prof.get('notif_prefs') or {})}
        out['onboarded'] = bool(prof.get('onboarded'))
        out['interests'] = prof.get('interests', [])
        # Block 2 — verification spine + monetisation gate.
        out['verification'] = verification_view(prof)
        out['monetisation_enabled'] = monetisation_ok(prof)
        out['account_nsfw'] = is_adult_account(prof)
    else:
        # My relation (block/mute/restrict) toward this user, for the profile menu.
        out['my_relation'] = await get_relation(viewer_id, prof['id'])
        # Real name is shown to others only per the owner's chosen visibility.
        vis = prof.get('real_name_visibility', 'private')
        rn = prof.get('real_name')
        is_fol = bool(following and following.get('status') == 'approved')
        is_inner = bool(inv and inv.get('status') == 'accepted')
        show_rn = rn and (
            vis == 'public'
            or (vis == 'followers' and (is_fol or is_inner))
            or (vis == 'inner' and is_inner)
        )
        if show_rn:
            out['real_name'] = rn
    # Pinned posts ribbon (up to 3), respecting tier visibility for the viewer.
    pinned = []
    for pid in (prof.get('pinned_post_ids', []) or [])[:tier_limits(prof).get('pinned', 3)]:
        pp = await db.posts.find_one({'id': pid})
        if pp and await can_view(viewer_id, pp):
            po = await post_out(pp, viewer_id)
            po['pinned'] = True
            pinned.append(po)
    out['pinned_posts'] = pinned
    return out

async def post_out(p: dict, viewer_id: str) -> dict:
    author = await db.profiles.find_one({'id': p['author_id']}, {'_id': 0})
    liked = viewer_id in p.get('likes', [])
    reactions = p.get('reactions', {}) or {}
    counts = {k: len(v) for k, v in reactions.items() if v}
    my_reaction = next((k for k, v in reactions.items() if viewer_id in v), None)
    is_author = p['author_id'] == viewer_id
    all_people = p.get('people_tags', []) or []
    # Others see only approved tags; the author and the tagged person see full status.
    if is_author or any(pt['user_id'] == viewer_id for pt in all_people):
        people_tags = all_people
    else:
        people_tags = [pt for pt in all_people if pt.get('status') == 'approved']
    my_tag_status = next((pt.get('status') for pt in all_people if pt['user_id'] == viewer_id), None)
    return {
        'id': p['id'], 'tier': p['tier'], 'text': p.get('text', ''),
        'media_url': p.get('media_url'), 'media_type': p.get('media_type'),
        'media': p.get('media') or ([{'url': p['media_url'], 'type': p.get('media_type') or 'image'}] if p.get('media_url') else []),
        'tags': p.get('tags', []), 'nsfw': bool(p.get('nsfw')), 'nsfw_tags': p.get('nsfw_tags', []), 'ai_label': p.get('ai_label', 'none'), 'edited': bool(p.get('edited')), 'edited_count': len(p.get('edit_history', [])), 'pinned': bool(p.get('pinned')), 'can_edit': p['author_id'] == viewer_id, 'created_at': p['created_at'],
        'people_tags': people_tags, 'my_tag_status': my_tag_status,
        'allow_download': p.get('allow_download', True) is not False, 'spoiler': bool(p.get('spoiler')),
        'watermark': bool(p.get('watermark')),
        'can_download': p['tier'] == 'public' and p.get('allow_download', True) is not False,
        'like_count': len(p.get('likes', [])), 'liked': liked,
        'likeable': p['tier'] == 'public',
        'reactions': counts, 'reaction_total': sum(counts.values()), 'my_reaction': my_reaction,
        'comment_count': await db.comments.count_documents({'post_id': p['id']}),
        'author': {'id': author['id'], 'handle': author['handle'],
                   'display_name': author['display_name'], 'avatar_url': author.get('avatar_url'),
                   'account_type': acct_type(author),
                   'verified': is_identity_verified(author),
                   'account_nsfw': is_adult_account(author),
                   'role': effective_role(author)} if author else None,
        'is_mine': p['author_id'] == viewer_id,
    }


# ----------------------------- Models -----------------------------

class DevLogin(BaseModel):
    name: Optional[str] = 'Guest'
    email: Optional[str] = None

class EmailAuth(BaseModel):
    email: str
    password: str
    name: Optional[str] = None
    dob: Optional[str] = None  # YYYY-MM-DD

class DobBody(BaseModel):
    dob: str  # YYYY-MM-DD

class ChangePassword(BaseModel):
    current_password: str
    new_password: str

class ProfileUpdate(BaseModel):
    display_name: Optional[str] = None
    bio: Optional[str] = None
    links: Optional[list] = None
    follow_mode: Optional[str] = None
    dm_open: Optional[bool] = None
    avatar_url: Optional[str] = None
    banner_url: Optional[str] = None
    comfort_zone: Optional[dict] = None
    real_name: Optional[str] = None
    real_name_visibility: Optional[str] = None  # private | inner | followers | public
    theme: Optional[str] = None                 # dark | light
    accent: Optional[str] = None                # violet | blue | emerald | rose | amber | cyan
    font_size: Optional[str] = None             # small | normal | large
    notif_prefs: Optional[dict] = None
    onboarded: Optional[bool] = None            # completed the "welcome to Skali" tour

class PostCreate(BaseModel):
    tier: str = 'public'
    text: Optional[str] = ''
    media_url: Optional[str] = None
    media_type: Optional[str] = None
    media: Optional[list] = None  # [{url, type}] gallery of photos/videos (+ audio)
    tags: Optional[list] = None
    nsfw_tags: Optional[list] = None    # closed vocab (@NSFW/@GNSFW/@LNSFW/@TNSFW); chosen, not typed
    people_tags: Optional[list] = None  # handles to tag; each requires that person's approval
    ai_label: Optional[str] = 'none'  # none | generated | assisted | altered
    allow_download: Optional[bool] = True  # poster can block downloads (only public posts are ever downloadable)
    spoiler: Optional[bool] = False        # media blurred until the viewer taps to reveal
    watermark: Optional[bool] = False      # creators only: downloaded photos carry '#handle-Skali'

class ReactBody(BaseModel):
    emoji: str  # like | love | haha | wow | sad | angry

class CommentCreate(BaseModel):
    text: str
    parent_id: Optional[str] = None

REACTIONS = ['like', 'love', 'haha', 'wow', 'sad', 'angry']

class DMSend(BaseModel):
    text: Optional[str] = ''
    media_url: Optional[str] = None
    media_type: Optional[str] = None  # audio | image
    duration: Optional[float] = None
    view_once: Optional[bool] = False  # disappearing media: recipient may open it a single time
    allow_save: Optional[bool] = True   # if False, recipient can't save/download the media
    spoiler: Optional[bool] = False     # media blurred until the recipient taps to reveal
    silent: Optional[bool] = False      # silent DM: deliver normally but skip the push notification
    scheduled_at: Optional[str] = None  # ISO datetime; if in the future, the DM is queued and delivered then

class ScheduledDMEdit(BaseModel):
    text: Optional[str] = None
    scheduled_at: Optional[str] = None

class TokenReq(BaseModel):
    room: str
    peer: Optional[str] = None  # handle of the person being called (for permission enforcement)


# ----------------------------- WS manager -----------------------------

class Manager:
    def __init__(self):
        self.rooms: dict[str, set[WebSocket]] = {}
    async def connect(self, room: str, ws: WebSocket):
        await ws.accept(); self.rooms.setdefault(room, set()).add(ws)
    def disconnect(self, room: str, ws: WebSocket):
        self.rooms.get(room, set()).discard(ws)
    async def broadcast(self, room: str, data: dict):
        for ws in list(self.rooms.get(room, set())):
            try: await ws.send_json(data)
            except Exception: self.disconnect(room, ws)

manager = Manager()

def dm_room(a: str, b: str, secret: bool = False) -> str:
    # Secret chat is a separate second conversation with the same person.
    return 'dm:' + ':'.join(sorted([a, b])) + (':secret' if secret else '')


# --- Phase 6-prep: unread tracking (DMs + groups) ---

async def mark_read(scope: str, key: str, uid: str):
    """Record that user `uid` has read `scope`:`key` up to now."""
    await db.reads.update_one(
        {'scope': scope, 'key': key, 'user_id': uid},
        {'$set': {'last_read_at': datetime.now(timezone.utc).isoformat()}},
        upsert=True)


async def read_marker(scope: str, key: str, uid: str) -> str:
    r = await db.reads.find_one({'scope': scope, 'key': key, 'user_id': uid})
    return r.get('last_read_at', '') if r else ''


async def dm_unread_count(room: str, uid: str, since: str) -> int:
    q = {'room': room, 'sender_id': {'$ne': uid}, 'hidden_for': {'$ne': uid}}
    if since:
        q['created_at'] = {'$gt': since}
    return await db.dms.count_documents(q)


# ----------------------------- Storage -----------------------------

def admin_headers():
    return {'apikey': SERVICE_ROLE_KEY, 'Authorization': f'Bearer {SERVICE_ROLE_KEY}'}

async def ensure_bucket():
    body = {'id': BUCKET, 'name': BUCKET, 'public': False,
            'file_size_limit': 50 * 1024 * 1024,
            'allowed_mime_types': ['image/*', 'video/*', 'audio/*']}
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f'{SUPABASE_URL}/storage/v1/bucket',
                         headers={**admin_headers(), 'Content-Type': 'application/json'},
                         json=body)
        log.info('ensure_bucket create %s', r.status_code)
        # If it already exists (400/409), UPDATE its config so mime-types/size limits are
        # correct (older buckets were image-only @15MB, which broke video/audio/large uploads).
        if r.status_code in (400, 409):
            upd = await c.put(f'{SUPABASE_URL}/storage/v1/bucket/{BUCKET}',
                              headers={**admin_headers(), 'Content-Type': 'application/json'},
                              json={'public': False, 'file_size_limit': 50 * 1024 * 1024,
                                    'allowed_mime_types': ['image/*', 'video/*', 'audio/*']})
            log.info('ensure_bucket update %s', upd.status_code)

# --- Emergent object storage fallback (used when Supabase storage isn't configured) ---
_EMERGENT_STORAGE_BASE = (os.environ.get('INTEGRATION_PROXY_URL') or '').strip() or 'https://integrations.emergentagent.com'
_EMERGENT_STORAGE_URL = _EMERGENT_STORAGE_BASE.rstrip('/') + '/objstore/api/v1/storage'
_STORAGE_PREFIX = 'skali'
_emergent_storage_key = None
_emergent_storage_lock = asyncio.Lock()

def _supabase_configured() -> bool:
    return bool(SUPABASE_URL and SERVICE_ROLE_KEY)

async def _emergent_init_storage(force: bool = False) -> str:
    global _emergent_storage_key
    if _emergent_storage_key and not force:
        return _emergent_storage_key
    async with _emergent_storage_lock:
        if _emergent_storage_key and not force:
            return _emergent_storage_key
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f'{_EMERGENT_STORAGE_URL}/init', json={'emergent_key': EMERGENT_LLM_KEY})
            r.raise_for_status()
            _emergent_storage_key = r.json()['storage_key']
    return _emergent_storage_key

async def _emergent_put(obj_path: str, data: bytes, content_type: str) -> dict:
    key = await _emergent_init_storage()
    async with httpx.AsyncClient(timeout=120) as c:
        r = await c.put(f'{_EMERGENT_STORAGE_URL}/objects/{obj_path}',
                        headers={'X-Storage-Key': key, 'Content-Type': content_type}, content=data)
        if r.status_code in (403, 404):
            key = await _emergent_init_storage(force=True)
            r = await c.put(f'{_EMERGENT_STORAGE_URL}/objects/{obj_path}',
                            headers={'X-Storage-Key': key, 'Content-Type': content_type}, content=data)
        r.raise_for_status()
        return r.json()

async def _emergent_get(obj_path: str):
    key = await _emergent_init_storage()
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.get(f'{_EMERGENT_STORAGE_URL}/objects/{obj_path}', headers={'X-Storage-Key': key})
        if r.status_code in (403, 404):
            key = await _emergent_init_storage(force=True)
            r = await c.get(f'{_EMERGENT_STORAGE_URL}/objects/{obj_path}', headers={'X-Storage-Key': key})
        r.raise_for_status()
        return r.content, r.headers.get('Content-Type', 'application/octet-stream')

async def upload_and_sign(path: str, content: bytes, content_type: str,
                          expires_in: int = 60 * 60 * 24 * 365 * 10) -> str:
    # Fallback to Emergent object storage when Supabase storage isn't configured,
    # serving the bytes back through our own /api/media/{path} endpoint.
    if not _supabase_configured():
        obj_path = f'{_STORAGE_PREFIX}/{path}'
        res = await _emergent_put(obj_path, content, content_type)
        stored = res.get('path', obj_path)
        await db.media_objects.update_one({'path': stored},
            {'$set': {'path': stored, 'content_type': content_type,
                      'created_at': datetime.now(timezone.utc).isoformat()}}, upsert=True)
        return f'/api/media/{stored}'
    async with httpx.AsyncClient(timeout=120) as c:
        up = await c.post(f'{SUPABASE_URL}/storage/v1/object/{BUCKET}/{path}',
                          headers={**admin_headers(), 'Content-Type': content_type, 'x-upsert': 'true'},
                          content=content)
        up.raise_for_status()
        s = await c.post(f'{SUPABASE_URL}/storage/v1/object/sign/{BUCKET}/{path}',
                         headers={**admin_headers(), 'Content-Type': 'application/json'},
                         json={'expiresIn': expires_in})
        s.raise_for_status()
        url = s.json()['signedURL']
    return url if url.startswith('http') else f'{SUPABASE_URL}/storage/v1{url}'


# ----------------------------- Startup seed -----------------------------

@app.on_event('startup')
async def startup():
    # Run one-time bootstrap (seeding, bucket, admin) in the BACKGROUND so the
    # server starts accepting requests immediately. This keeps cold-start
    # time-to-first-response fast — login no longer waits on Supabase/DB seeding.
    asyncio.create_task(_bootstrap())


async def _bootstrap():
    # Index to resolve linked auth identities (email/password + Google) to one
    # profile quickly. Multikey index over the linked subject ids.
    try:
        await db.profiles.create_index('linked_ids')
    except Exception as e:
        log.warning('linked_ids index skipped: %s', e)
    # Remove any seeded "bot"/demo accounts (and every post/message they created) on
    # every startup, so they never reappear in the feed — not even after a redeploy.
    # (Previously a 'Skali' system account + demo posts and alice/bob/teen demo users
    # were seeded here.)
    # Demo/bot account purge is opt-in only (PURGE_DEMO_ON_STARTUP=1); admins can also use Purge demo.
    try:
        if os.environ.get('PURGE_DEMO_ON_STARTUP') != '1':
            raise RuntimeError('disabled')
        bot_ids = {'system-skali'}
        async for p in db.profiles.find(
            {'$or': [{'id': 'system-skali'},
                     {'handle': {'$in': ['skali', 'alice', 'bob', 'teen']}}]},
            {'id': 1}):
            bot_ids.add(p['id'])
        for bid in bot_ids:
            await _purge_user(bid)
        # Belt-and-braces: drop any stray posts left behind by an old system account.
        await db.posts.delete_many({'author_id': {'$in': list(bot_ids)}})
    except Exception as e:
        log.warning('bot cleanup skipped: %s', e)
    # Backfill role-separated audit logs for entries written before log_role existed.
    try:
        ids = await db.audit.distinct('admin_id', {'log_role': {'$exists': False}})
        for aid in ids:
            p = await db.profiles.find_one({'id': aid}, {'_id': 0})
            await db.audit.update_many({'admin_id': aid, 'log_role': {'$exists': False}},
                                       {'$set': {'log_role': audit_log_of(p) if p else 'co_admin'}})
    except Exception as e:
        log.warning('audit backfill skipped: %s', e)
    try:
        await ensure_bucket()
    except Exception as e:
        log.warning('bucket: %s', e)
    # Seed a bootstrap super-admin login (email+password) you fully control.
    # SECURITY: the password has NO hardcoded default — it must come from the
    # SEED_ADMIN_PASSWORD env var. If it's unset, seeding is skipped (fail-closed)
    # so a known default can never ship in the repo.
    try:
        seed_email = os.environ.get('SEED_ADMIN_EMAIL', 'admin@skaliapp.com').strip().lower()
        seed_pw = os.environ.get('SEED_ADMIN_PASSWORD', '')
        if not seed_pw:
            log.warning('admin seed skipped: SEED_ADMIN_PASSWORD is not set (no default in code)')
        elif seed_email and not await db.auth.find_one({'email': seed_email}):
            salt = secrets.token_hex(16)
            uid = str(uuid.uuid4())
            await db.auth.insert_one({'email': seed_email, 'salt': salt,
                                      'hash': _pw_hash(seed_pw, salt), 'user_id': uid})
            prof = await ensure_profile(uid, seed_email, 'Skali Admin', None)
            await db.profiles.update_one({'id': uid}, {'$set': {'is_admin': True, 'role': 'admin', 'account_type': 'verified'}})
            log.info('seeded super-admin account: %s', seed_email)
    except Exception as e:
        log.warning('admin seed skipped: %s', e)
    # Ensure the automated Skali support bot account exists.
    try:
        await ensure_bot()
    except Exception as e:
        log.warning('support bot ensure skipped: %s', e)


# ----------------------------- Auth routes -----------------------------

@app.get('/api/')
async def root():
    return {'ok': True, 'service': 'skali', 'time': datetime.now(timezone.utc).isoformat()}

@app.get('/api/health/db')
async def health_db():
    """Quick DB connectivity probe — open this URL to see if the backend can reach Mongo.
    Never leaks the connection string; only reports reachability + which host type."""
    configured = not MONGO_URL.startswith('mongodb://localhost')
    try:
        await client.admin.command('ping')
        return {'db': 'ok', 'mongo_url_configured': configured, 'db_name': DB_NAME}
    except Exception as e:
        return JSONResponse(status_code=503, content={
            'db': 'unreachable', 'mongo_url_configured': configured, 'db_name': DB_NAME,
            'hint': ('MONGO_URL is not set on this service — set it to your Atlas URI.' if not configured
                     else 'MONGO_URL is set but the database is unreachable — check the Atlas IP allowlist (add 0.0.0.0/0) and the credentials.'),
            'error': str(e)[:200]})

def mint_token(uid: str, email: str, name: str) -> str:
    now = int(time.time())
    return jwt.encode({'sub': uid, 'email': email, 'aud': 'authenticated',
                       'role': 'authenticated', 'iss': 'skali', 'iat': now,
                       'exp': now + 60 * 60 * 24 * 30, 'user_metadata': {'name': name}},
                      JWT_SECRET, algorithm='HS256')

def _pw_hash(pw: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac('sha256', pw.encode(), bytes.fromhex(salt), 100_000).hex()


@app.post('/api/dev/token')
async def dev_token(body: DevLogin):
    name = (body.name or 'Guest').strip() or 'Guest'
    email = (body.email or f"{slugify_handle(name)}@sandbox.skali").strip()
    uid = str(uuid.uuid5(uuid.NAMESPACE_DNS, email))
    prof = await ensure_profile(uid, email, name, None)
    return {'access_token': mint_token(uid, email, name), 'token_type': 'bearer',
            'user': {'id': uid, 'handle': prof['handle'], 'display_name': prof['display_name'], 'email': email}}


@app.post('/api/auth/register')
async def auth_register(body: EmailAuth):
    email = (body.email or '').strip().lower()
    if '@' not in email or '.' not in email.split('@')[-1]:
        raise HTTPException(400, 'Enter a valid email')
    if not body.password or len(body.password) < 6:
        raise HTTPException(400, 'Password must be at least 6 characters')
    if await db.auth.find_one({'email': email}):
        raise HTTPException(400, 'That email is already registered — try signing in')
    age = calc_age(body.dob)
    if age is None:
        raise HTTPException(400, 'Please enter your date of birth')
    if age < 13:
        raise HTTPException(400, 'You must be at least 13 years old to use Skali')
    salt = secrets.token_hex(16)
    uid = str(uuid.uuid4())
    await db.auth.insert_one({'email': email, 'salt': salt, 'hash': _pw_hash(body.password, salt), 'user_id': uid})
    name = (body.name or email.split('@')[0]).strip()
    if contains_banned(name):
        raise HTTPException(400, 'That display name isn’t allowed. Please choose another.')
    prof = await ensure_profile(uid, email, name, None, dob=body.dob)
    return {'access_token': mint_token(uid, email, name), 'token_type': 'bearer',
            'user': {'id': uid, 'handle': prof['handle'], 'display_name': prof['display_name'], 'email': email}}


@app.post('/api/auth/dob')
async def set_dob(body: DobBody, u: dict = Depends(get_current_user)):
    """Set date of birth for accounts created without one (e.g. Google sign-in).
    DOB is write-once — it can't be changed after it's set."""
    if u.get('dob'):
        raise HTTPException(400, 'Your date of birth is already set')
    age = calc_age(body.dob)
    if age is None:
        raise HTTPException(400, 'Enter a valid date of birth')
    if age < 13:
        raise HTTPException(400, 'You must be at least 13 years old to use Skali')
    await db.profiles.update_one({'id': u['id']}, {'$set': {'dob': body.dob, 'is_minor': age < 18}})
    return {'ok': True, 'is_minor': age < 18}


@app.post('/api/auth/login')
async def auth_login(body: EmailAuth):
    email = (body.email or '').strip().lower()
    rec = await db.auth.find_one({'email': email})
    if not rec or not hmac.compare_digest(rec['hash'], _pw_hash(body.password or '', rec['salt'])):
        raise HTTPException(401, 'Invalid email or password')
    prof = await ensure_profile(rec['user_id'], email, email.split('@')[0], None)
    return {'access_token': mint_token(rec['user_id'], email, prof['display_name']), 'token_type': 'bearer',
            'user': {'id': prof['id'], 'handle': prof['handle'], 'display_name': prof['display_name'], 'email': email}}

@app.get('/api/me')
async def me(u: dict = Depends(get_current_user)):
    return await public_profile(u, u['id'])


# ----------------------------- Interests (followed topics) -----------------------------
# Interests are lightweight followed topics. They map 1:1 to public post #tags, so a
# post tagged "gaming" shows up on the @gaming interest page. Followed interests are
# stored on the profile so they sync across every device the member signs in on.
INTEREST_MAX = 100

def _norm_interest(name: str) -> str:
    return re.sub(r'[^a-z0-9]', '', (name or '').lower())[:30]

@app.get('/api/interests')
async def my_interests(u: dict = Depends(get_current_user)):
    return {'interests': u.get('interests', []) or []}

@app.post('/api/interests/{name}')
async def follow_interest(name: str, u: dict = Depends(get_current_user)):
    key = _norm_interest(name)
    if not key:
        raise HTTPException(400, 'Invalid interest')
    cur = list(u.get('interests', []) or [])
    if not any(_norm_interest(x) == key for x in cur):
        cur = (cur + [name.strip()[:30]])[:INTEREST_MAX]
        await db.profiles.update_one({'id': u['id']}, {'$set': {'interests': cur}})
    return {'interests': cur, 'following': True}

@app.delete('/api/interests/{name}')
async def unfollow_interest(name: str, u: dict = Depends(get_current_user)):
    key = _norm_interest(name)
    cur = [x for x in (u.get('interests', []) or []) if _norm_interest(x) != key]
    await db.profiles.update_one({'id': u['id']}, {'$set': {'interests': cur}})
    return {'interests': cur, 'following': False}

@app.get('/api/interests/feed')
async def interests_feed(u: dict = Depends(get_current_user)):
    """Fresh public posts aggregated from every interest the member follows (chronological)."""
    keys = list({_norm_interest(x) for x in (u.get('interests') or []) if _norm_interest(x)})
    if not keys:
        return []
    out = []
    adult_ids = await adult_author_ids()
    async for p in db.posts.find({'tier': 'public', 'tags': {'$in': keys}}).sort('created_at', -1).limit(80):
        if in_adult_section(p, adult_ids):
            continue
        if p['author_id'] != u['id'] and await is_blocked_between(u['id'], p['author_id']):
            continue
        out.append(await post_out(p, u['id']))
        if len(out) >= 40:
            break
    return out

@app.get('/api/interests/{name}/people')
async def interest_people(name: str, u: dict = Depends(get_current_user)):
    """Members who follow this interest — so people can discover others into @gaming, @art, etc.
    Also returns community counts (followers + public posts) for the interest page."""
    key = _norm_interest(name)
    if not key:
        return {'people': [], 'follower_count': 0, 'post_count': 0}
    people = []
    async for p in db.profiles.find({'interests': {'$exists': True, '$ne': []}}).limit(300):
        if not any(_norm_interest(x) == key for x in (p.get('interests') or [])):
            continue
        if p['id'] != u['id']:
            if await is_blocked_between(u['id'], p['id']):
                continue
            if await adult_minor_barrier(u['id'], p['id']):
                continue
        people.append(await public_profile(await db.profiles.find_one({'id': p['id']}, {'_id': 0}), u['id']))
        if len(people) >= 30:
            break
    follower_count = await db.profiles.count_documents(
        {'interests': {'$elemMatch': {'$regex': f'^{re.escape(key)}$', '$options': 'i'}}})
    post_count = await db.posts.count_documents({'tier': 'public', 'tags': key})
    return {'people': people, 'follower_count': follower_count, 'post_count': post_count}


@app.post('/api/auth/change-password')
async def change_password(body: ChangePassword, u: dict = Depends(get_current_user)):
    """Change the password for an email/password account."""
    rec = await db.auth.find_one({'user_id': u['id']})
    if not rec:
        raise HTTPException(400, 'This account signs in with Google, so it has no password to change')
    if not hmac.compare_digest(rec['hash'], _pw_hash(body.current_password or '', rec['salt'])):
        raise HTTPException(400, 'Current password is incorrect')
    if not body.new_password or len(body.new_password) < 6:
        raise HTTPException(400, 'New password must be at least 6 characters')
    salt = secrets.token_hex(16)
    await db.auth.update_one({'user_id': u['id']}, {'$set': {'salt': salt, 'hash': _pw_hash(body.new_password, salt)}})
    return {'ok': True}

class HandleUpdate(BaseModel):
    handle: str

HANDLE_COOLDOWN_DAYS = 60

@app.post('/api/profile/handle')
async def change_handle(body: HandleUpdate, u: dict = Depends(get_current_user)):
    """Change your #username. Allowed once every 60 days."""
    new_h = slugify_handle(body.handle)
    if len(new_h) < 3:
        raise HTTPException(400, 'Username must be at least 3 letters/numbers (a–z, 0–9)')
    if contains_banned(new_h):
        raise HTTPException(400, 'That username isn’t allowed. Please choose another.')
    if new_h == u['handle']:
        raise HTTPException(400, 'That’s already your username.')
    # 60-day cooldown
    last = u.get('handle_changed_at')
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            nxt = last_dt + timedelta(days=HANDLE_COOLDOWN_DAYS)
            now = datetime.now(timezone.utc)
            if now < nxt:
                days = (nxt - now).days + 1
                raise HTTPException(400, f'You can change your username again in {days} day{"s" if days != 1 else ""}.')
        except HTTPException:
            raise
        except Exception:
            pass
    # uniqueness (case-insensitive via normalized slug — handles are already lowercase slugs)
    taken = await db.profiles.find_one({'handle': new_h, 'id': {'$ne': u['id']}})
    if taken:
        raise HTTPException(409, 'That username is taken. Please choose another.')
    now_iso = datetime.now(timezone.utc).isoformat()
    old_h = u['handle']
    await db.profiles.update_one({'id': u['id']},
                                 {'$set': {'handle': new_h, 'handle_changed_at': now_iso}})
    # Handle history: remember the old handle so old @mentions/links still resolve,
    # and free the new handle from any stale history entry.
    await db.handle_history.delete_many({'handle': new_h})
    await db.handle_history.update_one(
        {'handle': old_h},
        {'$set': {'handle': old_h, 'user_id': u['id'], 'changed_at': now_iso}},
        upsert=True)
    return {'ok': True, 'handle': new_h, 'handle_changed_at': now_iso}


@app.put('/api/profile')
async def update_profile(body: ProfileUpdate, u: dict = Depends(get_current_user)):
    upd = {k: v for k, v in body.dict().items() if v is not None}
    lim = tier_limits(u)
    if 'display_name' in upd and contains_banned(upd['display_name']):
        raise HTTPException(400, 'That display name isn’t allowed. Please choose another.')
    if 'bio' in upd:
        if len(upd['bio']) > lim['bio']:
            raise HTTPException(400, f'Bio is limited to {lim["bio"]} characters on your plan.')
    if 'links' in upd:
        links = [l for l in (upd['links'] or []) if isinstance(l, str) and l.strip()]
        if len(links) > lim['links']:
            n = lim['links']
            raise HTTPException(400, f'You can add up to {n} links on your plan.' if n < 9999 else 'Too many links.')
        upd['links'] = links
    if 'follow_mode' in upd and upd['follow_mode'] not in ('open', 'approval'):
        upd.pop('follow_mode')
    if 'real_name_visibility' in upd and upd['real_name_visibility'] not in ('private', 'inner', 'followers', 'public'):
        upd.pop('real_name_visibility')
    if 'comfort_zone' in upd:
        cz = upd['comfort_zone'] or {}
        upd['comfort_zone'] = {k: bool(cz.get(k, COMFORT_ZONE_DEFAULTS[k])) for k in COMFORT_ZONE_KEYS}
        if u.get('is_minor'):
            upd['comfort_zone']['nsfw'] = False  # hardcoded: minors can't enable adult content
    if 'theme' in upd and upd['theme'] not in THEME_VALUES:
        upd.pop('theme')
    if 'accent' in upd and upd['accent'] not in ACCENT_VALUES:
        upd.pop('accent')
    if 'font_size' in upd and upd['font_size'] not in FONT_SIZE_VALUES:
        upd.pop('font_size')
    if 'notif_prefs' in upd:
        npf = upd['notif_prefs'] or {}
        upd['notif_prefs'] = {k: bool(npf.get(k, NOTIF_DEFAULTS[k])) for k in NOTIF_KEYS}
    if upd:
        await db.profiles.update_one({'id': u['id']}, {'$set': upd})
    prof = await db.profiles.find_one({'id': u['id']}, {'_id': 0})
    return await public_profile(prof, u['id'])


@app.delete('/api/account')
async def delete_account(u: dict = Depends(get_current_user)):
    """Permanently delete the signed-in user's account and all their data."""
    uid = u['id']
    await _purge_user(uid)
    await incr_deleted(1)
    return {'ok': True, 'deleted': uid}


async def _purge_user(uid: str):
    """Delete a user and all of their data across collections."""
    await db.profiles.delete_one({'id': uid})
    await db.auth.delete_many({'user_id': uid})
    await db.posts.delete_many({'author_id': uid})
    await db.comments.delete_many({'author_id': uid})
    await db.wall.delete_many({'$or': [{'owner_id': uid}, {'author_id': uid}]})
    await db.follows.delete_many({'$or': [{'follower_id': uid}, {'target_id': uid}]})
    await db.inner.delete_many({'$or': [{'owner_id': uid}, {'member_id': uid}]})
    await db.dms.delete_many({'participants': uid})
    await db.activity.delete_many({'$or': [{'user_id': uid}, {'actor_id': uid}]})
    await db.reports.delete_many({'reporter_id': uid})
    await db.relations.delete_many({'$or': [{'user_id': uid}, {'target_id': uid}]})
    await db.reads.delete_many({'user_id': uid})
    await db.group_messages.delete_many({'sender_id': uid})
    await db.groups.delete_many({'owner_id': uid})
    await db.groups.update_many({'members': uid}, {'$pull': {'members': uid}})
    await db.nsfw_queue.delete_many({'user_id': uid})
    await db.admin_notes.delete_many({'user_id': uid})
    await db.boards.delete_many({'owner_id': uid})
    await db.board_posts.delete_many({'author_id': uid})
    await db.board_reactions.delete_many({'user_id': uid})
    await db.device_tokens.delete_many({'user_id': uid})


async def incr_deleted(n: int = 1):
    if n:
        await db.counters.update_one({'_id': 'deleted'}, {'$inc': {'n': n}}, upsert=True)


# ----------------------------- Profiles / social graph -----------------------------

async def resolve_profile(handle: str, projection=None):
    """Find a profile by current handle, falling back to a past handle (handle history)
    so old @mentions and profile links still resolve to the same person."""
    h = slugify_handle(handle)
    prof = await db.profiles.find_one({'handle': h}, projection) if projection else await db.profiles.find_one({'handle': h})
    if prof:
        return prof
    hist = await db.handle_history.find_one({'handle': h}, sort=[('changed_at', -1)])
    if hist:
        return await db.profiles.find_one({'id': hist['user_id']}, projection) if projection else await db.profiles.find_one({'id': hist['user_id']})
    return None


@app.get('/api/discover/interests')
async def discover_interests(u: dict = Depends(get_current_user)):
    """Most-followed interests (interest communities) for the web Find / Groups panels."""
    counts: dict = {}
    names: dict = {}
    async for p in db.profiles.find({'interests': {'$exists': True, '$ne': []}}, {'_id': 0, 'interests': 1}).limit(5000):
        for x in p.get('interests') or []:
            k = _norm_interest(x)
            if k:
                counts[k] = counts.get(k, 0) + 1
                names.setdefault(k, x)
    mine = {_norm_interest(x) for x in (u.get('interests') or [])}
    top = sorted(counts, key=lambda k: -counts[k])[:12]
    return [{'name': names[k], 'key': k, 'people': counts[k], 'following': k in mine} for k in top]


@app.get('/api/discover/people')
async def discover_people(u: dict = Depends(get_current_user)):
    """People to follow: not followed yet, safe to show, sharing interests first."""
    followed = {f['target_id'] async for f in db.follows.find({'follower_id': u['id']}, {'_id': 0, 'target_id': 1})}
    mine = {_norm_interest(x) for x in (u.get('interests') or [])}
    picks = []
    async for p in db.profiles.find({'id': {'$nin': list(followed | {u['id']})}}, {'_id': 0}).sort('created_at', -1).limit(200):
        if p.get('suspended') or p['id'] == BOT_ID or await is_blocked_between(u['id'], p['id']) or await adult_minor_barrier(u['id'], p['id']):
            continue
        shared = len(mine & {_norm_interest(x) for x in (p.get('interests') or [])})
        picks.append((shared, p))
    picks.sort(key=lambda t: -t[0])
    return [await public_profile(p, u['id']) for _, p in picks[:12]]


@app.get('/api/users/{handle}/about')
async def user_about(handle: str, u: dict = Depends(get_current_user)):
    """Profile side panels: join date + mutual-follow friends."""
    prof = await resolve_profile(handle)
    if not prof or (prof['id'] != u['id'] and (await is_blocked_between(u['id'], prof['id']) or await adult_minor_barrier(u['id'], prof['id']))):
        raise HTTPException(404, 'User not found')
    following = {f['target_id'] async for f in db.follows.find({'follower_id': prof['id'], 'status': 'approved'}, {'_id': 0, 'target_id': 1})}
    friend_ids = [f['follower_id'] async for f in db.follows.find({'target_id': prof['id'], 'status': 'approved', 'follower_id': {'$in': list(following)}}, {'_id': 0, 'follower_id': 1})]
    visible = [fid for fid in friend_ids if not await is_blocked_between(u['id'], fid)]
    friends = []
    for fid in visible[:12]:
        fp = await db.profiles.find_one({'id': fid}, {'_id': 0})
        if fp:
            friends.append({'handle': fp['handle'], 'display_name': fp.get('display_name'), 'avatar_url': fp.get('avatar_url'), 'id': fid})
    # Interests are already public via /api/interests/{name}/people.
    return {'joined': prof.get('created_at'), 'friends_count': len(visible), 'friends': friends, 'interests': prof.get('interests') or []}


@app.get('/api/users/{handle}')
async def get_user(handle: str, u: dict = Depends(get_current_user)):
    prof = await resolve_profile(handle, {'_id': 0})
    if not prof:
        raise HTTPException(404, 'User not found')
    if prof['id'] != u['id'] and await is_blocked_between(u['id'], prof['id']):
        raise HTTPException(404, 'User not found')  # block = mutual invisibility
    return await public_profile(prof, u['id'])

@app.get('/api/users/{handle}/posts')
async def user_posts(handle: str, u: dict = Depends(get_current_user)):
    prof = await resolve_profile(handle)
    if not prof:
        raise HTTPException(404, 'User not found')
    out = []
    async for p in db.posts.find({'author_id': prof['id']}).sort('created_at', -1).limit(100):
        if await can_view(u['id'], p):
            out.append(await post_out(p, u['id']))
    return out

@app.post('/api/follow/{handle}')
async def follow(handle: str, u: dict = Depends(get_current_user)):
    target = await db.profiles.find_one({'handle': handle})
    if not target or target['id'] == u['id']:
        raise HTTPException(400, 'Cannot follow')
    if await is_blocked_between(u['id'], target['id']):
        raise HTTPException(403, 'Cannot follow this user')
    if await adult_minor_barrier(u['id'], target['id']):
        raise HTTPException(403, 'This account is not available to you')  # child-safety wall
    status = 'approved' if target.get('follow_mode', 'open') == 'open' else 'pending'
    await db.follows.update_one({'follower_id': u['id'], 'target_id': target['id']},
                                {'$set': {'status': status,
                                          'created_at': datetime.now(timezone.utc).isoformat()}},
                                upsert=True)
    await add_activity(target['id'], 'follow_request' if status == 'pending' else 'follow',
                       u, 'requested to follow you' if status == 'pending' else 'started following you')
    return {'status': status}

@app.delete('/api/follow/{handle}')
async def unfollow(handle: str, u: dict = Depends(get_current_user)):
    target = await db.profiles.find_one({'handle': handle})
    if target:
        await db.follows.delete_one({'follower_id': u['id'], 'target_id': target['id']})
    return {'status': 'none'}

@app.post('/api/follow-requests/{handle}/accept')
async def accept_follow(handle: str, u: dict = Depends(get_current_user)):
    fol = await db.profiles.find_one({'handle': handle})
    if not fol:
        raise HTTPException(404, 'Not found')
    await db.follows.update_one({'follower_id': fol['id'], 'target_id': u['id']},
                                {'$set': {'status': 'approved'}})
    await add_activity(fol['id'], 'follow_accepted', u, 'accepted your follow request')
    return {'status': 'approved'}

@app.post('/api/inner/invite/{handle}')
async def invite_inner(handle: str, u: dict = Depends(get_current_user)):
    member = await db.profiles.find_one({'handle': handle})
    if not member or member['id'] == u['id']:
        raise HTTPException(400, 'Cannot invite')
    if await is_blocked_between(u['id'], member['id']):
        raise HTTPException(403, 'Cannot invite this user')
    if await adult_minor_barrier(u['id'], member['id']):
        raise HTTPException(403, 'This account is not available to you')  # child-safety wall
    # One invite only: if a relationship already exists (invited or accepted),
    # do NOT re-send or spam the recipient's activity feed with duplicate invites.
    existing = await db.inner.find_one({'owner_id': u['id'], 'member_id': member['id']})
    if existing:
        return {'status': existing.get('status', 'pending')}
    await db.inner.insert_one({'owner_id': u['id'], 'member_id': member['id'],
                               'status': 'pending',
                               'created_at': datetime.now(timezone.utc).isoformat()})
    await add_activity(member['id'], 'inner_invite', u, 'invited you to their Inner Circle')
    return {'status': 'pending'}

@app.post('/api/inner/accept/{handle}')
async def accept_inner(handle: str, u: dict = Depends(get_current_user)):
    owner = await db.profiles.find_one({'handle': handle})
    if not owner:
        raise HTTPException(404, 'Not found')
    inv = await db.inner.find_one({'owner_id': owner['id'], 'member_id': u['id']})
    if not inv:
        raise HTTPException(400, 'No invite to accept')
    # Idempotent: only record the join activity on the first accept, never on repeats.
    if inv.get('status') == 'accepted':
        return {'status': 'accepted'}
    await db.inner.update_one({'owner_id': owner['id'], 'member_id': u['id']},
                              {'$set': {'status': 'accepted'}})
    await add_activity(owner['id'], 'inner_accepted', u, 'joined your Inner Circle')
    return {'status': 'accepted'}

@app.get('/api/inner')
async def my_inner(u: dict = Depends(get_current_user)):
    out = []
    async for r in db.inner.find({'owner_id': u['id'], 'status': 'accepted'}):
        p = await db.profiles.find_one({'id': r['member_id']}, {'_id': 0})
        if p:
            pp = await public_profile(p, u['id'])
            pp['nickname'] = r.get('nickname') or None
            out.append(pp)
    return out


# ----------------------------- Phase 5: block / mute / restrict -----------------------------

class RelationBody(BaseModel):
    kind: str  # block | mute | restrict


@app.post('/api/relations/{handle}')
async def set_relation(handle: str, body: RelationBody, u: dict = Depends(get_current_user)):
    """Block, mute, or restrict a user. Blocking severs all follow + Inner Circle ties both ways."""
    kind = (body.kind or '').strip().lower()
    if kind not in RELATION_KINDS:
        raise HTTPException(400, 'Invalid relation kind')
    target = await db.profiles.find_one({'handle': handle})
    if not target or target['id'] == u['id']:
        raise HTTPException(400, 'Cannot set a relation on this user')
    tid = target['id']
    await db.relations.update_one(
        {'user_id': u['id'], 'target_id': tid},
        {'$set': {'id': str(uuid.uuid4()), 'kind': kind,
                  'created_at': datetime.now(timezone.utc).isoformat()}},
        upsert=True)
    if kind == 'block':
        # Sever all ties in both directions.
        await db.follows.delete_many({'$or': [
            {'follower_id': u['id'], 'target_id': tid},
            {'follower_id': tid, 'target_id': u['id']}]})
        await db.inner.delete_many({'$or': [
            {'owner_id': u['id'], 'member_id': tid},
            {'owner_id': tid, 'member_id': u['id']}]})
    return {'ok': True, 'kind': kind}


@app.delete('/api/relations/{handle}')
async def clear_relation(handle: str, u: dict = Depends(get_current_user)):
    target = await db.profiles.find_one({'handle': handle})
    if target:
        await db.relations.delete_one({'user_id': u['id'], 'target_id': target['id']})
    return {'ok': True}


@app.get('/api/relations')
async def list_relations(u: dict = Depends(get_current_user)):
    out = {'block': [], 'mute': [], 'restrict': []}
    async for r in db.relations.find({'user_id': u['id']}):
        p = await db.profiles.find_one({'id': r['target_id']}, {'_id': 0})
        if p and r.get('kind') in out:
            out[r['kind']].append(await relation_slim(p))
    return out


# ----------------------------- Phase 5: Connections manager -----------------------------

@app.get('/api/connections')
async def connections(u: dict = Depends(get_current_user)):
    """Everything for the Connections manager: followers, following (+pending), Inner Circle,
    incoming follow requests, and my block/mute/restrict lists."""
    uid = u['id']
    followers, following, inner, requests = [], [], [], []

    async for f in db.follows.find({'target_id': uid, 'status': 'approved'}):
        p = await db.profiles.find_one({'id': f['follower_id']}, {'_id': 0})
        if p:
            s = await relation_slim(p)
            s['in_my_inner'] = await in_inner(uid, p['id'])
            followers.append(s)

    async for f in db.follows.find({'follower_id': uid}):
        p = await db.profiles.find_one({'id': f['target_id']}, {'_id': 0})
        if p:
            s = await relation_slim(p)
            s['status'] = f.get('status', 'approved')
            s['in_my_inner'] = await in_inner(uid, p['id'])
            following.append(s)

    async for r in db.inner.find({'owner_id': uid, 'status': 'accepted'}):
        p = await db.profiles.find_one({'id': r['member_id']}, {'_id': 0})
        if p:
            s = await relation_slim(p)
            s['perms'] = {'dm': True, 'voice': True, 'call': True, **(r.get('perms') or {})}
            inner.append(s)

    async for f in db.follows.find({'target_id': uid, 'status': 'pending'}):
        p = await db.profiles.find_one({'id': f['follower_id']}, {'_id': 0})
        if p:
            requests.append(await relation_slim(p))

    rel = await list_relations(u)
    return {'followers': followers, 'following': following, 'inner': inner,
            'requests': requests, 'relations': rel,
            'counts': {'followers': len(followers), 'following': len(following),
                       'inner': len(inner), 'requests': len(requests)}}


@app.post('/api/followers/{handle}/remove')
async def remove_follower(handle: str, u: dict = Depends(get_current_user)):
    """Remove someone who follows you (they stop following you)."""
    fol = await db.profiles.find_one({'handle': handle})
    if fol:
        await db.follows.delete_one({'follower_id': fol['id'], 'target_id': u['id']})
    return {'ok': True}


@app.delete('/api/inner/{handle}')
async def remove_inner(handle: str, u: dict = Depends(get_current_user)):
    """Remove a member from your Inner Circle (owner action)."""
    member = await db.profiles.find_one({'handle': handle})
    if member:
        await db.inner.delete_one({'owner_id': u['id'], 'member_id': member['id']})
    return {'ok': True}


class InnerPerms(BaseModel):
    dm: Optional[bool] = None
    voice: Optional[bool] = None
    call: Optional[bool] = None

@app.put('/api/inner/{handle}/perms')
async def set_inner_perms(handle: str, body: InnerPerms, u: dict = Depends(get_current_user)):
    """Owner sets what a specific Inner-Circle member may do toward them (DM / voice note / call)."""
    member = await db.profiles.find_one({'handle': handle})
    if not member:
        raise HTTPException(404, 'User not found')
    doc = await db.inner.find_one({'owner_id': u['id'], 'member_id': member['id'], 'status': 'accepted'})
    if not doc:
        raise HTTPException(404, 'That user is not in your Inner Circle')
    perms = {'dm': True, 'voice': True, 'call': True, **(doc.get('perms') or {})}
    for k in ('dm', 'voice', 'call'):
        v = getattr(body, k)
        if v is not None:
            perms[k] = bool(v)
    await db.inner.update_one({'id': doc['id']} if doc.get('id') else {'owner_id': u['id'], 'member_id': member['id']},
                              {'$set': {'perms': perms}})
    return {'ok': True, 'perms': perms}


class NicknameBody(BaseModel):
    nickname: Optional[str] = ''


@app.put('/api/inner/{handle}/nickname')
async def set_inner_nickname(handle: str, body: NicknameBody, u: dict = Depends(get_current_user)):
    """Set a PRIVATE nickname for one of your Inner-Circle members (only you see it).
    Send an empty string to clear it."""
    member = await db.profiles.find_one({'handle': handle})
    if not member:
        raise HTTPException(404, 'User not found')
    doc = await db.inner.find_one({'owner_id': u['id'], 'member_id': member['id'], 'status': 'accepted'})
    if not doc:
        raise HTTPException(403, 'You can only nickname people in your Inner Circle')
    nick = (body.nickname or '').strip()[:40]
    if nick and contains_banned(nick):
        raise HTTPException(400, 'That nickname isn’t allowed. Please choose another.')
    await db.inner.update_one({'id': doc['id']} if doc.get('id') else {'owner_id': u['id'], 'member_id': member['id']},
                              {'$set': {'nickname': nick}})
    return {'ok': True, 'nickname': nick}


# ----------------------------- Custom stickers (personal pack) -----------------------------

class StickerBody(BaseModel):
    url: str

MAX_STICKERS = 100

@app.get('/api/stickers')
async def list_stickers(u: dict = Depends(get_current_user)):
    out = []
    async for s in db.stickers.find({'user_id': u['id']}, {'_id': 0}).sort('created_at', -1):
        out.append(s)
    return out

@app.post('/api/stickers')
async def add_sticker(body: StickerBody, u: dict = Depends(get_current_user)):
    """Register an uploaded image as a personal sticker (upload the file via /api/upload first)."""
    url = (body.url or '').strip()
    if not url:
        raise HTTPException(400, 'Missing sticker image')
    count = await db.stickers.count_documents({'user_id': u['id']})
    if count >= MAX_STICKERS:
        raise HTTPException(400, f'You can keep up to {MAX_STICKERS} stickers. Delete some first.')
    doc = {'id': str(uuid.uuid4()), 'user_id': u['id'], 'url': url,
           'created_at': datetime.now(timezone.utc).isoformat()}
    await db.stickers.insert_one(dict(doc))
    return doc

@app.delete('/api/stickers/{sticker_id}')
async def delete_sticker(sticker_id: str, u: dict = Depends(get_current_user)):
    res = await db.stickers.delete_one({'id': sticker_id, 'user_id': u['id']})
    if res.deleted_count == 0:
        raise HTTPException(404, 'Sticker not found')
    return {'ok': True}




# ----------------------------- Feed / posts -----------------------------

@app.get('/api/feed')
async def feed(scope: str = 'general', u: dict = Depends(get_current_user)):
    author_filter = None
    if scope == 'followers':
        ids = [f['target_id'] async for f in db.follows.find({'follower_id': u['id'], 'status': 'approved'})]
        ids.append(u['id'])
        author_filter = {'author_id': {'$in': ids}}
    q = author_filter or {}
    hidden = await hidden_author_ids(u['id'])
    vp = await db.profiles.find_one({'id': u['id']})
    _cz = {**COMFORT_ZONE_DEFAULTS, **((vp or {}).get('comfort_zone') or {})}
    hide_ai = _cz.get('ai') is False       # "AI generated content" toggle off -> hide AI-labelled posts
    # Fail-closed NSFW gate (Block 2): NSFW is hidden unless the viewer has the Comfort-Zone
    # NSFW toggle ON *and* is an age-verified adult. Unverified/minor => always hidden.
    hide_nsfw = (_cz.get('nsfw') is not True) or (not is_age_verified_adult(vp))
    adult_ids = await adult_author_ids()
    out = []
    async for p in db.posts.find(q).sort('created_at', -1).limit(150):
        if p['author_id'] in hidden and p['author_id'] != u['id']:
            continue  # muted or blocked
        if in_adult_section(p, adult_ids):
            continue  # adult content lives only in the PIN-locked NSFW section (web)
        if p['author_id'] != u['id']:
            if hide_ai and p.get('ai_label', 'none') != 'none':
                continue  # comfort zone: AI content hidden
            if hide_nsfw and p.get('nsfw'):
                continue  # comfort zone / minor safety: NSFW hidden
        if await can_view(u['id'], p):
            out.append(await post_out(p, u['id']))
        if len(out) >= 60:
            break
    return out


@app.get('/api/reels')
async def reels(u: dict = Depends(get_current_user)):
    """TikTok-style feed: video posts the viewer can see, newest first."""
    adult_ids = await adult_author_ids()
    out = []
    async for p in db.posts.find({'media_type': 'video', 'media_url': {'$ne': None}}).sort('created_at', -1).limit(150):
        if in_adult_section(p, adult_ids):
            continue
        if await can_view(u['id'], p):
            out.append(await post_out(p, u['id']))
        if len(out) >= 40:
            break
    return out


# ----------------------------- NSFW section (web only, 6-digit code) -----------------------------
NSFW_MAX_FAILS = 5
NSFW_LOCK_MIN = 15
NSFW_SESSION_MIN = 30


async def adult_author_ids() -> set:
    return {p['id'] async for p in db.profiles.find({'$or': [{'account_nsfw': True}, {'creator_type': 'adult'}]}, {'_id': 0, 'id': 1})}


def in_adult_section(p: dict, adult_ids: set) -> bool:
    # NSFW-tagged posts, plus adult creators' Tier 3 (Inner Circle) posts; their Tier 1/2 posts stay in normal feeds.
    return bool(p.get('nsfw')) or (p['author_id'] in adult_ids and p.get('tier') == 'inner')


class NsfwPinIn(BaseModel):
    pin: str
    current_pin: Optional[str] = None


def _require_adult(u: dict):
    if not is_age_verified_adult(u):
        raise HTTPException(403, 'Verify your age to access adult content')


async def require_nsfw_session(x_nsfw_session: Optional[str] = Header(None), u: dict = Depends(get_current_user)) -> dict:
    _require_adult(u)
    if not x_nsfw_session:
        raise HTTPException(401, 'Enter your 6-digit code')
    now = datetime.now(timezone.utc).isoformat()
    if not await db.nsfw_sessions.find_one({'token_hash': hashlib.sha256(x_nsfw_session.encode()).hexdigest(),
                                            'user_id': u['id'], 'expires_at': {'$gt': now}}):
        raise HTTPException(401, 'Enter your 6-digit code')
    return u


@app.get('/api/nsfw/status')
async def nsfw_status(u: dict = Depends(get_current_user)):
    rec = await db.nsfw_pins.find_one({'user_id': u['id']}, {'_id': 0})
    now = datetime.now(timezone.utc).isoformat()
    return {'eligible': is_age_verified_adult(u), 'has_pin': bool(rec),
            'reset_pending': bool(await db.nsfw_reset_requests.find_one({'user_id': u['id'], 'status': 'pending'})),
            'locked_until': rec.get('locked_until') if rec and (rec.get('locked_until') or '') > now else None}


async def _check_nsfw_pin(u: dict, pin: str) -> dict:
    rec = await db.nsfw_pins.find_one({'user_id': u['id']})
    if not rec:
        raise HTTPException(400, 'Create your 6-digit code first')
    now = datetime.now(timezone.utc)
    if (rec.get('locked_until') or '') > now.isoformat():
        raise HTTPException(423, f'Too many wrong codes. Try again after {rec["locked_until"][11:16]} UTC.')
    if not hmac.compare_digest(_pw_hash((pin or '').strip(), rec['salt']), rec['hash']):
        fails = rec.get('failed', 0) + 1
        locked = fails >= NSFW_MAX_FAILS
        upd = {'failed': 0, 'locked_until': (now + timedelta(minutes=NSFW_LOCK_MIN)).isoformat()} if locked else {'failed': fails}
        await db.nsfw_pins.update_one({'user_id': u['id']}, {'$set': upd})
        if locked:
            raise HTTPException(423, f'Too many wrong codes. Locked for {NSFW_LOCK_MIN} minutes.')
        raise HTTPException(403, f'Wrong code. {NSFW_MAX_FAILS - fails} attempt(s) left.')
    await db.nsfw_pins.update_one({'user_id': u['id']}, {'$set': {'failed': 0}, '$unset': {'locked_until': ''}})
    return rec


@app.post('/api/nsfw/pin')
async def nsfw_set_pin(body: NsfwPinIn, u: dict = Depends(get_current_user)):
    """Create the code, or change it (current_pin required once one exists)."""
    _require_adult(u)
    pin = _valid_pin(body.pin)
    if await db.nsfw_pins.find_one({'user_id': u['id']}):
        await _check_nsfw_pin(u, body.current_pin or '')
    salt = secrets.token_hex(16)
    await db.nsfw_pins.update_one({'user_id': u['id']}, {'$set': {'user_id': u['id'], 'salt': salt, 'hash': _pw_hash(pin, salt),
                                                                  'failed': 0, 'updated_at': datetime.now(timezone.utc).isoformat()},
                                                         '$unset': {'locked_until': ''}}, upsert=True)
    return {'ok': True}


@app.post('/api/nsfw/unlock')
async def nsfw_unlock(body: NsfwPinIn, u: dict = Depends(get_current_user)):
    _require_adult(u)
    await _check_nsfw_pin(u, body.pin)
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    await db.nsfw_sessions.insert_one({'token_hash': hashlib.sha256(token.encode()).hexdigest(), 'user_id': u['id'],
                                       'expires_at': (now + timedelta(minutes=NSFW_SESSION_MIN)).isoformat(), 'created_at': now.isoformat()})
    return {'token': token}


@app.get('/api/nsfw/feed')
async def nsfw_feed(u: dict = Depends(require_nsfw_session)):
    adult_ids = await adult_author_ids()
    hidden = await hidden_author_ids(u['id'])
    out = []
    async for p in db.posts.find({'$or': [{'nsfw': True}, {'author_id': {'$in': list(adult_ids)}, 'tier': 'inner'}]}).sort('created_at', -1).limit(150):
        if p['author_id'] in hidden and p['author_id'] != u['id']:
            continue
        if await can_view(u['id'], p):
            out.append(await post_out(p, u['id']))
        if len(out) >= 60:
            break
    return out


@app.get('/api/nsfw/creators')
async def nsfw_creators(u: dict = Depends(require_nsfw_session)):
    hidden = await hidden_author_ids(u['id'])
    out = []
    async for p in db.profiles.find({'$or': [{'account_nsfw': True}, {'creator_type': 'adult'}], 'is_minor': {'$ne': True}}, {'_id': 0}).limit(200):
        if p['id'] in hidden or await is_blocked_between(u['id'], p['id']):
            continue
        out.append(await public_profile(p, u['id']))
        if len(out) >= 100:
            break
    return out


@app.post('/api/nsfw/reset-request')
async def nsfw_reset_request(u: dict = Depends(get_current_user)):
    """Forgot code: asks Super admins / Co-admins to reset it."""
    _require_adult(u)
    if not await db.nsfw_pins.find_one({'user_id': u['id']}):
        raise HTTPException(400, 'You have no code yet. Create one instead.')
    if await db.nsfw_reset_requests.find_one({'user_id': u['id'], 'status': 'pending'}):
        return {'ok': True, 'status': 'pending'}
    await db.nsfw_reset_requests.insert_one({'id': str(uuid.uuid4()), 'user_id': u['id'], 'handle': u['handle'],
                                             'display_name': u.get('display_name'), 'status': 'pending',
                                             'created_at': datetime.now(timezone.utc).isoformat()})
    async for p in db.profiles.find({}, {'_id': 0}):
        if effective_role(p) in FULL_ADMIN_ROLES:
            await add_activity(p['id'], 'admin', u, 'requested an adult section code reset')
            await push_to_user(p['id'], 'Code reset request', f"#{u['handle']} asked for an adult section code reset", {'url': '/admin'})
    return {'ok': True, 'status': 'pending'}



class WallPost(BaseModel):
    text: str


async def can_wall(viewer: str, owner: str) -> bool:
    return viewer == owner or await in_inner(owner, viewer) or await is_follower(viewer, owner)


@app.get('/api/wall/{handle}')
async def get_wall(handle: str, u: dict = Depends(get_current_user)):
    owner = await db.profiles.find_one({'handle': handle}, {'_id': 0})
    if not owner:
        raise HTTPException(404, 'Not found')
    can = await can_wall(u['id'], owner['id'])
    items = []
    if can or owner['id'] == u['id']:
        async for w in db.wall.find({'owner_id': owner['id']}).sort('created_at', -1).limit(100):
            a = await db.profiles.find_one({'id': w['author_id']}, {'_id': 0})
            items.append({'id': w['id'], 'text': w['text'], 'created_at': w['created_at'],
                          'edited': bool(w.get('edited')), 'edited_count': len(w.get('edit_history', [])),
                          'author': {'id': a['id'], 'handle': a['handle'], 'display_name': a['display_name'],
                                     'avatar_url': a.get('avatar_url')} if a else None,
                          'can_delete': w['author_id'] == u['id'] or owner['id'] == u['id'] or is_admin_user(u),
                          'can_edit': w['author_id'] == u['id']})
    return {'can_post': can, 'posts': items}


@app.post('/api/wall/{handle}')
async def post_wall(handle: str, body: WallPost, u: dict = Depends(get_current_user)):
    owner = await db.profiles.find_one({'handle': handle}, {'_id': 0})
    if not owner:
        raise HTTPException(404, 'Not found')
    if not await can_wall(u['id'], owner['id']):
        raise HTTPException(403, 'Only followers and Inner Circle can post on this wall')
    text = (body.text or '').strip()
    if not text:
        raise HTTPException(400, 'Empty post')
    if contains_banned(text):
        raise HTTPException(400, 'Your message contains a word that isn’t allowed here.')
    doc = {'id': str(uuid.uuid4()), 'owner_id': owner['id'], 'author_id': u['id'],
           'text': text[:2000], 'created_at': datetime.now(timezone.utc).isoformat()}
    await db.wall.insert_one(dict(doc))
    if owner['id'] != u['id']:
        await add_activity(owner['id'], 'wall', u, 'posted on your wall', doc['id'])
    a = await db.profiles.find_one({'id': u['id']}, {'_id': 0})
    return {'id': doc['id'], 'text': doc['text'], 'created_at': doc['created_at'], 'can_delete': True,
            'author': {'id': a['id'], 'handle': a['handle'], 'display_name': a['display_name'], 'avatar_url': a.get('avatar_url')}}


@app.delete('/api/wall/{wall_id}')
async def delete_wall(wall_id: str, u: dict = Depends(get_current_user)):
    w = await db.wall.find_one({'id': wall_id})
    if not w:
        raise HTTPException(404, 'Not found')
    if not (w['author_id'] == u['id'] or w['owner_id'] == u['id'] or is_admin_user(u)):
        raise HTTPException(403, 'Not allowed')
    await db.wall.delete_one({'id': wall_id})
    return {'ok': True}


# ----------------------------- Discussion Boards (tiered, creator-moderated) -----------------------------

class BoardCreate(BaseModel):
    title: str
    description: Optional[str] = ''
    tier: str = 'public'  # public (T1 read) | followers (T2) | inner (T3)

class BoardPost(BaseModel):
    text: str
    parent_id: Optional[str] = None  # set to reply to another board post (threaded)

class BoardReact(BaseModel):
    emoji: str  # like | love | haha | wow | sad | angry


async def can_read_board(viewer: str, board: dict) -> bool:
    owner = board['owner_id']
    if viewer == owner or await is_admin_user_id(viewer):
        return True
    if await adult_minor_barrier(viewer, owner) or await is_blocked_between(viewer, owner):
        return False
    t = board.get('tier', 'public')
    if t == 'public':
        return True
    if t == 'followers':
        return await is_follower(viewer, owner)
    if t == 'inner':
        return await in_inner(owner, viewer)
    return False


async def can_post_board(viewer: str, board: dict) -> bool:
    """T1 public boards: only the owner's approved followers (or owner) may post — read is open.
    T2/T3: same audience as read (followers / inner)."""
    owner = board['owner_id']
    if viewer == owner:
        return True
    if not await can_read_board(viewer, board):
        return False
    t = board.get('tier', 'public')
    if t == 'public':
        return await is_follower(viewer, owner)  # read-only for strangers on T1
    return True


def is_admin_user_id_sync():
    pass


async def is_admin_user_id(uid: str) -> bool:
    p = await db.profiles.find_one({'id': uid}, {'is_admin': 1, 'email': 1})
    return bool(p and is_admin_user(p))

async def board_out(b: dict, viewer: str) -> dict:
    owner = await db.profiles.find_one({'id': b['owner_id']}, {'_id': 0})
    return {'id': b['id'], 'title': b['title'], 'description': b.get('description', ''),
            'tier': b.get('tier', 'public'), 'owner_id': b['owner_id'],
            'owner': {'id': owner['id'], 'handle': owner['handle'], 'display_name': owner['display_name'],
                      'avatar_url': owner.get('avatar_url')} if owner else None,
            'is_owner': b['owner_id'] == viewer,
            'post_count': await db.board_posts.count_documents({'board_id': b['id']}),
            'can_post': await can_post_board(viewer, b),
            'created_at': b['created_at']}


@app.post('/api/boards')
async def create_board(body: BoardCreate, u: dict = Depends(get_current_user)):
    title = (body.title or '').strip()
    if not title:
        raise HTTPException(400, 'Board needs a title')
    if contains_banned(title) or contains_banned(body.description):
        raise HTTPException(400, 'That title or description contains a word that isn’t allowed.')
    tier = body.tier if body.tier in TIERS else 'public'
    doc = {'id': str(uuid.uuid4()), 'owner_id': u['id'], 'title': title[:100],
           'description': (body.description or '')[:500], 'tier': tier,
           'created_at': datetime.now(timezone.utc).isoformat()}
    await db.boards.insert_one(dict(doc))
    return await board_out(doc, u['id'])


@app.get('/api/boards/{handle}')
async def list_boards(handle: str, u: dict = Depends(get_current_user)):
    owner = await db.profiles.find_one({'handle': handle}, {'_id': 0})
    if not owner:
        raise HTTPException(404, 'User not found')
    out = []
    async for b in db.boards.find({'owner_id': owner['id']}).sort('created_at', -1).limit(100):
        if await can_read_board(u['id'], b):
            out.append(await board_out(b, u['id']))
    return out


async def board_post_reactions(post_id: str, viewer: str) -> dict:
    """Return {counts:{emoji:n}, mine: emoji|None} for a board post."""
    counts: dict = {}
    mine = None
    async for r in db.board_reactions.find({'post_id': post_id}):
        counts[r['emoji']] = counts.get(r['emoji'], 0) + 1
        if r['user_id'] == viewer:
            mine = r['emoji']
    return {'counts': counts, 'mine': mine}


async def board_post_out(p: dict, b: dict, viewer: str) -> dict:
    a = await db.profiles.find_one({'id': p['author_id']}, {'_id': 0})
    return {'id': p['id'], 'text': p['text'], 'created_at': p['created_at'],
            'parent_id': p.get('parent_id'),
            'author': {'id': a['id'], 'handle': a['handle'], 'display_name': a['display_name'],
                       'avatar_url': a.get('avatar_url')} if a else None,
            'reactions': await board_post_reactions(p['id'], viewer),
            'can_delete': p['author_id'] == viewer or b['owner_id'] == viewer or await is_admin_user_id(viewer)}


@app.get('/api/board/{board_id}')
async def get_board(board_id: str, u: dict = Depends(get_current_user)):
    b = await db.boards.find_one({'id': board_id})
    if not b:
        raise HTTPException(404, 'Board not found')
    if not await can_read_board(u['id'], b):
        raise HTTPException(403, 'You don’t have access to this board')
    tops = []
    replies_by_parent: dict = {}
    async for p in db.board_posts.find({'board_id': board_id}).sort('created_at', 1).limit(1000):
        out = await board_post_out(p, b, u['id'])
        if p.get('parent_id'):
            replies_by_parent.setdefault(p['parent_id'], []).append(out)
        else:
            tops.append(out)
    for t in tops:
        t['replies'] = replies_by_parent.get(t['id'], [])
    base = await board_out(b, u['id'])
    base['posts'] = tops
    return base


@app.post('/api/board/{board_id}/posts')
async def create_board_post(board_id: str, body: BoardPost, u: dict = Depends(get_current_user)):
    b = await db.boards.find_one({'id': board_id})
    if not b:
        raise HTTPException(404, 'Board not found')
    if not await can_post_board(u['id'], b):
        raise HTTPException(403, 'You can’t post on this board')
    text = (body.text or '').strip()
    if not text:
        raise HTTPException(400, 'Empty message')
    if contains_banned(text):
        raise HTTPException(400, 'Your message contains a word that isn’t allowed here.')
    parent_id = None
    if body.parent_id:
        parent = await db.board_posts.find_one({'id': body.parent_id, 'board_id': board_id})
        if not parent:
            raise HTTPException(404, 'Reply target not found')
        parent_id = parent['id']
    doc = {'id': str(uuid.uuid4()), 'board_id': board_id, 'author_id': u['id'], 'parent_id': parent_id,
           'text': text[:4000], 'created_at': datetime.now(timezone.utc).isoformat()}
    await db.board_posts.insert_one(dict(doc))
    if b['owner_id'] != u['id']:
        verb = 'replied in' if parent_id else 'posted in'
        await add_activity(b['owner_id'], 'board', u, f'{verb} “{b["title"]}”', board_id)
    out = await board_post_out(doc, b, u['id'])
    out['replies'] = []
    return out


@app.post('/api/board-posts/{post_id}/react')
async def react_board_post(post_id: str, body: BoardReact, u: dict = Depends(get_current_user)):
    if body.emoji not in REACTIONS:
        raise HTTPException(400, 'Invalid reaction')
    p = await db.board_posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Not found')
    b = await db.boards.find_one({'id': p['board_id']})
    if not b or not await can_read_board(u['id'], b):
        raise HTTPException(403, 'You don’t have access to this board')
    existing = await db.board_reactions.find_one({'post_id': post_id, 'user_id': u['id']})
    if existing and existing['emoji'] == body.emoji:
        await db.board_reactions.delete_one({'post_id': post_id, 'user_id': u['id']})  # toggle off
    else:
        await db.board_reactions.update_one(
            {'post_id': post_id, 'user_id': u['id']},
            {'$set': {'post_id': post_id, 'user_id': u['id'], 'emoji': body.emoji}}, upsert=True)
    return await board_post_reactions(post_id, u['id'])


@app.delete('/api/board-posts/{post_id}')
async def delete_board_post(post_id: str, u: dict = Depends(get_current_user)):
    p = await db.board_posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Not found')
    b = await db.boards.find_one({'id': p['board_id']})
    if not (p['author_id'] == u['id'] or (b and b['owner_id'] == u['id']) or is_admin_user(u)):
        raise HTTPException(403, 'Not allowed')
    await db.board_posts.delete_one({'id': post_id})
    await db.board_posts.delete_many({'parent_id': post_id})  # cascade replies
    await db.board_reactions.delete_many({'post_id': post_id})
    return {'ok': True}


@app.delete('/api/boards/{board_id}')
async def delete_board(board_id: str, u: dict = Depends(get_current_user)):
    b = await db.boards.find_one({'id': board_id})
    if not b:
        raise HTTPException(404, 'Board not found')
    if not (b['owner_id'] == u['id'] or is_admin_user(u)):
        raise HTTPException(403, 'Only the board owner can delete it')
    await db.boards.delete_one({'id': board_id})
    post_ids = [p['id'] async for p in db.board_posts.find({'board_id': board_id}, {'id': 1})]
    await db.board_posts.delete_many({'board_id': board_id})
    if post_ids:
        await db.board_reactions.delete_many({'post_id': {'$in': post_ids}})
    return {'ok': True}



@app.post('/api/posts')
async def create_post(body: PostCreate, u: dict = Depends(get_current_user)):
    tier = body.tier if body.tier in TIERS else 'public'
    text = (body.text or '').strip()
    if not text and not body.media_url:
        raise HTTPException(400, 'Empty post')
    # --- Block 5: freeform SFW tags (normalised + de-duped + per-tier capped + abuse-screened) ---
    cap = tier_limits(u).get('tags', 3)
    tags: list = []
    if tier != 'inner':  # spec: no tag field on Tier 3
        seen_keys = set()
        for raw in (body.tags or []):
            key = normalise_tag(raw)
            if not key:
                continue
            if is_disallowed_tag(key):
                await _log_abuse_attempt(u, 'tag', str(raw))
                raise HTTPException(400, "That tag isn't allowed here. Please choose a different word.")
            if key in seen_keys:
                continue  # duplicate collapse
            seen_keys.add(key)
            tags.append(key)
            if len(tags) >= cap:
                break
    # --- Block 5: closed NSFW selector (chosen from server vocab; adults-only, fail-closed) ---
    nsfw_tags: list = []
    if body.nsfw_tags:
        if tier == 'inner':
            raise HTTPException(400, 'NSFW tags are not used on Inner Circle posts')
        vocab = await nsfw_vocab_set()
        if not is_age_verified_adult(u):
            raise HTTPException(403, 'Adult (18+) verification is required to label content as NSFW.')
        for t in body.nsfw_tags:
            tt = str(t).strip().upper()
            if not tt.startswith('@'):
                tt = '@' + tt
            if tt in vocab and tt not in nsfw_tags:
                nsfw_tags.append(tt)
    is_nsfw = bool(nsfw_tags)
    ai_label = body.ai_label if body.ai_label in AI_LABELS else 'none'
    # People-tags: each tagged person must approve before the tag shows publicly.
    people = []
    seen_ids = set()
    for h in (body.people_tags or [])[:10]:
        handle = re.sub(r'[^a-z0-9_]', '', str(h).lower())[:30]
        if not handle:
            continue
        tp = await db.profiles.find_one({'handle': handle}, {'_id': 0})
        if not tp or tp['id'] == u['id'] or tp['id'] in seen_ids:
            continue
        if await is_blocked_between(u['id'], tp['id']) or await adult_minor_barrier(u['id'], tp['id']):
            continue  # safety: can't tag across block / adult-minor barrier
        seen_ids.add(tp['id'])
        people.append({'user_id': tp['id'], 'handle': tp['handle'],
                       'display_name': tp['display_name'], 'status': 'pending'})
    # Normalise media into a list of {url, type}. Accept the new `media` gallery
    # array, or fall back to the legacy single media_url/media_type. media_url/type
    # are also stored (first item) so older readers/filters keep working.
    raw_media = body.media if body.media else ([{'url': body.media_url, 'type': body.media_type}] if body.media_url else [])
    media_items = []
    for m in (raw_media or [])[:10]:
        try:
            murl = (m.get('url') or '').strip()
            mtype = (m.get('type') or '').strip().lower()
        except Exception:
            continue
        if not murl:
            continue
        if mtype not in ('image', 'video', 'audio'):
            mtype = 'image'
        media_items.append({'url': murl, 'type': mtype})
    first = media_items[0] if media_items else None
    doc = {'id': str(uuid.uuid4()), 'author_id': u['id'], 'tier': tier, 'text': text,
           'media_url': first['url'] if first else None,
           'media_type': first['type'] if first else None,
           'media': media_items, 'tags': tags,
           'nsfw_tags': nsfw_tags, 'nsfw': is_nsfw,
           'people_tags': people, 'ai_label': ai_label,
           'allow_download': body.allow_download is not False, 'spoiler': bool(body.spoiler) and bool(media_items),
           'watermark': bool(body.watermark) and _is_creator_account(u) and any(m['type'] == 'image' for m in media_items),
           'likes': [], 'created_at': datetime.now(timezone.utc).isoformat()}
    await db.posts.insert_one(dict(doc))
    # Block 5: register tags in the registry (dedupe + counts + nsfw flag).
    if tier == 'public':
        await register_tags(tags, nsfw=False)
        await register_tags([t.lstrip('@').lower() for t in nsfw_tags], nsfw=True)
    # NSFW anywhere on an account routes 100% of its money through CCBill (Block 3).
    if is_nsfw and not u.get('account_nsfw'):
        await db.profiles.update_one({'id': u['id']}, {'$set': {'account_nsfw': True}})
    for pt in people:
        await add_activity(pt['user_id'], 'tag_request', u, 'tagged you in a post', doc['id'])
    return await post_out(doc, u['id'])


@app.post('/api/posts/{post_id}/tag/{decision}')
async def decide_tag(post_id: str, decision: str, u: dict = Depends(get_current_user)):
    """Tagged person approves or rejects being tagged. decision = approve | reject."""
    if decision not in ('approve', 'reject'):
        raise HTTPException(400, 'Invalid decision')
    p = await db.posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Post not found')
    people = p.get('people_tags', []) or []
    mine = next((pt for pt in people if pt['user_id'] == u['id']), None)
    if not mine:
        raise HTTPException(403, 'You are not tagged in this post')
    if decision == 'reject':
        people = [pt for pt in people if pt['user_id'] != u['id']]  # remove the tag entirely
    else:
        for pt in people:
            if pt['user_id'] == u['id']:
                pt['status'] = 'approved'
    await db.posts.update_one({'id': post_id}, {'$set': {'people_tags': people}})
    return {'ok': True, 'decision': decision}

@app.delete('/api/posts/{post_id}')
async def delete_post(post_id: str, u: dict = Depends(get_current_user)):
    await db.posts.delete_one({'id': post_id, 'author_id': u['id']})
    await db.profiles.update_one({'id': u['id']}, {'$pull': {'pinned_post_ids': post_id}})
    return {'deleted': True}

class EditText(BaseModel):
    text: str

@app.put('/api/posts/{post_id}')
async def edit_post(post_id: str, body: EditText, u: dict = Depends(get_current_user)):
    p = await db.posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Post not found')
    if p['author_id'] != u['id']:
        raise HTTPException(403, 'Not your post')
    text = (body.text or '').strip()
    if contains_banned(text):
        raise HTTPException(400, 'Your text contains a word that isn’t allowed here.')
    prev = {'text': p.get('text', ''), 'at': p.get('edited_at') or p.get('created_at')}
    await db.posts.update_one({'id': post_id}, {
        '$set': {'text': text, 'edited': True, 'edited_at': datetime.now(timezone.utc).isoformat()},
        '$push': {'edit_history': prev}})
    return await post_out(await db.posts.find_one({'id': post_id}), u['id'])


def _is_creator_account(prof: dict) -> bool:
    """Same test the profile uses for `creator_account`: creator account switched on."""
    return bool(prof.get('is_creator')) or bool(prof.get('creator_override')) or monetisation_ok(prof)


def _stamp_watermark(data: bytes, text: str) -> tuple:
    """Stamp `text` in the bottom-right corner. Returns (bytes, content_type).
    Photos only: animated images are returned untouched. Output carries no EXIF/GPS data."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    im = Image.open(io.BytesIO(data))
    if getattr(im, 'is_animated', False):
        return data, Image.MIME.get(im.format or '', 'application/octet-stream')
    keep_png = (im.format == 'PNG')
    im = ImageOps.exif_transpose(im).convert('RGBA')
    w, h = im.size
    size = max(12, int(min(w, h) * 0.04))
    layer = Image.new('RGBA', im.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for _ in range(12):  # shrink until the mark fits inside narrow images
        font = ImageFont.load_default(size=size)
        l, t, r, b = d.textbbox((0, 0), text, font=font)
        if (r - l) + 2 * max(6, size // 2) + 8 <= w * 0.95 or size <= 8:
            break
        size = max(8, int(size * 0.85))
    pad = max(4, size // 2)
    box_w, box_h = (r - l) + 2 * pad, (b - t) + 2 * pad
    x0, y0 = max(0, w - box_w - pad), max(0, h - box_h - pad)
    d.rounded_rectangle([x0, y0, x0 + box_w, y0 + box_h], radius=pad, fill=(0, 0, 0, 120))
    d.text((x0 + pad - l, y0 + pad - t), text, font=font, fill=(255, 255, 255, 235))
    out = Image.alpha_composite(im, layer)
    buf = io.BytesIO()
    if keep_png:
        out.save(buf, 'PNG')
        return buf.getvalue(), 'image/png'
    out.convert('RGB').save(buf, 'JPEG', quality=92)
    return buf.getvalue(), 'image/jpeg'


async def _read_media_bytes(url: str) -> tuple:
    """Read a stored media file. Only our own storage is ever fetched (never an arbitrary URL)."""
    if url.startswith('/api/media/'):
        path = url[len('/api/media/'):].split('?')[0]
        if '..' in path:
            raise HTTPException(400, 'This media cannot be downloaded here')
        return await _emergent_get(path)
    if _supabase_configured() and url.startswith(f'{SUPABASE_URL}/storage/v1/'):
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.get(url)
            r.raise_for_status()
            return r.content, r.headers.get('Content-Type', 'application/octet-stream')
    raise HTTPException(400, 'This media cannot be downloaded here')


@app.get('/api/posts/{post_id}/download/{index}')
async def download_post_media(post_id: str, index: int, u: dict = Depends(get_current_user)):
    """Download one media item of a public post. If the creator turned on watermarking, every
    downloaded photo (the creator's own included) is stamped '#handle-Skali' in a bottom corner."""
    p = await db.posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Post not found')
    out = await post_out(p, u['id'])
    if not out.get('can_download'):
        raise HTTPException(403, 'Downloads are not allowed for this post')
    media = out.get('media') or []
    if index < 0 or index >= len(media):
        raise HTTPException(404, 'Media not found')
    item = media[index]
    try:
        data, ct = await _read_media_bytes(item['url'])
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(404, 'Media not found')
    if p.get('watermark') and item.get('type') == 'image':
        author = await db.profiles.find_one({'id': p['author_id']})
        handle = (author or {}).get('handle') or 'skali'
        try:
            data, ct = await asyncio.to_thread(_stamp_watermark, data, f'#{handle}-Skali')
        except Exception as e:
            log.info(f'watermark failed for post {post_id}: {e}')
            raise HTTPException(422, 'Could not prepare this image for download')
    ext = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp', 'image/gif': 'gif',
           'video/mp4': 'mp4', 'audio/webm': 'webm'}.get((ct or '').split(';')[0].strip(), 'bin')
    return Response(content=data, media_type=ct, headers={
        'Content-Disposition': f'attachment; filename="skali-{post_id[:8]}-{index + 1}.{ext}"',
        'Cache-Control': 'private, no-store'})


class WatermarkBody(BaseModel):
    enabled: bool


@app.put('/api/posts/{post_id}/watermark')
async def set_post_watermark(post_id: str, body: WatermarkBody, u: dict = Depends(get_current_user)):
    """Creators only: switch watermarking on or off for one of their own posts."""
    if not _is_creator_account(u):
        raise HTTPException(403, 'Turn on your creator account to add watermarks.')
    p = await db.posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Post not found')
    if p['author_id'] != u['id']:
        raise HTTPException(403, 'Not your post')
    out = await post_out(p, u['id'])
    if body.enabled and not any(m.get('type') == 'image' for m in (out.get('media') or [])):
        raise HTTPException(400, 'Watermarks only apply to photos')
    await db.posts.update_one({'id': post_id}, {'$set': {'watermark': bool(body.enabled)}})
    return await post_out(await db.posts.find_one({'id': post_id}), u['id'])


@app.get('/api/posts/{post_id}/history')
async def post_history(post_id: str, u: dict = Depends(get_current_user)):
    p = await db.posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Post not found')
    if not await can_view(u['id'], p):
        raise HTTPException(403, 'No access')
    return {'current': {'text': p.get('text', ''), 'at': p.get('edited_at') or p.get('created_at')},
            'history': list(reversed(p.get('edit_history', [])))}


@app.post('/api/posts/{post_id}/pin')
async def pin_post(post_id: str, u: dict = Depends(get_current_user)):
    p = await db.posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Post not found')
    if p['author_id'] != u['id']:
        raise HTTPException(403, 'You can only pin your own posts')
    prof = await db.profiles.find_one({'id': u['id']})
    pins = list((prof or {}).get('pinned_post_ids', []) or [])
    if post_id in pins:
        pins.remove(post_id)
        pinned = False
    else:
        max_pins = tier_limits(prof).get('pinned', 3)
        if len(pins) >= max_pins:
            raise HTTPException(400, f'You can pin up to {max_pins} posts on your plan — unpin one first.')
        pins.insert(0, post_id)
        pinned = True
    await db.profiles.update_one({'id': u['id']}, {'$set': {'pinned_post_ids': pins}})
    return {'ok': True, 'pinned': pinned, 'pinned_post_ids': pins}

@app.put('/api/wall/{wall_id}')
async def edit_wall(wall_id: str, body: EditText, u: dict = Depends(get_current_user)):
    w = await db.wall.find_one({'id': wall_id})
    if not w:
        raise HTTPException(404, 'Not found')
    if w['author_id'] != u['id']:
        raise HTTPException(403, 'Not your post')
    text = (body.text or '').strip()
    if not text:
        raise HTTPException(400, 'Empty')
    if contains_banned(text):
        raise HTTPException(400, 'Your message contains a word that isn’t allowed here.')
    prev = {'text': w.get('text', ''), 'at': w.get('edited_at') or w.get('created_at')}
    await db.wall.update_one({'id': wall_id}, {
        '$set': {'text': text, 'edited': True, 'edited_at': datetime.now(timezone.utc).isoformat()},
        '$push': {'edit_history': prev}})
    return {'ok': True, 'text': text, 'edited': True}


@app.get('/api/wall/{wall_id}/history')
async def wall_history(wall_id: str, u: dict = Depends(get_current_user)):
    w = await db.wall.find_one({'id': wall_id})
    if not w:
        raise HTTPException(404, 'Not found')
    return {'current': {'text': w.get('text', ''), 'at': w.get('edited_at') or w.get('created_at')},
            'history': list(reversed(w.get('edit_history', [])))}

@app.post('/api/posts/{post_id}/like')
async def like_post(post_id: str, u: dict = Depends(get_current_user)):
    p = await db.posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Post not found')
    if p['tier'] != 'public':
        raise HTTPException(400, 'Only public posts can be liked')
    if not await can_view(u['id'], p):
        raise HTTPException(403, 'Cannot view')
    liked = u['id'] in p.get('likes', [])
    op = '$pull' if liked else '$addToSet'
    await db.posts.update_one({'id': post_id}, {op: {'likes': u['id']}})
    if not liked and p['author_id'] != u['id']:
        author = await db.profiles.find_one({'id': p['author_id']})
        await add_activity(p['author_id'], 'like', u, 'liked your post', post_id)
    p = await db.posts.find_one({'id': post_id})
    return {'liked': not liked, 'like_count': len(p.get('likes', []))}


@app.post('/api/posts/{post_id}/react')
async def react_post(post_id: str, body: ReactBody, u: dict = Depends(get_current_user)):
    if body.emoji not in REACTIONS:
        raise HTTPException(400, 'Invalid reaction')
    p = await db.posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Post not found')
    if not await can_view(u['id'], p):
        raise HTTPException(403, 'Cannot view')
    reactions = p.get('reactions', {}) or {}
    current = next((k for k, v in reactions.items() if u['id'] in v), None)
    # Clear any existing reaction from this user
    for k in list(reactions.keys()):
        if u['id'] in reactions[k]:
            reactions[k] = [x for x in reactions[k] if x != u['id']]
    toggled_off = current == body.emoji
    if not toggled_off:
        reactions.setdefault(body.emoji, [])
        reactions[body.emoji].append(u['id'])
        if p['author_id'] != u['id']:
            await add_activity(p['author_id'], 'react', u, f'reacted {body.emoji} to your post', post_id)
    await db.posts.update_one({'id': post_id}, {'$set': {'reactions': reactions}})
    counts = {k: len(v) for k, v in reactions.items() if v}
    return {'reactions': counts, 'reaction_total': sum(counts.values()),
            'my_reaction': None if toggled_off else body.emoji}


async def comment_out(c: dict, viewer_id: str) -> dict:
    a = await db.profiles.find_one({'id': c['author_id']}, {'_id': 0})
    return {'id': c['id'], 'post_id': c['post_id'], 'parent_id': c.get('parent_id'),
            'text': c['text'], 'created_at': c['created_at'],
            'is_mine': c['author_id'] == viewer_id,
            'author': {'id': a['id'], 'handle': a['handle'], 'display_name': a['display_name'],
                       'avatar_url': a.get('avatar_url')} if a else None}


@app.get('/api/posts/{post_id}/comments')
async def list_comments(post_id: str, u: dict = Depends(get_current_user)):
    p = await db.posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Post not found')
    if not await can_view(u['id'], p):
        raise HTTPException(403, 'Cannot view')
    author_id = p['author_id']
    # Instagram-style Restrict: comments by users the post author restricted are
    # visible only to that commenter (and the post author, flagged as restricted).
    restricted_ids = set()
    async for r in db.relations.find({'user_id': author_id, 'kind': 'restrict'}):
        restricted_ids.add(r['target_id'])
    out = []
    async for c in db.comments.find({'post_id': post_id}).sort('created_at', 1).limit(500):
        cauthor = c['author_id']
        is_restricted = cauthor in restricted_ids
        if is_restricted and u['id'] != cauthor and u['id'] != author_id:
            continue  # hidden from everyone else
        co = await comment_out(c, u['id'])
        if is_restricted:
            co['restricted'] = True
        out.append(co)
    return out


@app.post('/api/posts/{post_id}/comments')
async def add_comment(post_id: str, body: CommentCreate, u: dict = Depends(get_current_user)):
    p = await db.posts.find_one({'id': post_id})
    if not p:
        raise HTTPException(404, 'Post not found')
    if not await can_view(u['id'], p):
        raise HTTPException(403, 'Cannot view')
    text = (body.text or '').strip()
    if not text:
        raise HTTPException(400, 'Empty comment')
    if body.parent_id and not await db.comments.find_one({'id': body.parent_id, 'post_id': post_id}):
        raise HTTPException(400, 'Parent comment not found')
    doc = {'id': str(uuid.uuid4()), 'post_id': post_id, 'author_id': u['id'],
           'text': text[:2000], 'parent_id': body.parent_id,
           'created_at': datetime.now(timezone.utc).isoformat()}
    await db.comments.insert_one(dict(doc))
    if p['author_id'] != u['id']:
        await add_activity(p['author_id'], 'comment', u, 'commented on your post', post_id)
    return await comment_out(doc, u['id'])


@app.delete('/api/comments/{comment_id}')
async def delete_comment(comment_id: str, u: dict = Depends(get_current_user)):
    c = await db.comments.find_one({'id': comment_id})
    if not c:
        raise HTTPException(404, 'Comment not found')
    p = await db.posts.find_one({'id': c['post_id']})
    is_owner = c['author_id'] == u['id'] or (p and p['author_id'] == u['id']) or is_admin_user(u)
    if not is_owner:
        raise HTTPException(403, 'Not allowed')
    # delete the comment and any direct replies
    await db.comments.delete_many({'$or': [{'id': comment_id}, {'parent_id': comment_id}]})
    return {'ok': True}


@app.delete('/api/dms/{handle}/{message_id}')
async def delete_dm(handle: str, message_id: str, u: dict = Depends(get_current_user)):
    m = await db.dms.find_one({'id': message_id})
    if not m:
        raise HTTPException(404, 'Message not found')
    if m['sender_id'] != u['id']:
        raise HTTPException(403, 'You can only delete your own messages')
    await db.dms.update_one({'id': message_id}, {'$set': {'deleted': True}})
    await manager.broadcast(m['room'], {'type': 'dm_deleted', 'id': message_id})
    return {'ok': True}

@app.delete('/api/dms/{handle}')
async def delete_dm_conversation(handle: str, u: dict = Depends(get_current_user)):
    # Deletes the conversation for this user only; the other person keeps theirs and records stay for legal review.
    other = await db.profiles.find_one({'handle': handle})
    if not other:
        raise HTTPException(404, 'User not found')
    rooms = [dm_room(u['id'], other['id']), dm_room(u['id'], other['id'], True)]
    res = await db.dms.update_many({'room': {'$in': rooms}}, {'$addToSet': {'hidden_for': u['id']}})
    return {'ok': True, 'removed': res.modified_count}

@app.get('/api/trending')
async def trending(u: dict = Depends(get_current_user)):
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    counts: dict[str, int] = {}
    async for p in db.posts.find({'tier': 'public', 'created_at': {'$gte': since}}):
        for t in p.get('tags', []):
            counts[t] = counts.get(t, 0) + 1
    top = sorted(counts.items(), key=lambda x: -x[1])[:10]
    return [{'tag': t, 'count': c} for t, c in top]

@app.get('/api/search')
async def search(q: str = '', u: dict = Depends(get_current_user)):
    q = q.strip().lstrip('#').lower()
    users, posts = [], []
    if q:
        async for p in db.profiles.find({'$or': [
            {'handle': {'$regex': q, '$options': 'i'}},
            {'display_name': {'$regex': q, '$options': 'i'}}]}).limit(20):
            if p['id'] != u['id'] and await is_blocked_between(u['id'], p['id']):
                continue  # hide blocked users from search
            if p['id'] != u['id'] and await adult_minor_barrier(u['id'], p['id']):
                continue  # child-safety: minors invisible to adults & vice-versa
            users.append(await public_profile(await db.profiles.find_one({'id': p['id']}, {'_id': 0}), u['id']))
            if len(users) >= 15:
                break
        async for p in db.posts.find({'tier': 'public', 'tags': q}).sort('created_at', -1).limit(40):
            if p['author_id'] != u['id'] and await is_blocked_between(u['id'], p['author_id']):
                continue
            posts.append(await post_out(p, u['id']))
            if len(posts) >= 30:
                break
    return {'users': users, 'posts': posts}


# ----------------------------- DMs (encrypted) -----------------------------

@app.get('/api/dms')
async def dm_threads(u: dict = Depends(get_current_user)):
    seen = {}
    async for m in db.dms.find({'participants': u['id'], 'hidden_for': {'$ne': u['id']}}).sort('created_at', -1).limit(400):
        other = [p for p in m['participants'] if p != u['id']]
        oid = other[0] if other else u['id']
        secret = bool(m.get('secret'))
        if (oid, secret) in seen:
            continue
        if secret != (oid != u['id'] and await _dm_secret(dm_room(u['id'], oid))):
            continue  # only the active chat (secret or original) is listed for each person
        prof = await db.profiles.find_one({'id': oid}, {'_id': 0})
        if not prof:
            continue
        room = dm_room(u['id'], oid, secret)
        since = await read_marker('dm', room, u['id'])
        seen[(oid, secret)] = {'user': {'id': prof['id'], 'handle': prof['handle'],
                              'display_name': prof['display_name'], 'avatar_url': prof.get('avatar_url'), 'role': effective_role(prof), 'account_type': acct_type(prof), 'account_nsfw': is_adult_account(prof), 'nickname': await nickname_for(u['id'], prof['id'])},
                     'last': 'Secret chat' if secret else ('🎤 Voice message' if m.get('media_type') == 'audio' else '📷 Photo' if m.get('media_url') else dec(m['content_enc'])[:80]), 'created_at': m['created_at'],
                     'mine': False if secret else m['sender_id'] == u['id'], 'secret': secret,
                     'unread': await dm_unread_count(room, u['id'], since)}
    return list(seen.values())

@app.get('/api/dms/{handle}')
async def dm_history(handle: str, secret: bool = False, u: dict = Depends(get_current_user)):
    other = await db.profiles.find_one({'handle': handle})
    if not other:
        raise HTTPException(404, 'User not found')
    secret = other['id'] != u['id'] and await _dm_secret(dm_room(u['id'], other['id']))  # toggle decides which chat shows
    room = dm_room(u['id'], other['id'], secret)
    out = []
    async for m in db.dms.find({'room': room, 'hidden_for': {'$ne': u['id']}}).sort('created_at', 1).limit(300):
        # Silently hide messages that were deleted or one-time media that's already been viewed.
        if m.get('deleted') or (m.get('view_once') and m.get('view_once_viewed')):
            continue
        mine = m['sender_id'] == u['id']
        vo = bool(m.get('view_once'))
        media_url = None if vo else m.get('media_url')
        out.append({'id': m['id'], 'sender_id': m['sender_id'],
                    'text': dec(m['content_enc']),
                    'media_url': media_url,
                    'media_type': m.get('media_type'), 'duration': m.get('duration'),
                    'view_once': vo, 'view_once_viewed': False,
                    'allow_save': m.get('allow_save', True), 'spoiler': bool(m.get('spoiler')),
                    'pinned': bool(m.get('pinned')), 'deleted': False,
                    'created_at': m['created_at'], 'mine': mine})
    await mark_read('dm', room, u['id'])  # opening a thread marks it read
    is_self = other['id'] == u['id']
    return {'peer': {'id': other['id'], 'handle': other['handle'],
                     'display_name': other['display_name'], 'avatar_url': other.get('avatar_url'), 'role': effective_role(other), 'account_type': acct_type(other), 'account_nsfw': is_adult_account(other), 'nickname': await nickname_for(u['id'], other['id'])},
            'can_dm': await can_dm(u['id'], other['id']),
            'peer_is_inner': await in_inner(u['id'], other['id']),
            'can_voice': is_self or await inner_perm(other['id'], u['id'], 'voice'),
            'can_call': is_self or await inner_perm(other['id'], u['id'], 'call'),
            'secret': secret, 'messages': out}

def _parse_dt_utc(s: str) -> datetime:
    """Parse an ISO datetime string into a tz-aware UTC datetime."""
    s = (s or '').strip().replace('Z', '+00:00')
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def _store_and_deliver_dm(sender: dict, other: dict, *, text: str, media_url, media_type,
                                duration, view_once_flag: bool, allow_save_flag: bool, silent: bool,
                                spoiler_flag: bool = False, secret: bool = False) -> dict:
    """Persist a DM, push it over the live WS, and (unless silent) fire a push notification.
    Shared by the instant-send endpoint and the scheduled-DM worker."""
    room = dm_room(sender['id'], other['id'], secret)
    created = datetime.now(timezone.utc).isoformat()
    if secret:
        allow_save_flag = False  # media in a secret chat can never be saved
    doc = {'id': str(uuid.uuid4()), 'room': room, 'participants': [sender['id'], other['id']],
           'sender_id': sender['id'], 'content_enc': enc(text),
           'media_url': media_url, 'media_type': media_type, 'duration': duration,
           'view_once': view_once_flag, 'view_once_viewed': False, 'allow_save': allow_save_flag,
           'spoiler': spoiler_flag, 'pinned': False, 'secret': secret, 'created_at': created}
    await db.dms.insert_one(dict(doc))
    wire_media = None if view_once_flag else media_url
    msg = {'id': doc['id'], 'sender_id': sender['id'], 'text': text, 'media_url': wire_media,
           'media_type': media_type, 'duration': duration,
           'view_once': view_once_flag, 'view_once_viewed': False, 'allow_save': allow_save_flag,
           'spoiler': spoiler_flag, 'created_at': created}
    await manager.broadcast(room, {'type': 'dm', 'message': msg})
    if other['id'] != sender['id'] and not silent:
        preview = '🎤 Voice message' if media_type == 'audio' else ('📷 Photo' if media_url else (text or '')[:100])
        if secret:
            await push_to_user(other['id'], 'Skali', 'Someone sent you a message', {'url': '/messages'})
        else:
            await push_to_user(other['id'], f"#{sender['handle']}", preview, {'url': f"/messages/{sender['handle']}"})
    return msg


async def _dm_secret(room: str) -> bool:
    return bool((await db.dm_settings.find_one({'room': room}, {'_id': 0, 'secret': 1}) or {}).get('secret'))


class DMSecretIn(BaseModel):
    secret: bool


@app.get('/api/dms/{handle}/secret')
async def dm_secret_get(handle: str, u: dict = Depends(get_current_user)):
    other = await db.profiles.find_one({'handle': handle}, {'_id': 0, 'id': 1})
    if not other:
        raise HTTPException(404, 'User not found')
    return {'secret': await _dm_secret(dm_room(u['id'], other['id']))}


@app.post('/api/dms/{handle}/secret')
async def dm_secret_set(handle: str, body: DMSecretIn, u: dict = Depends(get_current_user)):
    """Secret chat: either person can switch it; while on, push alerts hide the sender and text."""
    other = await db.profiles.find_one({'handle': handle}, {'_id': 0, 'id': 1})
    if not other:
        raise HTTPException(404, 'User not found')
    room = dm_room(u['id'], other['id'])
    await db.dm_settings.update_one({'room': room}, {'$set': {'room': room, 'secret': body.secret, 'secret_by': u['id'],
                                                              'updated_at': datetime.now(timezone.utc).isoformat()}}, upsert=True)
    await manager.broadcast(room, {'type': 'dm_secret', 'secret': body.secret})
    await manager.broadcast(dm_room(u['id'], other['id'], True), {'type': 'dm_secret', 'secret': body.secret})
    await db.dm_secret_log.insert_one({'room': room, 'by': u['id'], 'by_handle': u['handle'], 'secret': body.secret,
                                       'at': datetime.now(timezone.utc).isoformat()})
    if body.secret:
        # Everything already in the chat becomes permanently unsavable too.
        await db.dms.update_many({'room': room}, {'$set': {'allow_save': False}})
    return {'secret': body.secret}


@app.post('/api/dms/{handle}')
async def dm_send(handle: str, body: DMSend, secret: bool = False, u: dict = Depends(get_current_user)):
    other = await db.profiles.find_one({'handle': handle})
    if not other:
        raise HTTPException(404, 'User not found')
    if not await can_dm(u['id'], other['id']):
        raise HTTPException(403, 'DMs not allowed with this user (tier-gated)')
    if (body.media_type == 'audio') and not await inner_perm(other['id'], u['id'], 'voice'):
        raise HTTPException(403, 'This person has turned off voice notes from you')
    secret = other['id'] != u['id'] and await _dm_secret(dm_room(u['id'], other['id']))
    text = (body.text or '').strip()
    if not text and not body.media_url:
        raise HTTPException(400, 'Empty message')
    view_once = bool(body.view_once) and bool(body.media_url)  # only meaningful with media
    allow_save = bool(body.allow_save) and not view_once  # view-once media is never savable
    spoiler = bool(body.spoiler) and bool(body.media_url) and body.media_type != 'audio'
    # Scheduled send: if a future time is given, queue it instead of delivering now.
    if body.scheduled_at:
        try:
            when = _parse_dt_utc(body.scheduled_at)
        except Exception:
            raise HTTPException(400, 'Invalid scheduled time')
        if when > datetime.now(timezone.utc) + timedelta(seconds=15):
            sdoc = {'id': str(uuid.uuid4()), 'sender_id': u['id'], 'sender_handle': u['handle'],
                    'recipient_id': other['id'], 'recipient_handle': other['handle'],
                    'content_enc': enc(text), 'media_url': body.media_url, 'media_type': body.media_type,
                    'duration': body.duration, 'view_once': view_once, 'allow_save': allow_save, 'spoiler': spoiler,
                    'silent': bool(body.silent), 'secret': secret, 'deliver_at': when.isoformat(),
                    'status': 'pending', 'created_at': datetime.now(timezone.utc).isoformat()}
            await db.scheduled_dms.insert_one(dict(sdoc))
            return {'scheduled': True, 'id': sdoc['id'], 'deliver_at': sdoc['deliver_at'],
                    'text': text, 'recipient_handle': other['handle'],
                    'media_type': body.media_type, 'silent': bool(body.silent)}
        # time is essentially now (or past) — fall through and send immediately
    msg = await _store_and_deliver_dm(
        u, other, text=text, media_url=body.media_url, media_type=body.media_type,
        duration=body.duration, view_once_flag=view_once, allow_save_flag=allow_save, silent=bool(body.silent),
        spoiler_flag=spoiler, secret=secret)
    return {**msg, 'mine': True, 'pinned': False}


@app.get('/api/scheduled-dms')
async def list_scheduled_dms(handle: Optional[str] = None, u: dict = Depends(get_current_user)):
    """Pending scheduled DMs the current user has queued (optionally filtered to one recipient handle)."""
    q = {'sender_id': u['id'], 'status': 'pending'}
    if handle:
        q['recipient_handle'] = handle
    out = []
    async for s in db.scheduled_dms.find(q).sort('deliver_at', 1):
        out.append({'id': s['id'], 'recipient_handle': s.get('recipient_handle'),
                    'text': dec(s.get('content_enc', '')), 'media_type': s.get('media_type'),
                    'media_url': s.get('media_url'), 'silent': bool(s.get('silent')),
                    'deliver_at': s['deliver_at'], 'created_at': s.get('created_at')})
    return out


@app.patch('/api/scheduled-dms/{sid}')
async def edit_scheduled_dm(sid: str, body: ScheduledDMEdit, u: dict = Depends(get_current_user)):
    s = await db.scheduled_dms.find_one({'id': sid})
    if not s or s['sender_id'] != u['id'] or s.get('status') != 'pending':
        raise HTTPException(404, 'Scheduled message not found')
    upd: dict = {}
    if body.text is not None:
        t = body.text.strip()
        if not t and not s.get('media_url'):
            raise HTTPException(400, 'Empty message')
        upd['content_enc'] = enc(t)
    if body.scheduled_at is not None:
        try:
            when = _parse_dt_utc(body.scheduled_at)
        except Exception:
            raise HTTPException(400, 'Invalid scheduled time')
        if when <= datetime.now(timezone.utc) + timedelta(seconds=15):
            raise HTTPException(400, 'Pick a time in the future')
        upd['deliver_at'] = when.isoformat()
    if upd:
        await db.scheduled_dms.update_one({'id': sid}, {'$set': upd})
    return {'ok': True}


@app.delete('/api/scheduled-dms/{sid}')
async def cancel_scheduled_dm(sid: str, u: dict = Depends(get_current_user)):
    r = await db.scheduled_dms.update_one(
        {'id': sid, 'sender_id': u['id'], 'status': 'pending'},
        {'$set': {'status': 'canceled', 'canceled_at': datetime.now(timezone.utc).isoformat()}})
    if not r.matched_count:
        raise HTTPException(404, 'Scheduled message not found')
    return {'ok': True}


@app.on_event('startup')
async def _start_scheduled_dm_worker():
    asyncio.create_task(_scheduled_dm_worker())


async def _scheduled_dm_worker():
    """Every ~30s, deliver any scheduled DMs whose time has arrived (1:1 DMs only)."""
    while True:
        try:
            now_iso = datetime.now(timezone.utc).isoformat()
            due = [d async for d in db.scheduled_dms.find(
                {'status': 'pending', 'deliver_at': {'$lte': now_iso}}).limit(50)]
            for s in due:
                claim = await db.scheduled_dms.update_one(
                    {'id': s['id'], 'status': 'pending'}, {'$set': {'status': 'sending'}})
                if not claim.modified_count:
                    continue
                try:
                    sender = await db.profiles.find_one({'id': s['sender_id']})
                    other = await db.profiles.find_one({'id': s['recipient_id']})
                    if not sender or not other:
                        await db.scheduled_dms.update_one({'id': s['id']}, {'$set': {'status': 'failed', 'error': 'user missing'}})
                        continue
                    if not await can_dm(sender['id'], other['id']):
                        await db.scheduled_dms.update_one({'id': s['id']}, {'$set': {'status': 'skipped', 'error': 'dm no longer allowed'}})
                        continue
                    vo = bool(s.get('view_once')) and bool(s.get('media_url'))
                    asave = bool(s.get('allow_save')) and not vo
                    await _store_and_deliver_dm(
                        sender, other, text=dec(s.get('content_enc', '')), media_url=s.get('media_url'),
                        media_type=s.get('media_type'), duration=s.get('duration'),
                        view_once_flag=vo, allow_save_flag=asave, silent=bool(s.get('silent')),
                        spoiler_flag=bool(s.get('spoiler')), secret=bool(s.get('secret')))
                    await db.scheduled_dms.update_one({'id': s['id']}, {'$set': {'status': 'sent', 'sent_at': datetime.now(timezone.utc).isoformat()}})
                except Exception as e:
                    log.info(f'scheduled dm deliver failed {s.get("id")}: {e}')
                    await db.scheduled_dms.update_one({'id': s['id']}, {'$set': {'status': 'failed', 'error': str(e)[:200]}})
        except Exception as e:
            log.info(f'scheduled dm worker loop error: {e}')
        await asyncio.sleep(30)


@app.post('/api/dms/{handle}/{message_id}/view')
async def view_once_dm(handle: str, message_id: str, u: dict = Depends(get_current_user)):
    """Consume a disappearing (view-once) media message. Returns the media URL a single
    time to the RECIPIENT, then marks it viewed and wipes the stored URL so it can never
    be fetched again. The sender cannot re-open their own view-once media."""
    m = await db.dms.find_one({'id': message_id})
    if not m:
        raise HTTPException(404, 'Message not found')
    if u['id'] not in m.get('participants', []):
        raise HTTPException(403, 'Not allowed')
    if not m.get('view_once'):
        raise HTTPException(400, 'Not a view-once message')
    if m['sender_id'] == u['id']:
        raise HTTPException(403, "You can't reopen media you sent")
    if m.get('view_once_viewed') or not m.get('media_url'):
        raise HTTPException(410, 'This media has already been viewed')
    url = m['media_url']
    now = datetime.now(timezone.utc).isoformat()
    # Mark viewed and wipe the URL from storage (true disappearing).
    await db.dms.update_one({'id': message_id},
                            {'$set': {'view_once_viewed': True, 'view_once_viewed_at': now, 'media_url': None}})
    await manager.broadcast(m['room'], {'type': 'dm_viewed', 'id': message_id})
    return {'media_url': url, 'media_type': m.get('media_type')}


@app.post('/api/dms/{handle}/{message_id}/pin')
async def pin_dm(handle: str, message_id: str, u: dict = Depends(get_current_user)):
    m = await db.dms.find_one({'id': message_id})
    if not m:
        raise HTTPException(404, 'Message not found')
    if u['id'] not in m['participants']:
        raise HTTPException(403, 'Not allowed')
    newp = not m.get('pinned')
    await db.dms.update_one({'id': message_id}, {'$set': {'pinned': newp}})
    await manager.broadcast(m['room'], {'type': 'dm_pin', 'id': message_id, 'pinned': newp})
    return {'ok': True, 'pinned': newp}


# ----------------------------- Unread counts (DMs + groups) -----------------------------

@app.get('/api/unread')
async def unread(u: dict = Depends(get_current_user)):
    dm_total, seen = 0, set()
    async for m in db.dms.find({'participants': u['id'], 'hidden_for': {'$ne': u['id']}}).sort('created_at', -1).limit(400):
        other = [p for p in m['participants'] if p != u['id']]
        oid = other[0] if other else u['id']
        secret = bool(m.get('secret'))
        if (oid, secret) in seen:
            continue
        seen.add((oid, secret))
        if secret != (oid != u['id'] and await _dm_secret(dm_room(u['id'], oid))):
            continue
        room = dm_room(u['id'], oid, secret)
        since = await read_marker('dm', room, u['id'])
        dm_total += await dm_unread_count(room, u['id'], since)
    grp_total = 0
    async for g in db.groups.find({'members': u['id']}):
        since = await read_marker('group', g['id'], u['id'])
        q = {'group_id': g['id'], 'sender_id': {'$ne': u['id']}}
        if since:
            q['created_at'] = {'$gt': since}
        grp_total += await db.group_messages.count_documents(q)
    activity_unread = await db.activity.count_documents({'user_id': u['id'], 'read': False})
    return {'dms': dm_total, 'groups': grp_total, 'total': dm_total + grp_total, 'activity': activity_unread}


# ----------------------------- Inner-Circle Groups (encrypted group chat) -----------------------------

GROUP_MAX = 15

class GroupCreate(BaseModel):
    name: str
    members: Optional[list] = None  # list of handles (must be in owner's Inner Circle)

class GroupRename(BaseModel):
    name: str

class GroupMembers(BaseModel):
    handles: list

class GroupMessage(BaseModel):
    text: Optional[str] = ''
    media_url: Optional[str] = None
    media_type: Optional[str] = None
    duration: Optional[float] = None


async def _members_slim(ids: list) -> list:
    out = []
    for mid in ids:
        p = await db.profiles.find_one({'id': mid}, {'_id': 0})
        if p:
            out.append(await relation_slim(p))
    return out


async def group_out(g: dict, uid: str) -> dict:
    since = await read_marker('group', g['id'], uid)
    cq = {'group_id': g['id'], 'sender_id': {'$ne': uid}}
    if since:
        cq['created_at'] = {'$gt': since}
    unread = await db.group_messages.count_documents(cq)
    last_text, last_at = '', g['created_at']
    async for m in db.group_messages.find({'group_id': g['id']}).sort('created_at', -1).limit(1):
        last_at = m['created_at']
        last_text = ('🎤 Voice message' if m.get('media_type') == 'audio'
                     else '📷 Photo' if m.get('media_url') else dec(m['content_enc'])[:80])
    return {'id': g['id'], 'name': g['name'], 'owner_id': g['owner_id'],
            'is_owner': g['owner_id'] == uid, 'member_count': len(g['members']),
            'members': await _members_slim(g['members']),
            'last': last_text, 'last_at': last_at, 'unread': unread}


@app.post('/api/groups')
async def create_group(body: GroupCreate, u: dict = Depends(get_current_user)):
    name = (body.name or '').strip()[:60]
    if not name:
        raise HTTPException(400, 'Group needs a name')
    member_ids = [u['id']]
    for h in (body.members or []):
        p = await db.profiles.find_one({'handle': h})
        if not p or p['id'] == u['id']:
            continue
        if not await in_inner(u['id'], p['id']):
            raise HTTPException(400, f'#{h} must be in your Inner Circle to add to a group')
        if p['id'] not in member_ids:
            member_ids.append(p['id'])
    if len(member_ids) > GROUP_MAX:
        raise HTTPException(400, f'Groups are capped at {GROUP_MAX} members')
    doc = {'id': str(uuid.uuid4()), 'name': name, 'owner_id': u['id'],
           'members': member_ids, 'created_at': datetime.now(timezone.utc).isoformat()}
    await db.groups.insert_one(dict(doc))
    return await group_out(doc, u['id'])


@app.get('/api/groups')
async def my_groups(u: dict = Depends(get_current_user)):
    out = []
    async for g in db.groups.find({'members': u['id']}):
        out.append(await group_out(g, u['id']))
    out.sort(key=lambda x: x['last_at'], reverse=True)
    return out


@app.get('/api/groups/{gid}')
async def group_detail(gid: str, u: dict = Depends(get_current_user)):
    g = await db.groups.find_one({'id': gid})
    if not g:
        raise HTTPException(404, 'Group not found')
    if u['id'] not in g['members']:
        raise HTTPException(403, 'You are not a member of this group')
    msgs = []
    async for m in db.group_messages.find({'group_id': gid}).sort('created_at', 1).limit(300):
        deleted = bool(m.get('deleted'))
        s = await db.profiles.find_one({'id': m['sender_id']}, {'_id': 0})
        msgs.append({'id': m['id'], 'sender_id': m['sender_id'],
                     'sender': {'id': s['id'], 'handle': s['handle'], 'display_name': s['display_name'],
                                'avatar_url': s.get('avatar_url')} if s else None,
                     'text': 'This message was deleted' if deleted else dec(m['content_enc']),
                     'media_url': None if deleted else m.get('media_url'),
                     'media_type': m.get('media_type'), 'duration': m.get('duration'),
                     'deleted': deleted, 'created_at': m['created_at'],
                     'mine': m['sender_id'] == u['id']})
    await mark_read('group', gid, u['id'])
    base = await group_out(g, u['id'])
    base['messages'] = msgs
    # Read receipts: last_read time per member (computed BEFORE this viewer's open is
    # persisted above only for others; the frontend uses this to show "Seen by…").
    reads = {}
    for mid in g['members']:
        reads[mid] = await read_marker('group', gid, mid)
    base['reads'] = reads
    return base


@app.post('/api/groups/{gid}/messages')
async def group_send(gid: str, body: GroupMessage, u: dict = Depends(get_current_user)):
    g = await db.groups.find_one({'id': gid})
    if not g:
        raise HTTPException(404, 'Group not found')
    if u['id'] not in g['members']:
        raise HTTPException(403, 'You are not a member of this group')
    text = (body.text or '').strip()
    if not text and not body.media_url:
        raise HTTPException(400, 'Empty message')
    doc = {'id': str(uuid.uuid4()), 'group_id': gid, 'sender_id': u['id'],
           'content_enc': enc(text), 'media_url': body.media_url, 'media_type': body.media_type,
           'duration': body.duration, 'created_at': datetime.now(timezone.utc).isoformat()}
    await db.group_messages.insert_one(dict(doc))
    s = await db.profiles.find_one({'id': u['id']}, {'_id': 0})
    msg = {'id': doc['id'], 'sender_id': u['id'],
           'sender': {'id': s['id'], 'handle': s['handle'], 'display_name': s['display_name'],
                      'avatar_url': s.get('avatar_url')},
           'text': text, 'media_url': body.media_url, 'media_type': body.media_type,
           'duration': body.duration, 'created_at': doc['created_at']}
    await manager.broadcast('group:' + gid, {'type': 'group', 'message': msg})
    return {**msg, 'mine': True}


@app.put('/api/groups/{gid}')
async def rename_group(gid: str, body: GroupRename, u: dict = Depends(get_current_user)):
    g = await db.groups.find_one({'id': gid})
    if not g:
        raise HTTPException(404, 'Group not found')
    if g['owner_id'] != u['id']:
        raise HTTPException(403, 'Only the group owner can rename it')
    name = (body.name or '').strip()[:60]
    if not name:
        raise HTTPException(400, 'Group needs a name')
    await db.groups.update_one({'id': gid}, {'$set': {'name': name}})
    return {'ok': True, 'name': name}


@app.post('/api/groups/{gid}/members')
async def add_group_members(gid: str, body: GroupMembers, u: dict = Depends(get_current_user)):
    g = await db.groups.find_one({'id': gid})
    if not g:
        raise HTTPException(404, 'Group not found')
    if g['owner_id'] != u['id']:
        raise HTTPException(403, 'Only the group owner can add members')
    members = list(g['members'])
    for h in (body.handles or []):
        p = await db.profiles.find_one({'handle': h})
        if not p or p['id'] in members:
            continue
        if not await in_inner(u['id'], p['id']):
            raise HTTPException(400, f'#{h} must be in your Inner Circle to add')
        members.append(p['id'])
    if len(members) > GROUP_MAX:
        raise HTTPException(400, f'Groups are capped at {GROUP_MAX} members')
    await db.groups.update_one({'id': gid}, {'$set': {'members': members}})
    g['members'] = members
    return await group_out(g, u['id'])


@app.delete('/api/groups/{gid}/members/{handle}')
async def remove_group_member(gid: str, handle: str, u: dict = Depends(get_current_user)):
    g = await db.groups.find_one({'id': gid})
    if not g:
        raise HTTPException(404, 'Group not found')
    target = await db.profiles.find_one({'handle': handle})
    if not target:
        raise HTTPException(404, 'User not found')
    tid = target['id']
    is_self_leave = tid == u['id']
    if not is_self_leave and g['owner_id'] != u['id']:
        raise HTTPException(403, 'Only the owner can remove other members')
    members = [m for m in g['members'] if m != tid]
    if not members:
        await db.groups.delete_one({'id': gid})
        await db.group_messages.delete_many({'group_id': gid})
        return {'ok': True, 'deleted': True}
    upd = {'members': members}
    if g['owner_id'] == tid:  # owner left -> hand ownership to first remaining member
        upd['owner_id'] = members[0]
    await db.groups.update_one({'id': gid}, {'$set': upd})
    return {'ok': True, 'deleted': False}


@app.delete('/api/groups/{gid}')
async def delete_group(gid: str, u: dict = Depends(get_current_user)):
    g = await db.groups.find_one({'id': gid})
    if not g:
        raise HTTPException(404, 'Group not found')
    if g['owner_id'] != u['id']:
        raise HTTPException(403, 'Only the group owner can delete it')
    await db.groups.delete_one({'id': gid})
    await db.group_messages.delete_many({'group_id': gid})
    return {'ok': True}


GIPHY_API_KEY = os.environ.get('GIPHY_API_KEY', '')


@app.get('/api/giphy/search')
async def giphy_search(q: str = '', limit: int = 24, u: dict = Depends(get_current_user)):
    if not GIPHY_API_KEY:
        raise HTTPException(503, 'GIF search is not configured')
    base = 'https://api.giphy.com/v1/gifs/'
    url = base + ('search' if q.strip() else 'trending')
    params = {'api_key': GIPHY_API_KEY, 'limit': min(int(limit), 50), 'rating': 'pg-13'}
    if q.strip():
        params['q'] = q.strip()
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(url, params=params)
            r.raise_for_status()
            data = r.json().get('data', [])
    except Exception:
        raise HTTPException(502, 'GIF search failed')
    out = []
    for g in data:
        imgs = g.get('images', {})
        fh = imgs.get('fixed_height', {})
        if fh.get('url'):
            out.append({'id': g.get('id'), 'url': fh['url'],
                        'preview': imgs.get('fixed_height_small', {}).get('url', fh['url'])})
    return out


# ----------------------------- Activity -----------------------------

@app.get('/api/activity')
async def activity(u: dict = Depends(get_current_user)):
    prefs = {**NOTIF_DEFAULTS, **(u.get('notif_prefs') or {})}
    # Actors I've blocked (either direction) or restricted are silenced.
    silenced = set()
    async for r in db.relations.find({'user_id': u['id'], 'kind': {'$in': ['block', 'restrict']}}):
        silenced.add(r['target_id'])
    async for r in db.relations.find({'target_id': u['id'], 'kind': 'block'}):
        silenced.add(r['user_id'])
    out = []
    async for a in db.activity.find({'user_id': u['id']}, {'_id': 0}).sort('created_at', -1).limit(120):
        if a.get('actor_id') in silenced:
            continue
        key = ACTIVITY_TYPE_TO_NOTIF.get(a.get('type'))
        if key and not prefs.get(key, True):
            continue  # user turned this notification type off
        out.append(a)
        if len(out) >= 50:
            break
    await db.activity.update_many({'user_id': u['id'], 'read': False}, {'$set': {'read': True}})
    return out

@app.delete('/api/activity/{activity_id}')
async def delete_activity(activity_id: str, u: dict = Depends(get_current_user)):
    """Delete a single activity/notification (only the owner's own item)."""
    res = await db.activity.delete_one({'id': activity_id, 'user_id': u['id']})
    if res.deleted_count == 0:
        raise HTTPException(404, 'Activity not found')
    return {'ok': True}

@app.delete('/api/activity')
async def clear_activity(u: dict = Depends(get_current_user)):
    """Clear all of the current user's activity/notifications."""
    res = await db.activity.delete_many({'user_id': u['id']})
    return {'ok': True, 'deleted': res.deleted_count}

@app.get('/api/follow-requests')
async def follow_requests(u: dict = Depends(get_current_user)):
    out = []
    async for f in db.follows.find({'target_id': u['id'], 'status': 'pending'}):
        p = await db.profiles.find_one({'id': f['follower_id']}, {'_id': 0})
        if p: out.append({'handle': p['handle'], 'display_name': p['display_name'], 'avatar_url': p.get('avatar_url')})
    return out


# ----------------------------- Storage -----------------------------

@app.post('/api/upload')
async def upload(u: dict = Depends(get_current_user), file: UploadFile = File(...)):
    data = await file.read()
    kind = media_kind(file.content_type or '')
    limit = tier_limits(u).get(kind, 50 * MB)
    if len(data) > limit:
        mb = limit // MB
        tier = acct_type(u)
        raise HTTPException(413, f'File too large for your {tier} plan ({kind} limit {mb}MB). Upgrade for larger uploads.')
    ext = (file.filename or 'file').split('.')[-1][:8]
    path = f"{u['id']}/{uuid.uuid4().hex}.{ext}"
    ctype = file.content_type or 'application/octet-stream'
    url = await upload_and_sign(path, data, ctype)
    # NSFW scan (images only). If flagged, queue for admin review; report to uploader.
    verdict = await moderate_image(data, ctype)
    if verdict and not verdict['safe']:
        await db.nsfw_queue.insert_one({
            'id': str(uuid.uuid4()), 'user_id': u['id'], 'handle': u['handle'],
            'path': path, 'signed_url': url, 'verdict': verdict, 'status': 'open',
            'created_at': datetime.now(timezone.utc).isoformat()})
    return {'path': path, 'signed_url': url,
            'media_type': ctype.split('/')[0],
            'nsfw': (verdict and not verdict['safe']) or False,
            'nsfw_reason': verdict['reason'] if (verdict and not verdict['safe']) else None}


# ----------------------------- LiveKit -----------------------------

@app.post('/api/livekit/token')
async def livekit_token(body: TokenReq, u: dict = Depends(get_current_user)):
    if not LIVEKIT_API_KEY or not LIVEKIT_API_SECRET:
        raise HTTPException(500, 'LiveKit not configured')
    # Enforce call permission / safety barriers when a specific peer is being called.
    if body.peer:
        other = await db.profiles.find_one({'handle': body.peer})
        if other and other['id'] != u['id']:
            if await is_blocked_between(u['id'], other['id']):
                raise HTTPException(403, 'Call not available with this user')
            if await adult_minor_barrier(u['id'], other['id']):
                raise HTTPException(403, 'Call not available with this user')
            if not await inner_perm(other['id'], u['id'], 'call'):
                raise HTTPException(403, 'This person has turned off calls from you')
    room = re.sub(r'[^A-Za-z0-9_:-]', '', body.room)[:128] or f"room-{u['id']}"
    token = (lk_api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
             .with_identity(u['id']).with_name(f"#{u['handle']}")
             .with_ttl(timedelta(minutes=15))
             .with_grants(lk_api.VideoGrants(room_join=True, room=room,
                                             can_publish=True, can_subscribe=True)))
    return {'server_url': LIVEKIT_URL, 'participant_token': token.to_jwt(), 'room': room}


# ----------------------------- Call signaling (ringing) -----------------------------

class CallSignal(BaseModel):
    peer: str                       # handle of the other party
    room: str                       # shared LiveKit room name
    media: Optional[str] = 'video'  # 'audio' | 'video'


@app.post('/api/call/ring')
async def call_ring(body: CallSignal, u: dict = Depends(get_current_user)):
    """Ring a peer: notify their personal channel (and push) that a call is incoming.
    Enforces the same safety/permission barriers as the LiveKit token endpoint."""
    other = await db.profiles.find_one({'handle': body.peer})
    if not other:
        raise HTTPException(404, 'User not found')
    if other['id'] == u['id']:
        raise HTTPException(400, "You can't call yourself")
    if await is_blocked_between(u['id'], other['id']):
        raise HTTPException(403, 'Call not available with this user')
    if await adult_minor_barrier(u['id'], other['id']):
        raise HTTPException(403, 'Call not available with this user')
    if not await inner_perm(other['id'], u['id'], 'call'):
        raise HTTPException(403, 'This person has turned off calls from you')

    caller = await db.profiles.find_one({'id': u['id']}) or u
    media  = body.media or 'video'

    payload = {
        'type': 'incoming_call',
        'room': body.room,
        'media': media,
        'from': {
            'handle':       u['handle'],
            'display_name': caller.get('display_name') or u['handle'],
            'avatar_url':   caller.get('avatar_url'),
        },
    }
    await manager.broadcast('user:' + other['id'], payload)

    # Data-only, high-priority ring push so the native full-screen call
    # banner appears even when the app is force-killed.
    call_id = await push_call_ring_to_user(
        user_id       = other['id'],
        room          = body.room,
        media         = media,
        caller_handle = u['handle'],
        caller_name   = caller.get('display_name') or u['handle'],
        caller_avatar = caller.get('avatar_url'),
    )
    return {'ok': True, 'call_id': call_id}



@app.post('/api/call/cancel')
async def call_cancel(body: CallSignal, u: dict = Depends(get_current_user)):
    """Caller hangs up before the peer answers — stop the ring on their side."""
    other = await db.profiles.find_one({'handle': body.peer})
    if not other:
        raise HTTPException(404, 'User not found')
    await manager.broadcast('user:' + other['id'],
                            {'type': 'call_cancelled', 'room': body.room, 'from': u['handle']})
    await push_call_cancel_to_user(other['id'], body.room)
    return {'ok': True}


async def push_call_cancel_to_user(user_id: str, room: str):
    await send_voip_push(user_id, {'type': 'call_cancelled', 'uuid': call_uuid(room), 'room': room})
    # Android: silent data push so a locked / closed phone stops ringing.
    if not _init_fcm():
        return
    try:
        from firebase_admin import messaging
        async for d in db.device_tokens.find({'user_id': user_id}):
            if (d.get('platform') or 'android') != 'android':
                continue
            try:
                messaging.send(messaging.Message(token=d['token'], data={'type': 'call_cancelled', 'room': room},
                                                 android=messaging.AndroidConfig(priority='high', ttl=30)))
            except Exception:
                pass
    except Exception as e:
        log.info(f'push_call_cancel_to_user failed: {e}')


@app.post('/api/call/decline')
async def call_decline(body: CallSignal, u: dict = Depends(get_current_user)):
    """Peer declines — tell the caller so they can stop waiting."""
    other = await db.profiles.find_one({'handle': body.peer})
    if not other:
        raise HTTPException(404, 'User not found')
    evt = {'type': 'call_declined', 'room': body.room, 'from': u['handle']}
    await manager.broadcast('user:' + other['id'], evt)
    # Also hit the shared DM room so a caller with the chat open reacts immediately.
    await manager.broadcast(dm_room(u['id'], other['id']), evt)
    return {'ok': True}


@app.post('/api/call/accept')
async def call_accept(body: CallSignal, u: dict = Depends(get_current_user)):
    """Peer accepts — tell the caller so their UI can transition into the room."""
    other = await db.profiles.find_one({'handle': body.peer})
    if not other:
        raise HTTPException(404, 'User not found')
    await manager.broadcast('user:' + other['id'],
                            {'type': 'call_accepted', 'room': body.room, 'from': u['handle']})
    return {'ok': True}


# ----------------------------- Push notifications (FCM) -----------------------------

class PushRegister(BaseModel):
    token: str
    platform: Optional[str] = 'android'

_fcm_app = None
_fcm_ready = None  # None=unknown, True/False after first init attempt


def _init_fcm():
    """Lazily initialise firebase-admin from env. Returns True if send is available.
    Reads FIREBASE_CREDENTIALS_JSON (inline JSON) or GOOGLE_APPLICATION_CREDENTIALS (path).
    Fails open (returns False) if the package or credentials are missing."""
    global _fcm_app, _fcm_ready
    if _fcm_ready is not None:
        return _fcm_ready
    try:
        import json as _json
        import firebase_admin
        from firebase_admin import credentials as _creds
        inline = os.environ.get('FIREBASE_CREDENTIALS_JSON')
        path = os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')
        if inline:
            cred = _creds.Certificate(_json.loads(inline))
        elif path and os.path.exists(path):
            cred = _creds.Certificate(path)
        else:
            _fcm_ready = False
            return False
        _fcm_app = firebase_admin.initialize_app(cred) if not firebase_admin._apps else firebase_admin.get_app()
        _fcm_ready = True
    except Exception as e:
        log.info(f'FCM not configured/available: {e}')
        _fcm_ready = False
    return _fcm_ready


async def push_to_user(user_id: str, title: str, body: str, data: Optional[dict] = None):
    """Best-effort push to all of a user's registered devices. No-op if FCM not configured."""
    if not _init_fcm():
        return
    try:
        from firebase_admin import messaging
        tokens = [d['token'] async for d in db.device_tokens.find({'user_id': user_id})]
        try:
            # iPhone app-icon badge = unread DMs + group messages + activity.
            c = await unread({'id': user_id})
            badge = c['total'] + c['activity']
        except Exception:
            badge = None
        for tk in tokens:
            try:
                messaging.send(messaging.Message(
                    token=tk,
                    notification=messaging.Notification(title=title, body=body),
                    data={k: str(v) for k, v in (data or {}).items()},
                    android=messaging.AndroidConfig(priority='high'),
                    apns=messaging.APNSConfig(payload=messaging.APNSPayload(aps=messaging.Aps(sound='default', badge=badge)))))
            except Exception as se:
                # Drop tokens FCM reports as unregistered so the table stays clean.
                if 'Unregistered' in type(se).__name__ or 'NotRegistered' in str(se):
                    await db.device_tokens.delete_one({'user_id': user_id, 'token': tk})
    except Exception as e:
        log.info(f'push_to_user failed: {e}')



async def push_call_ring_to_user(user_id: str,
                                 room: str,
                                 media: str,
                                 caller_handle: str,
                                 caller_name: str,
                                 caller_avatar: Optional[str],
                                 report: Optional[list] = None) -> Optional[str]:
    """Best-effort data-only high-priority ring push.

    Data-only messages are what let our own CallMessagingService run and
    render a phone-style, over-the-lockscreen full-screen incoming call
    notification even when the app has been force-killed. Notification
    messages (with a `notification` block) would just become a system-tray
    notification instead.
    """
    import uuid as _uuid_for_calls
    call_id = _uuid_for_calls.uuid4().hex
    # iPhone: phone-style CallKit ring via a VoIP push (works with the app closed).
    voip_ok = await send_voip_push(user_id, {
        'type': 'incoming_call', 'uuid': call_uuid(room), 'room': room, 'media': media or 'video',
        'from_handle': caller_handle or '', 'from_name': caller_name or caller_handle or ''}, report)
    if not _init_fcm():
        if report is not None:
            report.append({'channel': 'firebase', 'ok': False, 'error': 'Server has no Firebase credentials'})
        return call_id
    try:
        from firebase_admin import messaging
        tokens = [d['token'] async for d in db.device_tokens.find({'user_id': user_id})
                  if not (voip_ok and d.get('platform') == 'ios')]
        data = {
            'type':        'incoming_call',
            'room':        room,
            'media':       media or 'video',
            'from_handle': caller_handle or '',
            'from_name':   caller_name or caller_handle or '',
            'from_avatar': caller_avatar or '',
            'call_id':     call_id,
        }
        plat = {d['token']: d.get('platform') async for d in db.device_tokens.find({'user_id': user_id})}
        for tk in tokens:
            try:
                messaging.send(messaging.Message(
                    token=tk,
                    data={k: str(v) for k, v in data.items()},
                    android=messaging.AndroidConfig(
                        priority='high',
                        ttl=45,
                        direct_boot_ok=True,
                    ),
                    # iPhone: no custom ring service, so show a visible alert with sound.
                    apns=messaging.APNSConfig(
                        headers={'apns-priority': '10', 'apns-push-type': 'alert'},
                        payload=messaging.APNSPayload(aps=messaging.Aps(
                            alert=messaging.ApsAlert(title=f"Incoming {media or 'video'} call",
                                                     body=f"{caller_name or caller_handle} is calling you"),
                            sound='default'))),
                ))
                if report is not None:
                    report.append({'channel': plat.get(tk) or 'android', 'ok': True})
            except Exception as se:
                if report is not None:
                    report.append({'channel': plat.get(tk) or 'android', 'ok': False, 'error': f'{type(se).__name__}: {se}'[:300]})
                if 'Unregistered' in type(se).__name__ or 'NotRegistered' in str(se):
                    await db.device_tokens.delete_one({'user_id': user_id, 'token': tk})
    except Exception as e:
        log.info(f'push_call_ring_to_user failed: {e}')
    return call_id


def call_uuid(room: str) -> str:
    import uuid as _u
    return str(_u.uuid5(_u.NAMESPACE_URL, 'skali-call:' + room)).upper()


_apns_jwt = {'token': None, 'at': 0.0}


def _apns_auth() -> Optional[str]:
    key, kid, team = os.environ.get('APNS_KEY_P8'), os.environ.get('APNS_KEY_ID'), os.environ.get('APNS_TEAM_ID')
    if not (key and kid and team):
        return None
    if not _apns_jwt['token'] or time.time() - _apns_jwt['at'] > 2400:
        pem = key.replace('\\n', '\n').strip()
        if 'BEGIN PRIVATE KEY' not in pem:
            pem = '-----BEGIN PRIVATE KEY-----\n' + pem + '\n-----END PRIVATE KEY-----'
        _apns_jwt['token'] = jwt.encode({'iss': team.strip(), 'iat': int(time.time())}, pem, algorithm='ES256',
                                        headers={'kid': kid.strip()})
        _apns_jwt['at'] = time.time()
    return _apns_jwt['token']


async def send_voip_push(user_id: str, payload: dict, report: Optional[list] = None) -> bool:
    # VoIP pushes go straight to Apple (Firebase can't send them); returns True if any phone got it.
    try:
        auth = _apns_auth()
    except Exception as e:
        log.info(f'APNs key invalid: {e}')
        if report is not None:
            report.append({'channel': 'iphone call screen', 'ok': False, 'error': f'Apple key is invalid: {e}'[:200]})
        return False
    if not auth:
        if report is not None and await db.voip_tokens.count_documents({'user_id': user_id}):
            report.append({'channel': 'iphone call screen', 'ok': False, 'error': 'Server is missing the Apple APNs key (APNS_KEY_P8 / APNS_KEY_ID / APNS_TEAM_ID)'})
        return False
    topic = (os.environ.get('IOS_BUNDLE_ID') or 'app.skali.mobile') + '.voip'
    headers = {'authorization': f'bearer {auth}', 'apns-topic': topic, 'apns-push-type': 'voip',
               'apns-priority': '10', 'apns-expiration': '0'}
    sent = False
    try:
        async with httpx.AsyncClient(http2=True, timeout=10) as c:
            async for d in db.voip_tokens.find({'user_id': user_id}):
                for host in ('https://api.push.apple.com', 'https://api.sandbox.push.apple.com'):
                    r = await c.post(f"{host}/3/device/{d['token']}", headers=headers, json=payload)
                    if r.status_code == 200:
                        sent = True
                        if report is not None:
                            report.append({'channel': 'iphone call screen', 'ok': True})
                        break
                    reason = (r.json() if r.content else {}).get('reason', '')
                    if report is not None and (reason != 'BadDeviceToken' or 'sandbox' in host):
                        report.append({'channel': 'iphone call screen', 'ok': False, 'error': f'Apple said {r.status_code} {reason}'})
                    if r.status_code == 410 or reason == 'Unregistered':
                        await db.voip_tokens.delete_one({'_id': d['_id']})
                        break
                    if reason != 'BadDeviceToken':
                        log.info(f'VoIP push failed: {r.status_code} {reason}')
                        break
    except Exception as e:
        log.info(f'send_voip_push failed: {e}')
    return sent


class VoipRegister(BaseModel):
    token: str


@app.post('/api/push/voip-register')
async def voip_register(body: VoipRegister, u: dict = Depends(get_current_user)):
    tok = (body.token or '').strip()
    if not tok:
        raise HTTPException(400, 'Missing token')
    await db.voip_tokens.delete_many({'token': tok, 'user_id': {'$ne': u['id']}})
    await db.voip_tokens.update_one({'user_id': u['id'], 'token': tok},
                                    {'$set': {'user_id': u['id'], 'token': tok,
                                              'updated_at': datetime.now(timezone.utc).isoformat()}}, upsert=True)
    # enabled = the server can actually send iPhone call rings (Apple key configured).
    try:
        enabled = bool(_apns_auth())
    except Exception:
        enabled = False
    return {'ok': True, 'enabled': enabled}


@app.post('/api/push/register')
async def push_register(body: PushRegister, u: dict = Depends(get_current_user)):
    tok = (body.token or '').strip()
    if not tok:
        raise HTTPException(400, 'Missing token')
    now = datetime.now(timezone.utc).isoformat()
    await db.device_tokens.update_one(
        {'user_id': u['id'], 'token': tok},
        {'$set': {'user_id': u['id'], 'token': tok, 'platform': body.platform or 'android', 'updated_at': now}},
        upsert=True)
    await db.push_diag.delete_one({'user_id': u['id'], 'platform': body.platform or 'android'})
    return {'ok': True}


class PushClientError(BaseModel):
    platform: Optional[str] = None
    error: str


@app.post('/api/push/client-error')
async def push_client_error(body: PushClientError, u: dict = Depends(get_current_user)):
    """Device reports why it could not register for push (shown by the test button)."""
    await db.push_diag.update_one({'user_id': u['id'], 'platform': body.platform or 'unknown'},
                                  {'$set': {'error': body.error[:500], 'at': datetime.now(timezone.utc).isoformat()}}, upsert=True)
    return {'ok': True}


@app.post('/api/push/test')
async def push_test(u: dict = Depends(get_current_user)):
    """Send a test alert to each of my devices and report what Firebase said."""
    devices = [d async for d in db.device_tokens.find({'user_id': u['id']}, {'_id': 0})]
    diag = [d async for d in db.push_diag.find({'user_id': u['id']}, {'_id': 0, 'user_id': 0})]
    if not _init_fcm():
        return {'server_ready': False, 'device_errors': diag,
                'devices': [{'platform': d.get('platform'), 'ok': None, 'updated_at': d.get('updated_at')} for d in devices]}
    from firebase_admin import messaging
    out = []
    for d in devices:
        try:
            messaging.send(messaging.Message(
                token=d['token'], notification=messaging.Notification(title='Skali', body='Test notification - push is working'),
                android=messaging.AndroidConfig(priority='high'),
                apns=messaging.APNSConfig(payload=messaging.APNSPayload(aps=messaging.Aps(sound='default')))))
            out.append({'platform': d.get('platform'), 'ok': True, 'updated_at': d.get('updated_at')})
        except Exception as e:
            out.append({'platform': d.get('platform'), 'ok': False, 'error': f'{type(e).__name__}: {e}'[:300], 'updated_at': d.get('updated_at')})
    return {'server_ready': True, 'devices': out, 'device_errors': diag}


@app.post('/api/push/test-call')
async def push_test_call(u: dict = Depends(get_current_user)):
    # Rings my own phones after 10 seconds (time to lock the phone) and records what happened.
    async def run():
        await asyncio.sleep(10)
        report: list = []
        await push_call_ring_to_user(u['id'], 'test-' + uuid.uuid4().hex[:8], 'audio', 'skali', 'Skali test call', None, report)
        await db.call_tests.update_one({'user_id': u['id']}, {'$set': {
            'user_id': u['id'], 'report': report, 'at': datetime.now(timezone.utc).isoformat()}}, upsert=True)
    await db.call_tests.delete_one({'user_id': u['id']})
    asyncio.create_task(run())
    return {'ok': True, 'in_seconds': 10}


@app.get('/api/push/test-call')
async def push_test_call_result(u: dict = Depends(get_current_user)):
    d = await db.call_tests.find_one({'user_id': u['id']}, {'_id': 0, 'user_id': 0})
    return d or {'report': None}


@app.delete('/api/push/register/{token}')
async def push_unregister(token: str, u: dict = Depends(get_current_user)):
    await db.device_tokens.delete_one({'user_id': u['id'], 'token': token})
    return {'ok': True}



# ----------------------------- WebSocket (DM realtime) -----------------------------

@app.websocket('/api/ws/dm/{handle}')
async def ws_dm(ws: WebSocket, handle: str):
    token = ws.query_params.get('token')
    try:
        claims = decode_jwt(token) if token else None
        me_id = claims['sub']
    except Exception:
        await ws.close(code=1008); return
    other = await db.profiles.find_one({'handle': handle})
    if not other:
        await ws.close(code=1008); return
    room = dm_room(me_id, other['id'], other['id'] != me_id and await _dm_secret(dm_room(me_id, other['id'])))
    await manager.connect(room, ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(room, ws)
    except Exception:
        manager.disconnect(room, ws)


@app.websocket('/api/ws/group/{gid}')
async def ws_group(ws: WebSocket, gid: str):
    token = ws.query_params.get('token')
    try:
        claims = decode_jwt(token) if token else None
        me_id = claims['sub']
    except Exception:
        await ws.close(code=1008); return
    g = await db.groups.find_one({'id': gid})
    if not g or me_id not in g['members']:
        await ws.close(code=1008); return
    room = 'group:' + gid
    await manager.connect(room, ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(room, ws)
    except Exception:
        manager.disconnect(room, ws)


@app.websocket('/api/ws/user')
async def ws_user(ws: WebSocket):
    """Personal per-user channel, connected app-wide while signed in.
    Used to deliver incoming-call rings and other user-scoped events."""
    token = ws.query_params.get('token')
    try:
        claims = decode_jwt(token) if token else None
        me_id = claims['sub']
    except Exception:
        await ws.close(code=1008); return
    room = 'user:' + me_id
    await manager.connect(room, ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(room, ws)
    except Exception:
        manager.disconnect(room, ws)


# ----------------------------- Reporting & Admin -----------------------------

class ReportIn(BaseModel):
    target_type: str  # post | user | message
    target_id: str
    category: str
    note: Optional[str] = ''

class ActionIn(BaseModel):
    action: str  # dismiss | remove_content | warn_user | strike_user | uphold
    reason: Optional[str] = ''
    severe: Optional[bool] = False  # zero-tolerance (threats/violence/targeted harassment)

class StrikeIn(BaseModel):
    reason: str
    stage: Optional[str] = None  # soft | strike (auto-increments if 'strike')


async def require_admin(u: dict = Depends(get_current_user)) -> dict:
    if not is_admin_user(u):
        raise HTTPException(403, 'Admin access required')
    return u

async def require_mod(u: dict = Depends(get_current_user)) -> dict:
    """Content-moderation access: super_admin, co_admin OR moderator."""
    if is_admin_user(u) or effective_role(u) in MOD_ROLES:
        return u
    raise HTTPException(403, 'Moderator access required')


async def require_full_admin(u: dict = Depends(get_current_user)) -> dict:
    """Owner (super_admin) or Co-Admin only. Legacy is_admin accounts map to co_admin.
    Moderators and first_testers are explicitly excluded from this tier."""
    if effective_role(u) in FULL_ADMIN_ROLES:
        return u
    raise HTTPException(403, 'Owner or Co-Admin access required')


def is_full_admin(u: dict) -> bool:
    return effective_role(u) in FULL_ADMIN_ROLES


async def require_super(u: dict = Depends(get_current_user)) -> dict:
    if effective_role(u) == 'super_admin':
        return u
    raise HTTPException(403, 'Super admin access required')


@app.get('/api/admin/nsfw-resets')
async def admin_nsfw_resets(a: dict = Depends(require_full_admin)):
    return [r async for r in db.nsfw_reset_requests.find({'status': 'pending'}, {'_id': 0}).sort('created_at', -1).limit(200)]


@app.post('/api/admin/nsfw-resets/{handle}/reset')
async def admin_nsfw_reset(handle: str, a: dict = Depends(require_super)):
    """Super admin wipes a user's adult section code; they create a new one next visit."""
    prof = await db.profiles.find_one({'handle': handle.lstrip('#@')}, {'_id': 0})
    if not prof:
        raise HTTPException(404, 'User not found')
    await db.nsfw_pins.delete_one({'user_id': prof['id']})
    await db.nsfw_sessions.delete_many({'user_id': prof['id']})
    await db.nsfw_reset_requests.update_many({'user_id': prof['id'], 'status': 'pending'},
                                             {'$set': {'status': 'done', 'done_by': a['handle'], 'done_at': datetime.now(timezone.utc).isoformat()}})
    await add_activity(prof['id'], 'admin', a, 'reset your adult section code. Create a new one next time you open it.')
    await audit(a, 'nsfw_code_reset', prof['handle'], 'adult section code reset')
    return {'ok': True}


def _ban_guard(admin: dict):
    if not is_full_admin(admin):
        raise HTTPException(403, 'This would ban the account. Only a Co-admin or Super admin can ban.')


# --- In-memory fixed-window rate limiter (per key) ---
_RL_BUCKETS: dict[str, list] = {}

def _rate_limit(key: str, max_calls: int, window_s: int):
    now = time.time()
    q = _RL_BUCKETS.setdefault(key, [])
    cutoff = now - window_s
    while q and q[0] < cutoff:
        q.pop(0)
    if len(q) >= max_calls:
        raise HTTPException(429, 'Too many sensitive-access attempts. Please wait before trying again.')
    q.append(now)


def _verify_step_up(x_step_up: Optional[str]):
    """Validate the server-side step-up secret. Fail-closed: no configured hash => locked."""
    if not CSAM_STEPUP_SECRET_HASH:
        raise HTTPException(503, 'Sensitive-access step-up is not configured on this server.')
    provided = hashlib.sha256((x_step_up or '').encode()).hexdigest()
    if not x_step_up or not hmac.compare_digest(provided, CSAM_STEPUP_SECRET_HASH):
        raise HTTPException(403, 'Step-up verification failed. Provide the sensitive-access secret.')


async def sensitive_access_guard(u: dict = Depends(require_full_admin),
                                 x_step_up: Optional[str] = Header(None)) -> dict:
    """Gate for CSAM / DM-review / silent-investigation areas:
    owner+co-admin ONLY  +  server-side step-up secret  +  per-admin rate limit.
    Every downstream endpoint additionally writes an immutable audit entry."""
    _rate_limit(f'sensitive:{u["id"]}', max_calls=10, window_s=300)
    _verify_step_up(x_step_up)
    return u


AUDIT_LOGS = ('super_admin', 'co_admin', 'moderator')
RESTRICTED_AUDIT_PREFIXES = ('inv_', 'csam', 'nsfw_', 'view_dms', 'silent_', 'dm_access')
# Entries only their own author can see: investigation activity and a reviewer's own CSAM
# checks. Report outcomes and every other restricted entry stay visible to full admins.
PRIVATE_AUDIT_PREFIXES = ('inv_', 'csam_list_view', 'csam_vote')
CSAM_REVIEW_CATS = ('csam', 'underage')
CSAM_REVIEW_TAGS = {'flag_police': 'Flag to police', 'joint_review': 'Joint review', 'closed': 'Case closed'}
SYSTEM_ACTOR = {'id': 'system', 'handle': 'system'}
CSAM_DEADLINE_HOURS = 72          # a report not closed by two 'no' reviews is passed on at this mark
CSAM_WARN_HOURS = (24, 6)         # 'due soon' pushes to full admins


def csam_review_outcome(verdicts: list) -> Optional[str]:
    """Blind two-person review. Nothing is decided until two reviewers have voted:
    yes+yes -> flag to police, no+no -> case closed, one of each -> joint review."""
    if len(verdicts) < 2:
        return None
    yes = sum(1 for v in verdicts[:2] if v == 'yes')
    return 'flag_police' if yes == 2 else ('closed' if yes == 0 else 'joint_review')


def audit_log_of(prof: dict) -> str:
    """Which role-separated audit log a staff member writes to / owns."""
    r = effective_role(prof)
    return r if r in AUDIT_LOGS else 'co_admin'


async def audit(admin: dict, action: str, target: str, detail: str = '', log_role: Optional[str] = None,
                restricted: bool = False):
    """Append-only legal record. Each entry is hash-chained to the previous one so any
    later edit or deletion is detectable. No endpoint edits or deletes audit entries."""
    last = await db.audit.find_one({'hash': {'$exists': True}}, {'_id': 0, 'hash': 1}, sort=[('created_at', -1)])
    entry = {
        'id': str(uuid.uuid4()), 'admin_handle': admin['handle'], 'admin_id': admin['id'],
        'admin_role': effective_role(admin), 'action': action, 'target': target, 'detail': detail,
        'log_role': log_role or audit_log_of(admin),
        'restricted': bool(restricted) or action.startswith(RESTRICTED_AUDIT_PREFIXES),
        'created_at': datetime.now(timezone.utc).isoformat(),
        'prev_hash': (last or {}).get('hash', ''),
    }
    entry['hash'] = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
    await db.audit.insert_one(entry)

async def _resolve_target_user(target_type: str, target_id: str) -> Optional[dict]:
    if target_type == 'user':
        return await db.profiles.find_one({'$or': [{'id': target_id}, {'handle': target_id}]}, {'_id': 0})
    if target_type == 'post':
        p = await db.posts.find_one({'id': target_id})
        if p:
            return await db.profiles.find_one({'id': p['author_id']}, {'_id': 0})
    if target_type == 'message':
        m = await db.dms.find_one({'id': target_id})
        if m:
            return await db.profiles.find_one({'id': m['sender_id']}, {'_id': 0})
    return None

async def apply_upheld(prof: dict, category: str, admin: dict, reason: str = '', severe: bool = False):
    """Increment a user's upheld-report count and auto-apply the Creator Support ladder:
       1 reminder · 3 Creator-Safety flag · 5 = 7-day suspension + rules re-accept ·
       7 = 30-day suspension + final warning · 10 = permanent ban.
       Threats/violence/recurring targeted harassment (severe) OR csam/underage =
       automatic termination, no appeal."""
    now = datetime.now(timezone.utc)
    zero_tolerance = bool(severe) or category in ('csam', 'underage')
    count = prof.get('upheld_reports', 0) + 1
    upd = {'upheld_reports': count, 'last_upheld_at': now.isoformat(), 'last_reason': reason or category}

    if zero_tolerance or count >= 10:
        _ban_guard(admin)
    if zero_tolerance:
        upd.update({'banned': True, 'no_appeal': True, 'termination_reason': reason or category})
        await db.profiles.update_one({'id': prof['id']}, {'$set': upd})
        await add_activity(prof['id'], 'strike', admin, 'Account terminated (zero-tolerance) — no appeal.')
        await audit(admin, 'terminate_no_appeal', prof['handle'], reason or category)
        return {'upheld_reports': count, 'stage': 'terminated_no_appeal', 'banned': True}

    stage = f'upheld_{count}'
    msg = None
    if count == 1:
        msg = 'Please be mindful of your conduct. Continued violations may result in restrictions.'
    elif count == 3:
        upd['creator_safety_flag'] = True
        msg = 'A Creator Safety flag has been added to your account due to a history of upheld reports.'
    elif count == 5:
        upd['suspended_until'] = (now + timedelta(days=7)).isoformat()
        upd['rules_reaccept_required'] = True
        msg = '7-day suspension. You must re-accept the rules to continue. Further violations carry harsher penalties.'
    elif count == 7:
        upd['suspended_until'] = (now + timedelta(days=30)).isoformat()
        upd['final_warning'] = True
        msg = '30-day suspension. This is your final warning.'
    elif count >= 10:
        upd['banned'] = True
        stage = 'upheld_permanent_ban'
        msg = 'Your account has been permanently banned after repeated upheld reports.'

    await db.profiles.update_one({'id': prof['id']}, {'$set': upd})
    await add_activity(prof['id'], 'strike', admin, msg or f'Upheld report #{count} recorded.')
    await audit(admin, stage, prof['handle'], reason or category)
    return {'upheld_reports': count, 'stage': stage, 'message': msg}


async def apply_strike(prof: dict, reason: str, admin: dict, soft: bool = False):
    now = datetime.now(timezone.utc)
    if soft:
        await add_activity(prof['id'], 'soft_warning', admin, f'Soft warning: {reason}')
        await audit(admin, 'soft_warning', prof['handle'], reason)
        return {'strikes': prof.get('strikes', 0), 'stage': 'soft_warning'}
    strikes = prof.get('strikes', 0) + 1
    if strikes >= 3:
        _ban_guard(admin)
    upd = {'strikes': strikes, 'last_reason': reason}
    if strikes == 1:
        upd['suspended_until'] = (now + timedelta(hours=48)).isoformat(); stage = 'strike_1_48h'
    elif strikes == 2:
        upd['suspended_until'] = (now + timedelta(days=7)).isoformat(); stage = 'strike_2_7d'
    else:
        upd['banned'] = True; stage = 'strike_3_permanent'
    await db.profiles.update_one({'id': prof['id']}, {'$set': upd})
    await add_activity(prof['id'], 'strike', admin, f'{stage}: {reason}')
    await audit(admin, stage, prof['handle'], reason)
    return {'strikes': strikes, 'stage': stage}


@app.post('/api/report')
async def create_report(body: ReportIn, u: dict = Depends(get_current_user)):
    if body.category not in REPORT_CATEGORIES:
        raise HTTPException(400, 'Invalid category')
    if body.target_type not in REPORT_TARGET_TYPES:
        raise HTTPException(400, 'Invalid report target')
    target_user = await _resolve_target_user(body.target_type, body.target_id)
    if not target_user:
        raise HTTPException(404, 'Nothing to report')
    if target_user['id'] == u['id']:
        raise HTTPException(400, 'You cannot report yourself')
    if body.target_type == 'message':
        m = await db.dms.find_one({'id': body.target_id}, {'participants': 1})
        if u['id'] not in (m or {}).get('participants', []):
            raise HTTPException(403, 'You can only report messages sent to you')
    doc = {
        'id': str(uuid.uuid4()), 'target_type': body.target_type, 'target_id': body.target_id,
        'category': body.category, 'note': (body.note or '')[:500],
        'reporter_id': u['id'], 'reporter_handle': u['handle'], 'target_user_id': target_user['id'],
        'sensitive': body.category in SENSITIVE_REPORT_CATS, 'assigned': None,
        'status': 'open', 'created_at': datetime.now(timezone.utc).isoformat(),
    }
    await db.reports.insert_one(dict(doc))
    # CSAM / underage -> auto-quarantine content + separate queue (law-enforcement matter)
    if body.category in ('csam', 'underage'):
        await db.csam_reports.insert_one({**doc})
        if body.target_type == 'post':
            await db.posts.update_one({'id': body.target_id}, {'$set': {'quarantined': True}})
    return {'ok': True, 'id': doc['id']}


@app.get('/api/admin/stats')
async def admin_stats(a: dict = Depends(require_mod)):
    deleted = (await db.counters.find_one({'_id': 'deleted'}) or {}).get('n', 0)
    full = is_full_admin(a)
    rq = {'status': {'$in': ['open', 'assigned']}}
    if not full:
        rq['category'] = {'$nin': list(SENSITIVE_REPORT_CATS)}
    return {
        'role': effective_role(a),
        'users': await db.profiles.count_documents({}),
        'posts': await db.posts.count_documents({}),
        'open_reports': await db.reports.count_documents(rq),
        'csam_reports': await db.csam_reports.count_documents({}) if full else None,
        'suspended': await db.profiles.count_documents({'suspended_until': {'$exists': True}}),
        'banned': await db.profiles.count_documents({'banned': True}),
        'flagged': await db.profiles.count_documents({'flagged': True}),
        'watchlisted': await db.profiles.count_documents({'watchlisted': True}),
        'nsfw_open': await db.nsfw_queue.count_documents({'status': 'open'}) if full else None,
        'deleted': deleted,
    }


class PromoteBody(BaseModel):
    email: str


class PurgeBody(BaseModel):
    include_admin: bool = False


@app.post('/api/admin/promote')
async def admin_promote(body: PromoteBody, a: dict = Depends(require_super)):
    """Promote a user (by email) to admin."""
    email = (body.email or '').strip().lower()
    if not email:
        raise HTTPException(400, 'Email required')
    prof = await db.profiles.find_one({'email': {'$regex': f'^{re.escape(email)}$', '$options': 'i'}}, {'_id': 0})
    if not prof:
        raise HTTPException(404, 'No account with that email')
    await db.profiles.update_one({'id': prof['id']}, {'$set': {'is_admin': True, 'role': 'co_admin'}})
    await audit(a, 'promote_admin', prof['handle'], email)
    return {'ok': True, 'promoted': prof['handle']}


@app.post('/api/admin/purge-demo')
async def admin_purge_demo(body: PurgeBody, a: dict = Depends(require_super)):
    """Purge seeded demo accounts. Optionally include the seeded admin.
    Never deletes the admin performing the action."""
    targets = list(await db.profiles.find(
        {'handle': {'$in': ['alice', 'bob', 'teen']}}, {'_id': 0, 'id': 1, 'handle': 1}
    ).to_list(50))
    if body.include_admin:
        seeded = await db.profiles.find_one(
            {'$or': [{'handle': 'admin'}, {'email': 'admin@sandbox.skali'}]}, {'_id': 0, 'id': 1, 'handle': 1})
        if seeded:
            targets.append(seeded)
    purged = []
    for t in targets:
        if t['id'] == a['id']:
            continue  # never delete yourself
        await _purge_user(t['id'])
        purged.append(t['handle'])
    await incr_deleted(len(purged))
    await audit(a, 'purge_demo', ','.join(purged) or 'none', f'include_admin={body.include_admin}')
    return {'ok': True, 'purged': purged, 'count': len(purged)}


class AdminEmailBody(BaseModel):
    email: str


@app.get('/api/admin/admins')
async def admin_list_admins(a: dict = Depends(require_super)):
    """List current admins + any allowlisted emails that don't yet have an account."""
    admins = await db.profiles.find(
        {'is_admin': True},
        {'_id': 0, 'id': 1, 'handle': 1, 'display_name': 1, 'email': 1, 'avatar_url': 1}
    ).to_list(500)
    for x in admins:
        x['super'] = (x.get('email') or '').lower() in ADMIN_EMAILS
    have = {(x.get('email') or '').lower() for x in admins}
    allow = [d['email'] async for d in db.admin_allow.find({}, {'_id': 0, 'email': 1})]
    pending = sorted(e for e in allow if e not in have)
    return {'admins': admins, 'pending': pending}


@app.post('/api/admin/admins')
async def admin_add_admin(body: AdminEmailBody, a: dict = Depends(require_super)):
    """Add an email as admin. Promotes the account if it exists, otherwise
    allowlists the email so it becomes admin the moment they sign up."""
    email = (body.email or '').strip().lower()
    if '@' not in email or '.' not in email.split('@')[-1]:
        raise HTTPException(400, 'Enter a valid email')
    await db.admin_allow.update_one({'email': email}, {'$set': {'email': email}}, upsert=True)
    prof = await db.profiles.find_one({'email': {'$regex': f'^{re.escape(email)}$', '$options': 'i'}}, {'_id': 0})
    promoted = False
    if prof:
        await db.profiles.update_one({'id': prof['id']}, {'$set': {'is_admin': True, 'role': 'co_admin'}})
        promoted = True
    await audit(a, 'add_admin', email, 'promoted existing account' if promoted else 'allowlisted (no account yet)')
    return {'ok': True, 'email': email, 'promoted': promoted}


@app.post('/api/admin/admins/remove')
async def admin_remove_admin(body: AdminEmailBody, a: dict = Depends(require_super)):
    """Revoke admin from an email. Cannot remove env super-admins or yourself."""
    email = (body.email or '').strip().lower()
    if email in ADMIN_EMAILS:
        raise HTTPException(400, 'That is a protected super-admin and cannot be removed here')
    await db.admin_allow.delete_one({'email': email})
    prof = await db.profiles.find_one({'email': {'$regex': f'^{re.escape(email)}$', '$options': 'i'}}, {'_id': 0})
    if prof:
        if prof['id'] == a['id']:
            raise HTTPException(400, 'You cannot remove your own admin access')
        await db.profiles.update_one({'id': prof['id']}, {'$set': {'is_admin': False, 'role': 'user'}})
    await audit(a, 'remove_admin', email, '')
    return {'ok': True, 'email': email}


# ----------------------------- Staff role assignment -----------------------------

class RoleAssignBody(BaseModel):
    handle: str
    role: str

class RoleRemoveBody(BaseModel):
    handle: str


@app.get('/api/admin/roles')
async def admin_list_roles(a: dict = Depends(require_super)):
    """List everyone who holds a staff role (super_admin / co_admin / moderator / first_tester)."""
    out = []
    async for p in db.profiles.find({}, {'_id': 0}):
        r = effective_role(p)
        if r:
            out.append({'id': p['id'], 'handle': p['handle'], 'display_name': p['display_name'],
                        'avatar_url': p.get('avatar_url'), 'email': p.get('email'), 'role': r,
                        'account_type': acct_type(p),
                        'protected': (p.get('email') or '').lower() in ADMIN_EMAILS})
    order = {'super_admin': 0, 'co_admin': 1, 'moderator': 2, 'first_tester': 3}
    out.sort(key=lambda x: order.get(x['role'], 9))
    return out


@app.post('/api/admin/roles/assign')
async def admin_assign_role(body: RoleAssignBody, a: dict = Depends(require_super)):
    """Assign a staff role by @handle. Only super_admin may assign the co_admin role.
    super_admin itself is reserved for built-in owner emails and cannot be assigned here."""
    role = (body.role or '').strip()
    if role not in ROLES_ASSIGNABLE:
        raise HTTPException(400, 'Invalid role. Choose co_admin, moderator or first_tester')
    actor_role = effective_role(a)
    if role == 'co_admin' and actor_role != 'super_admin':
        raise HTTPException(403, 'Only a Super Admin can assign Co-Admins')
    handle = body.handle.strip().lstrip('#@')
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    if (prof.get('email') or '').lower() in ADMIN_EMAILS:
        raise HTTPException(400, 'That account is a protected Super Admin and cannot be changed')
    upd = {'role': role, 'account_type': 'verified', 'is_admin': role in FULL_ADMIN_ROLES}
    await db.profiles.update_one({'id': prof['id']}, {'$set': upd})
    await audit(a, 'assign_role', handle, f'role={role}')
    return {'ok': True, 'handle': handle, 'role': role}


@app.post('/api/admin/roles/remove')
async def admin_remove_role(body: RoleRemoveBody, a: dict = Depends(require_super)):
    """Remove a staff role by @handle. Only super_admin may remove a Co-Admin.
    Protected built-in Super Admins cannot be demoted."""
    handle = body.handle.strip().lstrip('#@')
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    if (prof.get('email') or '').lower() in ADMIN_EMAILS:
        raise HTTPException(400, 'That account is a protected Super Admin and cannot be demoted')
    current = effective_role(prof)
    if current == 'co_admin' and effective_role(a) != 'super_admin':
        raise HTTPException(403, 'Only a Super Admin can remove a Co-Admin')
    if prof['id'] == a['id']:
        raise HTTPException(400, 'You cannot remove your own role')
    await db.profiles.update_one({'id': prof['id']},
                                 {'$set': {'role': 'user', 'is_admin': False, 'account_type': 'free'}})
    await audit(a, 'remove_role', handle, f'was={current}')
    return {'ok': True, 'handle': handle}


# ----------------------------- Account tier (free / premium / verified) -----------------------------

class AccountTypeBody(BaseModel):
    account_type: str


@app.post('/api/admin/users/{handle}/account-type')
async def admin_set_account_type(handle: str, body: AccountTypeBody, a: dict = Depends(require_admin)):
    """Manually set a user's account tier. Billing isn't wired yet, so the owner sets
    premium/verified by hand. Valid values: free, premium, verified."""
    t = (body.account_type or '').strip().lower()
    if t not in ACCOUNT_TYPES:
        raise HTTPException(400, 'Invalid account type (free, premium or verified)')
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    await db.profiles.update_one({'id': prof['id']}, {'$set': {'account_type': t}})
    await audit(a, 'set_account_type', handle, f'account_type={t}')
    return {'ok': True, 'handle': handle, 'account_type': t}




@app.get('/api/admin/reports')
async def admin_reports(status: str = 'open', a: dict = Depends(require_mod)):
    q: dict = {} if status == 'all' else ({'status': {'$in': ['open', 'assigned']}} if status == 'open'
                                           else {'status': status})
    if status == 'mine':
        q = {'assigned.id': a['id'], 'status': {'$in': ['open', 'assigned']}}
    if not is_full_admin(a):
        q['category'] = {'$nin': list(SENSITIVE_REPORT_CATS)}
    mine: dict = {}
    if is_full_admin(a):
        async for v in db.csam_votes.find({'reviewer_id': a['id']}, {'_id': 0}):
            mine[v['report_id']] = v['verdict']
    out = []
    async for r in db.reports.find(q, {'_id': 0}).sort('created_at', -1).limit(100):
        target_user = await _resolve_target_user(r['target_type'], r['target_id'])
        preview = None
        if r['target_type'] == 'post':
            p = await db.posts.find_one({'id': r['target_id']}, {'_id': 0})
            preview = {'text': (p.get('text') if p else '(deleted)'), 'media_url': p.get('media_url') if p else None,
                       'tier': p.get('tier') if p else None, 'quarantined': p.get('quarantined') if p else None}
        elif r['target_type'] == 'message':
            m = await db.dms.find_one({'id': r['target_id']}, {'_id': 0})
            preview = {'text': (dec(m['content_enc']) if m and m.get('content_enc') else '(no text)') if m else '(deleted)',
                       'media_url': m.get('media_url') if m else None}
        out.append({**r, 'target_user': {'handle': target_user['handle'], 'display_name': target_user['display_name']} if target_user else None,
                    'preview': preview, 'my_review': mine.get(r['id'])})
    return out

async def _report_for(report_id: str, a: dict) -> dict:
    r = await db.reports.find_one({'id': report_id}, {'_id': 0})
    if not r or (r.get('category') in SENSITIVE_REPORT_CATS and not is_full_admin(a)):
        raise HTTPException(404, 'Report not found')
    return r


class AssignIn(BaseModel):
    assign: bool = True


@app.post('/api/admin/reports/{report_id}/assign')
async def admin_report_assign(report_id: str, body: AssignIn, a: dict = Depends(require_mod)):
    r = await _report_for(report_id, a)
    if r['status'] not in ('open', 'assigned'):
        raise HTTPException(400, 'This report is already resolved')
    cur = r.get('assigned') or {}
    if not body.assign and cur.get('id') not in (a['id'], None) and not is_full_admin(a):
        raise HTTPException(403, 'Only the assignee or a Co-admin can release this report')
    assigned = {'id': a['id'], 'handle': a['handle'], 'display_name': a.get('display_name'),
                'at': datetime.now(timezone.utc).isoformat()} if body.assign else None
    await db.reports.update_one({'id': report_id}, {'$set': {'assigned': assigned,
                                                             'status': 'assigned' if body.assign else 'open'}})
    target = await _resolve_target_user(r['target_type'], r['target_id'])
    detail = f'report {report_id[:8]} ({r["category"]})' + (f'; took over from #{cur["handle"]}' if body.assign and cur.get('handle') and cur.get('id') != a['id'] else '')
    await audit(a, 'report_assigned' if body.assign else 'report_released', (target or {}).get('handle', r['target_id']),
                detail, restricted=r.get('category') in SENSITIVE_REPORT_CATS)
    return {'ok': True, 'assigned': assigned}


@app.post('/api/admin/reports/{report_id}/action')
async def admin_action(report_id: str, body: ActionIn, a: dict = Depends(require_mod)):
    r = await _report_for(report_id, a)
    if r.get('category') in CSAM_REVIEW_CATS and not r.get('review_outcome'):
        raise HTTPException(409, 'This report needs two independent reviews (CSAM tab) before any action.')
    if body.severe and not is_full_admin(a):
        raise HTTPException(403, 'Only a Co-admin or Super admin can terminate an account')
    sens = r.get('category') in SENSITIVE_REPORT_CATS
    target = await _resolve_target_user(r['target_type'], r['target_id'])
    th = (target or {}).get('handle', r['target_id'])
    result = {'action': body.action}
    if body.action == 'dismiss':
        await db.reports.update_one({'id': report_id}, {'$set': {'status': 'dismissed'}})
        await audit(a, 'dismiss_report', report_id, body.reason or '', restricted=sens)
    elif body.action == 'remove_content':
        if r['target_type'] == 'post':
            await db.posts.update_one({'id': r['target_id']}, {'$set': {'quarantined': True}})
        await db.reports.update_one({'id': report_id}, {'$set': {'status': 'actioned'}})
        await audit(a, 'remove_content', r['target_id'], body.reason or '')
    elif body.action in ('warn_user', 'strike_user'):
        prof = await _resolve_target_user(r['target_type'], r['target_id'])
        if not prof:
            raise HTTPException(404, 'Target user not found')
        result.update(await apply_strike(prof, body.reason or r['category'], a, soft=(body.action == 'warn_user')))
        await db.reports.update_one({'id': report_id}, {'$set': {'status': 'actioned'}})
    elif body.action == 'uphold':
        prof = await _resolve_target_user(r['target_type'], r['target_id'])
        if not prof:
            raise HTTPException(404, 'Target user not found')
        result.update(await apply_upheld(prof, r['category'], a, body.reason or r['category'], severe=bool(body.severe)))
        await db.reports.update_one({'id': report_id}, {'$set': {'status': 'upheld'}})
    else:
        raise HTTPException(400, 'Unknown action')
    final = 'dismissed' if body.action == 'dismiss' else 'upheld'
    await db.reports.update_one({'id': report_id}, {'$set': {
        'resolution': final, 'resolved_by': a['handle'], 'resolved_at': datetime.now(timezone.utc).isoformat()}})
    await audit(a, f'report_resolved_{final}', th, f'report {report_id[:8]} ({r["category"]}) via {body.action}', restricted=sens)
    return {'ok': True, **result}

@app.get('/api/admin/csam')
async def admin_csam(a: dict = Depends(sensitive_access_guard)):
    try:
        await csam_deadline_sweep()
    except Exception as e:
        log.info(f'csam deadline sweep (list) failed: {e}')
    mine: dict = {}
    async for v in db.csam_votes.find({'reviewer_id': a['id']}, {'_id': 0}):
        mine[v['report_id']] = v['verdict']
    items = []
    async for r in db.csam_reports.find({}, {'_id': 0}).sort('created_at', -1).limit(500):
        oc = r.get('review_outcome')
        # Never include anyone else's vote, or whether a second reviewer has looked yet.
        r['review'] = {'status': oc or 'pending', 'tag': CSAM_REVIEW_TAGS.get(oc), 'my_vote': mine.get(r['id'])}
        r['deadline_at'] = _csam_deadline(r).isoformat()
        for k in ('warned_24h', 'warned_6h'):
            r.pop(k, None)
        items.append(r)
    # Most urgent first: open cases by soonest deadline, then everything else newest first.
    live = sorted([r for r in items if not r.get('escalated') and r['review']['status'] != 'closed'],
                  key=lambda r: r['deadline_at'])
    live_ids = {r['id'] for r in live}
    out = (live + [r for r in items if r['id'] not in live_ids])[:200]
    await audit(a, 'csam_list_view', 'csam_queue', f'viewed {len(out)} report(s)')
    return out

@app.get('/api/admin/users')
async def admin_users(q: str = '', a: dict = Depends(require_mod)):
    query = {}
    if q:
        query = {'$or': [{'handle': {'$regex': q, '$options': 'i'}}, {'display_name': {'$regex': q, '$options': 'i'}}]}
    out = []
    async for p in db.profiles.find(query, {'_id': 0}).sort('created_at', -1).limit(100):
        out.append({'id': p['id'], 'handle': p['handle'], 'display_name': p['display_name'],
                    'email': p.get('email'), 'account_type': acct_type(p),
                    'strikes': p.get('strikes', 0), 'suspended_until': p.get('suspended_until'),
                    'upheld_reports': p.get('upheld_reports', 0), 'creator_safety_flag': p.get('creator_safety_flag', False),
                    'no_appeal': p.get('no_appeal', False), 'final_warning': p.get('final_warning', False),
                    'banned': p.get('banned', False), 'is_admin': is_admin_user(p),
                    'flagged': p.get('flagged', False), 'flag_reason': p.get('flag_reason'),
                    'watchlisted': p.get('watchlisted', False), 'watch_reason': p.get('watch_reason'),
                    'is_creator': bool(p.get('creator_override')),
                    'account_nsfw': is_adult_account(p), 'creator_type': p.get('creator_type'),
                    'created_at': p.get('created_at')})
    return out

@app.post('/api/admin/users/{handle}/strike')
async def admin_strike(handle: str, body: StrikeIn, a: dict = Depends(require_mod)):
    prof = await db.profiles.find_one({'handle': handle}, {'_id': 0})
    if not prof:
        raise HTTPException(404, 'User not found')
    return {'ok': True, **await apply_strike(prof, body.reason, a, soft=(body.stage == 'soft'))}

@app.post('/api/admin/users/{handle}/unsuspend')
async def admin_unsuspend(handle: str, a: dict = Depends(require_full_admin)):
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    await db.profiles.update_one({'id': prof['id']}, {'$set': {'strikes': 0, 'banned': False},
                                                       '$unset': {'suspended_until': '', 'last_reason': ''}})
    await audit(a, 'unsuspend', handle, '')
    return {'ok': True}

@app.post('/api/admin/users/{handle}/clear-strikes')
async def admin_clear_strikes(handle: str, a: dict = Depends(require_full_admin)):
    """Rehabilitation / successful appeal: wipe strikes, upheld reports and safety flags.
    Intended for the '12 months of good behaviour' appeal. Super/Co-Admin only.
    Does NOT lift a zero-tolerance (no_appeal) termination."""
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    if prof.get('no_appeal'):
        raise HTTPException(403, 'This account was terminated under zero-tolerance and cannot be appealed.')
    await db.profiles.update_one({'id': prof['id']}, {
        '$set': {'strikes': 0, 'upheld_reports': 0, 'creator_safety_flag': False,
                 'final_warning': False, 'rules_reaccept_required': False, 'banned': False},
        '$unset': {'suspended_until': '', 'last_reason': ''}})
    await add_activity(prof['id'], 'strike', a, 'Your record has been cleared following review of good behaviour.')
    await audit(a, 'clear_strikes', handle, '')
    return {'ok': True}

# ----------------------------- Audit log (immutable, role-filtered) -----------------------------
# Full admins (super_admin / co_admin) see every entry EXCEPT other admins' private ones
# (investigations and individual CSAM checks, which only their author sees). Moderators see
# general actions only — never investigation, DM, CSAM or NSFW entries. No edit/delete endpoint.

def _moderator_audit_filter() -> dict:
    return {'restricted': {'$ne': True},
            'action': {'$not': re.compile('^(' + '|'.join(re.escape(x) for x in RESTRICTED_AUDIT_PREFIXES) + ')')}}


def _private_audit_filter(me_id: str) -> dict:
    return {'$or': [
        {'action': {'$not': re.compile('^(' + '|'.join(re.escape(x) for x in PRIVATE_AUDIT_PREFIXES) + ')')}},
        {'admin_id': me_id},
    ]}


AUDIT_ACCESS_HOURS = 24


async def _audit_grant(me_id: str, log_role: str) -> Optional[dict]:
    now = datetime.now(timezone.utc).isoformat()
    return await db.audit_access.find_one({'requester_id': me_id, 'log_role': log_role, 'status': 'approved',
                                           'expires_at': {'$gt': now}}, {'_id': 0})


@app.get('/api/admin/audit')
async def admin_audit(q: str = '', action: str = '', limit: int = 200, log: str = '', a: dict = Depends(require_mod)):
    full = is_full_admin(a)
    mine = audit_log_of(a)
    target = log.strip() or mine
    if target not in AUDIT_LOGS:
        raise HTTPException(400, 'Unknown audit log')
    if target != mine:
        grant = await _audit_grant(a['id'], target) if full else None
        if not grant:
            raise HTTPException(403, 'Request access to view this audit log')
    query: dict = _private_audit_filter(a['id']) if full else _moderator_audit_filter()
    query = {'$and': [query, {'log_role': target}]}
    conds = []
    if q.strip():
        rx = {'$regex': re.escape(q.strip().lstrip('#@')), '$options': 'i'}
        conds.append({'$or': [{'admin_handle': rx}, {'target': rx}, {'detail': rx}]})
    if action.strip():
        conds.append({'action': {'$regex': '^' + re.escape(action.strip()), '$options': 'i'}})
    if conds:
        query = {'$and': [query, *conds]} if query else {'$and': conds}
    out = []
    async for r in db.audit.find(query, {'_id': 0}).sort('created_at', -1).limit(max(1, min(limit, 500))):
        out.append(r)
    return {'scope': 'full' if full else 'general', 'log': target, 'my_log': mine, 'entries': out}


class AuditAccessIn(BaseModel):
    log_role: str


@app.get('/api/admin/audit/access')
async def audit_access_list(a: dict = Depends(require_mod)):
    mine = audit_log_of(a)
    now = datetime.now(timezone.utc).isoformat()
    incoming = [r async for r in db.audit_access.find({'log_role': mine, 'status': 'pending'}, {'_id': 0}).sort('created_at', -1)]
    outgoing = [r async for r in db.audit_access.find({'requester_id': a['id']}, {'_id': 0}).sort('created_at', -1).limit(50)]
    active = sorted({r['log_role'] for r in outgoing if r['status'] == 'approved' and r.get('expires_at', '') > now})
    return {'my_log': mine, 'can_request': is_full_admin(a), 'incoming': incoming, 'outgoing': outgoing, 'active': active}


@app.post('/api/admin/audit/access/request')
async def audit_access_request(body: AuditAccessIn, a: dict = Depends(require_full_admin)):
    mine = audit_log_of(a)
    if body.log_role not in AUDIT_LOGS or body.log_role == mine:
        raise HTTPException(400, 'Choose another role\'s audit log')
    if await _audit_grant(a['id'], body.log_role):
        return {'ok': True, 'status': 'approved'}
    existing = await db.audit_access.find_one({'requester_id': a['id'], 'log_role': body.log_role, 'status': 'pending'}, {'_id': 0})
    if existing:
        return {'ok': True, 'status': 'pending', 'id': existing['id']}
    doc = {'id': str(uuid.uuid4()), 'log_role': body.log_role, 'requester_id': a['id'], 'requester_handle': a['handle'],
           'requester_role': mine, 'status': 'pending', 'created_at': datetime.now(timezone.utc).isoformat()}
    await db.audit_access.insert_one(dict(doc))
    await audit(a, 'audit_access_request', body.log_role, f'#{a["handle"]} asked to view the {body.log_role} log')
    return {'ok': True, 'status': 'pending', 'id': doc['id']}


@app.post('/api/admin/audit/access/{req_id}/{decision}')
async def audit_access_decide(req_id: str, decision: str, a: dict = Depends(require_mod)):
    if decision not in ('approve', 'decline'):
        raise HTTPException(400, 'Invalid decision')
    r = await db.audit_access.find_one({'id': req_id}, {'_id': 0})
    if not r:
        raise HTTPException(404, 'Request not found')
    if r['log_role'] != audit_log_of(a):
        raise HTTPException(403, 'Only staff who own this audit log can decide')
    if r['status'] != 'pending':
        raise HTTPException(400, f'Request already {r["status"]}')
    now = datetime.now(timezone.utc)
    upd = {'status': 'approved' if decision == 'approve' else 'declined', 'decided_at': now.isoformat(),
           'decided_by': a['handle']}
    if decision == 'approve':
        upd['expires_at'] = (now + timedelta(hours=AUDIT_ACCESS_HOURS)).isoformat()
    await db.audit_access.update_one({'id': req_id}, {'$set': upd})
    await audit(a, f'audit_access_{upd["status"]}', r['requester_handle'],
                f'{r["log_role"]} log' + (f' for {AUDIT_ACCESS_HOURS}h' if decision == 'approve' else ''))
    return {'ok': True, 'status': upd['status']}


# ----------------------------- Admin: flag accounts & discreet DM review -----------------------------

class FlagIn(BaseModel):
    reason: Optional[str] = ''


@app.post('/api/admin/users/{handle}/flag')
async def admin_flag(handle: str, body: FlagIn, a: dict = Depends(require_mod)):
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    await db.profiles.update_one({'id': prof['id']}, {'$set': {
        'flagged': True, 'flag_reason': (body.reason or 'suspicious activity')[:300],
        'flagged_by': a['handle'], 'flagged_at': datetime.now(timezone.utc).isoformat()}})
    await audit(a, 'flag_user', handle, body.reason or 'suspicious activity')
    return {'ok': True, 'flagged': True}


@app.post('/api/admin/users/{handle}/unflag')
async def admin_unflag(handle: str, a: dict = Depends(require_mod)):
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    await db.profiles.update_one({'id': prof['id']},
                                 {'$set': {'flagged': False}, '$unset': {'flag_reason': '', 'flagged_by': '', 'flagged_at': ''}})
    await audit(a, 'unflag_user', handle, '')
    return {'ok': True, 'flagged': False}


# ----------------------------- Investigations (Feed + DMs, PIN-protected) -----------------------------
# Co-admins & Super admins only. Each sets a personal 6-digit PIN; unlocking returns a short-lived
# session token (X-Inv-Session). Every case is private to its owner; colleagues must request access
# per case. Every PIN attempt, search, FEED/DMS open and access decision is written to the audit log.

INV_SESSION_MIN = 30
INV_MAX_FAILS = 5
INV_LOCK_MIN = 15


class PinIn(BaseModel):
    pin: str


class HandleIn(BaseModel):
    handle: str


class RevokeIn(BaseModel):
    admin_id: str


def _valid_pin(pin: str) -> str:
    pin = (pin or '').strip()
    if not re.fullmatch(r'\d{6}', pin):
        raise HTTPException(400, 'PIN must be exactly 6 digits')
    return pin


@app.get('/api/admin/investigations/status')
async def inv_status(a: dict = Depends(require_full_admin)):
    rec = await db.inv_pins.find_one({'admin_id': a['id']}, {'_id': 0})
    now = datetime.now(timezone.utc).isoformat()
    locked = rec.get('locked_until') if rec and (rec.get('locked_until') or '') > now else None
    return {'has_pin': bool(rec and rec.get('hash')), 'locked_until': locked}


@app.post('/api/admin/investigations/pin')
async def inv_set_pin(body: PinIn, a: dict = Depends(require_full_admin)):
    pin = _valid_pin(body.pin)
    if await db.inv_pins.find_one({'admin_id': a['id'], 'hash': {'$exists': True}}):
        raise HTTPException(400, 'You already have a PIN. Ask the Super admin to reset it.')
    salt = secrets.token_hex(16)
    await db.inv_pins.update_one({'admin_id': a['id']}, {'$set': {
        'admin_id': a['id'], 'salt': salt, 'hash': _pw_hash(pin, salt), 'failed': 0,
        'created_at': datetime.now(timezone.utc).isoformat()}, '$unset': {'locked_until': ''}}, upsert=True)
    await audit(a, 'inv_pin_set', a['handle'], 'personal investigation PIN created', restricted=True)
    return {'ok': True}


@app.post('/api/admin/investigations/unlock')
async def inv_unlock(body: PinIn, a: dict = Depends(require_full_admin)):
    rec = await db.inv_pins.find_one({'admin_id': a['id']})
    if not rec or not rec.get('hash'):
        raise HTTPException(400, 'Set your PIN first')
    now = datetime.now(timezone.utc)
    if (rec.get('locked_until') or '') > now.isoformat():
        await audit(a, 'inv_pin_blocked', a['handle'], 'attempt while locked out', restricted=True)
        raise HTTPException(423, f'Investigations locked until {rec["locked_until"]}')
    pin = (body.pin or '').strip()
    if not hmac.compare_digest(_pw_hash(pin, rec['salt']), rec['hash']):
        fails = rec.get('failed', 0) + 1
        upd: dict = {'failed': fails}
        await audit(a, 'inv_pin_failed', a['handle'], f'wrong PIN (attempt {fails}/{INV_MAX_FAILS})', restricted=True)
        if fails >= INV_MAX_FAILS:
            upd = {'failed': 0, 'locked_until': (now + timedelta(minutes=INV_LOCK_MIN)).isoformat()}
            await audit(a, 'inv_lockout', a['handle'], f'locked for {INV_LOCK_MIN} min after {INV_MAX_FAILS} wrong PINs', restricted=True)
        await db.inv_pins.update_one({'admin_id': a['id']}, {'$set': upd})
        if fails >= INV_MAX_FAILS:
            raise HTTPException(423, f'Too many wrong PINs. Investigations locked for {INV_LOCK_MIN} minutes.')
        raise HTTPException(403, f'Wrong PIN. {INV_MAX_FAILS - fails} attempt(s) left.')
    token = secrets.token_urlsafe(32)
    expires = (now + timedelta(minutes=INV_SESSION_MIN)).isoformat()
    await db.inv_pins.update_one({'admin_id': a['id']}, {'$set': {'failed': 0}, '$unset': {'locked_until': ''}})
    await db.inv_sessions.insert_one({'token_hash': hashlib.sha256(token.encode()).hexdigest(),
                                      'admin_id': a['id'], 'expires_at': expires, 'created_at': now.isoformat()})
    await audit(a, 'inv_pin_success', a['handle'], 'investigation session opened', restricted=True)
    return {'token': token, 'expires_at': expires}


@app.post('/api/admin/investigations/pin/reset')
async def inv_reset_pin(body: HandleIn, a: dict = Depends(require_super)):
    target = await db.profiles.find_one({'handle': body.handle.strip().lstrip('#@')}, {'_id': 0})
    if not target:
        raise HTTPException(404, 'User not found')
    await db.inv_pins.delete_one({'admin_id': target['id']})
    await db.inv_sessions.delete_many({'admin_id': target['id']})
    await audit(a, 'inv_pin_reset', target['handle'], 'PIN reset by Super admin', restricted=True)
    return {'ok': True}


async def require_inv_session(a: dict = Depends(require_full_admin),
                              x_inv_session: Optional[str] = Header(None)) -> dict:
    if not x_inv_session:
        raise HTTPException(401, 'Enter your Investigations PIN')
    s = await db.inv_sessions.find_one({'token_hash': hashlib.sha256(x_inv_session.encode()).hexdigest(),
                                        'admin_id': a['id']})
    if not s or s['expires_at'] <= datetime.now(timezone.utc).isoformat():
        raise HTTPException(401, 'Investigation session expired. Enter your PIN again.')
    return a


@app.post('/api/admin/investigations/lock')
async def inv_lock(a: dict = Depends(require_full_admin), x_inv_session: Optional[str] = Header(None)):
    if x_inv_session:
        await db.inv_sessions.delete_one({'token_hash': hashlib.sha256(x_inv_session.encode()).hexdigest()})
    await audit(a, 'inv_session_closed', a['handle'], '', restricted=True)
    return {'ok': True}


def _case_access(case: dict, uid: str) -> bool:
    return case['owner_id'] == uid or any(g['admin_id'] == uid for g in case.get('grants', []))


async def _inv_subject(handle: str, a: dict) -> dict:
    prof = await db.profiles.find_one({'handle': (handle or '').strip().lstrip('#@')}, {'_id': 0})
    if not prof:
        raise HTTPException(404, 'User not found')
    if effective_role(prof) == 'super_admin' and effective_role(a) != 'super_admin':
        raise HTTPException(403, 'Only a Super admin can investigate a Super admin account')
    return prof


async def _case_view(case: Optional[dict], uid: str) -> Optional[dict]:
    if not case:
        return None
    req = await db.inv_requests.find_one({'case_id': case['id'], 'requester_id': uid}, {'_id': 0},
                                         sort=[('created_at', -1)])
    mine = case['owner_id'] == uid
    return {'id': case['id'], 'subject_handle': case['subject_handle'], 'subject_name': case.get('subject_name'),
            'owner_handle': case['owner_handle'], 'mine': mine, 'has_access': _case_access(case, uid),
            'reason': case.get('reason') if _case_access(case, uid) else None,
            'grants': case.get('grants', []) if mine else [],
            'request_status': req['status'] if req else None,
            'created_at': case['created_at'], 'last_opened_at': case.get('last_opened_at')}


@app.get('/api/admin/investigations/search')
async def inv_search(handle: str, a: dict = Depends(require_inv_session)):
    prof = await _inv_subject(handle, a)
    case = await db.inv_cases.find_one({'subject_id': prof['id'], 'status': 'open'}, {'_id': 0})
    await audit(a, 'inv_handle_search', prof['handle'], 'case exists' if case else 'no open case', restricted=True)
    return {'subject': {'handle': prof['handle'], 'display_name': prof['display_name'],
                        'avatar_url': prof.get('avatar_url'), 'account_type': acct_type(prof),
                        'flagged': bool(prof.get('flagged')), 'watchlisted': bool(prof.get('watchlisted')),
                        'banned': bool(prof.get('banned')), 'is_minor': bool(prof.get('is_minor'))},
            'case': await _case_view(case, a['id'])}


async def _open_case(prof: dict, a: dict, reason: str, kind: str) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    case = await db.inv_cases.find_one({'subject_id': prof['id'], 'status': 'open'}, {'_id': 0})
    if case and not _case_access(case, a['id']):
        await audit(a, f'inv_{kind}_denied', prof['handle'], f'case owned by #{case["owner_handle"]}', restricted=True)
        raise HTTPException(403, f'This person is in #{case["owner_handle"]}\'s private case list. Request access first.')
    if not case:
        case = {'id': str(uuid.uuid4()), 'owner_id': a['id'], 'owner_handle': a['handle'],
                'subject_id': prof['id'], 'subject_handle': prof['handle'], 'subject_name': prof['display_name'],
                'reason': (reason or '').strip()[:300], 'status': 'open', 'grants': [], 'created_at': now}
        await db.inv_cases.insert_one(dict(case))
        await audit(a, 'inv_case_opened', prof['handle'], case['reason'] or 'no reason given', restricted=True)
    await db.inv_cases.update_one({'id': case['id']}, {'$set': {'last_opened_at': now}})
    return case


@app.get('/api/admin/investigations/{handle}/feed')
async def inv_feed(handle: str, reason: str = '', a: dict = Depends(require_inv_session)):
    prof = await _inv_subject(handle, a)
    case = await _open_case(prof, a, reason, 'feed')
    posts = []
    async for p in db.posts.find({'author_id': prof['id']}, {'_id': 0}).sort('created_at', -1).limit(500):
        posts.append({'id': p['id'], 'tier': p.get('tier'), 'text': p.get('text', ''),
                      'media_url': p.get('media_url'), 'media_type': p.get('media_type'),
                      'nsfw': bool(p.get('nsfw')), 'quarantined': bool(p.get('quarantined')),
                      'ai_label': p.get('ai_label', 'none'), 'created_at': p.get('created_at')})
    tiers: dict = {}
    for p in posts:
        tiers[p['tier'] or 'unknown'] = tiers.get(p['tier'] or 'unknown', 0) + 1
    await audit(a, 'inv_feed_open', prof['handle'], f'case {case["id"][:8]}; {len(posts)} post(s) across {len(tiers)} tier(s)', restricted=True)
    return {'subject': {'handle': prof['handle'], 'display_name': prof['display_name']},
            'case_id': case['id'], 'tiers': tiers, 'posts': posts}


@app.get('/api/admin/investigations/{handle}/dms')
async def inv_dms(handle: str, reason: str = '', a: dict = Depends(require_inv_session)):
    prof = await _inv_subject(handle, a)
    case = await _open_case(prof, a, reason, 'dms')
    uid = prof['id']
    threads: dict = {}
    async for m in db.dms.find({'participants': uid}).sort('created_at', 1):
        peer = next((pid for pid in m['participants'] if pid != uid), uid)
        threads.setdefault(peer, []).append({
            'from_subject': m['sender_id'] == uid,
            'text': dec(m['content_enc']) if m.get('content_enc') else '',
            'media_url': m.get('media_url'), 'media_type': m.get('media_type'),
            'view_once': bool(m.get('view_once')), 'deleted': bool(m.get('deleted')),
            'secret': bool(m.get('secret')), 'created_at': m['created_at']})
    out = []
    for peer_id, msgs in threads.items():
        peer = await db.profiles.find_one({'id': peer_id}, {'_id': 0})
        out.append({'peer': {'handle': peer['handle'], 'display_name': peer['display_name']} if peer else {'handle': 'unknown', 'display_name': 'Unknown'},
                    'secret': any(x['secret'] for x in msgs) or await _dm_secret(dm_room(uid, peer_id)),
                    'messages': msgs})
    out.sort(key=lambda t: t['messages'][-1]['created_at'] if t['messages'] else '', reverse=True)
    await audit(a, 'inv_dms_open', prof['handle'], f'case {case["id"][:8]}; {len(out)} DM thread(s)', restricted=True)
    return {'subject': {'handle': prof['handle'], 'display_name': prof['display_name']},
            'case_id': case['id'], 'threads': out}


@app.get('/api/admin/investigations/cases')
async def inv_cases(a: dict = Depends(require_inv_session)):
    mine, shared = [], []
    async for c in db.inv_cases.find({'owner_id': a['id'], 'status': 'open'}, {'_id': 0}).sort('created_at', -1):
        mine.append(await _case_view(c, a['id']))
    async for c in db.inv_cases.find({'grants.admin_id': a['id'], 'status': 'open'}, {'_id': 0}).sort('created_at', -1):
        shared.append(await _case_view(c, a['id']))
    incoming = [r async for r in db.inv_requests.find({'owner_id': a['id'], 'status': 'pending'}, {'_id': 0}).sort('created_at', -1)]
    outgoing = [r async for r in db.inv_requests.find({'requester_id': a['id']}, {'_id': 0}).sort('created_at', -1).limit(50)]
    return {'mine': mine, 'shared': shared, 'incoming': incoming, 'outgoing': outgoing}


@app.post('/api/admin/investigations/cases/{case_id}/request')
async def inv_request_access(case_id: str, a: dict = Depends(require_inv_session)):
    case = await db.inv_cases.find_one({'id': case_id, 'status': 'open'}, {'_id': 0})
    if not case:
        raise HTTPException(404, 'Case not found')
    if _case_access(case, a['id']):
        return {'ok': True, 'status': 'approved'}
    existing = await db.inv_requests.find_one({'case_id': case_id, 'requester_id': a['id'], 'status': 'pending'}, {'_id': 0})
    if existing:
        return {'ok': True, 'status': 'pending', 'id': existing['id']}
    doc = {'id': str(uuid.uuid4()), 'case_id': case_id, 'subject_handle': case['subject_handle'],
           'owner_id': case['owner_id'], 'owner_handle': case['owner_handle'],
           'requester_id': a['id'], 'requester_handle': a['handle'], 'status': 'pending',
           'created_at': datetime.now(timezone.utc).isoformat()}
    await db.inv_requests.insert_one(dict(doc))
    await audit(a, 'inv_access_request', case['subject_handle'], f'asked #{case["owner_handle"]} for case {case_id[:8]}', restricted=True)
    return {'ok': True, 'status': 'pending', 'id': doc['id']}


@app.post('/api/admin/investigations/requests/{req_id}/{decision}')
async def inv_decide(req_id: str, decision: str, a: dict = Depends(require_inv_session)):
    if decision not in ('approve', 'decline'):
        raise HTTPException(400, 'Invalid decision')
    r = await db.inv_requests.find_one({'id': req_id}, {'_id': 0})
    if not r:
        raise HTTPException(404, 'Request not found')
    if r['owner_id'] != a['id']:
        raise HTTPException(403, 'Only the case owner can decide')
    if r['status'] != 'pending':
        raise HTTPException(400, f'Request already {r["status"]}')
    status = 'approved' if decision == 'approve' else 'declined'
    now = datetime.now(timezone.utc).isoformat()
    await db.inv_requests.update_one({'id': req_id}, {'$set': {'status': status, 'decided_at': now}})
    if status == 'approved':
        await db.inv_cases.update_one({'id': r['case_id']}, {'$push': {'grants': {
            'admin_id': r['requester_id'], 'handle': r['requester_handle'], 'at': now}}})
    await audit(a, f'inv_access_{status}', r['subject_handle'], f'#{r["requester_handle"]} · case {r["case_id"][:8]}', restricted=True)
    return {'ok': True, 'status': status}


@app.post('/api/admin/investigations/cases/{case_id}/revoke')
async def inv_revoke(case_id: str, body: RevokeIn, a: dict = Depends(require_inv_session)):
    case = await db.inv_cases.find_one({'id': case_id}, {'_id': 0})
    if not case or case['owner_id'] != a['id']:
        raise HTTPException(403, 'Only the case owner can revoke access')
    g = next((g for g in case.get('grants', []) if g['admin_id'] == body.admin_id), None)
    if not g:
        raise HTTPException(404, 'No such grant')
    await db.inv_cases.update_one({'id': case_id}, {'$pull': {'grants': {'admin_id': body.admin_id}}})
    await db.inv_requests.update_many({'case_id': case_id, 'requester_id': body.admin_id, 'status': 'approved'},
                                      {'$set': {'status': 'revoked'}})
    await audit(a, 'inv_access_revoked', case['subject_handle'], f'#{g["handle"]} · case {case_id[:8]}', restricted=True)
    return {'ok': True}


@app.post('/api/admin/investigations/cases/{case_id}/close')
async def inv_close(case_id: str, a: dict = Depends(require_inv_session)):
    case = await db.inv_cases.find_one({'id': case_id}, {'_id': 0})
    if not case or case['owner_id'] != a['id']:
        raise HTTPException(403, 'Only the case owner can close this case')
    await db.inv_cases.update_one({'id': case_id}, {'$set': {'status': 'closed', 'closed_at': datetime.now(timezone.utc).isoformat()}})
    await db.inv_requests.update_many({'case_id': case_id, 'status': 'pending'}, {'$set': {'status': 'declined'}})
    await audit(a, 'inv_case_closed', case['subject_handle'], f'case {case_id[:8]}', restricted=True)
    return {'ok': True}


# ----------------------------- Phase 6: Admin+ & Safety -----------------------------

class NoteIn(BaseModel):
    note: str

class WatchIn(BaseModel):
    reason: Optional[str] = ''

class NsfwResolve(BaseModel):
    action: str  # dismiss | remove


@app.get('/api/admin/nsfw')
async def admin_nsfw_queue(status: str = 'open', a: dict = Depends(require_full_admin)):
    """AI-flagged media awaiting review."""
    q = {} if status == 'all' else {'status': status}
    out = []
    async for r in db.nsfw_queue.find(q, {'_id': 0}).sort('created_at', -1).limit(200):
        out.append(r)
    return out


@app.post('/api/admin/nsfw/{item_id}/resolve')
async def admin_nsfw_resolve(item_id: str, body: NsfwResolve, a: dict = Depends(require_full_admin)):
    item = await db.nsfw_queue.find_one({'id': item_id})
    if not item:
        raise HTTPException(404, 'Item not found')
    action = (body.action or '').lower()
    if action not in ('dismiss', 'remove'):
        raise HTTPException(400, 'Invalid action')
    if action == 'remove':
        # Quarantine any posts that used this media URL.
        await db.posts.update_many({'media_url': item.get('signed_url')}, {'$set': {'quarantined': True}})
    await db.nsfw_queue.update_one({'id': item_id}, {'$set': {
        'status': 'removed' if action == 'remove' else 'dismissed',
        'resolved_by': a['handle'], 'resolved_at': datetime.now(timezone.utc).isoformat()}})
    await audit(a, f'nsfw_{action}', item.get('handle', ''), item.get('reason', ''))
    return {'ok': True, 'status': 'removed' if action == 'remove' else 'dismissed'}


@app.get('/api/admin/watchlist')
async def admin_watchlist(a: dict = Depends(require_mod)):
    out = []
    async for p in db.profiles.find({'watchlisted': True}, {'_id': 0}).sort('watched_at', -1).limit(200):
        out.append({'id': p['id'], 'handle': p['handle'], 'display_name': p['display_name'],
                    'avatar_url': p.get('avatar_url'), 'email': p.get('email'),
                    'watch_reason': p.get('watch_reason'), 'watched_by': p.get('watched_by'),
                    'watched_at': p.get('watched_at'), 'strikes': p.get('strikes', 0),
                    'flagged': p.get('flagged', False)})
    return out


@app.post('/api/admin/users/{handle}/watch')
async def admin_watch(handle: str, body: WatchIn, a: dict = Depends(require_mod)):
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    await db.profiles.update_one({'id': prof['id']}, {'$set': {
        'watchlisted': True, 'watch_reason': (body.reason or 'under review')[:300],
        'watched_by': a['handle'], 'watched_at': datetime.now(timezone.utc).isoformat()}})
    await audit(a, 'watch_user', handle, body.reason or '')
    return {'ok': True, 'watchlisted': True}


@app.post('/api/admin/users/{handle}/unwatch')
async def admin_unwatch(handle: str, a: dict = Depends(require_mod)):
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    await db.profiles.update_one({'id': prof['id']},
                                 {'$set': {'watchlisted': False}, '$unset': {'watch_reason': '', 'watched_by': '', 'watched_at': ''}})
    await audit(a, 'unwatch_user', handle, '')
    return {'ok': True, 'watchlisted': False}


@app.get('/api/admin/users/{handle}/notes')
async def admin_get_notes(handle: str, a: dict = Depends(require_mod)):
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    out = []
    async for n in db.admin_notes.find({'user_id': prof['id']}, {'_id': 0}).sort('created_at', -1).limit(200):
        out.append(n)
    return out


@app.post('/api/admin/users/{handle}/note')
async def admin_add_note(handle: str, body: NoteIn, a: dict = Depends(require_mod)):
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    note = (body.note or '').strip()
    if not note:
        raise HTTPException(400, 'Empty note')
    doc = {'id': str(uuid.uuid4()), 'user_id': prof['id'], 'handle': handle,
           'note': note[:2000], 'admin_handle': a['handle'],
           'created_at': datetime.now(timezone.utc).isoformat()}
    await db.admin_notes.insert_one(dict(doc))
    return {'id': doc['id'], 'note': doc['note'], 'admin_handle': doc['admin_handle'], 'created_at': doc['created_at']}


@app.post('/api/admin/csam/{report_id}/escalate')
async def admin_csam_escalate(report_id: str, a: dict = Depends(sensitive_access_guard)):
    """CEOP-style escalation: mark a CSAM report as escalated to authorities."""
    r = await db.csam_reports.find_one({'id': report_id})
    if not r:
        raise HTTPException(404, 'Report not found')
    if r.get('review_outcome') != 'flag_police':
        raise HTTPException(409, 'Escalation needs two matching "yes" reviews first.')
    await db.csam_reports.update_one({'id': report_id}, {'$set': {
        'escalated': True, 'ceop_ref': f"CEOP-{report_id[:8].upper()}",
        'escalated_by': a['handle'], 'escalated_at': datetime.now(timezone.utc).isoformat()}})
    await audit(a, 'csam_escalate_ceop', r.get('target_id', ''), report_id)
    return {'ok': True, 'escalated': True, 'ceop_ref': f"CEOP-{report_id[:8].upper()}"}


@app.post('/api/admin/csam/{report_id}/resolve')
async def admin_csam_resolve(report_id: str, a: dict = Depends(sensitive_access_guard)):
    r = await db.csam_reports.find_one({'id': report_id})
    if not r:
        raise HTTPException(404, 'Report not found')
    if not r.get('review_outcome'):
        raise HTTPException(409, 'This report needs two independent reviews first.')
    await db.csam_reports.update_one({'id': report_id}, {'$set': {
        'status': 'resolved', 'resolved_by': a['handle'],
        'resolved_at': datetime.now(timezone.utc).isoformat()}})
    await audit(a, 'csam_resolve', r.get('target_id', ''), report_id)
    return {'ok': True, 'status': 'resolved'}


class CsamVoteIn(BaseModel):
    verdict: str  # 'yes' = this is CSAM, 'no' = it is not


@app.post('/api/admin/csam/{report_id}/vote')
async def admin_csam_vote(report_id: str, body: CsamVoteIn, a: dict = Depends(sensitive_access_guard)):
    """Blind two-person verification of a CSAM / underage report.
    Each reviewer votes once and cannot see the other's vote (or whether it exists). The outcome is
    only set when the second vote lands: yes+yes -> flag to police, one each -> joint review,
    no+no -> case closed. Each vote is written to the voter's own private audit log."""
    verdict = (body.verdict or '').strip().lower()
    if verdict not in ('yes', 'no'):
        raise HTTPException(400, "Verdict must be 'yes' or 'no'")
    await csam_deadline_sweep()  # a report already past 72h is passed on, not voted on
    r = await db.csam_reports.find_one({'id': report_id})
    if not r:
        raise HTTPException(404, 'Report not found')
    if r.get('review_outcome'):
        raise HTTPException(409, 'This report has already been reviewed')
    if await db.csam_votes.find_one({'report_id': report_id, 'reviewer_id': a['id']}):
        raise HTTPException(409, 'You have already reviewed this report')
    now = datetime.now(timezone.utc).isoformat()
    await db.csam_votes.insert_one({
        'id': str(uuid.uuid4()), 'report_id': report_id, 'reviewer_id': a['id'],
        'reviewer_handle': a['handle'], 'verdict': verdict, 'created_at': now})
    await audit(a, 'csam_vote', r.get('target_id', ''), f'report {report_id[:8]} · verdict {verdict}', restricted=True)

    verdicts = []
    async for v in db.csam_votes.find({'report_id': report_id}, {'_id': 0}).sort('created_at', 1).limit(2):
        verdicts.append(v['verdict'])
    outcome = csam_review_outcome(verdicts)
    if not outcome:
        return {'ok': True, 'my_vote': verdict, 'status': 'pending'}

    tag = CSAM_REVIEW_TAGS[outcome]
    patch = {'review_outcome': outcome, 'review_tag': tag, 'review_at': now, 'status': outcome}
    res = await db.csam_reports.update_one({'id': report_id, 'review_outcome': {'$exists': False}}, {'$set': patch})
    if res.modified_count:
        await db.reports.update_one({'id': report_id}, {'$set': patch})
        await audit(SYSTEM_ACTOR, 'csam_review_outcome', r.get('target_id', ''),
                    f'report {report_id[:8]} · {tag}', restricted=True)
    return {'ok': True, 'my_vote': verdict, 'status': outcome, 'tag': tag}


# ---- 72-hour legal deadline -------------------------------------------------------------
def _csam_deadline(r: dict) -> datetime:
    try:
        created = datetime.fromisoformat(r['created_at'])
    except Exception:
        created = datetime.now(timezone.utc)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return created + timedelta(hours=CSAM_DEADLINE_HOURS)


async def _full_admin_ids() -> list:
    q = {'$or': [{'role': {'$in': list(FULL_ADMIN_ROLES)}}, {'is_admin': True},
                 {'email': {'$in': list(ADMIN_EMAILS)}}]}
    return [p['id'] async for p in db.profiles.find(q, {'_id': 0}) if is_full_admin(p)]


async def _push_full_admins(title: str, body: str):
    # Deliberately generic: no names, handles or content on a lock screen.
    for uid in await _full_admin_ids():
        await push_to_user(uid, title, body, {'type': 'csam_deadline'})


async def csam_deadline_sweep() -> int:
    """Anything not closed by two 'no' reviews and not yet passed on, once 72 hours old, is
    passed on regardless of review state (none / one vote / joint review / flagged-but-unsent).
    Also sends 'due soon' pushes at 24h and 6h. Safe to call often and from several places."""
    now = datetime.now(timezone.utc)
    passed = 0
    async for r in db.csam_reports.find({'escalated': {'$ne': True}, 'review_outcome': {'$ne': 'closed'}}, {'_id': 0}):
        left = _csam_deadline(r) - now
        rid = r['id']
        if left > timedelta(0):
            due = [h for h in sorted(CSAM_WARN_HOURS) if left <= timedelta(hours=h)]
            if due and not r.get(f'warned_{due[0]}h'):
                claim = await db.csam_reports.update_one(
                    {'id': rid, f'warned_{due[0]}h': {'$ne': True}},
                    {'$set': {f'warned_{h}h': True for h in CSAM_WARN_HOURS if h >= due[0]}})
                if claim.modified_count:
                    await _push_full_admins('Review deadline', f'A report is due in under {due[0]} hours.')
            continue
        now_iso = now.isoformat()
        patch = {'review_outcome': 'flag_police', 'review_tag': CSAM_REVIEW_TAGS['flag_police'],
                 'status': 'flag_police', 'review_at': r.get('review_at') or now_iso,
                 'escalated': True, 'ceop_ref': f'CEOP-{rid[:8].upper()}',
                 'escalated_by': 'system (72-hour deadline)', 'escalated_at': now_iso,
                 'auto_escalated': True, 'outcome_before_deadline': r.get('review_outcome') or 'pending'}
        res = await db.csam_reports.update_one(
            {'id': rid, 'escalated': {'$ne': True}, 'review_outcome': {'$ne': 'closed'}}, {'$set': patch})
        if res.modified_count:
            await db.reports.update_one({'id': rid}, {'$set': {
                k: patch[k] for k in ('review_outcome', 'review_tag', 'status', 'review_at', 'auto_escalated')}})
            await audit(SYSTEM_ACTOR, 'csam_deadline_escalation', r.get('target_id', ''),
                        f'report {rid[:8]} · passed on at the {CSAM_DEADLINE_HOURS}-hour deadline (review not complete)',
                        restricted=True)
            await _push_full_admins('Report passed on', 'A report was passed on automatically at the 72-hour deadline.')
            passed += 1
    return passed


@app.on_event('startup')
async def _start_csam_deadline_worker():
    asyncio.create_task(_csam_deadline_worker())


async def _csam_deadline_worker():
    while True:
        try:
            await csam_deadline_sweep()
        except Exception as e:
            log.info(f'csam deadline worker error: {e}')
        await asyncio.sleep(60)


# ═══════════════════════════════════════════════════════════════════════════
# BLOCK 2 — Verification spine (identity + age)  ·  gates ALL monetisation
# ═══════════════════════════════════════════════════════════════════════════
# We store STATUS ONLY, never raw identity documents. Providers (Yoti / OneID)
# run server-side and confirm results via SIGNED webhooks. Fail-closed: an
# unset provider secret means that provider's webhook is rejected, and an
# unverified user has monetisation_enabled = False and cannot see adult content.

YOTI_WEBHOOK_SECRET = os.environ.get('YOTI_WEBHOOK_SECRET', '')
ONEID_WEBHOOK_SECRET = os.environ.get('ONEID_WEBHOOK_SECRET', '')

VERIFY_TYPES = {'identity', 'age'}
VERIFY_PROVIDERS = {'yoti', 'oneid'}
VERIFY_STATUSES = {'unverified', 'pending', 'verified', 'failed'}


def _blank_verification() -> dict:
    return {
        'identity': {'status': 'unverified', 'provider': None, 'at': None},
        'age': {'status': 'unverified', 'provider': None, 'region': None, 'at': None},
    }


def verification_view(prof: dict) -> dict:
    """Normalised verification block for API responses (status only — no documents)."""
    v = (prof or {}).get('verification') or {}
    base = _blank_verification()
    ident = {**base['identity'], **(v.get('identity') or {})}
    age = {**base['age'], **(v.get('age') or {})}
    return {'identity': ident, 'age': age}


def is_identity_verified(prof: dict) -> bool:
    return (((prof or {}).get('verification') or {}).get('identity') or {}).get('status') == 'verified'


def is_age_verified_adult(prof: dict) -> bool:
    """True only when the account is an age-verified ADULT. Minors are always False.
    Used as the fail-closed gate for all NSFW viewing / selection / discovery."""
    if not prof or prof.get('is_minor'):
        return False
    return (((prof.get('verification') or {}).get('age')) or {}).get('status') == 'verified'


def monetisation_ok(prof: dict) -> bool:
    """Creator tools unlock only when BOTH identity AND age are verified (adult).
    A manual `creator_override` (granted by an admin from the Creators panel) also
    unlocks creator tools — used before Yoti/Stripe are wired up."""
    if bool(prof) and prof.get('creator_override'):
        return True
    return bool(prof) and is_identity_verified(prof) and is_age_verified_adult(prof)


async def require_monetisation(u: dict = Depends(get_current_user)) -> dict:
    """Dependency for creator/monetisation endpoints. Fail-closed."""
    if not monetisation_ok(u):
        raise HTTPException(403, 'Monetisation is locked. Verify your identity and age to unlock creator tools.')
    return u


async def require_creator(u: dict = Depends(get_current_user)) -> dict:
    """Lightweight gate for creator-account SETUP (any account may become a creator).
    Actually selling / receiving money is still gated separately by monetisation_ok."""
    if not u.get('is_creator'):
        raise HTTPException(403, 'Turn on your creator account first.')
    return u


class CreatorEnable(BaseModel):
    enabled: Optional[bool] = None
    creator_type: Optional[str] = None


def _health_settings(prof: dict) -> dict:
    """Creator Health is OPTIONAL and separate from monetisation. Creators can hide the
    metrics and stop/restart collection at any time, without penalty."""
    h = (prof or {}).get('health') or {}
    return {
        'collection_enabled': h.get('collection_enabled', True),
        'hidden': bool(h.get('hidden', False)),
    }


async def _creator_status(prof: dict) -> dict:
    offers = prof.get('offers') or _default_offers()
    return {
        'is_creator': bool(prof.get('is_creator')),
        'creator_type': prof.get('creator_type'),
        'creator_types': sorted(CREATOR_TYPES),
        'account_nsfw': account_is_nsfw(prof),
        # Whether the creator can actually SELL / receive money yet (verified adult).
        'can_sell': monetisation_ok(prof),
        'monetisation_enabled': monetisation_ok(prof),
        'verification': verification_view(prof),
        'is_minor': bool(prof.get('is_minor')),
        'is_age_verified_adult': is_age_verified_adult(prof),
        'inner_circle_min': INNER_CIRCLE_MIN,
        'inner_circle_max': INNER_CIRCLE_MAX,
        'inner_circle_price': creator_inner_price(prof),
        'inner_circle_enabled': offers.get('inner_circle_enabled', True),
        'accepts_tips': offers.get('accepts_tips', True),
        'health': _health_settings(prof),
    }


@app.get('/api/creator/me')
async def creator_me(u: dict = Depends(get_current_user)):
    """Creator-account status for the signed-in user (drives the Creator Hub UI)."""
    prof = await db.profiles.find_one({'id': u['id']}, {'_id': 0})
    return await _creator_status(prof)


@app.post('/api/creator/enable')
async def creator_enable(body: CreatorEnable, u: dict = Depends(get_current_user)):
    """Any account can switch on a creator account and pick a category. Choosing the
    'adult' category requires an age-verified adult. Selling still needs full verification."""
    upd = {}
    if body.enabled is not None:
        upd['is_creator'] = bool(body.enabled)
    if body.creator_type is not None:
        ct = (body.creator_type or '').strip().lower()
        if ct not in CREATOR_TYPES:
            raise HTTPException(400, 'Invalid creator type')
        if ct == 'adult' and not is_age_verified_adult(u):
            raise HTTPException(403, 'Verify your age (18+) before choosing the Adult creator category.')
        upd['creator_type'] = ct
    if not upd:
        raise HTTPException(400, 'Nothing to update')
    await db.profiles.update_one({'id': u['id']}, {'$set': upd})
    prof = await db.profiles.find_one({'id': u['id']}, {'_id': 0})
    return await _creator_status(prof)


class VerificationStart(BaseModel):
    type: str       # identity | age
    provider: str   # yoti | oneid


@app.post('/api/verification/start')
async def verification_start(body: VerificationStart, u: dict = Depends(get_current_user)):
    """Begin an identity or age verification. Creates a provider session and marks the
    relevant status 'pending'. The real provider redirect/SDK handshake happens client-side;
    the authoritative result arrives later via the provider's SIGNED webhook.
    NOTE: minors can never age-verify as adults — the hardcoded minor block stays on top."""
    vtype = (body.type or '').strip().lower()
    provider = (body.provider or '').strip().lower()
    if vtype not in VERIFY_TYPES:
        raise HTTPException(400, 'Invalid verification type (identity | age)')
    if provider not in VERIFY_PROVIDERS:
        raise HTTPException(400, 'Invalid provider (yoti | oneid)')
    session_id = str(uuid.uuid4())
    await db.verification_sessions.insert_one({
        'id': session_id, 'user_id': u['id'], 'type': vtype, 'provider': provider,
        'status': 'pending', 'created_at': datetime.now(timezone.utc).isoformat()})
    v = verification_view(u)
    v[vtype]['status'] = 'pending'
    v[vtype]['provider'] = provider
    await db.profiles.update_one({'id': u['id']}, {'$set': {'verification': v}})
    # In production this returns the provider's hosted-flow URL / SDK token. Stubbed here.
    return {'session_id': session_id, 'type': vtype, 'provider': provider, 'status': 'pending',
            'redirect_url': f'https://verify.skaliapp.com/{provider}/{vtype}?session={session_id}'}


@app.get('/api/verification/status')
async def verification_status(u: dict = Depends(get_current_user)):
    prof = await db.profiles.find_one({'id': u['id']}, {'_id': 0})
    return {'verification': verification_view(prof),
            'monetisation_enabled': monetisation_ok(prof),
            'is_minor': bool(prof.get('is_minor'))}


def _verify_hmac(secret: str, raw: bytes, signature: Optional[str]) -> bool:
    """Constant-time HMAC-SHA256 check. Fail-closed: no secret or no signature => reject."""
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    sig = signature.strip().lower()
    if sig.startswith('sha256='):
        sig = sig[7:]
    return hmac.compare_digest(expected, sig)


async def _apply_verification_result(user_id: str, vtype: str, status: str,
                                     provider: str, region: Optional[str] = None):
    """Write STATUS ONLY to the profile. Never stores identity documents.
    Respects the hardcoded minor block: a minor can never become age-verified adult."""
    prof = await db.profiles.find_one({'id': user_id})
    if not prof:
        raise HTTPException(404, 'Unknown subject')
    v = verification_view(prof)
    now = datetime.now(timezone.utc).isoformat()
    if vtype == 'age':
        if prof.get('is_minor') and status == 'verified':
            status = 'failed'  # hardcoded child-safety wall stays on top
        v['age'] = {'status': status, 'provider': provider, 'region': region, 'at': now}
    else:
        v['identity'] = {'status': status, 'provider': provider, 'at': now}
    upd = {'verification': v}
    # Recompute the monetisation gate from the fresh verification block.
    merged = {**prof, 'verification': v}
    upd['monetisation_enabled'] = monetisation_ok(merged)
    await db.profiles.update_one({'id': user_id}, {'$set': upd})
    await db.verification_sessions.update_many(
        {'user_id': user_id, 'type': vtype, 'status': 'pending'},
        {'$set': {'status': status, 'resolved_at': now}})


async def _handle_verification_webhook(request_body: bytes, payload: dict, provider: str):
    """Shared webhook logic for Yoti/OneID. Expected JSON (status only):
    {user_id, type: 'identity'|'age', status: 'verified'|'failed'|'pending', region?}."""
    user_id = payload.get('user_id') or payload.get('subject_id')
    vtype = (payload.get('type') or '').strip().lower()
    status = (payload.get('status') or '').strip().lower()
    region = payload.get('region')
    if vtype not in VERIFY_TYPES or status not in VERIFY_STATUSES or not user_id:
        raise HTTPException(400, 'Malformed verification payload')
    await _apply_verification_result(user_id, vtype, status, provider, region)
    return {'ok': True, 'user_id': user_id, 'type': vtype, 'status': status}


@app.post('/api/webhooks/yoti')
async def yoti_webhook(request: Request):
    raw = await request.body()
    sig = request.headers.get('X-Yoti-Signature') or request.headers.get('x-yoti-signature')
    if not _verify_hmac(YOTI_WEBHOOK_SECRET, raw, sig):
        raise HTTPException(401, 'Invalid or missing webhook signature')
    import json as _json
    try:
        payload = _json.loads(raw.decode() or '{}')
    except Exception:
        raise HTTPException(400, 'Invalid JSON')
    return await _handle_verification_webhook(raw, payload, 'yoti')


@app.post('/api/webhooks/oneid')
async def oneid_webhook(request: Request):
    raw = await request.body()
    sig = request.headers.get('X-OneID-Signature') or request.headers.get('x-oneid-signature')
    if not _verify_hmac(ONEID_WEBHOOK_SECRET, raw, sig):
        raise HTTPException(401, 'Invalid or missing webhook signature')
    import json as _json
    try:
        payload = _json.loads(raw.decode() or '{}')
    except Exception:
        raise HTTPException(400, 'Invalid JSON')
    return await _handle_verification_webhook(raw, payload, 'oneid')



# ═══════════════════════════════════════════════════════════════════════════
# BLOCK 3 — Payments + entitlements (multi-PSP, account-level routing)
# ═══════════════════════════════════════════════════════════════════════════
# Skali is Merchant-of-Record. All purchases happen off-app on skaliapp.com; the
# app only READS entitlements. Account-level PSP routing: any NSFW anywhere on an
# account routes 100% of that account's money through CCBill (fallback Segpay/
# Paxum); fully-SFW accounts use Stripe/Xsolla. Never per-transaction splitting.
#
# Money waterfall (exact): prices are VAT-INCLUSIVE.
#   1) VAT carved out first        -> net_ex_vat = gross / (1 + vat_rate)
#   2) Skali fee on NET ex-VAT     -> 10% subs/inner-circle, 7.5% tips
#   3) PSP fee borne by CREATOR    -> psp_fee = psp_rate * gross
#   creator_net = net_ex_vat - skali_fee - psp_fee   (Premium sub = 100% Skali)
# Advertise "90% of net, less processing." Skali is positive-margin on every tier.

STRIPE_WEBHOOK_SECRET = os.environ.get('STRIPE_WEBHOOK_SECRET', '')
XSOLLA_WEBHOOK_SECRET = os.environ.get('XSOLLA_WEBHOOK_SECRET', '')
CCBILL_WEBHOOK_SECRET = os.environ.get('CCBILL_WEBHOOK_SECRET', '')

# Skali platform fee rates (charged on NET ex-VAT).
SKALI_FEE_RATES = {'premium': 1.0, 'inner_circle': 0.10, 'tip': 0.075, 'shop': 0.10}
# Approximate PSP processing rates (fraction of gross, borne by the creator).
PSP_RATES = {'stripe': 0.029, 'xsolla': 0.05, 'ccbill': 0.109, 'segpay': 0.109, 'paxum': 0.05}
# Paid Inner Circle price caps (monthly, GBP, VAT-inclusive).
INNER_CIRCLE_TIERS = {1: 15.0, 2: 30.0, 3: 50.0}
# Inner Circle is now a SINGLE creator-set monthly price (GBP, VAT-inclusive), £10-£50.
INNER_CIRCLE_MIN = 10.0
INNER_CIRCLE_MAX = 50.0
INNER_CIRCLE_DEFAULT = 15.0
# Creator categories a creator picks for their account.
CREATOR_TYPES = {'gaming', 'adult', 'music', 'influencer', 'art', 'fitness', 'education', 'other'}
CHARGEBACK_FLAG_THRESHOLD = 3  # repeat offenders auto-flagged for review


def clamp_inner_price(p) -> float:
    """Clamp any proposed Inner Circle price into the allowed £10-£50 band."""
    try:
        p = round(float(p), 2)
    except Exception:
        p = INNER_CIRCLE_DEFAULT
    return round(min(max(p, INNER_CIRCLE_MIN), INNER_CIRCLE_MAX), 2)


def creator_inner_price(prof: dict) -> float:
    """The single monthly Inner Circle price this creator charges (£10-£50)."""
    offers = (prof or {}).get('offers') or {}
    p = offers.get('inner_circle_price')
    if p is None:
        tiers = offers.get('inner_circle_tiers') or []
        p = tiers[0].get('price') if tiers else INNER_CIRCLE_DEFAULT
    return clamp_inner_price(p)


def account_is_nsfw(prof: dict) -> bool:
    return bool((prof or {}).get('account_nsfw'))


def route_psp(prof: dict) -> str:
    """Resolve the single processor for this creator's account by NSFW flag.
    NSFW anywhere on the account -> CCBill (adult-friendly). Otherwise Stripe."""
    return 'ccbill' if account_is_nsfw(prof) else 'stripe'


def compute_waterfall(gross: float, vat_rate: float, product: str, psp: str) -> dict:
    """Exact money waterfall. gross is VAT-INCLUSIVE. Returns a rounded breakdown."""
    gross = round(float(gross), 2)
    vat_rate = max(0.0, float(vat_rate))
    net_ex_vat = gross / (1 + vat_rate)
    vat = gross - net_ex_vat
    skali_fee = SKALI_FEE_RATES.get(product, 0.10) * net_ex_vat
    psp_fee = PSP_RATES.get(psp, 0.03) * gross
    if product == 'premium':
        # Premium is Skali's own product (100% Skali). No creator payout.
        skali_fee = net_ex_vat
        creator_net = 0.0
    else:
        creator_net = net_ex_vat - skali_fee - psp_fee
    r = lambda x: round(x + 1e-9, 2)
    return {'gross': r(gross), 'vat': r(vat), 'vat_rate': vat_rate,
            'net_ex_vat': r(net_ex_vat), 'skali_fee': r(skali_fee),
            'psp_fee': r(psp_fee), 'creator_net': r(max(0.0, creator_net)),
            'skali_margin': r(skali_fee)}


async def _record_transaction(**kw) -> dict:
    doc = {'id': str(uuid.uuid4()), 'status': 'settled',
           'created_at': datetime.now(timezone.utc).isoformat(), **kw}
    await db.transactions.insert_one(dict(doc))
    return doc


async def _grant_entitlement(user_id: str, etype: str, tier, psp: str,
                             creator_id: Optional[str], period_days: int = 30) -> dict:
    """Idempotent-ish upsert of an active entitlement the app reads."""
    now = datetime.now(timezone.utc)
    period_end = (now + timedelta(days=period_days)).isoformat() if period_days else None
    key = {'user_id': user_id, 'type': etype, 'creator_id': creator_id}
    doc = {**key, 'tier': tier, 'source_psp': psp, 'status': 'active',
           'period_end': period_end, 'updated_at': now.isoformat()}
    await db.entitlements.update_one(key, {'$set': doc,
        '$setOnInsert': {'id': str(uuid.uuid4()), 'created_at': now.isoformat()}}, upsert=True)
    return await db.entitlements.find_one(key, {'_id': 0})


async def _revoke_entitlement(user_id: str, etype: str, creator_id: Optional[str], reason: str):
    await db.entitlements.update_one(
        {'user_id': user_id, 'type': etype, 'creator_id': creator_id},
        {'$set': {'status': 'revoked' if reason == 'chargeback' else 'canceled',
                  'revoke_reason': reason, 'updated_at': datetime.now(timezone.utc).isoformat()}})


async def _adjust_creator_balance(creator_id: Optional[str], delta: float):
    if not creator_id:
        return
    await db.payout_balances.update_one({'creator_id': creator_id},
        {'$inc': {'pending': round(delta, 2)},
         '$set': {'updated_at': datetime.now(timezone.utc).isoformat()}}, upsert=True)


@app.get('/api/entitlements')
async def my_entitlements(u: dict = Depends(get_current_user)):
    """The app reads this to know what the user has unlocked. Read-only on every platform
    (iOS build shows status only — no price/buy/subscribe UI for digital goods)."""
    out = []
    now = datetime.now(timezone.utc).isoformat()
    async for e in db.entitlements.find({'user_id': u['id']}, {'_id': 0}):
        if e.get('status') == 'active' and e.get('period_end') and e['period_end'] < now:
            e['status'] = 'expired'
            await db.entitlements.update_one({'id': e['id']}, {'$set': {'status': 'expired'}})
        out.append(e)
    return {'entitlements': out,
            'premium': any(e['type'] == 'premium' and e['status'] == 'active' for e in out)}


class CheckoutStart(BaseModel):
    product: str                       # premium | inner_circle | tip
    creator_handle: Optional[str] = None
    tier: Optional[int] = None         # inner_circle: 1|2|3
    amount: Optional[float] = None     # tip amount (VAT-inclusive)
    vat_rate: Optional[float] = 0.20   # customer-country VAT rate
    promo_code: Optional[str] = None   # inner_circle: creator discount code


@app.post('/api/checkout/session')
async def checkout_session(body: CheckoutStart, u: dict = Depends(get_current_user)):
    """Create a WEB checkout session (fulfilled on skaliapp.com). Returns the hosted
    checkout URL and the resolved PSP. The PSP is chosen by the SELLER account's NSFW flag
    (Skali itself for Premium). No money moves here — the PSP webhook grants entitlements."""
    product = (body.product or '').strip().lower()
    if product not in SKALI_FEE_RATES:
        raise HTTPException(400, 'Unknown product')
    creator = None
    if product in ('inner_circle', 'tip'):
        if not body.creator_handle:
            raise HTTPException(400, 'creator_handle is required')
        creator = await resolve_profile(body.creator_handle, {'_id': 0})
        if not creator:
            raise HTTPException(404, 'Creator not found')
        if not monetisation_ok(creator):
            raise HTTPException(403, 'This creator is not set up to receive payments yet')
    # Price + PSP resolution
    if product == 'inner_circle':
        tier = int(body.tier or 1)
        if tier not in INNER_CIRCLE_TIERS:
            raise HTTPException(400, 'Invalid Inner Circle tier (1, 2 or 3)')
        gross = INNER_CIRCLE_TIERS[tier]
    elif product == 'tip':
        gross = round(float(body.amount or 0), 2)
        if gross <= 0:
            raise HTTPException(400, 'Tip amount must be greater than zero')
        tier = None
    else:  # premium
        gross = round(float(body.amount or 5.0), 2)
        tier = 'premium'
    # PSP: Premium is billed by Skali (Stripe/Xsolla, SFW); creator products follow the
    # creator account's NSFW flag.
    psp = route_psp(creator) if creator else 'stripe'
    # Creator promo codes (Creator Studio > Analytics > Subscribers) — Inner Circle only.
    promo = None
    if product == 'inner_circle' and (body.promo_code or '').strip():
        promo = await db.creator_promos.find_one({'creator_id': creator['id'], 'code': body.promo_code.strip().upper(),
                                                  'active': True}, {'_id': 0})
        if promo and promo.get('expires_at') and promo['expires_at'] < datetime.now(timezone.utc).isoformat():
            await db.creator_promos.update_one({'id': promo['id']}, {'$set': {'active': False, 'ended_reason': 'expired',
                                               'ended_at': datetime.now(timezone.utc).isoformat()}})
            promo = None
        if not promo or (promo.get('max_uses') and promo.get('uses', 0) >= promo['max_uses']):
            raise HTTPException(400, 'That promo code is not valid')
        gross = round(gross * (1 - float(promo['percent_off']) / 100), 2)
    session_id = str(uuid.uuid4())
    quote = compute_waterfall(gross, float(body.vat_rate or 0.20), product, psp)
    await db.checkout_sessions.insert_one({
        'id': session_id, 'buyer_id': u['id'],
        'creator_id': creator['id'] if creator else None,
        'promo_id': promo['id'] if promo else None,
        'product': product, 'tier': tier, 'gross': gross, 'psp': psp,
        'content_class': 'nsfw' if (creator and account_is_nsfw(creator)) else 'sfw',
        'vat_rate': float(body.vat_rate or 0.20), 'quote': quote,
        'status': 'created', 'created_at': datetime.now(timezone.utc).isoformat()})
    return {'session_id': session_id, 'psp': psp, 'gross': gross, 'currency': 'GBP',
            'quote': quote, 'promo_applied': promo['code'] if promo else None,
            'checkout_url': f'https://skaliapp.com/checkout?session={session_id}&psp={psp}'}


async def _fulfil_checkout(session_id: str, psp: str) -> dict:
    """Grant the entitlement + write the ledger transaction for a completed checkout."""
    s = await db.checkout_sessions.find_one({'id': session_id})
    if not s:
        raise HTTPException(404, 'Unknown checkout session')
    if s.get('status') == 'fulfilled':
        return {'ok': True, 'already': True}
    product, buyer, creator = s['product'], s['buyer_id'], s.get('creator_id')
    wf = s.get('quote') or compute_waterfall(s['gross'], s.get('vat_rate', 0.20), product, psp)
    if product == 'shop':
        # Digital download unlocks an entitlement; physical creates a Printful order.
        kind = s.get('shop_kind', 'digital')
        prod = await db.shop_products.find_one({'id': s.get('shop_product_id')}, {'_id': 0})
        if kind == 'digital':
            await _grant_entitlement(buyer, 'download', s.get('shop_product_id'), psp, creator, period_days=0)
        await db.shop_orders.insert_one({
            'id': str(uuid.uuid4()), 'creator_id': creator, 'buyer_id': buyer,
            'product_id': s.get('shop_product_id'), 'title': (prod or {}).get('title'),
            'kind': kind, 'gross': s['gross'], 'psp': psp,
            'download_url': (prod or {}).get('download_url') if kind == 'digital' else None,
            'fulfilment_status': 'delivered' if kind == 'digital' else 'printful_submitted',
            'created_at': datetime.now(timezone.utc).isoformat()})
    elif product != 'tip':
        etype = 'premium' if product == 'premium' else 'inner_circle'
        await _grant_entitlement(buyer, etype, s.get('tier'), psp, creator, period_days=30)
        if product == 'inner_circle':
            await db.subscriptions.update_one(
                {'buyer_id': buyer, 'creator_id': creator, 'type': 'inner_circle'},
                {'$set': {'id': str(uuid.uuid4()), 'buyer_id': buyer, 'creator_id': creator,
                          'type': 'inner_circle', 'tier': s.get('tier'), 'price': s['gross'],
                          'psp': psp, 'status': 'active',
                          'updated_at': datetime.now(timezone.utc).isoformat()}}, upsert=True)
    txn = await _record_transaction(
        session_id=session_id, buyer_id=buyer, creator_id=creator, product=product,
        currency='GBP', psp=psp, content_class=s.get('content_class', 'sfw'), **wf)
    if s.get('promo_id'):
        await db.creator_promos.update_one({'id': s['promo_id']}, {'$inc': {'uses': 1}})
    await _adjust_creator_balance(creator, wf['creator_net'])
    await db.checkout_sessions.update_one({'id': session_id},
        {'$set': {'status': 'fulfilled', 'psp': psp,
                  'fulfilled_at': datetime.now(timezone.utc).isoformat()}})
    return {'ok': True, 'transaction_id': txn['id'], 'creator_net': wf['creator_net']}


async def _handle_chargeback(session_id: str):
    """Proportional clawback from the creator's payout + repeat-offender flag."""
    txn = await db.transactions.find_one({'session_id': session_id})
    if not txn:
        return {'ok': False, 'reason': 'no transaction'}
    await db.transactions.update_one({'id': txn['id']},
        {'$set': {'status': 'chargeback', 'updated_at': datetime.now(timezone.utc).isoformat()}})
    creator = txn.get('creator_id')
    if creator:
        await _adjust_creator_balance(creator, -abs(txn.get('creator_net', 0)))  # proportional clawback
        cnt = await db.transactions.count_documents({'creator_id': creator, 'status': 'chargeback'})
        if cnt >= CHARGEBACK_FLAG_THRESHOLD:
            await db.payout_balances.update_one({'creator_id': creator},
                {'$set': {'payout_review_flag': True}}, upsert=True)
    # Revoke the buyer's entitlement for this purchase.
    etype = 'premium' if txn['product'] == 'premium' else ('inner_circle' if txn['product'] == 'inner_circle' else 'tip')
    if txn['product'] != 'tip':
        await _revoke_entitlement(txn['buyer_id'], etype, creator, 'chargeback')
    return {'ok': True, 'clawed_back': txn.get('creator_net', 0)}


async def _process_psp_event(psp: str, payload: dict):
    """Normalised PSP event handler. Expected: {event, session_id?, subscription_ref?}."""
    event = (payload.get('event') or payload.get('type') or '').lower()
    session_id = payload.get('session_id') or payload.get('client_reference_id')
    if event in ('checkout.completed', 'checkout.session.completed', 'invoice.paid',
                 'payment.success', 'newsalesuccess', 'renewalsuccess'):
        if not session_id:
            raise HTTPException(400, 'Missing session_id')
        return await _fulfil_checkout(session_id, psp)
    if event in ('subscription.canceled', 'customer.subscription.deleted', 'cancellation', 'expiration'):
        s = await db.checkout_sessions.find_one({'id': session_id}) if session_id else None
        if s:
            etype = 'premium' if s['product'] == 'premium' else 'inner_circle'
            await _revoke_entitlement(s['buyer_id'], etype, s.get('creator_id'), 'canceled')
            await db.subscriptions.update_many(
                {'buyer_id': s['buyer_id'], 'creator_id': s.get('creator_id')},
                {'$set': {'status': 'canceled'}})
        return {'ok': True, 'revoked': True}
    if event in ('charge.dispute.created', 'chargeback', 'dispute'):
        return await _handle_chargeback(session_id)
    return {'ok': True, 'ignored': event}


@app.post('/api/webhooks/stripe')
async def stripe_webhook(request: Request):
    raw = await request.body()
    sig = request.headers.get('Stripe-Signature') or request.headers.get('stripe-signature')
    if not _verify_hmac(STRIPE_WEBHOOK_SECRET, raw, sig):
        raise HTTPException(401, 'Invalid or missing webhook signature')
    import json as _json
    return await _process_psp_event('stripe', _json.loads(raw.decode() or '{}'))


@app.post('/api/webhooks/ccbill')
async def ccbill_webhook(request: Request):
    raw = await request.body()
    sig = request.headers.get('X-CCBill-Signature') or request.headers.get('x-ccbill-signature')
    if not _verify_hmac(CCBILL_WEBHOOK_SECRET, raw, sig):
        raise HTTPException(401, 'Invalid or missing webhook signature')
    import json as _json
    return await _process_psp_event('ccbill', _json.loads(raw.decode() or '{}'))


@app.post('/api/webhooks/xsolla')
async def xsolla_webhook(request: Request):
    raw = await request.body()
    sig = request.headers.get('X-Xsolla-Signature') or request.headers.get('authorization')
    if not _verify_hmac(XSOLLA_WEBHOOK_SECRET, raw, sig):
        raise HTTPException(401, 'Invalid or missing webhook signature')
    import json as _json
    return await _process_psp_event('xsolla', _json.loads(raw.decode() or '{}'))


@app.post('/api/account/nsfw-flip')
async def account_nsfw_flip(u: dict = Depends(get_current_user)):
    """Flip a fully-SFW account to NSFW. Existing Stripe/Xsolla subscriptions run to
    period end, then cancel and must re-subscribe on CCBill (adult money NEVER runs
    through Stripe retroactively). Fans get a re-consent prompt. Sets account_nsfw=True
    so all FUTURE checkout routing goes through CCBill."""
    if account_is_nsfw(u):
        return {'ok': True, 'account_nsfw': True, 'already': True}
    await db.profiles.update_one({'id': u['id']}, {'$set': {'account_nsfw': True,
        'nsfw_flipped_at': datetime.now(timezone.utc).isoformat()}})
    # Mark existing non-CCBill subs to run to period end, then re-subscribe on CCBill.
    flip_count = 0
    async for sub in db.subscriptions.find({'creator_id': u['id'], 'status': 'active',
                                            'psp': {'$in': ['stripe', 'xsolla']}}):
        await db.subscriptions.update_one({'id': sub['id']},
            {'$set': {'flip_pending': True, 'resubscribe_psp': 'ccbill', 'cancel_at_period_end': True}})
        # Fan re-consent prompt for the buyer.
        await db.reconsent_prompts.update_one(
            {'buyer_id': sub['buyer_id'], 'creator_id': u['id']},
            {'$set': {'id': str(uuid.uuid4()), 'buyer_id': sub['buyer_id'], 'creator_id': u['id'],
                      'reason': 'creator_switched_to_nsfw', 'status': 'pending',
                      'created_at': datetime.now(timezone.utc).isoformat()}}, upsert=True)
        flip_count += 1
    return {'ok': True, 'account_nsfw': True, 'subscriptions_flipped': flip_count,
            'future_psp': 'ccbill'}


@app.get('/api/creator/finance')
async def creator_finance(u: dict = Depends(require_monetisation)):
    """Consolidated earnings across ALL PSPs into one ledger (Block 4 Finance foundation).
    Every line carries gross / VAT / PSP fee / Skali cut / creator net."""
    txns, totals = [], {'gross': 0.0, 'vat': 0.0, 'psp_fee': 0.0, 'skali_fee': 0.0, 'creator_net': 0.0}
    async for t in db.transactions.find({'creator_id': u['id']}, {'_id': 0}).sort('created_at', -1).limit(500):
        txns.append(t)
        if t.get('status') != 'chargeback':
            for k in totals:
                totals[k] = round(totals[k] + float(t.get(k, 0) or 0), 2)
    bal = await db.payout_balances.find_one({'creator_id': u['id']}, {'_id': 0}) or {}
    return {'transactions': txns, 'totals': totals,
            'pending_payout': round(float(bal.get('pending', 0) or 0), 2),
            'payout_review_flag': bool(bal.get('payout_review_flag')),
            'note': 'Skali is Merchant-of-Record; VAT is remitted by Skali. You keep 90% of net, less processing.'}



# ═══════════════════════════════════════════════════════════════════════════
# BLOCK 4 — Creator Hub (Overview · Subscribers · Shop · Finance · Payouts)
# ═══════════════════════════════════════════════════════════════════════════
# Built on the Block 3 ledger. Every money line carries gross / VAT / PSP fee /
# Skali cut / creator net. Earnings are consolidated across ALL PSPs into one
# ledger. Tax docs are issued by Skali (Merchant-of-Record). Creator Health is
# DEFERRED (needs an event pipeline) and must never touch strike enforcement.

PAYOUT_SCHEDULES = {'weekly', 'monthly', 'threshold'}
SHOP_PRODUCT_KINDS = {'digital', 'physical'}  # physical = Printful POD


def _month_starts():
    """(this_month_start_iso, last_month_start_iso) in UTC ISO — for chronological string compares."""
    now = datetime.now(timezone.utc)
    this_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_end = this_start - timedelta(seconds=1)
    last_start = prev_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return this_start.isoformat(), last_start.isoformat()


async def _payout_doc(creator_id: str) -> dict:
    return await db.payout_balances.find_one({'creator_id': creator_id}, {'_id': 0}) or {}


@app.get('/api/creator/overview')
async def creator_overview(u: dict = Depends(require_monetisation)):
    """Overview tab: monthly revenue, new subs, tips, pending payouts, growth vs last month."""
    this_start, last_start = _month_starts()
    rev_this = rev_last = tips_this = 0.0
    new_subs = 0
    async for t in db.transactions.find({'creator_id': u['id'], 'status': {'$ne': 'chargeback'}}):
        c = float(t.get('creator_net', 0) or 0)
        created = t.get('created_at', '')
        if created >= this_start:
            rev_this += c
            if t.get('product') == 'tip':
                tips_this += c
            if t.get('product') == 'inner_circle':
                new_subs += 1
        elif last_start <= created < this_start:
            rev_last += c
    growth = None
    if rev_last > 0:
        growth = round(((rev_this - rev_last) / rev_last) * 100, 1)
    elif rev_this > 0:
        growth = 100.0
    bal = await _payout_doc(u['id'])
    active_subs = await db.subscriptions.count_documents({'creator_id': u['id'], 'status': 'active'})
    return {
        'revenue_this_month': round(rev_this, 2),
        'revenue_last_month': round(rev_last, 2),
        'growth_pct': growth,
        'new_subs_this_month': new_subs,
        'tips_this_month': round(tips_this, 2),
        'active_subscribers': active_subs,
        'pending_payout': round(float(bal.get('pending', 0) or 0), 2),
        'currency': bal.get('currency', 'GBP'),
    }


@app.get('/api/creator/subscribers')
async def creator_subscribers(u: dict = Depends(require_monetisation)):
    """Subscribers tab: active count, churn, renewals, discounts + the subscriber list."""
    this_start, _ = _month_starts()
    active, churned, renewals = 0, 0, 0
    subs = []
    async for s in db.subscriptions.find({'creator_id': u['id']}).sort('updated_at', -1):
        buyer = await db.profiles.find_one({'id': s['buyer_id']}, {'_id': 0})
        if s.get('status') == 'active':
            active += 1
        if s.get('status') == 'canceled' and (s.get('updated_at', '') >= this_start):
            churned += 1
        subs.append({
            'buyer_handle': buyer['handle'] if buyer else 'unknown',
            'buyer_name': buyer['display_name'] if buyer else 'Unknown',
            'tier': s.get('tier'), 'price': s.get('price'), 'psp': s.get('psp'),
            'status': s.get('status'), 'since': s.get('updated_at'),
        })
    async for t in db.transactions.find({'creator_id': u['id'], 'product': 'inner_circle',
                                         'status': {'$ne': 'chargeback'}, 'created_at': {'$gte': this_start}}):
        renewals += 1
    return {'active': active, 'churn_this_month': churned, 'renewals_this_month': renewals,
            'discounts': 0, 'subscribers': subs}


# --------------------------- Shop (Printful POD + digital downloads) ---------------------------

class ShopProduct(BaseModel):
    title: str
    kind: str            # digital | physical
    price: float         # VAT-inclusive
    description: Optional[str] = ''
    download_url: Optional[str] = None      # digital goods
    printful_variant_id: Optional[str] = None  # physical (Printful)


@app.post('/api/creator/shop/products')
async def shop_create_product(body: ShopProduct, u: dict = Depends(require_monetisation)):
    kind = (body.kind or '').strip().lower()
    if kind not in SHOP_PRODUCT_KINDS:
        raise HTTPException(400, 'Invalid product kind (digital | physical)')
    if not body.title.strip() or float(body.price) <= 0:
        raise HTTPException(400, 'Title and a positive price are required')
    doc = {'id': str(uuid.uuid4()), 'creator_id': u['id'], 'title': body.title.strip(),
           'kind': kind, 'price': round(float(body.price), 2), 'description': (body.description or '')[:500],
           'download_url': body.download_url if kind == 'digital' else None,
           'printful_variant_id': body.printful_variant_id if kind == 'physical' else None,
           'active': True, 'created_at': datetime.now(timezone.utc).isoformat()}
    await db.shop_products.insert_one(dict(doc))
    doc.pop('_id', None)
    return doc


@app.delete('/api/creator/shop/products/{product_id}')
async def shop_delete_product(product_id: str, u: dict = Depends(require_monetisation)):
    # Soft delete — never destroy data in place.
    await db.shop_products.update_one({'id': product_id, 'creator_id': u['id']},
        {'$set': {'active': False, 'deleted_at': datetime.now(timezone.utc).isoformat()}})
    return {'ok': True}


@app.get('/api/creator/shop')
async def creator_shop(u: dict = Depends(require_monetisation)):
    """Shop tab: products + orders with Printful fulfilment status. Revenue feeds Finance."""
    products, orders = [], []
    async for p in db.shop_products.find({'creator_id': u['id'], 'active': True}, {'_id': 0}).sort('created_at', -1):
        products.append(p)
    async for o in db.shop_orders.find({'creator_id': u['id']}, {'_id': 0}).sort('created_at', -1).limit(200):
        orders.append(o)
    return {'products': products, 'orders': orders}


@app.post('/api/shop/order/{product_id}')
async def shop_order(product_id: str, u: dict = Depends(get_current_user)):
    """Buyer purchases a shop product. Creates an off-app checkout session (fulfilled on
    skaliapp.com). PSP follows the SELLER account's NSFW flag. Digital goods unlock a
    download entitlement on fulfilment; physical goods create a Printful order."""
    prod = await db.shop_products.find_one({'id': product_id, 'active': True})
    if not prod:
        raise HTTPException(404, 'Product not found')
    creator = await db.profiles.find_one({'id': prod['creator_id']}, {'_id': 0})
    if not creator or not monetisation_ok(creator):
        raise HTTPException(403, 'This shop is not open for orders')
    psp = route_psp(creator)
    session_id = str(uuid.uuid4())
    quote = compute_waterfall(prod['price'], 0.20, 'shop', psp)
    await db.checkout_sessions.insert_one({
        'id': session_id, 'buyer_id': u['id'], 'creator_id': creator['id'],
        'product': 'shop', 'shop_product_id': product_id, 'shop_kind': prod['kind'],
        'gross': prod['price'], 'psp': psp, 'vat_rate': 0.20, 'quote': quote,
        'content_class': 'nsfw' if account_is_nsfw(creator) else 'sfw',
        'status': 'created', 'created_at': datetime.now(timezone.utc).isoformat()})
    return {'session_id': session_id, 'psp': psp, 'gross': prod['price'], 'currency': 'GBP',
            'quote': quote, 'checkout_url': f'https://skaliapp.com/checkout?session={session_id}&psp={psp}'}


# --------------------------- Finance (payouts, VAT, tax docs, export) ---------------------------

@app.get('/api/creator/finance/export.csv')
async def creator_finance_csv(u: dict = Depends(require_monetisation)):
    """CSV export of the consolidated ledger for accounting."""
    rows = ['date,product,psp,content_class,currency,gross,vat,psp_fee,skali_fee,creator_net,status']
    async for t in db.transactions.find({'creator_id': u['id']}, {'_id': 0}).sort('created_at', -1):
        rows.append(','.join(str(x) for x in [
            t.get('created_at', ''), t.get('product', ''), t.get('psp', ''),
            t.get('content_class', ''), t.get('currency', 'GBP'), t.get('gross', 0),
            t.get('vat', 0), t.get('psp_fee', 0), t.get('skali_fee', 0),
            t.get('creator_net', 0), t.get('status', '')]))
    return PlainTextResponse('\n'.join(rows), media_type='text/csv',
        headers={'Content-Disposition': 'attachment; filename="skali-earnings.csv"'})


# --------------------------- Finance PDF export ---------------------------

@app.get('/api/creator/finance/export.pdf')
async def creator_finance_pdf(u: dict = Depends(require_monetisation)):
    """Printable PDF statement of the consolidated ledger (accounting / records)."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as pdfcanvas
    import io

    totals = {'gross': 0.0, 'vat': 0.0, 'psp_fee': 0.0, 'skali_fee': 0.0, 'creator_net': 0.0}
    txns = []
    async for t in db.transactions.find({'creator_id': u['id']}, {'_id': 0}).sort('created_at', -1).limit(500):
        txns.append(t)
        if t.get('status') != 'chargeback':
            for k in totals:
                totals[k] = round(totals[k] + float(t.get(k, 0) or 0), 2)

    buf = io.BytesIO()
    c = pdfcanvas.Canvas(buf, pagesize=A4)
    w, h = A4
    y = h - 25 * mm
    c.setFont('Helvetica-Bold', 18); c.drawString(20 * mm, y, 'Skali - Earnings statement')
    y -= 8 * mm
    c.setFont('Helvetica', 9); c.setFillGray(0.35)
    c.drawString(20 * mm, y, f"Creator: @{u.get('handle','')}   -   Issued by Skali Ltd (Merchant-of-Record)   -   {datetime.now(timezone.utc).strftime('%Y-%m-%d')}")
    c.setFillGray(0)
    y -= 12 * mm
    c.setFont('Helvetica-Bold', 11); c.drawString(20 * mm, y, 'Summary (confirmed transactions only)')
    y -= 7 * mm
    c.setFont('Helvetica', 10)
    for label, key in [('Gross', 'gross'), ('VAT (remitted by Skali)', 'vat'),
                       ('Processing (PSP)', 'psp_fee'), ('Skali fee', 'skali_fee'),
                       ('Your net earnings', 'creator_net')]:
        c.drawString(24 * mm, y, label)
        c.drawRightString(w - 20 * mm, y, f"GBP {totals[key]:.2f}")
        y -= 6 * mm
    y -= 6 * mm
    c.setFont('Helvetica-Bold', 11); c.drawString(20 * mm, y, 'Transactions')
    y -= 7 * mm
    c.setFont('Helvetica-Bold', 8)
    c.drawString(20 * mm, y, 'Date'); c.drawString(62 * mm, y, 'Stream'); c.drawString(92 * mm, y, 'PSP')
    c.drawRightString(140 * mm, y, 'Gross'); c.drawRightString(170 * mm, y, 'Net'); c.drawRightString(w - 20 * mm, y, 'Status')
    y -= 5 * mm
    c.setFont('Helvetica', 8)
    for t in txns:
        if y < 20 * mm:
            c.showPage(); y = h - 25 * mm; c.setFont('Helvetica', 8)
        c.drawString(20 * mm, y, (t.get('created_at') or '')[:10])
        c.drawString(62 * mm, y, str(t.get('product', ''))[:14])
        c.drawString(92 * mm, y, str(t.get('psp', ''))[:12])
        c.drawRightString(140 * mm, y, f"{float(t.get('gross', 0) or 0):.2f}")
        c.drawRightString(170 * mm, y, f"{float(t.get('creator_net', 0) or 0):.2f}")
        c.drawRightString(w - 20 * mm, y, str(t.get('status', ''))[:10])
        y -= 5 * mm
    c.showPage(); c.save()
    buf.seek(0)
    return StreamingResponse(buf, media_type='application/pdf',
        headers={'Content-Disposition': 'attachment; filename="skali-earnings.pdf"'})


# --------------------------- Creator Health (optional analytics) ---------------------------
# Optional analytics to help creators understand retention & engagement. This is an
# analytics/support area - NEVER a disciplinary score, and kept fully SEPARATE from
# whether a creator can monetise. Creators can hide the metrics and stop/restart
# collection at any time, without penalty. Gated by require_creator (not monetisation).

class HealthSettings(BaseModel):
    collection_enabled: Optional[bool] = None
    hidden: Optional[bool] = None


@app.put('/api/creator/health/settings')
async def set_health_settings(body: HealthSettings, u: dict = Depends(require_creator)):
    """Creator wellbeing controls: hide/show metrics and stop/restart optional collection.
    Turning collection off stops FUTURE collection only; it does not delete past data."""
    prof = await db.profiles.find_one({'id': u['id']}, {'_id': 0}) or {}
    h = dict(prof.get('health') or {})
    if body.collection_enabled is not None:
        h['collection_enabled'] = bool(body.collection_enabled)
        h['collection_changed_at'] = datetime.now(timezone.utc).isoformat()
    if body.hidden is not None:
        h['hidden'] = bool(body.hidden)
    await db.profiles.update_one({'id': u['id']}, {'$set': {'health': h}})
    return _health_settings({'health': h})


@app.get('/api/creator/health')
async def creator_health(u: dict = Depends(require_creator)):
    """Creator Health tab: returning subscribers, renewal rate, avg watch time, retention,
    and Inner Circle message engagement. Reflects confirmed data only. Returns settings so
    the UI can honour hide/show + collection on/off. Available to any creator (separate
    from monetisation)."""
    prof = await db.profiles.find_one({'id': u['id']}, {'_id': 0}) or {}
    settings = _health_settings(prof)
    if not settings['collection_enabled']:
        # Collection is OFF - do not compute/return new metrics (past data untouched).
        return {'settings': settings, 'collecting': False, 'metrics': None,
                'note': 'Optional Creator Health collection is turned off. Turn it back on any time - no penalty.'}

    this_start, _ = _month_starts()
    cid = u['id']

    active = await db.subscriptions.count_documents({'creator_id': cid, 'status': 'active'})
    churned = await db.subscriptions.count_documents(
        {'creator_id': cid, 'status': 'canceled', 'updated_at': {'$gte': this_start}})

    # Returning subscribers = buyers with >= 2 confirmed Inner Circle transactions.
    counts: dict[str, int] = {}
    async for t in db.transactions.find(
            {'creator_id': cid, 'product': 'inner_circle', 'status': {'$ne': 'chargeback'}},
            {'_id': 0, 'buyer_id': 1}):
        b = t.get('buyer_id')
        if b:
            counts[b] = counts.get(b, 0) + 1
    returning = sum(1 for n in counts.values() if n >= 2)

    renewals = await db.transactions.count_documents(
        {'creator_id': cid, 'product': 'inner_circle', 'status': {'$ne': 'chargeback'},
         'created_at': {'$gte': this_start}})
    renewal_rate = round((renewals / active) * 100, 1) if active else None
    retention = round((active / (active + churned)) * 100, 1) if (active + churned) else None

    # Inner Circle engagement = DMs the creator RECEIVED this month from active subscribers.
    sub_ids = set()
    async for s in db.subscriptions.find({'creator_id': cid, 'status': 'active'}, {'_id': 0, 'buyer_id': 1}):
        if s.get('buyer_id'):
            sub_ids.add(s['buyer_id'])
    ic_messages = 0
    if sub_ids:
        ic_messages = await db.dms.count_documents(
            {'participants': cid, 'sender_id': {'$in': list(sub_ids)},
             'created_at': {'$gte': this_start}})

    return {
        'settings': settings,
        'collecting': True,
        'metrics': {
            'returning_subscribers': returning,
            'renewal_rate': renewal_rate,      # % or null
            'retention': retention,            # % or null
            'avg_watch_time': None,            # requires a view-event pipeline (not yet available)
            'inner_circle_messages': ic_messages,
            'active_subscribers': active,
            'churn_this_month': churned,
        },
        'note': 'Analytics only - this is not a score and never affects your account standing.',
    }



@app.get('/api/creator/finance/tax-docs')
async def creator_tax_docs(u: dict = Depends(require_monetisation)):
    """Monthly tax statements issued by Skali (Merchant-of-Record). VAT is remitted by Skali."""
    by_month: dict[str, dict] = {}
    async for t in db.transactions.find({'creator_id': u['id'], 'status': {'$ne': 'chargeback'}}):
        m = (t.get('created_at') or '')[:7]  # YYYY-MM
        if not m:
            continue
        d = by_month.setdefault(m, {'month': m, 'gross': 0.0, 'vat': 0.0, 'skali_fee': 0.0,
                                    'psp_fee': 0.0, 'creator_net': 0.0})
        for k in ('gross', 'vat', 'skali_fee', 'psp_fee', 'creator_net'):
            d[k] = round(d[k] + float(t.get(k, 0) or 0), 2)
    docs = sorted(by_month.values(), key=lambda x: x['month'], reverse=True)
    for d in docs:
        d['issuer'] = 'Skali Ltd (Merchant-of-Record)'
        d['statement_id'] = f"SKALI-{u['handle'][:6].upper()}-{d['month']}"
    return {'tax_documents': docs}


class PayoutSettings(BaseModel):
    schedule: Optional[str] = None   # weekly | monthly | threshold
    currency: Optional[str] = None
    threshold: Optional[float] = None


@app.put('/api/creator/payout-settings')
async def set_payout_settings(body: PayoutSettings, u: dict = Depends(require_monetisation)):
    upd = {}
    if body.schedule:
        if body.schedule not in PAYOUT_SCHEDULES:
            raise HTTPException(400, 'Invalid schedule (weekly | monthly | threshold)')
        upd['schedule'] = body.schedule
    if body.currency:
        upd['currency'] = body.currency.upper()[:3]
    if body.threshold is not None:
        upd['threshold'] = round(float(body.threshold), 2)
    if upd:
        upd['updated_at'] = datetime.now(timezone.utc).isoformat()
        await db.payout_balances.update_one({'creator_id': u['id']}, {'$set': upd}, upsert=True)
    return await _payout_doc(u['id'])


@app.get('/api/creator/payouts')
async def creator_payouts(u: dict = Depends(require_monetisation)):
    bal = await _payout_doc(u['id'])
    history = []
    async for p in db.payouts.find({'creator_id': u['id']}, {'_id': 0}).sort('created_at', -1).limit(100):
        history.append(p)
    return {
        'pending': round(float(bal.get('pending', 0) or 0), 2),
        'available': round(float(bal.get('available', 0) or 0), 2),
        'paid': round(float(bal.get('paid', 0) or 0), 2),
        'currency': bal.get('currency', 'GBP'),
        'schedule': bal.get('schedule', 'monthly'),
        'threshold': bal.get('threshold'),
        'payout_kyc': bal.get('payout_kyc') or {'status': 'unverified', 'provider': None},
        'payout_review_flag': bool(bal.get('payout_review_flag')),
        'history': history,
    }


@app.post('/api/creator/payouts/request')
async def request_payout(u: dict = Depends(require_monetisation)):
    """Request a payout of the pending balance. Payout KYC is triggered HERE (on first
    payout), not upfront. If KYC isn't verified yet, we hand off to the PSP and return
    202 without moving money."""
    bal = await _payout_doc(u['id'])
    if bal.get('payout_review_flag'):
        raise HTTPException(403, 'Your account is under review after repeated chargebacks. Payouts are paused.')
    kyc = bal.get('payout_kyc') or {'status': 'unverified'}
    if kyc.get('status') != 'verified':
        psp = route_psp(u)
        await db.payout_balances.update_one({'creator_id': u['id']},
            {'$set': {'payout_kyc': {'status': 'pending', 'provider': psp,
                                     'at': datetime.now(timezone.utc).isoformat()}}}, upsert=True)
        return JSONResponse(status_code=202, content={
            'kyc_required': True, 'provider': psp,
            'kyc_url': f'https://payouts.skaliapp.com/{psp}/kyc?creator={u["handle"]}',
            'message': 'Complete payout KYC with the processor to receive your first payout.'})
    amount = round(float(bal.get('pending', 0) or 0), 2)
    if amount <= 0:
        raise HTTPException(400, 'No funds available to pay out')
    payout = {'id': str(uuid.uuid4()), 'creator_id': u['id'], 'amount': amount,
              'currency': bal.get('currency', 'GBP'), 'status': 'pending', 'psp': route_psp(u),
              'created_at': datetime.now(timezone.utc).isoformat()}
    await db.payouts.insert_one(dict(payout))
    await db.payout_balances.update_one({'creator_id': u['id']},
        {'$set': {'pending': 0.0}, '$inc': {'paid': amount}})
    payout.pop('_id', None)
    return {'ok': True, 'payout': payout}



# ═══════════════════════════════════════════════════════════════════════════
# BLOCK 5 — Discovery: tag registry · closed NSFW selector · Choices · sponsored
# ═══════════════════════════════════════════════════════════════════════════

# Closed, server-extensible NSFW vocabulary (never user-created). Seeded on boot.
NSFW_TAG_VOCAB_DEFAULT = ['@NSFW', '@GNSFW', '@LNSFW', '@TNSFW']
# Freeform explicit/anatomical words that must NOT be typeable as tags — users are
# redirected to the closed NSFW selector instead. (Slurs are handled by BANNED_WORDS.)
EXPLICIT_TAG_WORDS = {
    'porn', 'porno', 'sex', 'sexy', 'nude', 'nudes', 'naked', 'pussy', 'dick', 'cock',
    'tits', 'boobs', 'anal', 'cum', 'blowjob', 'xxx', 'nsfw', 'gnsfw', 'lnsfw', 'tnsfw',
    'milf', 'hentai', 'creampie', 'onlyfans', 'fetish', 'bdsm', 'escort',
}
ABUSE_WATCHLIST_THRESHOLD = 3  # repeated banned-tag attempts -> silent auto-watchlist


def normalise_tag(name: str) -> str:
    """lowercase + de-leet + strip non-alnum + light singularise. Powers 'similar tags exist'."""
    s = re.sub(r'[^a-z0-9]', '', (name or '').lower().translate(_LEET))[:30]
    if len(s) > 3 and s.endswith('s') and not s.endswith('ss'):
        s = s[:-1]  # singularise (cats -> cat)
    return s


def is_disallowed_tag(key: str) -> bool:
    """True if a freeform tag key is an explicit/anatomical term or a slur (banned)."""
    return key in EXPLICIT_TAG_WORDS or contains_banned(key)


async def _log_abuse_attempt(u: dict, kind: str, raw: str):
    """Silent log of a blocked hate/explicit attempt. The offending word is never shown
    back to the user. Repeated attempts auto-add the account to the moderation watchlist
    (NOT an auto-strike — that stays a human decision)."""
    await db.abuse_log.insert_one({
        'id': str(uuid.uuid4()), 'user_id': u['id'], 'handle': u.get('handle'),
        'kind': kind, 'raw': (raw or '')[:100],
        'created_at': datetime.now(timezone.utc).isoformat()})
    cnt = await db.abuse_log.count_documents({'user_id': u['id']})
    if cnt >= ABUSE_WATCHLIST_THRESHOLD:
        prof = await db.profiles.find_one({'id': u['id']}, {'watchlisted': 1})
        if prof and not prof.get('watchlisted'):
            await db.profiles.update_one({'id': u['id']}, {'$set': {
                'watchlisted': True, 'watch_reason': 'repeated blocked-tag attempts (auto)',
                'watched_by': 'system', 'watched_at': datetime.now(timezone.utc).isoformat()}})


async def nsfw_vocab_set() -> set:
    doc = await db.config.find_one({'_id': 'nsfw_vocab'})
    return set((doc or {}).get('tags') or NSFW_TAG_VOCAB_DEFAULT)


async def register_tags(keys: list, nsfw: bool):
    for key in keys:
        if not key:
            continue
        await db.tags.update_one({'normalised_key': key},
            {'$set': {'name': key, 'nsfw_flag': nsfw,
                      'updated_at': datetime.now(timezone.utc).isoformat()},
             '$setOnInsert': {'id': str(uuid.uuid4()), 'created_at': datetime.now(timezone.utc).isoformat()},
             '$inc': {'post_count': 1}}, upsert=True)


@app.on_event('startup')
async def _seed_nsfw_vocab():
    try:
        if not await db.config.find_one({'_id': 'nsfw_vocab'}):
            await db.config.insert_one({'_id': 'nsfw_vocab', 'tags': NSFW_TAG_VOCAB_DEFAULT})
    except Exception as e:
        log.warning('nsfw vocab seed skipped: %s', e)


@app.get('/api/nsfw-tags')
async def get_nsfw_tags(u: dict = Depends(get_current_user)):
    """The closed NSFW vocabulary — visible ONLY to age-verified adults with Comfort-Zone
    NSFW ON. Everyone else gets an empty list (namespace invisible)."""
    cz = {**COMFORT_ZONE_DEFAULTS, **(u.get('comfort_zone') or {})}
    if not is_age_verified_adult(u) or cz.get('nsfw') is not True:
        return {'tags': [], 'eligible': False}
    return {'tags': sorted(await nsfw_vocab_set()), 'eligible': True}


class NsfwVocabAdd(BaseModel):
    tag: str


@app.post('/api/admin/nsfw-tags')
async def add_nsfw_tag(body: NsfwVocabAdd, a: dict = Depends(require_full_admin)):
    """Extend the closed NSFW vocabulary (server-side only; never user-created)."""
    tag = body.tag.strip().upper()
    if not tag.startswith('@'):
        tag = '@' + tag
    tag = '@' + re.sub(r'[^A-Z]', '', tag[1:])
    if len(tag) < 2:
        raise HTTPException(400, 'Invalid NSFW tag')
    cur = sorted(await nsfw_vocab_set() | {tag})
    await db.config.update_one({'_id': 'nsfw_vocab'}, {'$set': {'tags': cur}}, upsert=True)
    return {'tags': cur}


@app.get('/api/tags/similar')
async def tags_similar(q: str = '', u: dict = Depends(get_current_user)):
    """'Similar tags exist' — normalise the query and return existing SFW tags that collapse
    to the same/near key, so people reuse tags instead of creating duplicates."""
    key = normalise_tag(q)
    if not key:
        return {'query': q, 'normalised': '', 'matches': []}
    matches = []
    prefix = key[:3]
    async for t in db.tags.find({'nsfw_flag': False,
                                 'normalised_key': {'$regex': f'^{re.escape(prefix)}'}},
                                {'_id': 0}).sort('post_count', -1).limit(10):
        matches.append({'tag': t['normalised_key'], 'post_count': t.get('post_count', 0),
                        'exact': t['normalised_key'] == key})
    return {'query': q, 'normalised': key, 'matches': matches}


@app.get('/api/tags/trending')
async def tags_trending(u: dict = Depends(get_current_user)):
    out = []
    async for t in db.tags.find({'nsfw_flag': False}, {'_id': 0}).sort('post_count', -1).limit(20):
        out.append({'tag': t['normalised_key'], 'post_count': t.get('post_count', 0)})
    return {'tags': out}


# --------------------------- Choices (opt-in discovery + sponsored) ---------------------------

@app.post('/api/choices/opt-in')
async def choices_opt_in(u: dict = Depends(get_current_user)):
    new = not bool(u.get('choices_opt_in'))
    await db.profiles.update_one({'id': u['id']}, {'$set': {'choices_opt_in': new}})
    return {'opt_in': new}


class SponsorBody(BaseModel):
    post_id: str
    topics: Optional[list] = None
    label: Optional[str] = 'Sponsored'


@app.post('/api/sponsored')
async def create_sponsored(body: SponsorBody, u: dict = Depends(require_monetisation)):
    """Promote one of YOUR public posts into Choices. Verified creators only; labelled;
    NSFW is not sponsored by default (only shown to eligible adults if the post is NSFW)."""
    if effective_role(u) not in {'super_admin', 'co_admin'} and not is_identity_verified(u):
        raise HTTPException(403, 'Sponsored posts are for verified accounts only')
    post = await db.posts.find_one({'id': body.post_id, 'author_id': u['id']})
    if not post:
        raise HTTPException(404, 'Post not found')
    if post.get('tier') != 'public':
        raise HTTPException(400, 'Only public posts can be sponsored')
    topics = [normalise_tag(t) for t in (body.topics or post.get('tags') or []) if normalise_tag(t)][:6]
    doc = {'id': str(uuid.uuid4()), 'creator_id': u['id'], 'post_id': body.post_id,
           'topics': topics, 'label': (body.label or 'Sponsored')[:24],
           'nsfw': bool(post.get('nsfw')), 'active': True,
           'created_at': datetime.now(timezone.utc).isoformat()}
    await db.sponsored_posts.insert_one(dict(doc))
    doc.pop('_id', None)
    return doc


@app.get('/api/choices')
async def choices(u: dict = Depends(get_current_user)):
    """Opt-in, tag-driven discovery layer — separate from My Feed and the ONLY place
    sponsored posts appear. NSFW content only surfaces for eligible (age-verified, NSFW-on) adults."""
    if not u.get('choices_opt_in'):
        return {'opt_in': False, 'posts': [], 'sponsored': []}
    cz = {**COMFORT_ZONE_DEFAULTS, **(u.get('comfort_zone') or {})}
    eligible_nsfw = is_age_verified_adult(u) and cz.get('nsfw') is True
    hidden = await hidden_author_ids(u['id'])
    # Topic set: followed interests + trending tags.
    keys = {_norm_interest(x) for x in (u.get('interests') or []) if _norm_interest(x)}
    if len(keys) < 3:
        async for t in db.tags.find({'nsfw_flag': False}, {'_id': 0}).sort('post_count', -1).limit(10):
            keys.add(t['normalised_key'])
    posts = []
    q = {'tier': 'public'}
    if keys:
        q['tags'] = {'$in': list(keys)}
    async for p in db.posts.find(q).sort('created_at', -1).limit(120):
        if p['author_id'] == u['id'] or p['author_id'] in hidden:
            continue
        if p.get('nsfw') and not eligible_nsfw:
            continue  # NSFW namespace invisible to unverified/minors/NSFW-off
        posts.append(await post_out(p, u['id']))
        if len(posts) >= 40:
            break
    # Sponsored (labelled), verified-only, topic-targeted, no NSFW by default.
    sponsored = []
    async for s in db.sponsored_posts.find({'active': True}, {'_id': 0}).sort('created_at', -1).limit(30):
        if s.get('nsfw') and not eligible_nsfw:
            continue
        post = await db.posts.find_one({'id': s['post_id']})
        if not post or post['author_id'] in hidden or not await can_view(u['id'], post):
            continue
        po = await post_out(post, u['id'])
        po['sponsored'] = True
        po['sponsor_label'] = s.get('label', 'Sponsored')
        sponsored.append(po)
        if len(sponsored) >= 5:
            break
    return {'opt_in': True, 'posts': posts, 'sponsored': sponsored}


# --------------------------- Creator offers + public storefront ---------------------------

class CreatorOffers(BaseModel):
    inner_circle_enabled: Optional[bool] = None
    tiers: Optional[list] = None        # [{tier:1|2|3, price:float(<=cap)}]
    accepts_tips: Optional[bool] = None


@app.put('/api/creator/offers')
async def set_creator_offers(body: CreatorOffers, u: dict = Depends(require_monetisation)):
    upd = {}
    if body.inner_circle_enabled is not None:
        upd['inner_circle_enabled'] = bool(body.inner_circle_enabled)
    if body.accepts_tips is not None:
        upd['accepts_tips'] = bool(body.accepts_tips)
    if body.tiers is not None:
        clean = []
        for t in body.tiers:
            try:
                tn = int(t.get('tier'))
                price = round(float(t.get('price')), 2)
            except Exception:
                continue
            if tn in INNER_CIRCLE_TIERS and 0 < price <= INNER_CIRCLE_TIERS[tn]:
                clean.append({'tier': tn, 'price': price})
        upd['inner_circle_tiers'] = clean
    if upd:
        await db.profiles.update_one({'id': u['id']}, {'$set': {'offers': {**(u.get('offers') or {}), **upd}}})
    prof = await db.profiles.find_one({'id': u['id']}, {'_id': 0})
    return (prof or {}).get('offers') or {}


def _default_offers() -> dict:
    return {'inner_circle_enabled': True, 'accepts_tips': True,
            'inner_circle_tiers': [{'tier': t, 'price': p} for t, p in INNER_CIRCLE_TIERS.items()]}


@app.get('/api/creators/{handle}/offers')
async def creator_offers(handle: str, u: dict = Depends(get_current_user)):
    """What a fan can buy from this creator: Inner Circle tiers + tips. Empty if the creator
    isn't verified/monetisation-enabled."""
    prof = await resolve_profile(handle, {'_id': 0})
    if not prof:
        raise HTTPException(404, 'Creator not found')
    if not monetisation_ok(prof):
        return {'monetisation_enabled': False, 'inner_circle_enabled': False,
                'accepts_tips': False, 'tiers': []}
    offers = prof.get('offers') or _default_offers()
    tiers = offers.get('inner_circle_tiers') or _default_offers()['inner_circle_tiers']
    return {'monetisation_enabled': True,
            'inner_circle_enabled': offers.get('inner_circle_enabled', True),
            'accepts_tips': offers.get('accepts_tips', True),
            'account_nsfw': account_is_nsfw(prof),
            'tiers': tiers if offers.get('inner_circle_enabled', True) else []}


@app.get('/api/creators/{handle}/shop')
async def creator_public_shop(handle: str, u: dict = Depends(get_current_user)):
    """Public storefront — a verified creator's active products fans can browse and buy."""
    prof = await resolve_profile(handle, {'_id': 0})
    if not prof:
        raise HTTPException(404, 'Creator not found')
    if not monetisation_ok(prof):
        return {'monetisation_enabled': False, 'products': []}
    products = []
    async for p in db.shop_products.find({'creator_id': prof['id'], 'active': True}, {'_id': 0}).sort('created_at', -1):
        products.append(p)
    return {'monetisation_enabled': True, 'products': products}



# ============================================================================
#  Media serving (Emergent object-storage fallback)
# ============================================================================

@app.get('/api/media/{path:path}')
async def serve_media(path: str):
    """Serve a media object uploaded to the Emergent object-storage fallback.
    Access mirrors Supabase's unguessable signed-URL model (UUID paths)."""
    rec = await db.media_objects.find_one({'path': path})
    try:
        data, got_ct = await _emergent_get(path)
    except Exception:
        raise HTTPException(404, 'Media not found')
    ct = (rec or {}).get('content_type') or got_ct
    return Response(content=data, media_type=ct,
                    headers={'Cache-Control': 'public, max-age=31536000, immutable'})


# ============================================================================
#  Automated Skali support bot + moderator support inbox
# ============================================================================

BOT_ID = 'skali-support-bot'
BOT_HANDLE = 'skali_support'
BOT_NAME = 'Skali Team'
WELCOME_TEXT = (
    "Hi, welcome to Skali. You're own personal gathering. Here is a safe space "
    "where you can combine all social media into one convient area. If you have "
    "any issues or questions. Feel free to message here and the team will get back to you."
)


async def ensure_bot() -> dict:
    """Create (or return) the official Skali support bot profile. Idempotent."""
    b = await db.profiles.find_one({'id': BOT_ID}, {'_id': 0})
    if b:
        return b
    b = {
        'id': BOT_ID, 'handle': BOT_HANDLE, 'display_name': BOT_NAME, 'real_name': None,
        'email': 'support@skaliapp.com',
        'bio': 'Official Skali support. Message here with any issues or questions — the team will get back to you.',
        'links': [], 'avatar_url': None,
        'account_type': 'verified', 'follow_mode': 'open', 'dm_open': True,
        'is_admin': False, 'role': 'user', 'is_bot': True, 'allow_coadmin_dms': False,
        'verification': {'identity': {'status': 'verified', 'provider': 'skali', 'at': None},
                         'age': {'status': 'verified', 'provider': 'skali', 'region': None, 'at': None}},
        'dob': None, 'is_minor': False,
        'created_at': datetime.now(timezone.utc).isoformat(),
    }
    try:
        await db.profiles.insert_one(dict(b))
    except Exception:
        pass
    return b


async def _send_welcome_dm(user_id: str):
    """Send the one-time automated welcome message from the support bot to a new member."""
    try:
        await ensure_bot()
        if user_id == BOT_ID:
            return
        room = dm_room(BOT_ID, user_id)
        if await db.dms.find_one({'room': room, 'sender_id': BOT_ID, 'is_welcome': True}):
            return  # already welcomed
        now = datetime.now(timezone.utc).isoformat()
        doc = {'id': str(uuid.uuid4()), 'room': room, 'participants': [BOT_ID, user_id],
               'sender_id': BOT_ID, 'content_enc': enc(WELCOME_TEXT),
               'media_url': None, 'media_type': None, 'duration': None,
               'view_once': False, 'view_once_viewed': False, 'allow_save': True,
               'pinned': False, 'is_welcome': True, 'created_at': now}
        await db.dms.insert_one(dict(doc))
        msg = {'id': doc['id'], 'sender_id': BOT_ID, 'text': WELCOME_TEXT, 'media_url': None,
               'media_type': None, 'duration': None, 'view_once': False,
               'view_once_viewed': False, 'allow_save': True, 'created_at': now}
        try:
            await manager.broadcast(room, {'type': 'dm', 'message': msg})
        except Exception:
            pass
        await push_to_user(user_id, f'#{BOT_HANDLE}', WELCOME_TEXT[:100],
                           {'url': f'/messages/{BOT_HANDLE}'})
    except Exception as e:
        log.warning('welcome dm skipped: %s', e)


def _bot_profile_card(prof: dict, viewer_id: str) -> dict:
    return {'id': prof['id'], 'handle': prof['handle'], 'display_name': prof['display_name'],
            'avatar_url': prof.get('avatar_url'), 'account_type': acct_type(prof),
            'role': effective_role(prof)}


async def require_support(u: dict = Depends(get_current_user)) -> dict:
    """Support inbox: every staff member (super_admin, co_admin, moderator) plus the Skali Team account itself."""
    if u['id'] == BOT_ID or is_admin_user(u) or effective_role(u) in MOD_ROLES:
        return u
    raise HTTPException(403, 'Support access required')


@app.get('/api/admin/support/unread')
async def support_unread(a: dict = Depends(require_support)):
    n = await db.dms.count_documents({'participants': BOT_ID, 'sender_id': {'$ne': BOT_ID},
                                      'support_read': {'$ne': True}, 'deleted': {'$ne': True}})
    return {'unread': n}


async def _support_solved(user_id: str) -> Optional[dict]:
    """Solved status for a member's support chat; a newer message from the member reopens it."""
    st = await db.support_status.find_one({'user_id': user_id, 'solved': True}, {'_id': 0})
    if not st:
        return None
    last_in = await db.dms.find_one({'room': dm_room(BOT_ID, user_id), 'sender_id': user_id}, {'_id': 0, 'created_at': 1},
                                    sort=[('created_at', -1)])
    if last_in and last_in['created_at'] > st['solved_at']:
        return None
    return {'solved_by': st.get('solved_by'), 'solved_at': st['solved_at']}


class SupportSolve(BaseModel):
    solved: bool = True


@app.post('/api/admin/support/solve/{handle}')
async def support_solve(handle: str, body: SupportSolve, a: dict = Depends(require_support)):
    """Mark a member's support chat solved (clears it from Unread for every staff member) or reopen it."""
    user = await db.profiles.find_one({'handle': handle}, {'_id': 0, 'id': 1})
    if not user:
        raise HTTPException(404, 'User not found')
    now = datetime.now(timezone.utc).isoformat()
    await db.support_status.update_one({'user_id': user['id']}, {'$set': {
        'user_id': user['id'], 'solved': body.solved, 'solved_by': a['handle'], 'solved_at': now}}, upsert=True)
    if body.solved:
        await db.dms.update_many({'room': dm_room(BOT_ID, user['id']), 'sender_id': user['id']}, {'$set': {'support_read': True}})
    await audit(a, 'support_solved' if body.solved else 'support_reopened', handle, '')
    return {'ok': True, 'solved': body.solved}


class SupportClaim(BaseModel):
    claim: bool = True


async def _support_assigned(user_id: str) -> Optional[dict]:
    st = await db.support_status.find_one({'user_id': user_id}, {'_id': 0, 'assigned': 1})
    return (st or {}).get('assigned')


@app.post('/api/admin/support/claim/{handle}')
async def support_claim(handle: str, body: SupportClaim, a: dict = Depends(require_support)):
    """Claim a support chat so other staff can see who is handling it (or release it)."""
    user = await db.profiles.find_one({'handle': handle}, {'_id': 0, 'id': 1})
    if not user:
        raise HTTPException(404, 'User not found')
    assigned = {'id': a['id'], 'handle': a['handle'], 'display_name': a.get('display_name'),
                'at': datetime.now(timezone.utc).isoformat()} if body.claim else None
    await db.support_status.update_one({'user_id': user['id']}, {'$set': {'user_id': user['id'], 'assigned': assigned}}, upsert=True)
    await audit(a, 'support_claimed' if body.claim else 'support_released', handle, '')
    return {'ok': True, 'assigned': assigned}


@app.get('/api/admin/support/threads')
async def support_threads(a: dict = Depends(require_support)):
    """All support conversations (users who have messaged the bot). Visible to
    super_admin, co_admin and moderators."""
    await ensure_bot()
    seen = {}
    async for m in db.dms.find({'participants': BOT_ID}).sort('created_at', -1):
        others = [p for p in m['participants'] if p != BOT_ID]
        oid = others[0] if others else None
        if not oid or oid in seen:
            continue
        prof = await db.profiles.find_one({'id': oid}, {'_id': 0})
        if not prof:
            continue
        last_txt = dec(m['content_enc']) if m.get('content_enc') else ''
        preview = ('📷 Photo' if m.get('media_url') and not last_txt else last_txt)[:90]
        unread = await db.dms.count_documents({'room': m['room'], 'sender_id': oid,
                                               'support_read': {'$ne': True}})
        solved = await _support_solved(oid)
        seen[oid] = {'user': _bot_profile_card(prof, a['id']),
                     'last': preview, 'created_at': m['created_at'],
                     'from_user': m['sender_id'] == oid, 'unread': 0 if solved else unread, 'solved': solved,
                     'assigned': await _support_assigned(oid)}
    out = list(seen.values())
    out.sort(key=lambda t: t['created_at'], reverse=True)
    # Unread first, then open chats, then solved — newest first within each group.
    out.sort(key=lambda t: 0 if t['unread'] else (2 if t['solved'] else 1))
    return out


@app.get('/api/admin/support/threads/{handle}')
async def support_thread(handle: str, a: dict = Depends(require_support)):
    await ensure_bot()
    user = await db.profiles.find_one({'handle': handle}, {'_id': 0})
    if not user:
        raise HTTPException(404, 'User not found')
    room = dm_room(BOT_ID, user['id'])
    out = []
    async for m in db.dms.find({'room': room}).sort('created_at', 1).limit(500):
        if m.get('deleted'):
            continue
        out.append({'id': m['id'], 'text': dec(m['content_enc']) if m.get('content_enc') else '',
                    'media_url': m.get('media_url'), 'media_type': m.get('media_type'),
                    'created_at': m['created_at'], 'from_bot': m['sender_id'] == BOT_ID,
                    'replied_by': m.get('replied_by')})
    # Mark the user's inbound messages as read by the support team.
    await db.dms.update_many({'room': room, 'sender_id': user['id']}, {'$set': {'support_read': True}})
    return {'user': _bot_profile_card(user, a['id']), 'messages': out, 'solved': await _support_solved(user['id']),
            'assigned': await _support_assigned(user['id'])}


class SupportReply(BaseModel):
    text: str


@app.post('/api/admin/support/reply/{handle}')
async def support_reply(handle: str, body: SupportReply, a: dict = Depends(require_support)):
    """Reply to a user AS the Skali support bot."""
    await ensure_bot()
    user = await db.profiles.find_one({'handle': handle}, {'_id': 0})
    if not user:
        raise HTTPException(404, 'User not found')
    text = (body.text or '').strip()
    if not text:
        raise HTTPException(400, 'Empty message')
    room = dm_room(BOT_ID, user['id'])
    now = datetime.now(timezone.utc).isoformat()
    doc = {'id': str(uuid.uuid4()), 'room': room, 'participants': [BOT_ID, user['id']],
           'sender_id': BOT_ID, 'content_enc': enc(text), 'media_url': None, 'media_type': None,
           'duration': None, 'view_once': False, 'view_once_viewed': False, 'allow_save': True,
           'pinned': False, 'replied_by': a['handle'], 'support_read': True, 'created_at': now}
    await db.dms.insert_one(dict(doc))
    msg = {'id': doc['id'], 'sender_id': BOT_ID, 'text': text, 'media_url': None,
           'media_type': None, 'duration': None, 'view_once': False,
           'view_once_viewed': False, 'allow_save': True, 'created_at': now}
    try:
        await manager.broadcast(room, {'type': 'dm', 'message': msg})
    except Exception:
        pass
    await push_to_user(user['id'], f'#{BOT_HANDLE}', text[:100], {'url': f'/messages/{BOT_HANDLE}'})
    await audit(a, 'support_reply', handle, text[:120])
    return {'ok': True, **msg}


@app.get('/api/support/bot')
async def support_bot_info(u: dict = Depends(get_current_user)):
    """Public handle of the support bot so the client can open a chat with it."""
    b = await ensure_bot()
    return {'handle': b['handle'], 'display_name': b['display_name'], 'avatar_url': b.get('avatar_url')}


# ============================================================================
#  Creator accounts — manual admin assignment (pre Yoti/Stripe)
# ============================================================================

@app.get('/api/admin/creators')
async def admin_list_creators(a: dict = Depends(require_admin)):
    """Everyone who currently has manually-granted creator access."""
    out = []
    async for p in db.profiles.find({'creator_override': True}, {'_id': 0}).sort('created_at', -1):
        out.append({'id': p['id'], 'handle': p['handle'], 'display_name': p['display_name'],
                    'avatar_url': p.get('avatar_url'), 'email': p.get('email'),
                    'account_type': acct_type(p),
                    'account_nsfw': is_adult_account(p), 'creator_type': p.get('creator_type')})
    return out


@app.post('/api/admin/users/{handle}/creator')
async def admin_grant_creator(handle: str, a: dict = Depends(require_admin)):
    """Manually grant creator access (unlocks Creator Hub / monetisation tools)
    without requiring Yoti identity + Stripe. Reversible."""
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    upd = {'creator_override': True}
    if acct_type(prof) not in ('premium', 'verified'):
        upd['account_type'] = 'verified'
    await db.profiles.update_one({'id': prof['id']}, {'$set': upd})
    await audit(a, 'grant_creator', handle, 'manual creator access')
    return {'ok': True, 'handle': handle, 'is_creator': True}


@app.delete('/api/admin/users/{handle}/creator')
async def admin_revoke_creator(handle: str, a: dict = Depends(require_admin)):
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    await db.profiles.update_one({'id': prof['id']}, {'$set': {'creator_override': False}})
    await audit(a, 'revoke_creator', handle, '')
    return {'ok': True, 'handle': handle, 'is_creator': False}


# ============================================================================
#  Stories — Instagram-style, 24h expiry, tap avatar to view
# ============================================================================

STORY_TTL_HOURS = 24


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _has_active_story(author_id: str) -> bool:
    return await db.stories.count_documents(
        {'author_id': author_id, 'expires_at': {'$gt': _now_iso()}}) > 0


def _story_active_q() -> dict:
    return {'expires_at': {'$gt': _now_iso()}}


class StoryCreate(BaseModel):
    media_url: str
    media_type: Optional[str] = 'image'   # image | video
    caption: Optional[str] = ''


def _story_item(s: dict, viewer_id: str, is_owner: bool) -> dict:
    viewers = s.get('viewers') or []
    return {'id': s['id'], 'media_url': s.get('media_url'),
            'media_type': s.get('media_type', 'image'), 'caption': s.get('caption', ''),
            'created_at': s['created_at'], 'expires_at': s['expires_at'],
            'viewed': viewer_id in viewers, 'mine': is_owner,
            'viewer_count': len(viewers) if is_owner else None}


@app.post('/api/stories')
async def create_story(body: StoryCreate, u: dict = Depends(get_current_user)):
    if not (body.media_url or '').strip():
        raise HTTPException(400, 'A photo or video is required')
    now = datetime.now(timezone.utc)
    doc = {'id': str(uuid.uuid4()), 'author_id': u['id'],
           'media_url': body.media_url.strip(),
           'media_type': (body.media_type or 'image'),
           'caption': (body.caption or '')[:200],
           'created_at': now.isoformat(),
           'expires_at': (now + timedelta(hours=STORY_TTL_HOURS)).isoformat(),
           'viewers': []}
    await db.stories.insert_one(dict(doc))
    return {'id': doc['id'], 'expires_at': doc['expires_at']}


@app.get('/api/stories')
async def stories_feed(u: dict = Depends(get_current_user)):
    """Story rings for the current user + everyone they follow (active, grouped by author)."""
    ids = {u['id']}
    async for f in db.follows.find({'follower_id': u['id'], 'status': 'approved'}):
        ids.add(f['target_id'])
    groups: dict = {}
    async for s in db.stories.find({'author_id': {'$in': list(ids)}, **_story_active_q()}).sort('created_at', 1):
        groups.setdefault(s['author_id'], []).append(s)
    out = []
    for aid, items in groups.items():
        prof = await db.profiles.find_one({'id': aid}, {'_id': 0})
        if not prof:
            continue
        is_self = aid == u['id']
        all_viewed = all((u['id'] in (it.get('viewers') or [])) for it in items)
        out.append({
            'user': {'id': aid, 'handle': prof['handle'], 'display_name': prof['display_name'],
                     'avatar_url': prof.get('avatar_url'), 'account_type': acct_type(prof),
                     'role': effective_role(prof)},
            'is_self': is_self, 'all_viewed': all_viewed,
            'latest': items[-1]['created_at'],
            'stories': [_story_item(it, u['id'], is_self) for it in items],
        })
    out.sort(key=lambda g: g['latest'], reverse=True)
    out.sort(key=lambda g: (0 if g['is_self'] else 1, 0 if not g['all_viewed'] else 1))
    return out


@app.get('/api/stories/{handle}')
async def stories_of_user(handle: str, u: dict = Depends(get_current_user)):
    prof = await db.profiles.find_one({'handle': handle}, {'_id': 0})
    if not prof:
        raise HTTPException(404, 'User not found')
    is_self = prof['id'] == u['id']
    items = []
    async for s in db.stories.find({'author_id': prof['id'], **_story_active_q()}).sort('created_at', 1):
        items.append(_story_item(s, u['id'], is_self))
    return {'user': {'id': prof['id'], 'handle': prof['handle'], 'display_name': prof['display_name'],
                     'avatar_url': prof.get('avatar_url'), 'account_type': acct_type(prof),
                     'role': effective_role(prof)},
            'is_self': is_self, 'stories': items}


@app.post('/api/stories/{story_id}/view')
async def view_story(story_id: str, u: dict = Depends(get_current_user)):
    s = await db.stories.find_one({'id': story_id})
    if not s:
        raise HTTPException(404, 'Story not found')
    if s['author_id'] != u['id']:
        await db.stories.update_one({'id': story_id}, {'$addToSet': {'viewers': u['id']}})
    return {'ok': True}


@app.get('/api/stories/{story_id}/viewers')
async def story_viewers(story_id: str, u: dict = Depends(get_current_user)):
    s = await db.stories.find_one({'id': story_id})
    if not s:
        raise HTTPException(404, 'Story not found')
    if s['author_id'] != u['id']:
        raise HTTPException(403, 'Only the author can see who viewed a story')
    out = []
    for vid in (s.get('viewers') or []):
        p = await db.profiles.find_one({'id': vid}, {'_id': 0})
        if p:
            out.append({'handle': p['handle'], 'display_name': p['display_name'],
                        'avatar_url': p.get('avatar_url')})
    return out


@app.delete('/api/stories/{story_id}')
async def delete_story(story_id: str, u: dict = Depends(get_current_user)):
    s = await db.stories.find_one({'id': story_id})
    if not s:
        raise HTTPException(404, 'Story not found')
    if s['author_id'] != u['id'] and not is_admin_user(u):
        raise HTTPException(403, 'Not allowed')
    await db.stories.delete_one({'id': story_id})
    return {'ok': True}


# ============================================================================
#  Adult content creators — admin designation (Trust & Safety)
#  An admin can flag an account as an ADULT content creator: NSFW badge shown
#  everywhere, creator mode + the 'adult' category switched on, and (a TEMPORARY
#  admin override until Yoti age-verification is wired) age marked verified so
#  the adult creator tools unlock. Fully reversible.
# ============================================================================

@app.post('/api/admin/users/{handle}/adult-creator')
async def admin_grant_adult_creator(handle: str, a: dict = Depends(require_admin)):
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    if prof.get('is_minor'):
        raise HTTPException(403, 'This account is a minor and cannot be an adult creator')
    # Admin override of age verification (temporary until Yoti). Never fabricates
    # identity verification — only the age gate needed for adult creator tools.
    v = verification_view(prof)
    v['age'] = {**v.get('age', {}), 'status': 'verified', 'provider': 'admin', 'method': 'admin_override'}
    upd = {
        'account_nsfw': True,
        'is_creator': True,
        'creator_type': 'adult',
        'creator_override': True,
        'adult_admin_grant': True,
        'verification': v,
        'nsfw_flipped_at': prof.get('nsfw_flipped_at') or datetime.now(timezone.utc).isoformat(),
    }
    if acct_type(prof) not in ('premium', 'verified'):
        upd['account_type'] = 'verified'
    await db.profiles.update_one({'id': prof['id']}, {'$set': upd})
    await audit(a, 'grant_adult_creator', handle, 'admin override (age-verify bypassed)')
    return {'ok': True, 'handle': handle, 'account_nsfw': True, 'creator_type': 'adult'}


@app.delete('/api/admin/users/{handle}/adult-creator')
async def admin_revoke_adult_creator(handle: str, a: dict = Depends(require_admin)):
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    upd = {'account_nsfw': False, 'creator_type': None, 'adult_admin_grant': False}
    # If the adult status came from an admin override, roll the age override back too
    # (leave any genuine Yoti verification untouched).
    if prof.get('adult_admin_grant'):
        v = verification_view(prof)
        if (v.get('age') or {}).get('provider') == 'admin':
            v['age'] = {**v.get('age', {}), 'status': 'unverified', 'provider': None, 'method': None}
            upd['verification'] = v
    await db.profiles.update_one({'id': prof['id']}, {'$set': upd})
    await audit(a, 'revoke_adult_creator', handle, '')
    return {'ok': True, 'handle': handle, 'account_nsfw': False}


# ============================================================================
#  Live streaming — Instagram-style "Go Live" (one host publishes, many watch).
#  Reuses LiveKit (already powering calls). Audience is either the host's
#  Followers (tier 2 & 3) or Inner Circle only (tier 3). Live chat, hearts and
#  the viewer count run over the existing WebSocket manager.
# ============================================================================

# Tier 1 (public) is Twitch-style open discovery; tier 2 (followers) and tier 3
# (inner circle) keep the private gating. 'group' streams only to a group-DM.
LIVE_AUDIENCES = {'public', 'followers', 'inner', 'group'}

# Twitch-style stream categories. `key` is stored; `label`/`icon` drive the UI.
LIVE_CATEGORIES = [
    {'key': 'gaming', 'label': 'Gaming'},
    {'key': 'just_chatting', 'label': 'Just Chatting'},
    {'key': 'music', 'label': 'Music'},
    {'key': 'creative', 'label': 'Creative'},
    {'key': 'irl', 'label': 'IRL'},
    {'key': 'sports', 'label': 'Sports'},
]
LIVE_CATEGORY_KEYS = {c['key'] for c in LIVE_CATEGORIES}


class LiveStart(BaseModel):
    audience: str = 'public'         # 'public' | 'followers' | 'inner' | 'group'
    category: Optional[str] = 'just_chatting'
    save: Optional[bool] = False     # save the finished broadcast to the host's wall
    title: Optional[str] = ''
    group_id: Optional[str] = None   # required when audience == 'group'
    kind: Optional[str] = 'story'    # 'story' = Live Story (everyone) | 'stream' = Content Streaming (creators)


def _live_room_count(live_id: str) -> int:
    try:
        return max(0, len(manager.rooms.get('live:' + live_id, set())))
    except Exception:
        return 0


def _live_out(s: dict) -> dict:
    return {'id': s['id'], 'host': s.get('host'), 'audience': s.get('audience'),
            'category': s.get('category') or 'just_chatting',
            'title': s.get('title', ''), 'status': s.get('status'),
            'started_at': s.get('started_at'),
            'viewers': ((s.get('lk_viewers') or 0) if s.get('source') == 'obs' else _live_room_count(s['id']))
                       if s.get('status') == 'live' else (s.get('peak_viewers') or 0),
            'source': s.get('source') or 'camera',
            'kind': 'stream' if s.get('source') == 'obs' else (s.get('kind') or 'stream'),
            'peak_viewers': s.get('peak_viewers', 0),
            'group_id': s.get('group_id'),
            'save': bool(s.get('save'))}


async def _can_watch_live(viewer_id: str, s: dict) -> bool:
    host = s['host_id']
    if viewer_id == host:
        return True
    if await is_blocked_between(viewer_id, host):
        return False
    if await adult_minor_barrier(viewer_id, host):
        return False
    aud = s.get('audience')
    if aud == 'public':
        return True
    if aud == 'group':
        g = await db.groups.find_one({'id': s.get('group_id')})
        return bool(g and viewer_id in g.get('members', []))
    if aud == 'inner':
        return await in_inner(host, viewer_id)
    return await is_follower(viewer_id, host) or await in_inner(host, viewer_id)


async def _notify_live(doc: dict, host_user: dict):
    host = doc['host_id']
    targets = set()
    aud = doc['audience']
    if aud == 'group':
        g = await db.groups.find_one({'id': doc.get('group_id')})
        for m in (g or {}).get('members', []):
            targets.add(m)
    elif aud == 'inner':
        async for r in db.inner.find({'owner_id': host, 'status': 'accepted'}):
            targets.add(r['member_id'])
    else:
        # public + followers both ping followers and inner circle.
        async for f in db.follows.find({'target_id': host, 'status': 'approved'}):
            targets.add(f['follower_id'])
        async for r in db.inner.find({'owner_id': host, 'status': 'accepted'}):
            targets.add(r['member_id'])
    payload = {'type': 'live_started', 'live': _live_out(doc)}
    title = doc.get('title') or ''
    activity_text = 'is live now' + (f' · {title}' if title else '')
    push_title = f"#{host_user['handle']} is live"
    push_body = title or 'Tap to watch the stream'
    push_data = {'type': 'live', 'live_id': doc['id'], 'url': '/'}
    # Live alerts: fans can switch alerts off per creator; tapping opens the stream.
    try:
        import live_alerts as _la
        if aud == 'public':
            targets |= await _la.alerts_subscribed_for(host)
        targets -= await _la.alerts_disabled_for(host)
        push_data['url'] = _la.watch_url(doc)
    except Exception as e:
        log.warning('live alert prefs unavailable: %s', e)
    for t in targets:
        if t == host:
            continue
        await manager.broadcast('user:' + t, payload)
        try:
            await add_activity(t, 'live', host_user, activity_text)
        except Exception as e:
            log.warning('live activity failed: %s', e)
        try:
            await push_to_user(t, push_title, push_body, push_data)
        except Exception as e:
            log.warning('live push failed: %s', e)


# Going live is temporarily limited to staff (moderator / co-admin / super admin) plus
# anyone the owner (super admin) grants streaming access to.
def can_go_live(prof: dict) -> bool:
    return bool(prof) and (effective_role(prof) in MOD_ROLES or is_admin_user(prof) or bool(prof.get('can_stream')))


def require_can_go_live(prof: dict):
    if not can_go_live(prof):
        raise HTTPException(403, 'Going live is currently limited to the Skali team and invited streamers.')


class StreamerBody(BaseModel):
    handle: str


@app.get('/api/admin/streamers')
async def admin_list_streamers(a: dict = Depends(require_admin)):
    out = []
    async for p in db.profiles.find({'can_stream': True}, {'_id': 0}):
        out.append({'id': p['id'], 'handle': p['handle'], 'display_name': p['display_name'],
                    'avatar_url': p.get('avatar_url'), 'granted_at': p.get('can_stream_at')})
    return out


@app.post('/api/admin/streamers/assign')
async def admin_assign_streamer(body: StreamerBody, a: dict = Depends(require_admin)):
    if effective_role(a) != 'super_admin':
        raise HTTPException(403, 'Only the owner (Super Admin) can grant streaming access')
    handle = body.handle.strip().lstrip('#@')
    prof = await db.profiles.find_one({'handle': handle})
    if not prof:
        raise HTTPException(404, 'User not found')
    await db.profiles.update_one({'id': prof['id']}, {'$set': {'can_stream': True,
                                 'can_stream_at': datetime.now(timezone.utc).isoformat()}})
    await audit(a, 'grant_streaming', handle, 'can_stream=true')
    return {'ok': True, 'handle': handle}


@app.post('/api/admin/streamers/remove')
async def admin_remove_streamer(body: StreamerBody, a: dict = Depends(require_admin)):
    if effective_role(a) != 'super_admin':
        raise HTTPException(403, 'Only the owner (Super Admin) can remove streaming access')
    handle = body.handle.strip().lstrip('#@')
    res = await db.profiles.update_one({'handle': handle}, {'$set': {'can_stream': False}})
    if not res.matched_count:
        raise HTTPException(404, 'User not found')
    await audit(a, 'revoke_streaming', handle, 'can_stream=false')
    return {'ok': True, 'handle': handle}


@app.post('/api/live/start')
async def live_start(body: LiveStart, u: dict = Depends(get_current_user)):
    kind = 'stream' if body.kind == 'stream' else 'story'
    if kind == 'stream':
        require_can_go_live(u)
    if not LIVEKIT_API_KEY or not LIVEKIT_API_SECRET:
        raise HTTPException(500, 'LiveKit is not configured on the server yet.')
    audience = body.audience if body.audience in LIVE_AUDIENCES else 'public'
    category = body.category if body.category in LIVE_CATEGORY_KEYS else ('live_story' if kind == 'story' else 'just_chatting')
    group_id = None
    if audience == 'group':
        group_id = (body.group_id or '').strip()
        g = await db.groups.find_one({'id': group_id})
        if not g or u['id'] not in g.get('members', []):
            raise HTTPException(403, 'You can only stream into a group you belong to.')
    # Only one active broadcast per host — end any previous one first.
    await db.live_streams.update_many(
        {'host_id': u['id'], 'status': 'live'},
        {'$set': {'status': 'ended', 'ended_at': datetime.now(timezone.utc).isoformat()}})
    live_id = uuid.uuid4().hex[:12]
    room = f'live-{live_id}'
    doc = {
        'id': live_id, 'room': room, 'host_id': u['id'],
        'host': {'handle': u['handle'], 'display_name': u['display_name'],
                 'avatar_url': u.get('avatar_url'), 'account_nsfw': is_adult_account(u),
                 'role': effective_role(u)},
        'audience': audience, 'category': category, 'group_id': group_id, 'kind': kind,
        'title': (body.title or '')[:120], 'save': bool(body.save),
        'status': 'live', 'peak_viewers': 0,
        'started_at': datetime.now(timezone.utc).isoformat(),
    }
    await db.live_streams.insert_one(dict(doc))
    token = (lk_api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
             .with_identity(u['id']).with_name(f"#{u['handle']}")
             .with_ttl(timedelta(hours=4))
             .with_grants(lk_api.VideoGrants(room_join=True, room=room,
                                             can_publish=True, can_subscribe=True)))
    try:
        await _notify_live(doc, u)
    except Exception as e:
        log.warning('live notify failed: %s', e)
    return {'id': live_id, 'room': room, 'server_url': LIVEKIT_URL,
            'participant_token': token.to_jwt(), 'audience': audience,
            'category': category, 'save': bool(body.save)}


@app.get('/api/live/categories')
async def live_categories(u: dict = Depends(get_current_user)):
    """Category list with a live-count, for the discovery page chips."""
    counts: dict = {}
    async for s in db.live_streams.find({'status': 'live'}):
        if s.get('audience') == 'public' or await _can_watch_live(u['id'], s):
            k = s.get('category') or 'just_chatting'
            counts[k] = counts.get(k, 0) + 1
    return [{**c, 'live': counts.get(c['key'], 0)} for c in LIVE_CATEGORIES]


@app.get('/api/live')
async def live_list(u: dict = Depends(get_current_user), category: Optional[str] = None):
    out = []
    async for s in db.live_streams.find({'status': 'live'}).sort('started_at', -1).limit(100):
        if category and (s.get('category') or 'just_chatting') != category:
            continue
        if await _can_watch_live(u['id'], s):
            out.append(_live_out(s))
    # Busiest streams first (Twitch-style), then most recent.
    out.sort(key=lambda x: (x.get('viewers', 0), x.get('started_at', '')), reverse=True)
    return out


@app.get('/api/streamers')
async def streamers(u: dict = Depends(get_current_user), q: Optional[str] = None):
    """Find > Streamers: creators who can Content Stream, plus who is streaming right now."""
    import live_alerts as _la
    term = (q or '').strip().lstrip('#@').lower()
    live_by_host = {}
    async for s in db.live_streams.find({'status': 'live'}).sort('started_at', -1):
        if s.get('source') != 'obs' and (s.get('kind') or 'stream') != 'stream':
            continue
        if s['host_id'] not in live_by_host and await _can_watch_live(u['id'], s):
            live_by_host[s['host_id']] = _live_out(s)
    query = {'$or': [{'can_stream': True}, {'role': {'$in': list(MOD_ROLES)}}, {'is_admin': True},
                     {'email': {'$in': list(ADMIN_EMAILS)}}, {'id': {'$in': list(live_by_host)}}]}
    creators = []
    async for p in db.profiles.find(query, {'_id': 0}).limit(300):
        if not (can_go_live(p) or p['id'] in live_by_host):
            continue
        if term and term not in (p.get('handle') or '').lower() and term not in (p.get('display_name') or '').lower():
            continue
        if p['id'] != u['id'] and await is_blocked_between(u['id'], p['id']):
            continue
        lv = live_by_host.get(p['id'])
        creators.append({'id': p['id'], 'handle': p['handle'], 'display_name': p.get('display_name'),
                         'avatar_url': p.get('avatar_url'), 'live': lv, 'is_self': p['id'] == u['id'],
                         'alert': p['id'] != u['id'] and await _la.alert_enabled(u['id'], p['id'])})
    creators.sort(key=lambda c: (c['live'] is None, (c['display_name'] or '').lower()))
    return {'live': [c for c in creators if c['live']], 'creators': creators}


@app.get('/api/live/past/{handle}')
async def live_past(handle: str, u: dict = Depends(get_current_user)):
    """A host's ended streams — powers the profile 'Past Streams' list."""
    host = await db.profiles.find_one({'handle': handle.lstrip('#').lower()}, {'_id': 0})
    if not host:
        raise HTTPException(404, 'User not found')
    out = []
    async for s in db.live_streams.find({'host_id': host['id'], 'status': 'ended'}).sort('started_at', -1).limit(30):
        started = s.get('started_at'); ended = s.get('ended_at')
        dur = None
        try:
            if started and ended:
                dur = int((datetime.fromisoformat(ended) - datetime.fromisoformat(started)).total_seconds())
        except Exception:
            dur = None
        out.append({'id': s['id'], 'title': s.get('title', ''),
                    'category': s.get('category') or 'just_chatting',
                    'peak_viewers': s.get('peak_viewers', 0),
                    'started_at': started, 'ended_at': ended, 'duration': dur,
                    'saved': bool(s.get('save'))})
    return out


@app.post('/api/live/{live_id}/join')
async def live_join(live_id: str, u: dict = Depends(get_current_user)):
    if not LIVEKIT_API_KEY or not LIVEKIT_API_SECRET:
        raise HTTPException(500, 'LiveKit is not configured on the server yet.')
    s = await db.live_streams.find_one({'id': live_id})
    if not s or s.get('status') != 'live':
        raise HTTPException(404, 'This live stream has ended')
    if not await _can_watch_live(u['id'], s):
        raise HTTPException(403, 'This live stream is not available to you')
    is_host = s['host_id'] == u['id']
    token = (lk_api.AccessToken(LIVEKIT_API_KEY, LIVEKIT_API_SECRET)
             .with_identity(u['id']).with_name(f"#{u['handle']}")
             .with_ttl(timedelta(hours=4))
             .with_grants(lk_api.VideoGrants(room_join=True, room=s['room'],
                                             can_publish=is_host, can_subscribe=True)))
    return {'id': live_id, 'room': s['room'], 'server_url': LIVEKIT_URL,
            'participant_token': token.to_jwt(), 'is_host': is_host,
            'host': s.get('host'), 'title': s.get('title', ''),
            'category': s.get('category') or 'just_chatting', 'audience': s['audience']}


@app.post('/api/live/{live_id}/end')
async def live_end(live_id: str, u: dict = Depends(get_current_user)):
    s = await db.live_streams.find_one({'id': live_id})
    if not s:
        raise HTTPException(404, 'Not found')
    if s['host_id'] != u['id'] and not is_admin_user(u):
        raise HTTPException(403, 'Only the host can end this live stream')
    await db.live_streams.update_one(
        {'id': live_id},
        {'$set': {'status': 'ended', 'ended_at': datetime.now(timezone.utc).isoformat()}})
    await manager.broadcast('live:' + live_id, {'type': 'live_ended'})
    return {'ok': True, 'save': bool(s.get('save')), 'audience': s['audience']}


@app.websocket('/api/ws/live/{live_id}')
async def ws_live(ws: WebSocket, live_id: str):
    """Live-stream side channel: chat, hearts and the live viewer count."""
    import json as _json
    token = ws.query_params.get('token')
    try:
        claims = decode_jwt(token) if token else None
        me_id = claims['sub']
    except Exception:
        await ws.close(code=1008); return
    prof = await db.profiles.find_one({'id': me_id}, {'_id': 0})
    s = await db.live_streams.find_one({'id': live_id})
    if not prof or not s:
        await ws.close(code=1008); return
    if not await _can_watch_live(me_id, s):
        await ws.close(code=1008); return
    room = 'live:' + live_id
    who = {'handle': prof['handle'], 'display_name': prof['display_name'],
           'avatar_url': prof.get('avatar_url'), 'account_nsfw': is_adult_account(prof),
           'role': effective_role(prof)}

    def _count() -> int:
        return max(0, len(manager.rooms.get(room, set())))

    await manager.connect(room, ws)
    n = _count()
    if n > (s.get('peak_viewers') or 0):
        await db.live_streams.update_one({'id': live_id}, {'$set': {'peak_viewers': n}})
    await manager.broadcast(room, {'type': 'viewers', 'count': n})
    await manager.broadcast(room, {'type': 'system', 'text': f"{prof['display_name']} joined", 'who': who})
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = _json.loads(raw)
            except Exception:
                continue
            typ = msg.get('type')
            if typ == 'chat':
                text = str(msg.get('text', ''))[:400].strip()
                if text:
                    await manager.broadcast(room, {'type': 'chat', 'who': who, 'text': text,
                                                   'at': datetime.now(timezone.utc).isoformat()})
            elif typ == 'heart':
                await manager.broadcast(room, {'type': 'heart', 'who': who})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        manager.disconnect(room, ws)
        try:
            await manager.broadcast(room, {'type': 'viewers', 'count': _count()})
        except Exception:
            pass


# ---- Phase 2 (web): OBS streaming + live chat moderation + 24h VODs — isolated module ----
try:
    import sys as _sys
    import streaming as _streaming
    _streaming.setup(app, _sys.modules[__name__])
except Exception as _e:
    log.warning('streaming module disabled: %s', _e)


# ---- Creator Studio > Analytics — isolated, additive module ----
try:
    import sys as _sys
    import creator_analytics as _creator_analytics
    _creator_analytics.setup(app, _sys.modules[__name__])
except Exception as _e:
    log.warning('creator analytics module disabled: %s', _e)


# ---- Live alerts + 24h stream replays — isolated, additive module ----
try:
    import sys as _sys
    import live_alerts as _live_alerts
    _live_alerts.setup(app, _sys.modules[__name__])
except Exception as _e:
    log.warning('live alerts module disabled: %s', _e)
