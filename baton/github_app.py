"""GitHub App installation tokens (#882, ADR 0047).

`check_key` is the offline `--validate` check of the App's private key file. `AppTokens.token`
mints, and caches, an installation access token limited to one repository. The JWT is signed with the
host's `openssl` and HTTP goes through the standard library, so baton gains no dependency. Every
failure is a GitHubAppError whose message names the reason, the repository and the key file, never
key, JWT, token or response contents.
"""
import base64
import http.client
import json
import os
import socket
import stat
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

API_URL = "https://api.github.com"
REFRESH_MARGIN = 60          # seconds before expires_at at which a cached token is minted again
OPENSSL_CHECK_SECONDS = 10   # the --validate probe of the key
READ_CHUNK = 4096


class GitHubAppError(Exception):
    """A key, signing, lookup or mint failure; `status` is the HTTP status when there was one."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _openssl(args, *, stdin, timeout, passin=True, pass_fds=()):
    """Run openssl non-interactively; returns stdout. Raises OSError, SubprocessError on failure."""
    # This value prevents prompts. The PEM check, independent of this value, rejects encrypted keys.
    command = ["openssl", args[0], *(["-passin", "pass:baton-never-the-passphrase"] if passin else []), *args[1:]]
    return subprocess.run(command, input=stdin, capture_output=True, timeout=timeout, check=True,
                          pass_fds=pass_fds).stdout


def probe_key(key, run):
    """True when KEY is an unencrypted plain RSA private key, the only kind RS256 (PKCS#1 v1.5) signs with.

    RUN(args, stdin, passin) runs openssl and returns stdout, or raises. The public half names the key
    algorithm: rsaEncryption, not RSA-PSS (which `openssl rsa` and `dgst -sign` also take) or EC."""
    # Encrypted PKCS#8 names encryption in the PEM label. Traditional PEM uses a Proc-Type header.
    for line in key.splitlines():
        if (line.lstrip().startswith(b"-----BEGIN ") or b":" in line) and b"ENCRYPTED" in line.upper():
            return False
    public = run(["pkey", "-inform", "PEM", "-pubout"], key, True)
    return b":rsaEncryption" in run(["asn1parse"], public, False)


def _file_problem(key_file):
    """Why KEY_FILE cannot be used as the key, or ''. Checks existence, kind and mode only."""
    try:
        info = os.stat(key_file)
    except FileNotFoundError:
        return "does not exist"
    except OSError:
        return "cannot be read"
    if not stat.S_ISREG(info.st_mode):
        return "is not a regular file"
    if stat.S_IMODE(info.st_mode) != 0o600:
        return f"must be mode 600 (is {stat.S_IMODE(info.st_mode):o})"
    return ""


def check_key(key_file, forbidden_roots=()):
    """Offline checks of the App key; raises GitHubAppError naming the file, never its contents."""
    def fail(reason):
        return GitHubAppError(f"github_app.key_file {key_file}: {reason}")
    if problem := _file_problem(key_file):
        raise fail(problem)
    real = Path(key_file).resolve()
    for root in forbidden_roots:
        if real.is_relative_to(Path(root).resolve()):
            raise fail(f"must not be inside {root}; keep the key outside every worktree")
    try:
        key = real.read_bytes()
    except OSError:
        raise fail("cannot be read") from None
    try:
        usable = probe_key(key, lambda args, stdin, passin: _openssl(
            args, stdin=stdin, timeout=OPENSSL_CHECK_SECONDS, passin=passin))
    except subprocess.TimeoutExpired:
        raise fail("openssl timed out checking the key") from None
    except (OSError, subprocess.SubprocessError):
        usable = False
    if not usable:
        raise fail("is not an unencrypted RSA private key that can sign RS256")


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


class AppTokens:
    """Installation tokens for one App, one cache entry per OWNER/NAME repository.

    A deadline is an absolute `time.monotonic()` value: each blocking step gets the time left."""

    def __init__(self, app_id, key_file, installation_id=None, api_url=API_URL):
        self.app_id, self.key_file, self.installation_id = app_id, key_file, installation_id
        self.api_url = api_url
        self._tokens = {}          # repository -> (token, expires_at epoch seconds)
        self._installations = {}   # repository -> installation id, once it matched the config

    def drop(self, repo):
        """Forget REPO's cached token (the caller's retry after GitHub rejected it)."""
        self._tokens.pop(repo, None)

    def token(self, repo, deadline):
        """A token limited to REPO, from the cache while it lasts, else minted before DEADLINE."""
        self._left(repo, deadline)
        cached = self._tokens.get(repo)
        if cached and cached[1] - REFRESH_MARGIN > time.time():
            return cached[0]
        try:
            return self._mint(repo, deadline)
        except GitHubAppError:
            raise
        except Exception as error:   # the contract: no raw exception escapes the public interface
            raise self._error(repo, f"unexpected {type(error).__name__}") from None

    def _error(self, repo, reason, status=None):
        suffix = f" (HTTP {status})" if status else ""
        return GitHubAppError(f"GitHub App token for {repo}: {reason}{suffix}; key file {self.key_file}", status)

    def _target(self, repo):
        """(owner, name) of REPO once it is OWNER/NAME and the key file is usable."""
        owner, _, name = repo.partition("/")
        if not owner or not name or "/" in name:
            raise self._error(repo, "expected OWNER/NAME")
        if problem := _file_problem(self.key_file):
            raise self._error(repo, f"key file {problem}")
        return owner, name

    def _left(self, repo, deadline):
        left = deadline - time.monotonic()
        if left <= 0:
            raise self._error(repo, "deadline passed")
        return left

    def _mint(self, repo, deadline):
        owner, name = self._target(repo)
        jwt = self._jwt(repo, deadline)
        headers = {"Authorization": f"Bearer {jwt}"}
        installation = self._installations.get(repo)
        if installation is None:
            installation, status = self._lookup(repo, owner, name, headers, deadline)
        status, minted = self._call(repo, "POST", f"/app/installations/{installation}/access_tokens", headers,
                            {"repositories": [name]}, deadline)
        token, expires = minted.get("token"), minted.get("expires_at")
        try:
            moment = datetime.fromisoformat(expires)
            expires_at = (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()
        except (TypeError, ValueError):
            expires_at = None
        if not isinstance(token, str) or not token or expires_at is None:
            raise self._error(repo, "the token response lacks a token or a valid expires_at", status)
        self._left(repo, deadline)
        self._installations[repo] = installation
        self._tokens[repo] = (token, expires_at)
        return token

    def installation(self, repo, deadline):
        """The installation id of REPO (an OWNER/NAME), looked up under the App JWT before DEADLINE and
        remembered, so the following `token()` call skips its own lookup."""
        owner, name = self._target(repo)
        if (found := self._installations.get(repo)) is not None:
            return found
        headers = {"Authorization": f"Bearer {self._jwt(repo, deadline)}"}
        try:
            installation, _ = self._lookup(repo, owner, name, headers, deadline)
        except GitHubAppError:
            raise
        except Exception as error:   # the contract: no raw exception escapes the public interface
            raise self._error(repo, f"unexpected {type(error).__name__}") from None
        self._installations[repo] = installation
        return installation

    def _lookup(self, repo, owner, name, headers, deadline):
        status, found = self._call(repo, "GET", f"/repos/{quote(owner)}/{quote(name)}/installation", headers,
                                   None, deadline)
        installation = found.get("id")
        if type(installation) is not int:
            raise self._error(repo, "installation lookup returned no id", status)
        if self.installation_id is not None and installation != self.installation_id:
            raise self._error(repo, "the repository's installation is not the configured installation_id", status)
        return installation, status

    def _jwt(self, repo, deadline):
        try:
            key = Path(self.key_file).read_bytes()
        except OSError:
            raise self._error(repo, "key file cannot be read") from None
        if not probe_key(key, lambda args, stdin, passin: self._openssl_key(repo, args, stdin, deadline, passin)):
            raise self._error(repo, "the key is not an unencrypted RSA private key that can sign RS256")
        now = int(time.time())
        head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        body = _b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": self.app_id}).encode())
        signing_input = head + b"." + body
        # Give dgst the JWT bytes on an inherited file descriptor so the key can stay on stdin.
        with tempfile.TemporaryFile() as message:
            message.write(signing_input)
            message.seek(0)
            fd = message.fileno()
            signature = self._openssl_key(repo, ["dgst", "-sha256", "-sign", "/dev/stdin", f"/dev/fd/{fd}"],
                                          key, deadline, pass_fds=(fd,))
        return (signing_input + b"." + _b64(signature)).decode()

    def _openssl_key(self, repo, args, stdin, deadline, passin=True, pass_fds=()):
        try:
            return _openssl(args, stdin=stdin, timeout=self._left(repo, deadline), passin=passin, pass_fds=pass_fds)
        except subprocess.TimeoutExpired:
            raise self._error(repo, "deadline passed while running openssl") from None
        except (OSError, subprocess.SubprocessError):
            raise self._error(repo, "the key is not an unencrypted RSA private key that can sign RS256") from None

    def _call(self, repo, method, path, headers, payload, deadline):
        """One API call, wall-clock bounded by DEADLINE; returns (HTTP status, decoded JSON object).

        The exchange runs in a daemon thread, so name resolution, connecting, sending and parsing the
        response (framing and trailers included) all stop mattering at the deadline: the caller stops
        waiting, the socket is cut, and nothing the thread produced afterwards is used."""
        url = urlsplit(self.api_url)
        connection_class = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        connection = connection_class(url.hostname, url.port, timeout=self._left(repo, deadline))
        body = json.dumps(payload).encode() if payload is not None else None
        sent = {**headers, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "baton", **({"Content-Type": "application/json"} if body else {})}
        state = {"status": None, "data": b"", "error": None, "sock": None}
        cancelled = threading.Event()   # set by the caller at the deadline

        def exchange():
            try:
                connection.connect()   # name resolution and TCP/TLS setup: nothing is sent yet
                state["sock"] = connection.sock
                if cancelled.is_set() or time.monotonic() >= deadline:
                    connection.close()
                    return
                connection.request(method, url.path.rstrip("/") + path, body, sent)
                state["sock"] = connection.sock   # getresponse() detaches it from the connection for a closing response
                response = connection.getresponse()
                state["status"] = response.status
                chunks = []
                while not response.isclosed():
                    state["sock"].settimeout(max(deadline - time.monotonic(), 0.001))
                    chunks.append(response.read1(READ_CHUNK))
                # read1() closes on EOF even when bytes promised by Content-Length are still pending.
                if response.length:
                    raise http.client.IncompleteRead(b"", response.length)
                state["data"] = b"".join(chunks)
            except Exception as error:   # reported to the caller as a typed error below
                state["error"] = error

        worker = threading.Thread(target=exchange, daemon=True, name="github-app-call")
        worker.start()
        worker.join(max(deadline - time.monotonic(), 0))
        cancelled.set()
        if worker.is_alive():
            self._cut(connection, state["sock"])
        connection.close()
        status = state["status"]
        if time.monotonic() >= deadline:
            raise self._error(repo, "deadline passed", status)
        if state["error"] is not None:
            raise self._error(repo, f"transport failure ({type(state['error']).__name__})", status)
        if status not in (200, 201):
            raise self._error(repo, "GitHub rejected the request", status)
        try:
            result = json.loads(state["data"])
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise self._error(repo, "malformed response", status)
        return status, result

    @staticmethod
    def _cut(connection, sock):
        for candidate in (connection.sock, sock):
            try:
                if candidate is not None:
                    candidate.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
