import os, time, jwt, base64, sys, asyncio
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
k = ec.generate_private_key(ec.SECP256R1())
pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
os.environ.update({'SUPABASE_JWT_SECRET': 'local-test-secret', 'DB_NAME': 'voip_check', 'DM_ENC_KEY': base64.b64encode(os.urandom(32)).decode(),
                   'APNS_KEY_P8': pem.replace('\n', '\\n'), 'APNS_KEY_ID': 'ABC123', 'APNS_TEAM_ID': 'TEAM1'})
sys.path.insert(0, '/app/backend')
import server, httpx
from fastapi.testclient import TestClient
sent = []
class FakeResp:
    def __init__(s, code, body): s.status_code, s._b, s.content = code, body, b'x'
    def json(s): return s._b
async def fake_post(self, url, headers=None, json=None):
    sent.append((url, headers, json))
    return FakeResp(400, {'reason': 'BadDeviceToken'}) if 'api.push' in url and 'sandbox' not in url and json.get('type') == 'call_cancelled' else FakeResp(200, {})
httpx.AsyncClient.post = fake_post
tok = lambda s: {'Authorization': 'Bearer ' + jwt.encode({'sub': s, 'email': s + '@t.io', 'aud': 'authenticated', 'exp': int(time.time()) + 3600}, 'local-test-secret', algorithm='HS256')}
with TestClient(server.app) as c:
    c.portal.call(lambda: server.client.drop_database('voip_check'))  # throwaway test DB
    A = tok('ua'); uid = c.get('/api/me', headers=A).json()['id']
    r = c.post('/api/push/voip-register', json={'token': 'deadbeef'}, headers=A).json()
    assert r == {'ok': True, 'enabled': True}, r
    assert c.portal.call(server.send_voip_push, uid, {'type': 'incoming_call', 'uuid': server.call_uuid('room1'), 'room': 'room1'})
    url, h, body = sent[-1]
    assert url.endswith('/3/device/deadbeef') and h['apns-push-type'] == 'voip' and h['apns-topic'] == 'app.skali.mobile.voip'
    claims = jwt.decode(h['authorization'].split()[1], k.public_key(), algorithms=['ES256'])
    assert claims['iss'] == 'TEAM1' and jwt.get_unverified_header(h['authorization'].split()[1])['kid'] == 'ABC123'
    assert c.portal.call(server.send_voip_push, uid, {'type': 'call_cancelled', 'uuid': 'x', 'room': 'room1'})
    assert 'sandbox' in sent[-1][0], 'falls back to sandbox on BadDeviceToken'
    assert server.call_uuid('room1') == server.call_uuid('room1') and len(server.call_uuid('room1')) == 36
    os.environ.pop('APNS_KEY_ID'); server._apns_jwt['token'] = None
    assert c.post('/api/push/voip-register', json={'token': 'deadbeef'}, headers=A).json()['enabled'] is False
    print('ALL VOIP CHECKS PASSED')
    c.portal.call(lambda: server.client.drop_database('voip_check'))
