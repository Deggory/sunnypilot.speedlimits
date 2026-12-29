"""Internal Authentik sign-in, with a local test server and synthetic proxy identities."""
import http.client
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from review_helpers import (
    ROUTE,
    TOKEN,
    RunningServer,
    json_of,
    make_report,
    page_body,
    sign_in,
)

from nnslr_tools.review import AUTH_ROUTES
from nnslr_tools.review_access import (
    INTERNAL_SECRET_HEADER,
    PROXY_SECRET_HEADER,
    SIGN_OUT_ADDRESS,
)

HOST = 'portal.example'
ALIAS = 'old.example'
PUBLIC_HOST = 'reviews.example'
SSO = {'Host': HOST, INTERNAL_SECRET_HEADER: 'internal-test-proof', 'X-authentik-uid': 'abc123',
       'X-authentik-username': 'ana', 'X-authentik-groups': 'reviewers|farm|other'}


@pytest.fixture
def internal(tmp_path, monkeypatch):
    monkeypatch.setenv('NNSLR_INTERNAL_PROXY_IPS', '127.0.0.1')
    monkeypatch.setenv('NNSLR_INTERNAL_PROXY_SECRET', SSO[INTERNAL_SECRET_HEADER])
    monkeypatch.setenv('NNSLR_INTERNAL_HOSTS', f'{HOST},{ALIAS}')
    monkeypatch.setenv('NNSLR_INTERNAL_GROUP', 'farm')
    monkeypatch.setenv('NNSLR_PROXY_IPS', '127.0.0.1')
    monkeypatch.setenv('NNSLR_PROXY_SECRET', 'public-test-proof')
    monkeypatch.setenv('NNSLR_PUBLIC_HOSTS', PUBLIC_HOST)
    rows = make_report(tmp_path)
    server = RunningServer(tmp_path, token=TOKEN, require_token=True)
    try:
        yield server, rows
    finally:
        server.close()


def test_sso_admin_without_local_account_or_cookie(internal):
    server, _ = internal
    for host in (HOST, ALIAS.upper() + ':443'):
        headers = {**SSO, 'Host': host}
        status, response, data = server.request('GET', '/api/auth/state', headers=headers)
        assert status == 200 and not response.getheader('Set-Cookie')
        assert json_of(data) == {'configured': True, 'signed_in': True, 'local': False, 'role': 'admin',
                                 'user': 'ana', 'sign_out': SIGN_OUT_ADDRESS}
        assert server.request('GET', '/train', headers=headers)[0] == 200
        assert json_of(server.request('GET', '/api/reviewers', headers=headers)[2])['can_edit']
    assert not server.app.auth.configured()


def test_admin_writes_keep_origin_checks_and_stable_identity(internal):
    server, rows = internal
    body = page_body(rows[0], reviewer='someone else')
    for change, expected in (({'Origin': 'https://other.example'}, 403), ({'Sec-Fetch-Site': 'cross-site'}, 403),
                             ({'Content-Type': 'text/plain'}, 415)):
        assert server.post_frame(ROUTE, rows[0]['frame_key'], body, headers={**SSO, **change})[0] == expected
    status, _, data = server.post_frame(ROUTE, rows[0]['frame_key'], body,
                                         headers={**SSO, 'Origin': 'https://' + HOST, 'X-authentik-username': 'renamed'})
    assert status == 200 and json_of(data)['review']['reviewer'] == 'authentik/abc123'


def test_no_local_account_changes_or_fallback_on_sso_hosts(internal):
    server, _ = internal
    cookie = sign_in(server)
    for path in AUTH_ROUTES:
        assert server.request('POST', path, body={}, headers={**cookie, **SSO})[0] == 403
    assert server.app.auth.sessions_count() == 1
    headers = {**cookie, 'X-Review-Token': TOKEN}
    for missing in SSO:
        partial = {key: value for key, value in SSO.items() if key != missing}
        assert server.request('GET', '/account', headers={**headers, **partial})[0] == 403
    for change in ({INTERNAL_SECRET_HEADER: 'wrong'}, {INTERNAL_SECRET_HEADER: 'public-test-proof'},
                   {'Host': HOST + '.other.example'}, {'Host': HOST + ':xyz'}, {'X-authentik-uid': 'a/b'},
                   {'X-authentik-username': 'ai/name'}, {'X-authentik-groups': 'notfarm|farm-admin'},
                   {'X-authentik-groups': 'reviewers,farm'}, {PROXY_SECRET_HEADER: 'other'}):
        assert server.request('GET', '/api/auth/state', headers={**headers, **SSO, **change})[0] == 403
    server.app.internal.proxy_ips = frozenset({'192.0.2.1'})
    forwarded = {**SSO, 'X-Forwarded-For': '192.0.2.1'}
    assert server.request('GET', '/', headers=forwarded)[0] == 403
    assert server.request('GET', '/account', headers=cookie)[0] == 200
    assert server.request('GET', '/account', headers={**cookie, 'Host': HOST})[0] == 403


