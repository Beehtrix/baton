"""GitHub App key validation and installation-token minting (#882) against a fake GitHub API."""
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from baton.github_app import AppTokens, GitHubAppError, check_key
from test_serve import wait_for

ROOT = Path(__file__).resolve().parents[1]
TEXT = (ROOT / 'config.example.toml').read_text()
REPO = 'acme/app'
OTHER = 'rival/app'


def openssl(*args):
    subprocess.run(['openssl', *args], check=True, capture_output=True, stdin=subprocess.DEVNULL)


@pytest.fixture(scope='module')
def keys(tmp_path_factory):
    root = tmp_path_factory.mktemp('keys')
    keys = {name: root / f'{name}.pem' for name in ('rsa', 'ec', 'public', 'pss', 'locked', 'blank', 'matching',
                                                       'traditional')}
    rsa, ec, public, pss = (keys[name] for name in ('rsa', 'ec', 'public', 'pss'))
    openssl('genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048', '-out', str(rsa))
    openssl('genpkey', '-algorithm', 'EC', '-pkeyopt', 'ec_paramgen_curve:P-256', '-out', str(ec))
    openssl('pkey', '-in', str(rsa), '-pubout', '-out', str(public))
    openssl('genpkey', '-algorithm', 'RSA-PSS', '-out', str(pss))
    for name, passphrase in [('locked', 'hunter2'), ('blank', ''), ('matching', 'baton-never-the-passphrase'),
                             ('traditional', 'baton-never-the-passphrase')]:
        format_args = ['-traditional'] if name == 'traditional' else []
        openssl('pkey', '-in', str(rsa), '-aes256', '-passout', f'pass:{passphrase}', *format_args,
                '-out', str(keys[name]))
    return keys


def key_copy(keys, tmp_path, name='rsa', mode=0o600, where='keys'):
    target = tmp_path / where / 'app.pem'
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(keys[name], target)
    target.chmod(mode)
    return target


