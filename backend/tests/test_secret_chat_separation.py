# Secret chat = separate conversation: in-process FastAPI TestClient tests (throwaway DB, temp JWT secret)
import os, time, base64, asyncio
from datetime import datetime, timezone, timedelta
os.environ['SUPABASE_JWT_SECRET'] = 'local-test-secret'
os.environ['DB_NAME'] = 'TEST_secret_chat_sep'
os.environ['DM_ENC_KEY'] = base64.b64encode(os.urandom(32)).decode()
import sys; sys.path.insert(0, '/app/backend')
import jwt
import pytest
import server
from fastapi.testclient import TestClient

DBN = 'TEST_secret_chat_sep'
PUSHES = []


async def _fake_push(uid, title, body, data=None):
    PUSHES.append((uid, title, body, data))


async def _yes(*a, **k):
    return True


def tok(s):
    return {'Authorization': 'Bearer ' + jwt.encode({'sub': s, 'email': s + '@t.io', 'aud': 'authenticated',
                                                     'exp': int(time.time()) + 3600}, 'local-test-secret', algorithm='HS256')}


@pytest.fixture(scope='module')
def ctx():
    server.push_to_user = _fake_push
    server.can_dm = _yes
    with TestClient(server.app) as c:
        A, B, ADM = tok('TEST_ua'), tok('TEST_ub'), tok('TEST_uadm')
        ha = c.get('/api/me', headers=A).json()['handle']
        hb = c.get('/api/me', headers=B).json()['handle']
        hadm = c.get('/api/me', headers=ADM).json()['handle']
        server.inner_perm = _yes
        yield {'c': c, 'A': A, 'B': B, 'ADM': ADM, 'ha': ha, 'hb': hb, 'hadm': hadm}
        c.portal.call(lambda: server.client.drop_database(DBN))


def texts(c, h, handle, secret=False):
    r = c.get(f'/api/dms/{handle}' + ('?secret=true' if secret else ''), headers=h)
    assert r.status_code == 200, r.text
    return r.json()


# Send separation + push privacy
def test_send_and_separation(ctx):
    c, A, B, ha, hb = ctx['c'], ctx['A'], ctx['B'], ctx['ha'], ctx['hb']
    r = c.post(f'/api/dms/{hb}', json={'text': 'normal hello'}, headers=A); assert r.status_code == 200, r.text
    assert PUSHES[-1][1] == f'#{ha}' and PUSHES[-1][2] == 'normal hello'
    r = c.post(f'/api/dms/{hb}?secret=true', json={'text': 'secret hi'}, headers=A); assert r.status_code == 200, r.text
    assert PUSHES[-1][1:3] == ('Skali', 'Someone sent you a message')
    assert 'secret hi' not in str(PUSHES[-1]) and ha not in str(PUSHES[-1][3])
    r = c.post(f'/api/dms/{ha}', json={'text': 'normal reply'}, headers=B); assert r.status_code == 200
    r = c.post(f'/api/dms/{ha}?secret=true', json={'text': 'secret reply'}, headers=B); assert r.status_code == 200
    for who, other in ((B, ha), (A, hb)):
        norm = texts(c, who, other); sec = texts(c, who, other, True)
        nt = [m['text'] for m in norm['messages']]; st = [m['text'] for m in sec['messages']]
        assert nt == ['normal hello', 'normal reply'], nt
        assert st == ['secret hi', 'secret reply'], st
        assert norm['secret'] is False and sec['secret'] is True


# Media in secret chat never saveable
def test_secret_media_not_saveable(ctx):
    c, A, B, ha, hb = ctx['c'], ctx['A'], ctx['B'], ctx['ha'], ctx['hb']
    r = c.post(f'/api/dms/{hb}?secret=true', json={'media_url': 'https://x/y.jpg', 'media_type': 'image', 'allow_save': True}, headers=A)
    assert r.status_code == 200 and r.json()['allow_save'] is False
    r = c.post(f'/api/dms/{hb}?secret=true', json={'text': 'v', 'media_url': 'https://x/v.m4a', 'media_type': 'audio', 'allow_save': True}, headers=A)
    assert r.status_code == 200, r.text
    assert r.json()['allow_save'] is False
    r = c.post(f'/api/dms/{hb}', json={'media_url': 'https://x/n.jpg', 'media_type': 'image', 'allow_save': True}, headers=A)
    assert r.json()['allow_save'] is True
    sec = [m for m in texts(c, B, ha, True)['messages'] if m['media_url']]
    assert len(sec) == 2 and all(m['allow_save'] is False for m in sec)
    norm = [m for m in texts(c, B, ha)['messages'] if m['media_url']]
    assert len(norm) == 1 and norm[0]['allow_save'] is True
    # push for secret media must still be anonymous
    assert PUSHES[-2][1:3] == ('Skali', 'Someone sent you a message')


# Thread list returns two separate threads
def test_thread_list(ctx):
    c, B, ha = ctx['c'], ctx['B'], ctx['ha']
    c.post(f'/api/dms/{ctx["hb"]}', json={'text': 'latest normal'}, headers=ctx['A'])
    c.post(f'/api/dms/{ctx["hb"]}?secret=true', json={'text': 'latest secret'}, headers=ctx['A'])
    th = [t for t in c.get('/api/dms', headers=B).json() if t['user']['handle'] == ha]
    assert len(th) == 2, th
    s = [t for t in th if t['secret']][0]; n = [t for t in th if not t['secret']][0]
    assert s['last'] == 'Secret chat' and s['mine'] is False
    assert n['last'] == 'latest normal'
    assert 'latest secret' not in str(th)


