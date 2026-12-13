"""Merge-stage network errors retry inside the tick with pr.MERGE_BACKOFF (#453): the classifier,
the pinned lost-merge check, `git fetch`, the implementation PR merge and the ADR PR merge."""
import json
import subprocess

import pytest
from test_adr_update import SAVED, UPDATED
from test_merge import NEW, OLD, PR, run as run  # noqa: PLC0414
from test_pr import scripted as scripted  # noqa: PLC0414
from test_spec import ACCEPTED, N, REAL_CI_GREEN, merges, resume_pending, updates
from test_spec import loop as loop  # noqa: PLC0414

from baton import git_retry, handoff, merge, notify, pr, session, spec, transient
from baton.common import Deferred


def failed(stderr):
    return subprocess.CompletedProcess([], 1, "", stderr)


# --- the classifier ---

@pytest.mark.parametrize("stderr", [
    "dial tcp: lookup api.github.com: no such host", "Temporary failure in name resolution",
    "Name or service not known", "Could not resolve host: github.com", "lookup x: server misbehaving",
    "connect: network is unreachable", "connect: no route to host", "net/http: TLS handshake timeout",
    "remote error: TLS handshake failure", "HTTP 500: x", "HTTP 502: x", "HTTP 504: x", "HTTP 529: x",
    "HTTP 403: You have exceeded a secondary rate limit"])
def test_network_5xx_and_rate_limit_failures_are_transient(stderr):
    assert pr.transient(failed(stderr))


@pytest.mark.parametrize("stderr", ["HTTP 401: Bad credentials", "HTTP 403: Forbidden", "HTTP 404: Not Found",
                                    "HTTP 422: Validation Failed", "boom"])
def test_permanent_failures_are_not_transient(stderr):
    assert not pr.transient(failed(stderr))


@pytest.mark.parametrize("stderr,expected", [
    ("fatal: unable to access 'https://x/': Could not resolve host: x", True),
    ("fatal: unable to access 'https://x/': Failed to connect to x port 443", True),
    ("fatal: unable to access 'https://x/': Connection timed out after 300 ms", True),
    ("fatal: unable to access 'https://x/': OpenSSL SSL_connect: Connection reset by peer", True),
    ("fatal: early EOF", True), ("fatal: The remote end hung up unexpectedly", True),
    ("fatal: unable to access 'https://x/': The requested URL returned error: 502", True),
    ("fatal: unable to access 'https://x/'", False),
    ("fatal: unable to access 'https://x/': The requested URL returned error: 403", False),
    ("fatal: unable to access 'https://x/': The requested URL returned error: 404", False),
    ("fatal: unable to access 'https://x/': The requested URL returned error: 401", False)])
def test_network_failure_names_a_transport_reason(stderr, expected):
    assert transient.network_failure(stderr) is expected


# --- a lost `pr merge` response counts only at the pinned head ---

@pytest.mark.parametrize("seen,merges_sent,ok", [
    ({"state": "MERGED", "headRefOid": "a" * 40}, 1, True),
    ({"state": "MERGED", "headRefOid": "b" * 40}, 1, False),
    ({"state": "OPEN", "headRefOid": "a" * 40}, 2, True)])
def test_a_lost_merge_response_counts_only_at_the_pinned_head(scripted, seen, merges_sent, ok):
    fake = scripted((1, "", "TLS handshake timeout"), (0, json.dumps(seen), ""), (0, "", ""))
    result = pr.gh("pr", "merge", "5", "-R", "o/r", "--squash", "--match-head-commit", "a" * 40)
    sent = [c for c in fake.calls if c[:2] == ("pr", "merge")]
    assert (result.returncode == 0) is ok and len(sent) == merges_sent


def test_the_final_failure_line_counts_the_tries_of_the_backoff_used(scripted, monkeypatch):
    lines = []
    monkeypatch.setattr(notify, "log", lines.append)
    scripted(*[(1, "", "HTTP 503: x")] * 5)
    pr.gh("issue", "view", "5", "-R", "o/r", backoff=pr.MERGE_BACKOFF)
    assert any("failed after 5 tries" in line for line in lines)


# --- git fetch ---

