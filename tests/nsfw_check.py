import os, time, jwt, base64
os.environ['SUPABASE_JWT_SECRET'] = 'local-test-secret'
os.environ['DB_NAME'] = 'nsfw_check'
os.environ['DM_ENC_KEY'] = base64.b64encode(os.urandom(32)).decode()
import sys; sys.path.insert(0, '/app/backend')
import server
from fastapi.testclient import TestClient

tok = lambda s: {'Authorization': 'Bearer ' + jwt.encode({'sub': s, 'email': s + '@t.io', 'aud': 'authenticated', 'exp': int(time.time()) + 3600}, 'local-test-secret', algorithm='HS256')}
with TestClient(server.app) as c:
    V, C, R = tok('viewer'), tok('creator'), tok('regular')
    for h in (V, C, R):
        c.get('/api/me', headers=h)
    db = server.db
    c.portal.call(lambda: db.profiles.update_one({'id': 'viewer'}, {'$set': {'verification.age.status': 'verified', 'is_minor': False}}))
    c.portal.call(lambda: db.profiles.update_one({'id': 'creator'}, {'$set': {'account_nsfw': True, 'verification.age.status': 'verified'}}))
    print('adult post', c.post('/api/posts', json={'text': 'adult creator post', 'tier': 'public'}, headers=C).status_code)
    print('normal post', c.post('/api/posts', json={'text': 'regular post', 'tier': 'public'}, headers=R).status_code)
    texts = lambda r: [p['text'] for p in r.json()] if r.status_code == 200 else r.status_code
    print('regular feed (viewer)', texts(c.get('/api/feed', headers=V)))
    print('status regular', c.get('/api/nsfw/status', headers=R).json(), 'viewer', c.get('/api/nsfw/status', headers=V).json())
    print('unverified set pin', c.post('/api/nsfw/pin', json={'pin': '123456'}, headers=R).status_code)
    print('feed no session', c.get('/api/nsfw/feed', headers=V).status_code)
    print('set pin', c.post('/api/nsfw/pin', json={'pin': '123456'}, headers=V).json())
    print('wrong', c.post('/api/nsfw/unlock', json={'pin': '000000'}, headers=V).json())
    t = c.post('/api/nsfw/unlock', json={'pin': '123456'}, headers=V).json()['token']
    S = {**V, 'X-NSFW-Session': t}
    print('nsfw feed', texts(c.get('/api/nsfw/feed', headers=S)))
    print('creators', [p['handle'] for p in c.get('/api/nsfw/creators', headers=S).json()])
    print('session for other user', c.get('/api/nsfw/feed', headers={**R, 'X-NSFW-Session': t}).status_code)
    print('change w/o current', c.post('/api/nsfw/pin', json={'pin': '654321'}, headers=V).status_code)
    print('change with current', c.post('/api/nsfw/pin', json={'pin': '654321', 'current_pin': '123456'}, headers=V).status_code)
    print('lockout', [c.post('/api/nsfw/unlock', json={'pin': '111111'}, headers=V).status_code for _ in range(5)])
    c.portal.call(lambda: server.client.drop_database('nsfw_check'))