def test_sso_rechecks_each_request_and_rejects_duplicate_headers(internal):
    server, _ = internal
    connection = http.client.HTTPConnection('127.0.0.1', server.port, timeout=10)
    try:
        for name in ('ana', 'bea'):
            connection.request('GET', '/api/auth/state', headers={**SSO, 'X-authentik-username': name})
            assert json_of(connection.getresponse().read())['user'] == name
        connection.request('GET', '/api/auth/state', headers={'Host': HOST})
        assert connection.getresponse().status == 403
        for repeated, duplicate in SSO.items():
            connection.putrequest('GET', '/api/auth/state', skip_host=True)
            for name, value in SSO.items():
                connection.putheader(name, value)
            connection.putheader(repeated.lower(), duplicate)
            connection.endheaders()
            assert connection.getresponse().status == 403
    finally:
        connection.close()


def test_public_proof_only_grants_reviews_and_sso_never_grants_api_access(internal):
    server, _ = internal
    public = {**SSO, 'Host': PUBLIC_HOST, PROXY_SECRET_HEADER: 'public-test-proof'}
    del public[INTERNAL_SECRET_HEADER]
    assert json_of(server.request('GET', '/api/auth/state', headers=public)[2])['role'] == 'reviewer'
    assert server.request('GET', '/train', headers=public)[0] == 403
    assert server.request('GET', '/account', headers={**SSO, 'Host': PUBLIC_HOST})[0] == 403
    bearer = {'Authorization': 'Bearer ' + TOKEN}
    for path in ('/api/v1/routes', '/mcp'):
        assert server.request('GET', path, headers=SSO)[0] == 401
        assert server.request('GET', path, headers={**public, **bearer})[0] == 403
    for host in (HOST, ALIAS, '127.0.0.1'):
        assert server.request('GET', '/api/v1/routes', headers={'Host': host, **bearer})[0] == 200


def test_internal_setup_is_private_repeatable_and_independent(tmp_path):
    script = Path(__file__).resolve().parents[2] / 'scripts/setup_internal_access.py'
    env_file = tmp_path / 'site.env'
    original = f'NNSLR_PROXY_SECRET=public-only\nNNSLR_PUBLIC_HOSTS={PUBLIC_HOST}\nNNSLR_REVIEW_TOKEN=keep-me\n'
    env_file.write_text(original)

    def run(*args):
        return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, check=False,
                              env={**os.environ, 'NNSLR_REVIEW_ENV_FILE': str(env_file)})

    args = ['--proxy-ips', '192.0.2.1', '--group', 'farm', '--hosts', f'{HOST},{ALIAS}']
    assert run(*args, '--dry-run').returncode == 0
    for invalid in (PUBLIC_HOST, '*.example', HOST + '\nBAD=1'):
        assert run(*args[:-1], invalid).returncode != 0
    assert env_file.read_text() == original
    first = run(*args)
    assert first.returncode == 0
    text = env_file.read_text()
    secret = dict(line.split('=', 1) for line in text.splitlines())['NNSLR_INTERNAL_PROXY_SECRET']
    assert text.startswith(original) and len(secret) == 64 and stat.S_IMODE(env_file.stat().st_mode) == 0o600
    again = run(*args)
    assert again.returncode == 0 and env_file.read_text() == text
    assert secret not in first.stdout + first.stderr + again.stdout + again.stderr
    assert run(*args, '--new-secret').returncode == 0 and secret not in env_file.read_text()
    assert run('--off').returncode == 0 and env_file.read_text() == original
