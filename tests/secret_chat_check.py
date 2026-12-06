import os, time, jwt, base64
os.environ['SUPABASE_JWT_SECRET'] = 'local-test-secret'
os.environ['DB_NAME'] = 'secret_chat_check'
os.environ['DM_ENC_KEY'] = base64.b64encode(os.urandom(32)).decode()
import sys; sys.path.insert(0, '/app/backend')
import server
from fastapi.testclient import TestClient
pushes = []
async def fake_push(uid, title, body, data=None): pushes.append((title, body))
server.push_to_user = fake_push
tok = lambda s: {'Authorization': 'Bearer ' + jwt.encode({'sub': s, 'email': s + '@t.io', 'aud': 'authenticated', 'exp': int(time.time()) + 3600}, 'local-test-secret', algorithm='HS256')}
with TestClient(server.app) as c:
    c.portal.call(lambda: server.client.drop_database('secret_chat_check'))  # isolated throwaway test DB only
    A, B = tok('ua'), tok('ub')
    ha = c.get('/api/me', headers=A).json()['handle']; hb = c.get('/api/me', headers=B).json()['handle']
    async def yes(*a): return True
    server.can_dm = yes
    texts = lambda: [m['text'] for m in c.get(f'/api/dms/{ha}', headers=B).json()['messages']]
    c.post(f'/api/dms/{hb}', json={'text': 'normal hello'}, headers=A)
    print(texts(), pushes); assert texts()[-1:] == ['normal hello']
    c.post(f'/api/dms/{hb}/secret', json={'secret': True}, headers=A)
    assert texts() == [], 'secret chat replaces original'
    c.post(f'/api/dms/{hb}', json={'text': 'secret hi'}, headers=A)
    c.post(f'/api/dms/{hb}', json={'media_url': 'https://x/y.jpg', 'media_type': 'image', 'allow_save': True}, headers=A)
    assert pushes[-1] == ('Skali', 'Someone sent you a message')
    h = c.get(f'/api/dms/{ha}', headers=B).json()
    assert h['secret'] and [m['text'] for m in h['messages']] == ['secret hi', ''] and not any(m['allow_save'] for m in h['messages'])
    th = c.get('/api/dms', headers=B).json(); assert [(t['last'], t['secret']) for t in th if t['user']['handle'] == ha] == [('Secret chat', True)]
    c.post(f'/api/dms/{ha}/secret', json={'secret': False}, headers=B)
    assert texts() == ['normal hello'], 'switches back to original'
    th = c.get('/api/dms', headers=B).json(); assert [(t['last'], t['secret']) for t in th if t['user']['handle'] == ha] == [('normal hello', False)]
    c.post(f'/api/dms/{hb}/secret', json={'secret': True}, headers=A)
    assert texts() == ['secret hi', ''], 'secret chat kept (legal) and returns when re-enabled'
    print('ALL SECRET TOGGLE CHECKS PASSED')
    c.portal.call(lambda: server.client.drop_database('secret_chat_check'))
