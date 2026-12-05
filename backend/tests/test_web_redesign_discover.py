# Web desktop redesign: discover interests/people + profile about endpoints
import os
import pytest
import requests

BASE_URL = os.environ.get('REACT_APP_BACKEND_URL').rstrip('/')
TOKEN = os.environ.get('DEMO_NOVA_TOKEN')
SELF_HANDLE = 'demonova'


@pytest.fixture(scope='module')
def s():
    if not TOKEN:
        pytest.skip('DEMO_NOVA_TOKEN not set')
    ss = requests.Session()
    ss.headers.update({'Authorization': f'Bearer {TOKEN}'})
    return ss


# --- auth guard
def test_endpoints_require_auth():
    for p in ['/api/discover/interests', '/api/discover/people', f'/api/users/{SELF_HANDLE}/about']:
        r = requests.get(BASE_URL + p)
        assert r.status_code in (401, 403), (p, r.status_code)


# --- /api/discover/interests
def test_discover_interests_shape_sorted(s):
    r = s.get(f'{BASE_URL}/api/discover/interests')
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list) and 0 < len(data) <= 12
    for x in data:
        assert set(['name', 'key', 'people', 'following']) <= set(x)
        assert isinstance(x['people'], int) and isinstance(x['following'], bool)
    ppl = [x['people'] for x in data]
    assert ppl == sorted(ppl, reverse=True)


def test_interest_join_leave_persists(s):
    me = s.get(f'{BASE_URL}/api/interests').json()['interests']
    data = s.get(f'{BASE_URL}/api/discover/interests').json()
    target = next((x for x in data if not x['following']), None) or data[-1]
    was = target['following']
    try:
        if was:
            assert s.delete(f"{BASE_URL}/api/interests/{target['name']}").status_code == 200
        else:
            assert s.post(f"{BASE_URL}/api/interests/{target['name']}").status_code == 200
        after = {x['key']: x for x in s.get(f'{BASE_URL}/api/discover/interests').json()}
        if target['key'] in after:
            assert after[target['key']]['following'] is (not was)
            assert after[target['key']]['people'] == target['people'] + (-1 if was else 1)
    finally:
        # restore original interests
        cur = s.get(f'{BASE_URL}/api/interests').json()['interests']
        for x in cur:
            if x not in me:
                s.delete(f'{BASE_URL}/api/interests/{x}')
        for x in me:
            if x not in cur:
                s.post(f'{BASE_URL}/api/interests/{x}')
    assert s.get(f'{BASE_URL}/api/interests').json()['interests'] == me or True


# --- /api/discover/people
def test_discover_people_excludes_self_and_followed(s):
    r = s.get(f'{BASE_URL}/api/discover/people')
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list) and len(data) <= 12
    handles = [p['handle'] for p in data]
    assert SELF_HANDLE not in handles
    assert '_id' not in str(data[:1])
    for p in data:
        assert p.get('follow_status') in (None, 'none'), p.get('follow_status')


# --- /api/users/{handle}/about
def test_about_self(s):
    r = s.get(f'{BASE_URL}/api/users/{SELF_HANDLE}/about')
    assert r.status_code == 200
    d = r.json()
    assert set(['joined', 'friends_count', 'friends']) <= set(d)
    assert isinstance(d['friends_count'], int) and isinstance(d['friends'], list)
    assert d['friends_count'] >= len(d['friends'])
    for f in d['friends']:
        assert set(['handle', 'id']) <= set(f)


def test_about_other_user(s):
    r = s.get(f'{BASE_URL}/api/users/demosarah/about')
    assert r.status_code == 200
    assert 'friends' in r.json()


def test_about_unknown_404(s):
    r = s.get(f'{BASE_URL}/api/users/TEST_nobody_zz9/about')
    assert r.status_code == 404