def b64decode(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


class FakeGitHub:
    """A local GitHub API: installations by repository, token mode "ok" | "reset" | "drip" | status."""

    def __init__(self, public, tmp):
        self.public, self.tmp = public, tmp
        self.installations = {REPO: 11, OTHER: 22}
        self.requests = []   # (method, path, body)
        self.jwt_ok = []
        self.mode = 'ok'
        self.lifetime = timedelta(hours=1)
        self.drip_until = 0
        self.body = None     # replaces the token success body when set
        self.count = 0
        self.finished = []   # client addresses whose handler has finished
        self.cut = threading.Event()   # a dripped response found its client gone
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), self.handler())
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def verify(self, header):
        head, body, signature = header.removeprefix('Bearer ').split('.')
        (self.tmp / 'sig').write_bytes(b64decode(signature))
        result = subprocess.run(['openssl', 'dgst', '-sha256', '-verify', str(self.public), '-signature',
                                 str(self.tmp / 'sig')], input=f'{head}.{body}'.encode(), capture_output=True)
        claims = json.loads(b64decode(body))
        return (result.returncode == 0 and json.loads(b64decode(head))['alg'] == 'RS256'
                and claims['iss'] == 424242 and claims['exp'] > time.time())

    def handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, payload, *, missing_bytes=0):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(data) + missing_bytes))
                self.end_headers()
                self.wfile.write(data)

            def start_chunked(self):
                self.close_connection = True
                status, payload = self.token_reply()
                self.send_response(status)
                self.send_header('Transfer-Encoding', 'chunked')
                self.send_header('Connection', 'close')
                self.end_headers()
                return json.dumps(payload).encode()

            def drip(self, piece):
                while time.monotonic() < fake.drip_until:
                    self.wfile.write(piece)
                    self.wfile.flush()
                    time.sleep(0.02)

            def finish(self):
                super().finish()
                fake.finished.append(self.client_address)

            def token_reply(self):
                expires = (datetime.now(timezone.utc) + fake.lifetime).strftime('%Y-%m-%dT%H:%M:%SZ')
                fake.count += 1
                return 201, {'token': f'ghs_secret{fake.count}', 'expires_at': expires}

            def handle_any(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.requests.append((self.command, self.path, body))
                fake.jwt_ok.append(fake.verify(self.headers['Authorization']))
                if self.command == 'GET':
                    repo = self.path.removeprefix('/repos/').removesuffix('/installation')
                    if repo in fake.installations:
                        return self.reply(200, {'id': fake.installations[repo]})
                    return self.reply(404, {'message': 'Not Found'})
                if fake.mode == 'reset':
                    self.connection.close()
                    return
                if fake.mode == 'drip':
                    self.send_response(201)
                    self.send_header('Content-Length', '100000')
                    self.end_headers()
                    try:
                        self.drip(b' ' * 10)
                    except OSError:
                        pass
                    return
                if fake.mode == 'late':   # a complete, valid token response that arrives after the deadline
                    while time.monotonic() < fake.drip_until:
                        time.sleep(0.02)
                    return self.reply(*self.token_reply())
                if fake.mode in ('chunked', 'chunk-line', 'chunk-trailer'):   # a closing chunked response, slow
                    data = self.start_chunked()
                    try:
                        if fake.mode == 'chunked':
                            self.drip(b'1\r\n \r\n')
                            self.wfile.write(f'{len(data):x}\r\n'.encode() + data + b'\r\n0\r\n\r\n')
                        elif fake.mode == 'chunk-line':   # one chunk-size line dripped digit by digit
                            self.drip(b'0')
                            self.wfile.write(b'1\r\n \r\n0\r\n\r\n')
                        else:   # the last chunk, then one trailer line dripped byte by byte
                            self.wfile.write(f'{len(data):x}\r\n'.encode() + data + b'\r\n0\r\n')
                            self.wfile.write(b'X-Trailer: ')
                            self.drip(b'a')
                            self.wfile.write(b'\r\n\r\n')
                    except OSError:
                        fake.cut.set()   # the client closed the connection before the drip ended
                    return
                if fake.mode == 'cut':   # valid JSON arrives, then the connection closes one byte early
                    self.close_connection = True
                    return self.reply(*self.token_reply(), missing_bytes=1)
                if fake.mode != 'ok':
                    return self.reply(int(fake.mode), {'message': 'secret-reason'})
                status, payload = self.token_reply()
                return self.reply(status, fake.body if fake.body is not None else payload)

            do_GET = do_POST = handle_any

        return Handler


@pytest.fixture
def github(keys, tmp_path):
    fake = FakeGitHub(keys['public'], tmp_path)
    yield fake
    fake.server.shutdown()


@pytest.fixture
def tokens(github, keys, tmp_path):
    def make(installation_id=None, key=None):
        return AppTokens(424242, key or key_copy(keys, tmp_path), installation_id, api_url=github.url)
    return make


def soon(seconds=10):
    return time.monotonic() + seconds


def posts(github):
    return [r for r in github.requests if r[0] == 'POST']


def test_minting_signs_a_jwt_looks_the_installation_up_and_limits_the_token_to_one_repository(github, tokens):
    assert tokens().token(REPO, soon()) == 'ghs_secret1'
    assert github.requests == [('GET', '/repos/acme/app/installation', None),
                               ('POST', '/app/installations/11/access_tokens', {'repositories': ['app']})]
    assert github.jwt_ok == [True, True]


def test_a_configured_installation_id_that_matches_the_lookup_mints(github, tokens):
    assert tokens(installation_id=11).token(REPO, soon()) == 'ghs_secret1'


def test_a_configured_installation_id_the_lookup_does_not_return_mints_nothing(github, tokens):
    app = tokens(installation_id=22)   # the fake serves rival/app under 22, not acme/app
    with pytest.raises(GitHubAppError, match='installation_id') as error:
        app.token(REPO, soon())
    assert posts(github) == [] and app._tokens == {} and app._installations == {}
    assert REPO in str(error.value) and error.value.status == 200


def test_a_second_call_within_the_token_life_makes_no_request(github, tokens):
    app = tokens()
    first = app.token(REPO, soon())
    count = len(github.requests)
    assert app.token(REPO, soon()) == first and len(github.requests) == count


def test_a_token_close_to_expiry_or_dropped_is_minted_again(github, tokens):
    app = tokens()
    github.lifetime = timedelta(seconds=30)   # inside the refresh margin
    assert app.token(REPO, soon()) == 'ghs_secret1'
    assert app.token(REPO, soon()) == 'ghs_secret2'
    github.lifetime = timedelta(hours=1)
    assert app.token(REPO, soon()) == 'ghs_secret3'
    assert app.token(REPO, soon()) == 'ghs_secret3'
    app.drop(REPO)
    assert app.token(REPO, soon()) == 'ghs_secret4'


def test_a_token_is_never_returned_for_another_repository(github, tokens):
    app = tokens()
    mine, theirs = app.token(REPO, soon()), app.token(OTHER, soon())
    assert mine != theirs
    assert app.token(REPO, soon()) == mine and app.token(OTHER, soon()) == theirs
    assert [r[2] for r in posts(github)] == [{'repositories': ['app']}] * 2
    assert [r[1] for r in posts(github)] == ['/app/installations/11/access_tokens',
                                             '/app/installations/22/access_tokens']


@pytest.mark.parametrize('mode', ['403', '401', '500'])
def test_a_rejected_mint_raises_with_the_status_and_caches_nothing(github, tokens, mode):
    github.mode = mode
    app = tokens()
    with pytest.raises(GitHubAppError) as error:
        app.token(REPO, soon())
    assert error.value.status == int(mode) and 'secret-reason' not in str(error.value)
    assert app._tokens == {}


def test_a_failed_lookup_raises_with_the_status(github, tokens):
    github.installations.clear()
    with pytest.raises(GitHubAppError) as error:
        tokens().token(REPO, soon())
    assert error.value.status == 404 and posts(github) == []


def test_a_connection_reset_raises_the_typed_error(github, tokens):
    github.mode = 'reset'
    app = tokens()
    with pytest.raises(GitHubAppError) as error:
        app.token(REPO, soon())
    assert error.value.status is None and app._tokens == {}


@pytest.mark.parametrize('body', [{'token': 'ghs_leaky'}, {'expires_at': '2999-01-01T00:00:00Z'},
                                  {'token': '', 'expires_at': '2999-01-01T00:00:00Z'},
                                  {'token': 'ghs_leaky', 'expires_at': 'soon'}, ['ghs_leaky']])
def test_a_malformed_success_response_raises_and_caches_nothing(github, tokens, body):
    github.body = body
    app = tokens()
    with pytest.raises(GitHubAppError) as error:
        app.token(REPO, soon())
    assert 'ghs_leaky' not in str(error.value) and app._tokens == {}
    assert error.value.status == 201


def test_a_lookup_without_an_id_raises_with_the_status(github, tokens):
    github.installations[REPO] = 'eleven'
    with pytest.raises(GitHubAppError, match='no id') as error:
        tokens().token(REPO, soon())
    assert error.value.status == 200 and posts(github) == []


def test_valid_token_json_shorter_than_content_length_raises_with_the_status(github, tokens):
    github.mode = 'cut'
    app = tokens()
    with pytest.raises(GitHubAppError) as error:
        app.token(REPO, soon())
    assert error.value.status == 201 and app._tokens == {}


@pytest.mark.parametrize('case, reason', [('missing', 'does not exist'), ('mode', 'mode 600'),
                                          ('ec', 'RS256'), ('pss', 'RS256'), ('locked', 'RS256'),
                                          ('blank', 'RS256'), ('matching', 'RS256'), ('traditional', 'RS256')])
def test_an_unusable_key_raises_its_own_diagnostic_without_key_text(github, keys, tokens, tmp_path, case, reason):
    key = (tmp_path / 'absent.pem' if case == 'missing' else
           key_copy(keys, tmp_path, mode=0o640) if case == 'mode' else key_copy(keys, tmp_path, case))
    with pytest.raises(GitHubAppError) as error:
        tokens(key=key).token(REPO, soon())
    assert str(key) in str(error.value) and reason in str(error.value) and 'PRIVATE' not in str(error.value)
    assert github.requests == []


@pytest.mark.skipif(os.geteuid() == 0, reason='root reads any file')
def test_a_key_that_cannot_be_read_raises_the_unreadable_diagnostic(github, keys, tokens, tmp_path):
    key = key_copy(keys, tmp_path, where='sealed')
    key.parent.chmod(0)
    try:
        with pytest.raises(GitHubAppError, match='cannot be read') as error:
            tokens(key=key).token(REPO, soon())
    finally:
        key.parent.chmod(0o700)
    assert str(key) in str(error.value) and github.requests == []


def test_a_key_replaced_after_a_first_mint_is_checked_again(github, keys, tokens, tmp_path):
    key = key_copy(keys, tmp_path)
    app = tokens(key=key)
    assert app.token(REPO, soon()) == 'ghs_secret1'
    shutil.copy(keys['pss'], key)
    key.chmod(0o600)
    app.drop(REPO)
    requests = len(github.requests)
    with pytest.raises(GitHubAppError, match='RS256'):
        app.token(REPO, soon())
    assert len(github.requests) == requests


def test_a_key_replaced_during_a_mint_cannot_change_the_signature(github, keys, tokens, tmp_path, monkeypatch):
    key = key_copy(keys, tmp_path)
    replacement = key_copy(keys, tmp_path, 'pss', where='replacement')
    run = subprocess.run

    def replace_after_probe(command, *args, **kwargs):
        result = run(command, *args, **kwargs)
        if command[:2] == ['openssl', 'pkey'] and '-pubout' in command:
            replacement.replace(key)
        return result

    monkeypatch.setattr(subprocess, 'run', replace_after_probe)
    assert tokens(key=key).token(REPO, soon()) == 'ghs_secret1'
    assert not replacement.exists()
    assert github.jwt_ok == [True, True]


def test_a_passed_deadline_raises_and_caches_nothing(github, tokens):
    app = tokens()
    with pytest.raises(GitHubAppError, match='deadline'):
        app.token(REPO, time.monotonic() - 1)
    assert github.requests == [] and app._tokens == {}


def test_a_response_still_arriving_at_the_deadline_is_cut_off_and_not_cached(github, tokens):
    app = tokens()
    github.mode = 'drip'
    github.drip_until = time.monotonic() + 5   # the fake keeps sending long after the deadline
    started = time.monotonic()
    with pytest.raises(GitHubAppError, match='deadline'):
        app.token(REPO, started + 1)
    assert 0.9 < time.monotonic() - started < 2 and time.monotonic() < github.drip_until
    assert app._tokens == {}
    github.mode = 'ok'
    assert app.token(REPO, soon()) == 'ghs_secret1'
    assert len(posts(github)) == 2


def test_a_cached_token_is_not_returned_after_the_deadline(github, tokens):
    app = tokens()
    app.token(REPO, soon())
    with pytest.raises(GitHubAppError, match='deadline'):
        app.token(REPO, time.monotonic() - 1)


@pytest.mark.parametrize('mode', ['late', 'chunked'])
def test_a_complete_valid_response_that_arrives_late_is_not_used_or_cached(github, tokens, mode):
    app = tokens()
    github.mode = mode
    github.drip_until = time.monotonic() + 3
    started = time.monotonic()
    with pytest.raises(GitHubAppError, match='deadline') as error:
        app.token(REPO, started + 1)
    assert time.monotonic() - started < 2.5 and app._tokens == {} and error.value.status in (None, 201)


class Stall:
    """Lets the first connection attempt through and holds the second one inside `target` until released."""

    def __init__(self, monkeypatch, target):
        self.reached, self.release = threading.Event(), threading.Event()
        self.local = []   # the client address of each connection that was opened
        self.calls, self.lock = 0, threading.Lock()
        real, real_create = getattr(socket, target), socket.create_connection

        def gated(*args, **kwargs):
            with self.lock:
                self.calls += 1
                second = self.calls == 2
            if second:
                self.worker = threading.current_thread()
                self.reached.set()
                assert self.release.wait(10)
            return real(*args, **kwargs)

        monkeypatch.setattr(socket, target, gated)
        create = socket.create_connection
        self.restore = lambda: (monkeypatch.setattr(socket, target, real),
                                monkeypatch.setattr(socket, 'create_connection', real_create))

        def recording(*args, **kwargs):
            opened = create(*args, **kwargs)
            self.local.append(opened.getsockname())
            return opened

        monkeypatch.setattr(socket, 'create_connection', recording)


@pytest.mark.parametrize('target', ['getaddrinfo', 'create_connection'])
def test_a_mint_post_delayed_past_the_deadline_in_resolution_or_connecting_is_never_sent(github, tokens, monkeypatch,
                                                                                         target):
    app = tokens()
    stall = Stall(monkeypatch, target)
    started = time.monotonic()
    with pytest.raises(GitHubAppError, match='deadline'):
        app.token(REPO, started + 2)
    assert time.monotonic() - started < 3.5
    assert stall.reached.wait(5)   # the POST's attempt, not the lookup's, is the one held
    stall.restore()   # the socket patches are gone before the retry
    stall.release.set()
    stall.worker.join(5)
    assert not stall.worker.is_alive()   # the very worker held in the stall has exited
    if len(stall.local) > 1:   # the delayed attempt opened a socket: wait until the endpoint has handled it
        wait_for(lambda: stall.local[1] in github.finished, 5)
    assert github.requests == [('GET', '/repos/acme/app/installation', None)]
    assert app._tokens == {}
    assert app.token(REPO, soon()) == 'ghs_secret1'
    assert len(posts(github)) == 1


@pytest.mark.parametrize('mode', ['chunk-line', 'chunk-trailer'])
def test_one_read_blocked_in_chunk_framing_at_the_deadline_is_cut(github, tokens, mode):
    app = tokens()
    github.mode = mode
    github.drip_until = time.monotonic() + 5
    started = time.monotonic()
    with pytest.raises(GitHubAppError, match='deadline') as error:
        app.token(REPO, started + 1)
    assert 0.9 < time.monotonic() - started < 2 and error.value.status == 201
    assert github.cut.wait(3) and time.monotonic() < github.drip_until   # the endpoint saw the cut mid-drip
    assert app._tokens == {}
    github.mode = 'ok'
    assert app.token(REPO, soon()).startswith('ghs_secret')
    assert len(posts(github)) == 2


def test_name_resolution_that_outlasts_the_deadline_is_cut_off(keys, tmp_path, monkeypatch):
    def slow(*args, **kwargs):
        time.sleep(4)
        raise OSError('no route')
    monkeypatch.setattr('socket.getaddrinfo', slow)
    app = AppTokens(424242, key_copy(keys, tmp_path), None, api_url='http://github.invalid')
    started = time.monotonic()
    with pytest.raises(GitHubAppError, match='deadline'):
        app.token(REPO, started + 1)
    assert time.monotonic() - started < 2.5


def run_validate(tmp_path, key_file, extra='', bot='baton-runner[bot]'):
    home = tmp_path / 'home'
    home.mkdir(exist_ok=True)
    (tmp_path / 'config.toml').write_text(
        TEXT + f'\n[github_app]\napp_id = 424242\nkey_file = "{key_file}"\nbot_login = "{bot}"\n{extra}')
    return subprocess.run([sys.executable, '-m', 'baton', '--validate', '--config', str(tmp_path / 'config.toml')],
                          cwd=ROOT, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
                          env={**os.environ, 'HOME': str(home)})


def test_validate_accepts_a_valid_unencrypted_rsa_key(keys, tmp_path):
    result = run_validate(tmp_path, key_copy(keys, tmp_path), 'installation_id = 11\n')
    assert result.returncode == 0, result.stderr


def validate_key(keys, tmp_path, case):
    home = tmp_path / 'home'
    if case == 'missing':
        return tmp_path / 'absent.pem'
    if case == 'directory':
        return tmp_path
    if case == 'mode':
        return key_copy(keys, tmp_path, mode=0o644)
    if case == 'worktrees':
        return key_copy(keys, home, where='baton/worktrees/acme/app')
    if case == 'clones':
        return key_copy(keys, home, where='baton/repos')
    return key_copy(keys, tmp_path, case)


@pytest.mark.parametrize('case, reason', [
    ('missing', 'does not exist'), ('directory', 'not a regular file'), ('mode', 'mode 600'),
    ('ec', 'RS256'), ('pss', 'RS256'), ('locked', 'RS256'), ('blank', 'RS256'),
    ('matching', 'RS256'), ('traditional', 'RS256'),
    ('worktrees', 'must not be inside'), ('clones', 'must not be inside')])
def test_validate_rejects_an_unusable_key_naming_the_file_without_key_text(keys, tmp_path, case, reason):
    key = validate_key(keys, tmp_path, case)
    started = time.monotonic()
    result = run_validate(tmp_path, key)
    assert result.returncode == 2 and str(key) in result.stderr and reason in result.stderr
    assert 'PRIVATE KEY' not in result.stderr + result.stdout and 'hunter2' not in result.stderr
    assert time.monotonic() - started < 30


def test_a_forbidden_root_that_resolves_to_the_filesystem_root_contains_every_key(keys, tmp_path):
    key = key_copy(keys, tmp_path)
    with pytest.raises(GitHubAppError, match='must not be inside'):
        check_key(key, (tmp_path / '..' / '..' / '..' / '..' / '..' / '..' / '..' / '..' / '..' / '..',))
    check_key(key, (tmp_path / 'elsewhere',))


def test_validate_rejects_a_key_reached_through_a_symlink_into_a_worktree(keys, tmp_path):
    inside = key_copy(keys, tmp_path / 'home', where='baton/worktrees/x')
    link = tmp_path / 'link.pem'
    link.symlink_to(inside)
    assert run_validate(tmp_path, link).returncode == 2


@pytest.mark.parametrize('extra, bot', [('', 'x'), ('installation_id = 0\n', 'baton[bot]')])
def test_validate_rejects_a_bad_app_field(keys, tmp_path, extra, bot):
    result = run_validate(tmp_path, key_copy(keys, tmp_path), extra, bot)
    assert result.returncode == 2 and 'github_app' in result.stderr
