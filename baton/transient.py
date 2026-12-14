"""Shared transient failure classifier for gh, git push and git fetch (ADR 0052)."""

import re

# A gh failure worth another try: the network or GitHub's edge, not the request (#46).
GH_TRANSIENT = re.compile(r"TLS handshake timeout|connection reset|connection refused|i/o timeout|unexpected EOF"
                          r"|timeout awaiting response headers|Client\.Timeout exceeded|error connecting to"
                          r"|HTTP 5\d\d|Something went wrong while executing your query|secondary rate limit"
                          r"|no such host|Temporary failure in name resolution|Name or service not known"
                          r"|Could not resolve host|server misbehaving|network is unreachable|no route to host"
                          r"|TLS handshake", re.IGNORECASE)

# Transport and GitHub edge failures are worth a later attempt; everything else is permanent (#151).
PUSH_TRANSIENT = re.compile(
    r"TLS handshake timeout|connection reset|connection refused|i/o timeout|unexpected EOF"
    r"|Could not resolve host|Failed to connect|The remote end hung up|early EOF"
    r"|(?:HTTP |The requested URL returned error: )5\d\d\b|timed out", re.IGNORECASE)
PUSH_REJECTED = re.compile(
    r"\[(?:remote )?rejected\]|hook declined|authentication failed|permission (?:to .* )?denied"
    r"|could not read username|invalid username or password|protected branch update failed",
    re.IGNORECASE)

# A `git fetch` transport failure (#453); a 4xx URL answer is permanent.
NETWORK = re.compile(
    r"Could not resolve host|Failed to connect|Connection timed out|Operation timed out|Connection reset"
    r"|Connection refused|\bSSL[_ ](?:connect|read|write|error|SYSCALL)|OpenSSL (?:SSL_|error)"
    r"|\bTLS (?:connection|handshake)|gnutls_\w+|GnuTLS recv error|early EOF"
    r"|The remote end hung up unexpectedly|The requested URL returned error: 5\d\d", re.IGNORECASE)
PERMANENT = re.compile(r"The requested URL returned error: 4\d\d")

_SECONDARY_RATE_LIMIT =re.compile(r"secondary rate limit", re.IGNORECASE)
_GH_CLIENT_ERROR = re.compile(r"HTTP 4\d\d")
_PUSH_CLIENT_ERROR = re.compile(r"(?:HTTP |The requested URL returned error: )4\d\d\b", re.IGNORECASE)


def agent_transient(diagnostics, evidence, *, verdict, launched, killed):
    """True when an agent CLI that ended without a VERDICT could not reach its vendor: it was LAUNCHED,
    the runner did not KILL it, and its vendor DIAGNOSTICS match the adapter's transport EVIDENCE
    (a pattern, or None for an adapter that supplies none). Auth, quota and capacity stops are
    settled before this is asked (agents.classify)."""
    if evidence is None or verdict or killed or not launched:
        return False
    return evidence.search(diagnostics) is not None


def gh_transient(result):
    """True when a `gh` result failed due to the network or GitHub's edge."""
    stderr = result.stderr or ""
    if _GH_CLIENT_ERROR.search(stderr) and not _SECONDARY_RATE_LIMIT.search(stderr):
        return False
    return bool(GH_TRANSIENT.search(stderr))


def push_transient(stderr):
    """True when STDERR is a transport or 5xx failure; empty or unclassified stderr is permanent."""
    text = stderr or ""
    if PUSH_REJECTED.search(text):
        return False
    if _PUSH_CLIENT_ERROR.search(text) and not _SECONDARY_RATE_LIMIT.search(text):
        return False
    return bool(PUSH_TRANSIENT.search(text))


def network_failure(stderr):
    """True when a `git fetch`'s STDERR (text or bytes) names a transport reason (#453).
    `unable to access` alone is not enough; a 401/403/404 answer is permanent."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    if not stderr or PERMANENT.search(stderr):
        return False
    return NETWORK.search(stderr) is not None
