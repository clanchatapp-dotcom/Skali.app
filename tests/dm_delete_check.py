import os, time, jwt, base64, sys
os.environ['SUPABASE_JWT_SECRET'] = 'local-test-secret'
os.environ['DB_NAME'] = 'dm_delete_check'
os.environ['DM_ENC_KEY'] = base64.b64encode(os.urandom(32)).decode()
sys.path.insert(0, '/app/backend')
import server
from fastapi.testclient import TestClient
async def fake_push(*a, **k): pass
server.push_to_user = fake_push
tok = lambda s: {'Authorization': 'Bearer ' + jwt.encode({'sub': s, 'email': s + '@t.io', 'aud': 'authenticated', 'exp': int(time.time()) + 3600}, 'local-test-secret', algorithm='HS256')}
with TestClient(server.app) as c:
    c.portal.call(lambda: server.client.drop_database('dm_delete_check'))  # isolated throwaway test DB only
    A, B = tok('ua'), tok('ub')
    ha = c.get('/api/me', headers=A).json()['handle']; hb = c.get('/api/me', headers=B).json()['handle']
    async def yes(*a): return True
    server.can_dm = yes
    c.post(f'/api/dms/{hb}', json={'text': 'one'}, headers=A)
    peers = lambda H: [t['user']['handle'] for t in c.get('/api/dms', headers=H).json()]
    assert hb in peers(A) and ha in peers(B)
    assert c.delete(f'/api/dms/{ha}', headers=B).json()['ok']
    assert ha not in peers(B) and hb in peers(A), 'only deleted for B'
    assert c.get(f'/api/dms/{ha}', headers=B).json()['messages'] == []
    assert c.get('/api/unread', headers=B).json()['dms'] == sum(t['unread'] for t in c.get('/api/dms', headers=B).json())
    c.post(f'/api/dms/{hb}', json={'text': 'two'}, headers=A)
    assert [m['text'] for m in c.get(f'/api/dms/{ha}', headers=B).json()['messages']] == ['two']
    assert [m['text'] for m in c.get(f'/api/dms/{hb}', headers=A).json()['messages']] == ['one', 'two']
    print('ALL DM DELETE CHECKS PASSED')
    c.portal.call(lambda: server.client.drop_database('dm_delete_check'))
