# iOS push backend check: register ios token, push_to_user message shape (APNS+android), DM push titles
import os, time, jwt, base64, sys
os.environ['SUPABASE_JWT_SECRET'] = 'local-test-secret'
os.environ['DB_NAME'] = 'ios_push_check_tmp'
os.environ['DM_ENC_KEY'] = base64.b64encode(os.urandom(32)).decode()
sys.path.insert(0, '/app/backend')
import server
from fastapi.testclient import TestClient
from firebase_admin import messaging

sent = []
messaging.send = lambda m, *a, **k: sent.append(m) or 'mid'
server._init_fcm = lambda: True
server._fcm_ready = True

tok = lambda s: {'Authorization': 'Bearer ' + jwt.encode({'sub': s, 'email': s + '@t.io', 'aud': 'authenticated', 'exp': int(time.time()) + 3600}, 'local-test-secret', algorithm='HS256')}
results = []
def check(name, cond, info=''):
    results.append((name, bool(cond))); print(('PASS' if cond else 'FAIL'), name, info)

with TestClient(server.app) as c:
    A, B = tok('TEST_ios_a'), tok('TEST_ios_b')
    ha = c.get('/api/me', headers=A).json()['handle']; meb = c.get('/api/me', headers=B).json(); hb = meb['handle']
    r = c.post('/api/push/register', json={'token': 'ios-test-token', 'platform': 'ios'}, headers=B)
    check('register 200 ok', r.status_code == 200 and r.json() == {'ok': True}, r.text)
    doc = c.portal.call(lambda: server.db.device_tokens.find_one({'user_id': meb['id']}, {'_id': 0}))
    check('token stored with platform ios', doc and doc['token'] == 'ios-test-token' and doc['platform'] == 'ios', doc)
    r2 = c.post('/api/push/register', json={'token': 'ios-test-token', 'platform': 'ios'}, headers=B)
    n = c.portal.call(lambda: server.db.device_tokens.count_documents({'user_id': meb['id']}))
    check('re-register idempotent', r2.status_code == 200 and n == 1, n)
    check('empty token 400', c.post('/api/push/register', json={'token': '  ', 'platform': 'ios'}, headers=B).status_code == 400)
    check('unauth 401/403', c.post('/api/push/register', json={'token': 'x', 'platform': 'ios'}).status_code in (401, 403))

    sent.clear()
    c.portal.call(lambda: server.push_to_user(meb['id'], 'T1', 'B1', {'url': '/x', 'n': 5}))
    m = sent[-1] if sent else None
    check('push_to_user sent 1 msg', len(sent) == 1)
    if m:
        enc = messaging._MessageEncoder().default(m) if hasattr(messaging, '_MessageEncoder') else None
        print('encoded:', enc)
        check('token', m.token == 'ios-test-token')
        check('notification title/body', m.notification.title == 'T1' and m.notification.body == 'B1')
        check('android high priority', m.android is not None and m.android.priority == 'high')
        check('apns sound default', m.apns is not None and m.apns.payload.aps.sound == 'default')
        check('data stringified', m.data == {'url': '/x', 'n': '5'})

    async def yes(*a): return True
    server.can_dm = yes
    sent.clear()
    r = c.post(f'/api/dms/{hb}', json={'text': 'normal hello'}, headers=A)
    check('normal DM 200', r.status_code == 200, r.text[:200])
    m = sent[-1] if sent else None
    check('normal DM push title/body', m and m.notification.title == f'#{ha}' and m.notification.body == 'normal hello' and m.apns.payload.aps.sound == 'default', m and (m.notification.title, m.notification.body))
    sent.clear()
    r = c.post(f'/api/dms/{hb}?secret=true', json={'text': 'secret hi'}, headers=A)
    check('secret DM 200', r.status_code == 200, r.text[:200])
    m = sent[-1] if sent else None
    check('secret DM push generic', m and m.notification.title == 'Skali' and m.notification.body == 'Someone sent you a message' and 'secret hi' not in str(m.data) and m.apns is not None, m and (m.notification.title, m.notification.body, m.data))

    d = c.delete('/api/push/register/ios-test-token', headers=B)
    n = c.portal.call(lambda: server.db.device_tokens.count_documents({'user_id': meb['id']}))
    check('unregister removes token', d.status_code == 200 and n == 0)
    c.portal.call(lambda: server.client.drop_database('ios_push_check_tmp'))

print(f"{sum(p for _, p in results)}/{len(results)} passed")