def fetch(monkeypatch, outcomes, *, capture=True, **kw):
    pauses, results = [], list(outcomes)
    monkeypatch.setattr(git_retry, "sleep", pauses.append)

    def runner(argv, **options):
        code, err = results.pop(0)
        stdout = b"" if isinstance(err, bytes) else ""
        return subprocess.CompletedProcess(argv, code, stdout, err)

    if capture:
        kw["capture_output"] = True
    return git_retry.run(["git", "fetch", "-q", "origin"], runner=runner, **kw), pauses


def test_a_network_fetch_retries_with_the_merge_backoff(monkeypatch):
    done, pauses = fetch(monkeypatch, [(128, "fatal: Connection reset by peer")] * 4 + [(0, "")], network=True)
    assert done.returncode == 0 and pauses == list(pr.MERGE_BACKOFF)


def test_a_fetch_without_the_network_option_is_not_retried(monkeypatch):
    done, pauses = fetch(monkeypatch, [(128, "fatal: Connection reset by peer"), (0, "")])
    assert done.returncode == 128 and pauses == []


def test_a_permanent_fetch_failure_is_not_retried(monkeypatch):
    done, pauses = fetch(monkeypatch, [(128, "fatal: unable to access 'x': The requested URL returned error: 403")],
                         network=True)
    assert done.returncode == 128 and pauses == []


@pytest.mark.parametrize("stderr,retried", [
    (b"fatal: unable to access 'x': Connection reset by peer\n", True),
    (b"fatal: unable to access 'x': The requested URL returned error: 404\n", False)])
def test_a_fetch_without_capture_forwards_byte_stderr_and_retries_only_transport_errors(monkeypatch, capfdbinary,
                                                                                         stderr, retried):
    done, pauses = fetch(monkeypatch, [(128, stderr), (0, b"")], capture=False, network=True)
    assert (done.returncode, pauses) == ((0, [pr.MERGE_BACKOFF[0]]) if retried else (128, []))
    assert capfdbinary.readouterr().err == stderr and done.stderr is None


def test_a_network_pause_that_would_end_at_the_deadline_is_not_taken(monkeypatch):
    monkeypatch.setattr(git_retry, "clock", lambda: 1000.0)
    done, pauses = fetch(monkeypatch, [(128, "fatal: Connection reset by peer")] * 5, network=True, deadline=1005.0)
    assert done.returncode == 128 and pauses == []


# --- the implementation PR ---

def network_errors(run, monkeypatch, prefix, errors):
    queue, real_call = list(errors), pr.call
    run.pauses = []
    monkeypatch.setattr(pr, "sleep", run.pauses.append)

    def call(*args, **kw):
        if args[:len(prefix)] == prefix and queue:
            return subprocess.CompletedProcess(["gh", *args], 1, "", queue.pop(0))
        return real_call(*args, **kw)
    monkeypatch.setattr(pr, "call", call)


@pytest.mark.parametrize("prefix", [("pr", "view"), ("pr", "merge")])
@pytest.mark.parametrize("error", ["net/http: TLS handshake timeout", "lookup api.github.com: no such host",
                                   "HTTP 503: Service Unavailable"])
def test_a_merge_stage_call_that_clears_within_the_backoff_still_merges(run, monkeypatch, prefix, error):
    network_errors(run, monkeypatch, prefix, [error] * 4)
    run.go()
    assert run.merged() and not run.labelled("ready-for-human")
    assert run.pauses == list(pr.MERGE_BACKOFF)


def test_a_merge_stage_call_that_outlasts_the_backoff_hands_off_with_todays_reason(run, monkeypatch):
    network_errors(run, monkeypatch, ("pr", "merge"), ["Could not resolve host: api.github.com"] * 9)
    run.go()
    assert run.pauses[:4] == list(pr.MERGE_BACKOFF)
    assert run.labelled("ready-for-human") and "notify PR #335 merge failed" in run.events
    assert any("gh pr merge failed after 5 tries" in line for line in run.log())


def test_a_caller_outside_the_merge_stage_keeps_the_short_backoff(run, monkeypatch):
    network_errors(run, monkeypatch, ("pr", "view"), ["HTTP 503: Service Unavailable"] * 2)
    assert pr.view(PR, "state") is not None
    assert run.pauses == list(pr.BACKOFF[:2])


# --- the ADR PR ---

def flaky_pauses(loop, monkeypatch):
    pauses = []
    monkeypatch.setattr(pr, "sleep", pauses.append)
    return pauses


