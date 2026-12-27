import os, time, jwt, base64, sys
os.environ.update({'SUPABASE_JWT_SECRET': 'local-test-secret', 'DB_NAME': 'test_call_check', 'DM_ENC_KEY': base64.b64encode(os.urandom(32)).decode()})
sys.path.insert(0, '/app/backend')
import server, asyncio
from fastapi.testclient import TestClient
_sleep = asyncio.sleep
async def fast(s): await _sleep(0.1)
server.asyncio.sleep = fast
tok = lambda s: {'Authorization': 'Bearer ' + jwt.encode({'sub': s, 'email': s + '@t.io', 'aud': 'authenticated', 'exp': int(time.time()) + 3600}, 'local-test-secret', algorithm='HS256')}
with TestClient(server.app) as c:
    c.portal.call(lambda: server.client.drop_database('test_call_check'))  # throwaway test DB
    A = tok('ua'); c.get('/api/me', headers=A)
    assert c.post('/api/push/test-call', headers=A).json()['ok']
    for _ in range(30):
        r = c.get('/api/push/test-call', headers=A).json()
        if r['report'] is not None: break
        time.sleep(0.2)
    print(r); assert isinstance(r['report'], list)
    print('TEST CALL CHECK PASSED')
    c.portal.call(lambda: server.client.drop_database('test_call_check'))
