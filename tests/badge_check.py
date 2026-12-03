import os, time, jwt, base64, sys, types
os.environ['SUPABASE_JWT_SECRET'] = 'local-test-secret'
os.environ['DB_NAME'] = 'badge_check'
os.environ['DM_ENC_KEY'] = base64.b64encode(os.urandom(32)).decode()
sys.path.insert(0, '/app/backend')
import server
from firebase_admin import messaging
from fastapi.testclient import TestClient
sent = []
messaging.send = lambda msg, *a, **k: sent.append(msg) or 'ok'
server._init_fcm = lambda: True
tok = lambda s: {'Authorization': 'Bearer ' + jwt.encode({'sub': s, 'email': s + '@t.io', 'aud': 'authenticated', 'exp': int(time.time()) + 3600}, 'local-test-secret', algorithm='HS256')}
with TestClient(server.app) as c:
    A, B = tok('ua'), tok('ub')
    c.get('/api/me', headers=A); hb = c.get('/api/me', headers=B).json()['handle']
    async def yes(*a): return True
    server.can_dm = yes
    c.portal.call(lambda: server.db.device_tokens.insert_one({'user_id': 'ub', 'token': 'tok-b', 'platform': 'ios'}))
    for i in range(3):
        c.post(f'/api/dms/{hb}', json={'text': f'hi {i}'}, headers=A)
    badges = [m.apns.payload.aps.badge for m in sent if m.token == 'tok-b']
    print('badges', badges)
    print('unread', c.get('/api/unread', headers=B).json())
    print('encoded aps', messaging._MessageEncoder().default(sent[-1])['apns'] if hasattr(messaging, '_MessageEncoder') else 'n/a')
    c.portal.call(lambda: server.client.drop_database('badge_check'))