def test_the_435_case_a_base_branch_read_that_fails_twice_still_updates_and_merges(loop, monkeypatch):
    resume_pending(loop, monkeypatch)
    pauses = flaky_pauses(loop, monkeypatch)
    loop.gh.merge_state = "BEHIND"
    loop.gh.update_heads = [UPDATED]
    real = loop.gh.__call__
    errors = ["net/http: TLS handshake timeout"] * 2

    def call(*args, input=None):
        if args[:2] == ("pr", "view") and "baseRefName" in args and errors:
            loop.gh.calls.append(list(args))
            return subprocess.CompletedProcess(args, 1, "", errors.pop(0))
        return real(*args, input=input)
    monkeypatch.setattr(pr, "call", lambda *args, input=None, limit=None, **_: call(*args, input=input))
    assert loop.run() is True
    assert len(updates(loop)) == 1 and len(merges(loop)) == 1 and loop.gh.posted(ACCEPTED)
    assert pauses[:2] == list(pr.MERGE_BACKOFF[:2])
    assert "ready-for-human" not in loop.gh.labels


def test_an_adr_merge_that_outlasts_the_backoff_leaves_todays_replay_record(loop, monkeypatch):
    resume_pending(loop, monkeypatch)
    pauses = flaky_pauses(loop, monkeypatch)
    loop.gh.flaky["pr merge"] = [("Could not resolve host: api.github.com", False)] * 5
    with pytest.raises(Deferred, match="spec_adr_merge_failed"):
        loop.run()
    assert len(merges(loop)) == 5 and pauses[-4:] == list(pr.MERGE_BACKOFF)


def test_an_adr_base_branch_read_that_outlasts_the_backoff_hands_off_with_no_replay(loop, monkeypatch):
    resume_pending(loop, monkeypatch)
    pauses = flaky_pauses(loop, monkeypatch)
    handoffs, perform = [], spec.owner_handoff.perform
    monkeypatch.setattr(spec.owner_handoff, "perform",
                        lambda env, reason, **kw: handoffs.append(reason) or perform(env, reason, **kw))
    loop.gh.merge_state = "BEHIND"
    real = loop.gh.__call__
    reads = []

    def call(*args, input=None):
        if args[:2] == ("pr", "view") and "baseRefName" in args:
            reads.append(args)
            return subprocess.CompletedProcess(args, 1, "", "net/http: TLS handshake timeout")
        return real(*args, input=input)
    monkeypatch.setattr(pr, "call", lambda *args, input=None, limit=None, **_: call(*args, input=input))
    assert loop.run() is False
    assert len(reads) == 5 and pauses == list(pr.MERGE_BACKOFF)
    assert merges(loop) == [] and updates(loop) == []
    assert "ready-for-human" in loop.gh.labels
    assert handoffs == ["spec_adr_merge_failed"]
    assert not replay_records(loop)


# --- #453 review round 1 ---

@pytest.mark.parametrize("stderr", [
    "fatal: unable to access 'https://github.com/rustls/rustls.git/': The requested URL returned error: 403",
    "fatal: repository 'https://github.com/o/tls-gnutls-OpenSSL.git/' not found",
    "fatal: unable to access 'https://x/tls.git/': The requested URL returned error: 404"])
def test_a_remote_url_with_tls_letters_does_not_make_a_permanent_failure_transient(monkeypatch, stderr):
    assert transient.network_failure(stderr) is False
    done, pauses = fetch(monkeypatch, [(128, stderr)], network=True)
    assert done.returncode == 128 and pauses == []


@pytest.mark.parametrize("stderr", ["fatal: unable to access 'x': OpenSSL SSL_connect: Connection reset by peer",
                                    "fatal: unable to access 'x': gnutls_handshake() failed: Error in the pull function.",
                                    "fatal: unable to access 'x': SSL_ERROR_SYSCALL, errno 104"])
def test_tls_errors_are_still_transport_failures(stderr):
    assert transient.network_failure(stderr) is True


@pytest.mark.parametrize("prefix", [("pr", "checks"), ("pr", "update-branch")])
def test_ci_and_update_branch_reads_that_clear_within_the_backoff_still_merge(run, monkeypatch, prefix):
    monkeypatch.setattr(merge.Merger, "ci_green", REAL_CI_GREEN)
    run.gh.set(mergeStateStatus="BEHIND", headRefOid=OLD, update_heads=[NEW], after_update_status="CLEAN")
    run.gh.watches((0, ""), (0, ""))
    network_errors(run, monkeypatch, prefix, ["net/http: TLS handshake timeout"] * 4)
    run.go()
    assert run.merged() and not run.labelled("ready-for-human")
    assert run.pauses == list(pr.MERGE_BACKOFF)