# Unread counts per room, no double count
def test_unread(ctx):
    c, A, B, ha, hb = ctx['c'], ctx['A'], ctx['B'], ctx['ha'], ctx['hb']
    texts(c, B, ha); texts(c, B, ha, True)  # mark both read
    others = [t for t in c.get('/api/dms', headers=B).json() if t['user']['handle'] != ha]
    print('other threads', [(t['user']['handle'], t['unread']) for t in others])
    base = sum(t['unread'] for t in others)
    assert c.get('/api/unread', headers=B).json()['dms'] == base
    c.post(f'/api/dms/{hb}', json={'text': 'u1'}, headers=A)
    c.post(f'/api/dms/{hb}', json={'text': 'u2'}, headers=A)
    c.post(f'/api/dms/{hb}?secret=true', json={'text': 'us1'}, headers=A)
    assert c.get('/api/unread', headers=B).json()['dms'] == base + 3
    th = {t['secret']: t['unread'] for t in c.get('/api/dms', headers=B).json() if t['user']['handle'] == ha}
    assert th == {False: 2, True: 1}, th
    texts(c, B, ha, True)  # read only the secret chat
    assert c.get('/api/unread', headers=B).json()['dms'] == base + 2
    texts(c, B, ha)
    assert c.get('/api/unread', headers=B).json()['dms'] == base


# Scheduled secret DM delivered into secret conversation
def test_scheduled_secret(ctx):
    c, A, B, ha, hb = ctx['c'], ctx['A'], ctx['B'], ctx['ha'], ctx['hb']
    when = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    r = c.post(f'/api/dms/{hb}?secret=true', json={'text': 'sched secret', 'scheduled_at': when}, headers=A)
    assert r.status_code == 200 and r.json()['scheduled'] is True, r.text
    sid = r.json()['id']
    doc = c.portal.call(lambda: server.db.scheduled_dms.find_one({'id': sid}))
    assert doc['secret'] is True
    past = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    c.portal.call(lambda: server.db.scheduled_dms.update_one({'id': sid}, {'$set': {'deliver_at': past}}))
    n0 = len(PUSHES)

    async def one_pass():
        try:
            await asyncio.wait_for(server._scheduled_dm_worker(), timeout=3)
        except asyncio.TimeoutError:
            pass
    c.portal.call(one_pass)
    doc = c.portal.call(lambda: server.db.scheduled_dms.find_one({'id': sid}))
    assert doc['status'] == 'sent', doc
    assert 'sched secret' in [m['text'] for m in texts(c, B, ha, True)['messages']]
    assert 'sched secret' not in [m['text'] for m in texts(c, B, ha)['messages']]
    assert PUSHES[n0:] and PUSHES[-1][1:3] == ('Skali', 'Someone sent you a message')


# WebSocket rooms separation
def test_websocket_rooms(ctx):
    c, A, B, ha, hb = ctx['c'], ctx['A'], ctx['B'], ctx['ha'], ctx['hb']
    tb = B['Authorization'].split(' ')[1]
    with c.websocket_connect(f'/api/ws/dm/{ha}?token={tb}&secret=1') as ws_s, \
            c.websocket_connect(f'/api/ws/dm/{ha}?token={tb}') as ws_n:
        c.post(f'/api/dms/{hb}?secret=true', json={'text': 'ws secret'}, headers=A)
        c.post(f'/api/dms/{hb}', json={'text': 'ws normal'}, headers=A)
        s_msg = ws_s.receive_json(); n_msg = ws_n.receive_json()
        assert s_msg['message']['text'] == 'ws secret', s_msg
        assert n_msg['message']['text'] == 'ws normal', n_msg
        # one more of each to ensure no cross delivery queued before
        c.post(f'/api/dms/{hb}', json={'text': 'ws normal2'}, headers=A)
        c.post(f'/api/dms/{hb}?secret=true', json={'text': 'ws secret2'}, headers=A)
        assert ws_s.receive_json()['message']['text'] == 'ws secret2'
        assert ws_n.receive_json()['message']['text'] == 'ws normal2'


# Investigations still see secret messages with secret flag
def test_investigations_sees_secret(ctx):
    c, ADM, ha = ctx['c'], ctx['ADM'], ctx['ha']
    c.portal.call(lambda: server.db.profiles.update_one({'handle': ctx['hadm']}, {'$set': {'role': 'super_admin'}}))
    r = c.post('/api/admin/investigations/pin', json={'pin': '135790'}, headers=ADM); assert r.status_code == 200, r.text
    r = c.post('/api/admin/investigations/unlock', json={'pin': '135790'}, headers=ADM); assert r.status_code == 200, r.text
    h = {**ADM, 'X-Inv-Session': r.json()['token']}
    r = c.get(f'/api/admin/investigations/{ha}/dms?reason=TEST', headers=h); assert r.status_code == 200, r.text
    threads = r.json()['threads']
    msgs = [m for t in threads for m in t['messages']]
    sec = [m['text'] for m in msgs if m['secret']]
    assert 'secret hi' in sec and 'secret reply' in sec
    assert 'normal hello' in [m['text'] for m in msgs if not m['secret']]
    assert any(t['secret'] for t in threads)


# Validation / 404
def test_errors(ctx):
    c, A = ctx['c'], ctx['A']
    assert c.get('/api/dms/nope_nobody?secret=true', headers=A).status_code == 404
    assert c.post(f'/api/dms/{ctx["hb"]}?secret=true', json={'text': '  '}, headers=A).status_code == 400
    assert c.get(f'/api/dms/{ctx["hb"]}?secret=true').status_code in (401, 403)
