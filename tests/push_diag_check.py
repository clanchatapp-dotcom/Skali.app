# Push diagnostics check: /api/push/test (no FCM, mocked FCM ok/fail) and /api/push/client-error upsert + auth
import os, time, jwt, base64, sys
os.environ['SUPABASE_JWT_SECRET'] = 'local-test-secret'
os.environ['DB_NAME'] = 'push_diag_check_tmp'
os.environ['DM_ENC_KEY'] = base64.b64encode(os.urandom(32)).decode()
os.environ.pop('FIREBASE_CREDENTIALS_JSON', None)
os.environ.pop('GOOGLE_APPLICATION_CREDENTIALS', None)
sys.path.insert(0, '/app/backend')
import server
from fastapi.testclient import TestClient
from firebase_admin import messaging

tok = lambda s: {'Authorization': 'Bearer ' + jwt.encode({'sub': s, 'email': s + '@t.io', 'aud': 'authenticated', 'exp': int(time.time()) + 3600}, 'local-test-secret', algorithm='HS256')}
results = []
def check(name, cond, info=''):
    results.append((name, bool(cond))); print(('PASS' if cond else 'FAIL'), name, info)

class UnregisteredError(Exception):
    pass

with TestClient(server.app) as c:
    try:
        A, B = tok('TEST_pd_a'), tok('TEST_pd_b')
        me = c.get('/api/me', headers=A).json(); c.get('/api/me', headers=B)
        # auth
        check('test unauth 401/403', c.post('/api/push/test').status_code in (401, 403))
        check('client-error unauth 401/403', c.post('/api/push/client-error', json={'platform': 'ios', 'error': 'x'}).status_code in (401, 403))
        check('client-error missing error 422', c.post('/api/push/client-error', json={'platform': 'ios'}, headers=A).status_code == 422)

        # no FCM
        server._fcm_ready = None
        c.post('/api/push/register', json={'token': 'ios-tok-1', 'platform': 'ios'}, headers=A)
        c.post('/api/push/register', json={'token': 'and-tok-1', 'platform': 'android'}, headers=A)
        r = c.post('/api/push/test', headers=A)
        j = r.json()
        check('no-fcm 200 + shape', r.status_code == 200 and j == {'server_ready': False, 'devices': [], 'device_errors': []}, j)

        # client-error upsert
        r = c.post('/api/push/client-error', json={'platform': 'ios', 'error': 'permission denied'}, headers=A)
        check('client-error 200 ok', r.status_code == 200 and r.json() == {'ok': True}, r.text)
        j = c.post('/api/push/test', headers=A).json()
        de = j['device_errors']
        check('device_errors has ios permission denied', len(de) == 1 and de[0]['platform'] == 'ios' and de[0]['error'] == 'permission denied' and 'at' in de[0] and '_id' not in de[0] and 'user_id' not in de[0], de)
        c.post('/api/push/client-error', json={'platform': 'ios', 'error': 'APNs: no valid aps-environment'}, headers=A)
        de = c.post('/api/push/test', headers=A).json()['device_errors']
        check('upsert latest wins (1 row)', len(de) == 1 and de[0]['error'] == 'APNs: no valid aps-environment', de)
        c.post('/api/push/client-error', json={'platform': 'android', 'error': 'permission prompt'}, headers=A)
        de = c.post('/api/push/test', headers=A).json()['device_errors']
        check('per-platform rows (2)', sorted(d['platform'] for d in de) == ['android', 'ios'], de)
        c.post('/api/push/client-error', json={'error': 'E' * 2000}, headers=A)
        de = c.post('/api/push/test', headers=A).json()['device_errors']
        unk = [d for d in de if d['platform'] == 'unknown']
        check('no platform -> unknown, truncated 500', len(unk) == 1 and len(unk[0]['error']) == 500, [len(d['error']) for d in de])
        jb = c.post('/api/push/test', headers=B).json()
        check('user isolation (B sees no A errors)', jb['device_errors'] == [], jb)

        # mocked FCM success
        sent = []
        messaging.send = lambda m, *a, **k: sent.append(m) or 'mid'
        server._init_fcm = lambda: True
        j = c.post('/api/push/test', headers=A).json()
        devs = j['devices']
        check('fcm ready true', j['server_ready'] is True, j)
        check('one entry per device', len(devs) == 2 and len(sent) == 2, devs)
        check('entries ok with platform', sorted(d['platform'] for d in devs) == ['android', 'ios'] and all(d['ok'] is True for d in devs) and all('updated_at' in d for d in devs), devs)
        check('message has apns sound + title', all(m.notification.title == 'Skali' and m.apns.payload.aps.sound == 'default' and m.android.priority == 'high' for m in sent))
        check('sent to registered tokens', sorted(m.token for m in sent) == ['and-tok-1', 'ios-tok-1'])
        jb = c.post('/api/push/test', headers=B).json()
        check('B no devices -> devices []', jb['server_ready'] is True and jb['devices'] == [], jb)

        # mocked FCM failure
        def boom(m, *a, **k):
            if m.token == 'ios-tok-1':
                raise UnregisteredError('Requested entity was not found.')
            return 'mid'
        messaging.send = boom
        devs = c.post('/api/push/test', headers=A).json()['devices']
        ios = [d for d in devs if d['platform'] == 'ios'][0]; andr = [d for d in devs if d['platform'] == 'android'][0]
        check('failure ok:false + error text', ios['ok'] is False and ios['error'] == 'UnregisteredError: Requested entity was not found.', ios)
        check('other device still ok', andr['ok'] is True, andr)
        def boom2(m, *a, **k): raise ValueError('x' * 1000)
        messaging.send = boom2
        devs = c.post('/api/push/test', headers=A).json()['devices']
        check('error truncated <=300', all(len(d['error']) <= 300 and d['error'].startswith('ValueError: ') for d in devs), [len(d['error']) for d in devs])
        n = c.portal.call(lambda: server.db.device_tokens.count_documents({'user_id': me['id']}))
        print('INFO tokens after failures (not auto-pruned by /push/test):', n)
    finally:
        c.portal.call(lambda: server.client.drop_database('push_diag_check_tmp'))

print(f"{sum(p for _, p in results)}/{len(results)} passed")