def test_a_ci_read_that_outlasts_the_backoff_hands_off_as_ci_not_green(run, monkeypatch):
    monkeypatch.setattr(merge.Merger, "ci_green", REAL_CI_GREEN)
    run.repair = 1
    network_errors(run, monkeypatch, ("pr", "checks"), ["Could not resolve host: api.github.com"] * 40)
    run.go()
    assert run.pauses[:4] == list(pr.MERGE_BACKOFF)
    assert run.labelled("ready-for-human") and not run.merged()
    assert "notify PR #335: CI not green" in run.events


def test_the_merger_fetch_retries_a_connection_reset_only_while_each_pause_ends_before_the_deadline(run, monkeypatch):
    pauses = []
    monkeypatch.setattr(git_retry, "sleep", pauses.append)
    monkeypatch.setattr(git_retry, "clock", lambda: 1000.0)
    monkeypatch.setattr(merge.time, "time", lambda: 1000.0)
    attempts = []

    def runner(argv, **options):
        attempts.append(argv)
        return subprocess.CompletedProcess(argv, 128, "", "fatal: Connection reset by peer")
    monkeypatch.setattr(session, "run_process", runner)
    done = run.merger().bounded(1000.0 + sum(pr.MERGE_BACKOFF[:2]) + 0.5, ["git", "fetch", "-q", "origin"])
    assert done is not None and len(attempts) == 3 and pauses == list(pr.MERGE_BACKOFF[:2])


def replay_records(loop):
    return handoff.load_retry(session.resolve(loop.env), N, handoff.SPEC_ADR_MERGE)


def adr_errors(loop, monkeypatch, prefix, count, marker=None):
    """Fail the first COUNT calls that start with PREFIX (and carry MARKER) with a network error."""
    queue, real = ["Could not resolve host: api.github.com"] * count, loop.gh.__call__
    pauses = flaky_pauses(loop, monkeypatch)

    def call(*args, input=None):
        if args[:len(prefix)] == prefix and (marker is None or marker in args) and queue:
            loop.gh.calls.append(list(args))
            return subprocess.CompletedProcess(args, 1, "", queue.pop(0))
        return real(*args, input=input)
    monkeypatch.setattr(pr, "call", lambda *args, input=None, limit=None, **_: call(*args, input=input))
    return pauses


def test_an_adr_ci_read_that_clears_within_the_backoff_still_merges(loop, monkeypatch):
    resume_pending(loop, monkeypatch)
    monkeypatch.setattr(merge.Merger, "ci_green", REAL_CI_GREEN)
    pauses = adr_errors(loop, monkeypatch, ("pr", "checks"), 4)
    assert loop.run() is True
    assert len(merges(loop)) == 1 and pauses[:4] == list(pr.MERGE_BACKOFF)


def test_an_adr_ci_read_that_outlasts_the_backoff_hands_off_before_merge_with_no_replay(loop, monkeypatch):
    resume_pending(loop, monkeypatch)
    monkeypatch.setattr(merge.Merger, "ci_green", REAL_CI_GREEN)
    pauses = adr_errors(loop, monkeypatch, ("pr", "checks"), 40)
    assert loop.run() is False
    assert pauses[:4] == list(pr.MERGE_BACKOFF) and merges(loop) == []
    assert "ready-for-human" in loop.gh.labels and not loop.gh.posted(ACCEPTED)
    assert not replay_records(loop)


def test_an_adr_ci_read_that_outlasts_the_backoff_after_an_update_hands_off_with_no_replay(loop, monkeypatch):
    resume_pending(loop, monkeypatch)
    reads = []

    def ci_green(self, minutes):
        reads.append(minutes)
        return True if len(reads) == 1 else REAL_CI_GREEN(self, minutes)   # the gate before the update is green
    monkeypatch.setattr(merge.Merger, "ci_green", ci_green)
    loop.gh.merge_state, loop.gh.update_heads = "BEHIND", [UPDATED]
    pauses = adr_errors(loop, monkeypatch, ("pr", "checks"), 40)
    assert loop.run() is False
    assert merges(loop) == [] and len(updates(loop)) == 1 and pauses[:4] == list(pr.MERGE_BACKOFF)
    assert "ready-for-human" in loop.gh.labels and not replay_records(loop)
