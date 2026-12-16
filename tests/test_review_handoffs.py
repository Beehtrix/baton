"""The review step: one handoff per terminal review failure, classified where it is raised, and a transient PR read before the review waiting on the category-1 backoff (#858).

Split from tests/test_review.py (#897); the shared fixtures and helpers stay there.
"""

import json
from pathlib import Path

import pytest

from conftest import gh_outage
from baton import checkpoint, handoff, review, session, tick, vendors
from baton import config
import conftest
from test_review_limit import handoff_bodies
from test_review import (  # noqa: F401  (fixtures)
    PR, _one_handoff, _tick, _watch, admit_stub, advised, loop, rest, resume_split_review, roles, screen_run,
    screenshot_comments, shoot,
)


def test_a_configured_model_refusal_hands_off_once_with_its_reason(loop, monkeypatch):
    admit_stub(loop, monkeypatch)
    seen = _watch(monkeypatch)
    for vendor in ("claude", "codex", "grok", "stub"):
        vendors.record_author(loop.env["STATE"], PR, vendor)
    monkeypatch.setattr(review.Review, "review_vendor", lambda self, current: "stub")
    assert loop.run(fixer="grok", reviewer="stub") == 0
    _one_handoff(loop, seen, "review_independence_denied")


def test_an_actual_model_refusal_hands_off_once_with_its_reason(loop, monkeypatch):
    seen = _watch(monkeypatch)
    answers = iter([True, False])
    monkeypatch.setattr(review.vendors, "review_allowed", lambda *args: next(answers))
    assert loop.run(fixer="grok", reviewer="claude") == 0
    assert [a["role"] for a in loop.agents] == ["review"]
    _one_handoff(loop, seen, "review_independence_denied")


def test_a_denied_reviewer_role_hands_off_once_with_its_reason(loop, monkeypatch):
    seen = _watch(monkeypatch)
    monkeypatch.setattr(review.Review, "review_vendor", lambda self, current: "claude")
    monkeypatch.setattr(config.Config, "allows", lambda self, vendor, role: role != "reviewer")
    assert loop.run(fixer="grok", reviewer="claude") == 0
    _one_handoff(loop, seen, "reviewer_role_denied")


@pytest.mark.parametrize("case, reason", [
    ("claude post", "review_comment_post_failed"),
    ("grok post", "review_comment_post_failed"),
    ("agent text", "review_run_failed"),
    ("no artifact", "review_run_failed"),
    ("seed", "review_author_state_failed"),
])
def test_a_failed_review_is_classified_where_it_fails(loop, monkeypatch, case, reason):
    seen = _watch(monkeypatch)
    reviewer = "claude"
    if case == "claude post":
        loop.after["review"] = lambda: loop.gh.fail("comment")
    elif case == "grok post":
        loop.gh.set(headRefName="owner/issue-1", author={"login": "owner"})
        loop.after["review"] = lambda: loop.gh.fail("comment")
        reviewer = "grok"
    elif case == "agent text":
        loop.reviews[:] = ["RESULT: failed could not post a comment, service unavailable"]
    elif case == "no artifact":
        loop.review_text = ""
    else:
        real, calls = review.vendors.seed_authors, []
        monkeypatch.setattr(review.vendors, "seed_authors",
                            lambda *args: real(*args) if not calls.append(1) and len(calls) == 1 else 1)
    assert loop.run(fixer="grok", reviewer=reviewer) == 0
    _one_handoff(loop, seen, reason)


def _comment_outage(monkeypatch, only=lambda args: True):
    """A GitHub whose PR comments answer 503 until the clock reaches 1_060; returns (clock, post times)."""
    return gh_outage(monkeypatch, review.pr_helpers, lambda args: args[:2] == ("pr", "comment") and only(args))


def test_a_transient_review_comment_post_defers_then_recovers_without_a_second_worker(loop, monkeypatch):
    """review_comment_post_failed: no early replay, one worker, landed after 60s (#151)."""
    from baton import handoff

    clock, posts = _comment_outage(monkeypatch)
    assert loop.run(fixer="grok", reviewer="claude") == 75
    assert len(loop.agents) == 1 and not loop.fixes and loop.checkpoint()
    saved = handoff.load_retry(session.resolve(loop.env), "297", "review_comment_post_failed", str(PR))
    assert saved["attempts"] == 0 and saved["continuation"]["body"].startswith("<!-- baton-review round=1")
    clock["now"] = 1_059
    before = len(posts)
    assert loop.run(fixer="grok", reviewer="claude") == 75
    assert len(posts) == before and len(loop.agents) == 1
    clock["now"] = 1_060
    assert loop.run(fixer="grok", reviewer="claude") == 0
    assert sum(1 for a in loop.agents if a["tag"].endswith("review-1")) == 1
    assert len(loop.fixes) == 1 and loop.merged == [PR]
    assert 1_000 in posts and 1_060 in posts
    assert not list(Path(loop.env["STATE"]).glob("handoff-retry-*"))


def test_a_lost_review_comment_response_is_recognized_without_a_second_write(loop, monkeypatch):
    """A comment that landed before its answer was lost counts as success (#151)."""
    from subprocess import CompletedProcess

    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    call, writes = review.pr_helpers.call, []

    def write_then_fail(*args, **kwargs):
        if args[:2] == ("pr", "comment"):
            writes.append(1)
            call(*args, **kwargs)   # land the comment
            return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "call", write_then_fail)
    assert loop.run(fixer="grok", reviewer="claude") == 0
    # Round 1's lost response is reconciled once; round 2 posts after the fix.
    assert len(writes) == 2 and len(loop.fixes) == 1 and loop.merged == [PR]
    assert not list(Path(loop.env["STATE"]).glob("handoff-retry-*"))


def test_restart_after_a_landed_review_post_records_one_verdict(loop, monkeypatch):
    from baton import handoff

    loop.reviews[:] = ["pass"]
    env = session.resolve(loop.env)
    retry = handoff.retry_path(env, "297", handoff.REVIEW_POST, str(PR))
    waiting = handoff.waiting_path(env, "297", handoff.REVIEW_POST, str(PR))
    verdicts = []
    monkeypatch.setattr(review.telemetry.Telemetry, "verdict",
                        lambda self, kind, vendor, head, round, outcome, *_, **kw: verdicts.append(outcome))
    unlink = Path.unlink

    def interrupt_cleanup(path, *args, **kwargs):
        if path == retry:
            raise KeyboardInterrupt
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(Path, "unlink", interrupt_cleanup)
        with pytest.raises(KeyboardInterrupt):
            loop.run(reviewer="claude")

    assert verdicts == ["REVIEW: pass"]
    assert retry.exists() and waiting.exists()
    assert tick.Tick(loop.env, argv=("review", str(PR))).run() == 0
    assert verdicts == ["REVIEW: pass"]
    assert len(loop.comments()) == len(loop.agents) == 1
    assert loop.merged == [str(PR)]
    assert not retry.exists() and not waiting.exists()


@pytest.mark.parametrize("pause", [False, True])
def test_a_waiting_review_post_resumes_through_tick_without_a_reviewer(loop, monkeypatch, pause):
    from subprocess import CompletedProcess
    from baton import handoff

    now = 1_000
    loop.reviews[:] = ["pass"]
    monkeypatch.setattr(handoff, "clock", lambda: now)
    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    verdicts = []
    monkeypatch.setattr(review.telemetry.Telemetry, "verdict",
                        lambda self, kind, vendor, head, round, outcome, *_, **kw: verdicts.append((vendor, outcome)))
    call, posts = review.pr_helpers.call, []

    def flaky(*args, **kwargs):
        if args[:2] == ("pr", "comment"):
            posts.append(now)
            if now < 1_360:
                return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "call", flaky)
    assert loop.run(reviewer="claude") == 75
    assert not verdicts
    assert loop.checkpoint()["post_waiting"] == "review_comment_post_failed"

    def unavailable(*args):
        pytest.fail("a waiting post must not select a reviewer")

    monkeypatch.setattr(review.Review, "review_vendor", unavailable)
    def resume():
        return tick.Tick(loop.env, argv=("review", str(PR)), clock=lambda: now).run()

    reads = lambda: sum(c[:2] == ["pr", "view"] and str(PR) in c for c in loop.gh.calls())
    now = 1_059
    before = reads()
    assert resume() == 75
    assert reads() == before
    now = 1_060
    if pause:
        loop.gh.set(labels=[{"name": "ready-for-human"}])
        assert resume() == 75
        assert set(posts) == {1_000}
        loop.gh.set(labels=[])
    assert resume() == 75
    now = 1_359
    assert resume() == 75
    now = 1_360
    assert resume() == 0
    assert set(posts) == {1_000, 1_060, 1_360}
    assert len(loop.agents) == 1 and loop.merged == [str(PR)]
    assert verdicts == [("claude", "REVIEW: pass")]
    assert not loop.checkpoint()
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*review_comment_post_failed.json"))


def test_a_review_started_before_owner_feedback_arrived_never_posts(loop, monkeypatch):
    seen = _watch(monkeypatch)
    loop.after["review"] = lambda: loop.gh.set(reviews=[{
        "author": {"login": "owner"}, "state": "CHANGES_REQUESTED", "body": "New feedback",
    }])
    assert loop.run(reviewer="claude") == 0
    assert len(loop.agents) == 1 and not loop.comments() and not loop.fixes
    _one_handoff(loop, seen, "review_comment_post_failed")


@pytest.mark.parametrize("damage", ["checkpoint", "records", "invalid body"])
def test_a_review_post_with_incomplete_saved_state_hands_off_via_tick(loop, monkeypatch, damage):
    from subprocess import CompletedProcess
    from baton import handoff

    seen = _watch(monkeypatch)
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    call = review.pr_helpers.call

    def unavailable(*args, **kwargs):
        if args[:2] == ("pr", "comment"):
            return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "call", unavailable)
    assert loop.run(reviewer="claude") == 75
    state = Path(loop.env["STATE"])
    if damage == "checkpoint":
        (state / f"review-pending-{PR}").unlink()
    else:
        for path in state.glob("handoff-*-*review_comment_post_failed.json"):
            if damage == "records":
                path.unlink()
            else:
                record = json.loads(path.read_text())
                record["continuation"]["body"] += "\ud800"
                path.write_text(json.dumps(record))
    assert tick.Tick(loop.env, argv=("review", str(PR))).run() == 0
    _one_handoff(loop, seen, "review_comment_post_failed")
    assert len(loop.agents) == 1 and not loop.merged
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*review_comment_post_failed.json"))


@pytest.mark.parametrize("case", ["older trusted", "new untrusted", "unreadable"])
def test_review_comment_reconciliation_respects_the_saved_id_boundary(loop, monkeypatch, case):
    from subprocess import CompletedProcess
    from baton import handoff

    seen = _watch(monkeypatch)
    now = 1_000
    monkeypatch.setattr(handoff, "clock", lambda: now)
    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    loop.reviews[:] = ["pass"]
    loop.review_text = "review text"
    body = "<!-- baton-review round=1 by=claude model=unknown -->\nreview text"
    old = {"id": 1, "author": {"login": "owner"}, "body": body}
    loop.gh.set(comments=[old] + [{"body": "filler", "author": {"login": "other"}}] * 101)
    call, writes = review.pr_helpers.call, []

    def submit(*args, **kwargs):
        if (case == "unreadable" and writes and now == 1_000 and args[:1] == ("api",)
                and "/issues/" in args[1]):
            return CompletedProcess(args, 1, "", "")
        if args[:2] == ("pr", "comment") and not args[-1].startswith("<!-- baton-handoff "):
            writes.append(now)
            assert args[-1] == body
            if len(writes) == 1:
                if case == "new untrusted":
                    loop.gh.set(comments=[*loop.gh.pr["comments"], {"id": 103, "author": {"login": "other"}, "body": body}])
                return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "call", submit)
    rc = loop.run(reviewer="claude")
    if case == "new untrusted":
        assert rc == 0 and writes == [1_000] and not loop.merged
        _one_handoff(loop, seen, "review_comment_post_failed")
    else:
        assert rc == (75 if case == "unreadable" else 0)
        if rc == 75:
            assert writes == [1_000]
            now = 1_060
            assert tick.Tick(loop.env, argv=("review", str(PR))).run() == 0
        assert writes == [1_000, now] and len(loop.merged) == 1 and not seen["reasons"]
    assert len(loop.agents) == 1


def test_an_exhausted_review_comment_post_hands_off_exactly_once(loop, monkeypatch):
    from subprocess import CompletedProcess
    from baton import handoff

    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    seen, call, writes = _watch(monkeypatch), review.pr_helpers.call, []

    def always_down(*args, **kwargs):
        if args[:2] == ("pr", "comment"):
            writes.append(clock["now"])
            return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "call", always_down)
    assert loop.run(fixer="grok", reviewer="claude") == 75
    for now, rc in [(1_059, 75), (1_060, 75), (1_359, 75), (1_360, 0)]:
        clock["now"] = now
        assert tick.Tick(loop.env, argv=("review", str(PR))).run() == rc
    assert set(writes) == {1_000, 1_060, 1_360} and len(loop.agents) == 1 and not loop.fixes
    _one_handoff(loop, seen, "review_comment_post_failed")


def test_owner_feedback_during_inner_backoff_prevents_a_second_write(loop, monkeypatch):
    from subprocess import CompletedProcess

    seen = _watch(monkeypatch)
    call, writes = review.pr_helpers.call, []

    def unavailable(*args, **kwargs):
        if args[:2] == ("pr", "comment") and not args[-1].startswith("<!-- baton-handoff "):
            writes.append(args)
            return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "call", unavailable)
    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: loop.gh.set(comments=[{
        "author": {"login": "owner"}, "body": "Wait for the follow-up commit",
    }]))
    assert loop.run(reviewer="claude") == 0
    assert len(writes) == len(loop.agents) == 1 and not loop.fixes
    _one_handoff(loop, seen, "review_comment_post_failed")


@pytest.mark.parametrize("change", ["head", "description", "owner review", "round", "closed"])
def test_a_changed_input_during_comment_post_deferral_hands_off(loop, monkeypatch, change):
    clock, _ = _comment_outage(monkeypatch)
    assert loop.run(fixer="grok", reviewer="claude") == 75
    if change == "head":
        loop.gh.set(headRefOid="f" * 40)
    elif change == "description":
        loop.gh.set(body="Refs #297\n\nowner edited the description")
    elif change == "owner review":
        loop.gh.set(reviews=[{"author": {"login": "owner"}, "state": "APPROVED", "body": ""}])
    elif change == "round":
        checkpoint.write(Path(loop.env["STATE"], f"review-pending-{PR}"), {**loop.checkpoint(), "round": 2})
    else:
        loop.gh.set(state="CLOSED")
    clock["now"] = 1_060
    assert tick.Tick(loop.env, argv=("review", str(PR))).run() == 0
    assert not loop.fixes and not loop.comments()
    assert loop.labelled("ready-for-human") == (change != "closed")
    assert not loop.checkpoint() and not list(Path(loop.env["STATE"]).glob("handoff-*-*review_comment_post_failed.json"))


def test_a_transient_screenshot_comment_post_defers_then_recovers_without_a_second_worker(loop, monkeypatch):
    """screenshot_comment_post_failed: no early replay, one worker, landed after 60s (#151)."""
    from baton import handoff

    clock, posts = _comment_outage(
        monkeypatch, only=lambda args: any(isinstance(a, str) and a.startswith("<!-- baton-screenshot-review") for a in args))
    loop.reviews[:] = ["pass"]
    loop.screens[:] = ["pass"]
    assert screen_run(loop) == 75
    assert roles(loop) == ["review", "screenshot_review"] and not loop.fixes and loop.checkpoint()
    saved = handoff.load_retry(session.resolve(loop.env), "297", "screenshot_comment_post_failed", str(PR))
    assert saved["attempts"] == 0 and saved["continuation"]["body"].startswith("<!-- baton-screenshot-review round=1")
    clock["now"] = 1_059
    before = len(posts)
    assert tick.Tick({**loop.env, "SCREENSHOT_REVIEW": "1"}, argv=("review", str(PR)),
                     clock=lambda: clock["now"]).run() == 75
    assert len(posts) == before and roles(loop) == ["review", "screenshot_review"]
    clock["now"] = 1_060
    assert tick.Tick({**loop.env, "SCREENSHOT_REVIEW": "1"}, argv=("review", str(PR)),
                     clock=lambda: clock["now"]).run() == 0
    assert roles(loop) == ["review", "screenshot_review"] and loop.merged == [str(PR)]
    assert 1_000 in posts and 1_060 in posts
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*screenshot_comment_post_failed.json"))


@pytest.mark.parametrize("pause", [False, True])
def test_a_waiting_screenshot_post_resumes_through_tick_without_a_reviewer(loop, monkeypatch, pause):
    from subprocess import CompletedProcess
    from baton import handoff

    now = 1_000
    loop.reviews[:] = ["pass"]
    loop.screens[:] = ["pass"]
    monkeypatch.setattr(handoff, "clock", lambda: now)
    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    verdicts = []
    monkeypatch.setattr(review.telemetry.Telemetry, "verdict",
                        lambda self, kind, vendor, head, round, outcome, *_, **kw: verdicts.append((kind, outcome)))
    call, posts = review.pr_helpers.call, []

    def flaky(*args, **kwargs):
        if args[:2] == ("pr", "comment") and any(
                isinstance(a, str) and a.startswith("<!-- baton-screenshot-review") for a in args):
            posts.append(now)
            if now < 1_360:
                return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "call", flaky)
    assert screen_run(loop) == 75
    assert ("screenshot_review", "REVIEW: pass") not in verdicts
    assert loop.checkpoint()["post_waiting"] == "screenshot_comment_post_failed"

    def unavailable(*args):
        pytest.fail("a waiting screenshot post must not select a reviewer")

    monkeypatch.setattr(review.Review, "screenshot_vendor", unavailable)

    def resume():
        return tick.Tick({**loop.env, "SCREENSHOT_REVIEW": "1"}, argv=("review", str(PR)),
                         clock=lambda: now).run()

    reads = lambda: sum(c[:2] == ["pr", "view"] and str(PR) in c for c in loop.gh.calls())
    now = 1_059
    before = reads()
    assert resume() == 75
    assert reads() == before
    now = 1_060
    if pause:
        loop.gh.set(labels=[{"name": "ready-for-human"}])
        assert resume() == 75
        assert set(posts) == {1_000}
        loop.gh.set(labels=[])
    assert resume() == 75
    now = 1_359
    assert resume() == 75
    now = 1_360
    assert resume() == 0
    assert set(posts) == {1_000, 1_060, 1_360}
    assert roles(loop) == ["review", "screenshot_review"] and loop.merged == [str(PR)]
    assert verdicts.count(("screenshot_review", "REVIEW: pass")) == 1
    assert not loop.checkpoint()
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*screenshot_comment_post_failed.json"))


def test_a_lost_screenshot_comment_response_is_recognized_without_a_second_write(loop, monkeypatch):
    """A screenshot comment that landed before its answer was lost counts as success (#151)."""
    from subprocess import CompletedProcess

    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    loop.reviews[:] = ["pass"]
    loop.screens[:] = ["pass"]
    call, writes = review.pr_helpers.call, []

    def write_then_fail(*args, **kwargs):
        if args[:2] == ("pr", "comment") and any(
                isinstance(a, str) and a.startswith("<!-- baton-screenshot-review") for a in args):
            writes.append(1)
            call(*args, **kwargs)
            return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "call", write_then_fail)
    assert screen_run(loop) == 0
    assert len(writes) == 1 and loop.merged == [PR]
    assert len(screenshot_comments(loop)) == 1
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*screenshot_comment_post_failed.json"))


@pytest.mark.parametrize("interrupted", [False, True])
def test_an_exhausted_screenshot_comment_post_hands_off_exactly_once(loop, monkeypatch, interrupted):
    from subprocess import CompletedProcess
    from baton import handoff

    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    loop.reviews[:] = ["pass"]
    loop.screens[:] = ["pass"]
    seen, call, writes = _watch(monkeypatch), review.pr_helpers.call, []
    crashed = False

    def always_down(*args, **kwargs):
        nonlocal crashed
        if args[:2] == ("pr", "comment") and any(
                isinstance(a, str) and a.startswith("<!-- baton-screenshot-review") for a in args):
            writes.append(clock["now"])
            if interrupted and clock["now"] == 1_360 and not crashed:
                crashed = True
                raise RuntimeError("interrupted during the final comment attempt")
            return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "call", always_down)
    assert screen_run(loop) == 75
    for now in (1_059, 1_060, 1_359):
        clock["now"] = now
        assert _tick(loop, clock) == 75
    clock["now"] = 1_360
    if interrupted:
        # A hard stop skips Tick's finally block. Interrupt the same review loop directly.
        with pytest.raises(RuntimeError, match="interrupted during the final comment attempt"):
            screen_run(loop)
        assert not seen["reasons"] and loop.checkpoint()
        pending = handoff.load_retry(session.resolve(loop.env), "297", handoff.SCREENSHOT_POST, str(PR))
        assert pending is not None and pending["attempts"] == 2
    before_restart = writes.copy()
    assert _tick(loop, clock) == 0
    if interrupted:
        assert writes == before_restart
    assert set(writes) == {1_000, 1_060, 1_360} and roles(loop) == ["review", "screenshot_review"]
    _one_handoff(loop, seen, "screenshot_comment_post_failed")
    assert not loop.fixes and not loop.merged and not loop.checkpoint()


@pytest.mark.parametrize("change", ["head", "description", "owner review", "closed"])
def test_a_changed_input_during_screenshot_post_deferral_hands_off(loop, monkeypatch, change):
    from subprocess import CompletedProcess
    from baton import handoff

    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    loop.reviews[:] = ["pass"]
    loop.screens[:] = ["pass"]
    call = review.pr_helpers.call

    def flaky_comment(*args, **kwargs):
        if args[:2] == ("pr", "comment") and any(
                isinstance(a, str) and a.startswith("<!-- baton-screenshot-review") for a in args):
            if clock["now"] < 1_060:
                return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "call", flaky_comment)
    assert screen_run(loop) == 75
    if change == "head":
        loop.gh.set(headRefOid="f" * 40)
    elif change == "description":
        loop.gh.set(body="Refs #297\n\n## Checks to verify\n\n- shot — still needed")
    elif change == "owner review":
        loop.gh.set(reviews=[{"author": {"login": "owner"}, "state": "APPROVED", "body": ""}])
    else:
        loop.gh.set(state="CLOSED")
    clock["now"] = 1_060
    assert tick.Tick({**loop.env, "SCREENSHOT_REVIEW": "1"}, argv=("review", str(PR)),
                     clock=lambda: clock["now"]).run() == 0
    assert not loop.fixes and not screenshot_comments(loop)
    assert loop.labelled("ready-for-human") == (change != "closed")
    assert not loop.checkpoint()
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*screenshot_comment_post_failed.json"))


@pytest.mark.parametrize("damage", ["checkpoint", "records"])
def test_a_screenshot_post_with_incomplete_saved_state_hands_off_via_tick(loop, monkeypatch, damage):
    from subprocess import CompletedProcess
    from baton import handoff

    seen = _watch(monkeypatch)
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    loop.reviews[:] = ["pass"]
    loop.screens[:] = ["pass"]
    call = review.pr_helpers.call

    def unavailable(*args, **kwargs):
        if args[:2] == ("pr", "comment") and any(
                isinstance(a, str) and a.startswith("<!-- baton-screenshot-review") for a in args):
            return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "call", unavailable)
    assert screen_run(loop) == 75
    state = Path(loop.env["STATE"])
    if damage == "checkpoint":
        (state / f"review-pending-{PR}").unlink()
    else:
        for path in state.glob("handoff-*-*screenshot_comment_post_failed.json"):
            path.unlink()
    assert tick.Tick({**loop.env, "SCREENSHOT_REVIEW": "1"}, argv=("review", str(PR))).run() == 0
    _one_handoff(loop, seen, "screenshot_comment_post_failed")
    assert roles(loop) == ["review", "screenshot_review"] and not loop.merged
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*screenshot_comment_post_failed.json"))


def test_an_agent_screenshot_failure_that_mentions_a_comment_stays_a_run_failure(loop, monkeypatch):
    seen = _watch(monkeypatch)
    loop.reviews[:] = ["pass"]
    loop.screens = ["RESULT: failed the comment was unavailable"]
    assert screen_run(loop) == 0
    _one_handoff(loop, seen, "screenshot_run_failed")


def test_a_missing_review_comment_defers_then_recovers_without_a_second_worker(loop, monkeypatch):
    """review_comment_missing: no early attempt, replay after 60s, one fixer on recovery (#151)."""
    from baton import handoff
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    loop.reviews = ["changes", "pass"]
    hidden = {"on": True}
    hide_review_comment(loop, monkeypatch, active=lambda: hidden["on"])
    assert loop.run(fixer="grok", reviewer="claude") == 75
    assert not loop.fixes and not loop.labelled("ready-for-human")
    saved = handoff.load_retry(session.resolve(loop.env), "297", "review_comment_missing", str(PR))
    assert saved["attempts"] == 0 and saved["continuation"]["base"] == "main"
    assert saved["continuation"]["head"]
    clock["now"] = 1_059
    assert loop.run(fixer="grok", reviewer="claude") == 75
    assert not loop.fixes
    hidden["on"] = False
    clock["now"] = 1_060
    loop.gh.set(labels=[{"name": "ready-for-human"}])
    assert loop.run(fixer="grok", reviewer="claude") == 75
    assert not loop.fixes and handoff.load_retry(session.resolve(loop.env), "297", "review_comment_missing", str(PR))[
        "attempts"] == 0
    assert len([args for args in loop.gh.calls() if args[:2] == ["pr", "edit"] and "--remove-label" in args
                and "ready-for-human" in args]) == 1
    loop.gh.set(labels=[])
    assert loop.run(fixer="grok", reviewer="claude") == 0
    assert len(loop.fixes) == 1 and loop.merged == [PR]
    assert not list(Path(loop.env["STATE"]).glob("handoff-retry-*"))


def hide_review_comment(loop, monkeypatch, until_fixed=True, active=lambda: True):
    """Hide the round-1 review comment from the fixer's feedback read while ACTIVE() (until a fix ran, when UNTIL_FIXED)."""
    call = review.pr_helpers.call
    marker = "<!-- baton-review round=1 "

    def hide_comment(*args, **kwargs):
        result = call(*args, **kwargs)
        if args[:2] != ("pr", "view") or not any("comments,labels" in arg for arg in args) or (
                until_fixed and loop.fixes) or not active():
            return result
        data = json.loads(result.stdout)
        data["comments"] = [c for c in data["comments"] if not c["body"].startswith(marker)]
        from subprocess import CompletedProcess
        return CompletedProcess(result.args, result.returncode, json.dumps(data), result.stderr)

    monkeypatch.setattr(review.pr_helpers, "call", hide_comment)


@pytest.mark.parametrize("change", ["head", "base", "closed"])
def test_a_head_or_base_change_during_feedback_deferral_stops_the_saved_fix(loop, monkeypatch, change):
    """A review_comment_missing retry is bound to the reviewed head and base branch (#151)."""
    from baton import handoff
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    loop.reviews = ["changes", "pass"]
    hide_review_comment(loop, monkeypatch)
    assert loop.run(fixer="grok", reviewer="claude") == 75
    assert not loop.fixes
    if change == "head":
        loop.gh.set(headRefOid="f" * 40)
    elif change == "base":
        loop.gh.set(baseRefName="release")
    else:
        loop.gh.set(state="CLOSED")
    clock["now"] = 1_060
    assert loop.run(fixer="grok", reviewer="claude") == 0
    assert not loop.fixes and loop.labelled("ready-for-human") == (change != "closed")
    assert not list(Path(loop.env["STATE"]).glob("handoff-retry-*"))


# --- a transient PR read before the review waits on the category-1 backoff (#858) ----------

PRE_REVIEW = "review_comment_missing"


def pre_review_retry(loop):
    return handoff.load_retry(session.resolve(loop.env), "297", PRE_REVIEW, str(PR))


def only_view(args):
    return args[:2] == ("pr", "view") and any("title,labels" in arg for arg in args)


def only_history(args):
    return args[:1] == ("api",) and "--slurp" in args


@pytest.fixture
def pre_review_outage(loop, monkeypatch):
    """Start an outage of the reads MATCH accepts, ending at UNTIL; returns the clock. The review is a pass."""
    monkeypatch.setattr(review.Review, "recover_worker",
                        lambda *a, **k: pytest.fail("recover_worker called for a pre-review read"))
    loop.reviews[:] = ["pass"]

    def start(match, until=1_060):
        return conftest.gh_outage(monkeypatch, review.pr_helpers, match, until=until)[0]
    return start


def fail_pre_review_read(monkeypatch, result, match=only_view):
    """Answer the read MATCH accepts before a review with RESULT (a CompletedProcess builder)."""
    call = review.pr_helpers.call

    def answer(*args, **kwargs):
        return result(call(*args, **kwargs)) if match(args) else call(*args, **kwargs)
    monkeypatch.setattr(review.pr_helpers, "call", answer)


@pytest.mark.parametrize("match", [only_view, only_history])
def test_a_transient_pre_review_read_schedules_a_category_one_retry(loop, pre_review_outage, match):
    pre_review_outage(match)
    assert loop.run() == 75
    assert not loop.agents and not loop.labelled("ready-for-human")
    saved = pre_review_retry(loop)
    assert saved["attempts"] == 0
    assert saved["continuation"] == {"pr": str(PR), "round": 1, "head": loop.gh.pr["headRefOid"],
                                     "base": "pre-review", "digest": "0" * 64, "issue": "",
                                     "screenshot_digest": "", "read": "review"}


@pytest.mark.parametrize("match", [only_view, only_history])
def test_a_due_pre_review_retry_that_reads_runs_the_review_and_clears_the_record(loop, pre_review_outage, match):
    clock = pre_review_outage(match)
    assert loop.run() == 75
    clock["now"] = 1_060
    assert loop.run() == 0
    assert len(loop.agents) == 1 and loop.merged == [PR] and not loop.labelled("ready-for-human")
    assert not list(Path(loop.env["STATE"]).glob("handoff-retry-*"))


def handoff_comments(loop, reason):
    return [args for args in loop.gh.calls() if args[:2] == ["pr", "comment"]
            and args[args.index("--body") + 1].startswith(f"<!-- baton-handoff reason={reason} -->")]


def assert_read_failed_handoff(loop, seen, comments):
    """One handoff as review_pr_read_failed, titled for the read, no retry file and no second failure comment."""
    _one_handoff(loop, seen, "review_pr_read_failed")
    assert seen["notices"][0][0] == f"PR #{PR} could not be read before review"
    assert len(handoff_comments(loop, "review_pr_read_failed")) == comments
    assert not handoff_comments(loop, "review_comment_missing")
    assert not [c for c in loop.comments() if "review failed" in c.lower()]
    assert not loop.agents and loop.merged == []
    assert not list(Path(loop.env["STATE"]).glob("handoff-retry-*"))
    assert not list(Path(loop.env["STATE"]).glob("handoff-waiting-*"))


@pytest.mark.parametrize("match, comments", [(only_view, 1), (only_history, 0)])
def test_a_pre_review_read_that_fails_every_attempt_hands_off_once(advised, monkeypatch, match, comments):
    loop = advised
    loop.advice = [{"action": "handoff", "reason": "the read keeps failing",
                    "evidence": ["Decision point: review_pr_read_failed"]}]
    seen = _watch(monkeypatch)
    clock, _ = conftest.gh_outage(monkeypatch, review.pr_helpers, match, until=10**9)
    loop.reviews[:] = ["pass"]
    assert loop.run() == 75
    assert pre_review_retry(loop)["attempts"] == 0
    clock["now"] = 1_060
    assert loop.run() == 75
    clock["now"] = 1_360
    assert loop.run() == 0
    assert_read_failed_handoff(loop, seen, comments)
    assert len(loop.advice_calls) == 1                    # one consultation, for the exhausted stop
    record = advisor_record(loop, "review_pr_read_failed")
    assert record["executed"] == "handoff" and record["item"] == str(PR)


@pytest.mark.parametrize("failure", ["http-401", "malformed"])
def test_a_non_transient_pre_review_failure_hands_off_at_once(loop, monkeypatch, failure):
    from subprocess import CompletedProcess
    seen = _watch(monkeypatch)
    if failure == "http-401":
        fail_pre_review_read(monkeypatch, lambda r: CompletedProcess(r.args, 1, "", "HTTP 401 bad credentials"))
    else:
        fail_pre_review_read(monkeypatch, lambda r: CompletedProcess(r.args, 0, "{not json", ""))
    loop.reviews[:] = ["pass"]
    assert loop.run() == 0
    assert_read_failed_handoff(loop, seen, 1)


def test_a_non_transient_pre_review_history_failure_hands_off_at_once(loop, monkeypatch):
    from subprocess import CompletedProcess
    seen = _watch(monkeypatch)
    fail_pre_review_read(monkeypatch, lambda r: CompletedProcess(r.args, 1, "", "HTTP 401 bad credentials"),
                         match=only_history)
    loop.reviews[:] = ["pass"]
    assert loop.run() == 0
    assert_read_failed_handoff(loop, seen, 0)


def test_a_pre_review_retry_written_by_the_previous_release_keeps_its_budget(loop, monkeypatch):
    seen = _watch(monkeypatch)
    clock, hits = conftest.gh_outage(monkeypatch, review.pr_helpers, only_view, until=10**9)
    loop.reviews[:] = ["pass"]
    env = session.resolve(loop.env)
    binding = {"pr": str(PR), "round": 1, "head": loop.gh.pr["headRefOid"], "base": "pre-review",
               "digest": "0" * 64, "issue": "", "screenshot_digest": "", "read": "review"}
    handoff.prepare_retry(env, "297", PRE_REVIEW, str(PR), binding)
    path = handoff.retry_path(env, "297", PRE_REVIEW, str(PR))
    saved = json.loads(path.read_text())
    path.write_text(json.dumps({**saved, "attempts": 1, "due": 1_300}))
    assert loop.run() == 75 and not hits   # waits until due, with no read
    clock["now"] = 1_300
    assert loop.run() == 0                  # attempt 2 of 2 remaining reads fails, and the budget is spent
    assert_read_failed_handoff(loop, seen, 1)


def test_a_pre_review_head_mismatch_hands_off_at_once(loop, monkeypatch):
    seen = _watch(monkeypatch)
    loop.reviews[:] = ["pass"]
    loop.gh.set(headRefOid="f" * 40)
    assert loop.run() == 0
    assert not loop.agents and loop.labelled("ready-for-human")
    assert seen["reasons"] == [("review_comment_missing", "--reason", "review_comment_missing")]
    assert not list(Path(loop.env["STATE"]).glob("handoff-retry-*"))


def test_a_closed_pr_before_a_review_does_not_hand_off_as_a_read_failure(loop, monkeypatch):
    seen = _watch(monkeypatch)
    loop.reviews[:] = ["pass"]
    loop.gh.set(state="CLOSED")
    loop.run()
    assert not loop.agents
    assert ("review_pr_read_failed", "--reason", "review_pr_read_failed") not in seen["reasons"]
    assert not handoff_comments(loop, "review_pr_read_failed")


def test_a_leftover_fixer_record_hands_off_without_being_resumed(loop, monkeypatch):
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    loop.reviews = ["changes", "pass"]
    hide_review_comment(loop, monkeypatch, until_fixed=False)
    assert loop.run(fixer="grok", reviewer="claude") == 75
    saved = pre_review_retry(loop)
    assert saved["continuation"].get("read") != "review"
    Path(loop.env["STATE"], f"review-pending-{PR}").unlink()   # a fresh loop reaches the review read
    monkeypatch.setattr(review.Review, "recover_worker",
                        lambda *a, **k: pytest.fail("recover_worker called after a leftover record"))
    reviewed = len(loop.agents)
    clock["now"] = 1_060
    assert loop.run(fixer="grok", reviewer="claude") == 0
    assert len(loop.agents) == reviewed and loop.labelled("ready-for-human")
    assert not list(Path(loop.env["STATE"]).glob("handoff-retry-*"))


def test_a_due_pre_review_retry_that_sees_ready_for_human_stays_paused(loop, pre_review_outage):
    clock = pre_review_outage(only_view)
    assert loop.run() == 75
    loop.gh.set(labels=[{"name": "ready-for-human"}])
    clock["now"] = 1_060
    assert loop.run() == 75
    assert not loop.agents and not loop.labelled("ready-for-human")
    assert pre_review_retry(loop)["attempts"] == 0


@pytest.mark.parametrize("change", ["push", "comment", "issue", "screenshot"])
def test_feedback_must_match_the_revision_and_bodies_the_runner_reviewed(loop, monkeypatch, change):
    call = review.pr_helpers.call
    if change == "push":
        loop.after["review"] = lambda: loop.gh.set(headRefOid="f" * 40)
    if change == "issue":
        loop.after["review"] = lambda: loop.gh.set(headRefName="cursor/issue-298", body="Refs #298")
    if change == "screenshot":
        loop.gh.set(body="Closes #297\n\n## Checks to verify\n- Check the layout")
        loop.screens = ["changes"]

    def replace_comment(*args, **kwargs):
        result = call(*args, **kwargs)
        if change not in ("comment", "screenshot") or args[:2] != ("pr", "view") or result.returncode:
            return result
        fields = args[args.index("--json") + 1].split(",") if "--json" in args else []
        if "comments" not in fields or "reviews" in fields:
            return result
        data = json.loads(result.stdout)
        marker = "baton-screenshot-review" if change == "screenshot" else "baton-review"
        for comment in data["comments"]:
            if comment["body"].startswith(f"<!-- {marker} round=1 "):
                comment["body"] = f"<!-- {marker} round=1 by=claude -->\nDifferent trusted comment"
        from subprocess import CompletedProcess
        return CompletedProcess(result.args, result.returncode, json.dumps(data), result.stderr)

    monkeypatch.setattr(review.pr_helpers, "call", replace_comment)
    assert loop.run(fixer="grok", reviewer="claude", SCREENSHOT_REVIEW="1" if change == "screenshot" else "0") == 0
    assert not loop.fixes and not loop.merged and loop.labelled("ready-for-human")


@pytest.mark.parametrize("delete", [False, True])
def test_review_feedback_transport_waits_and_lost_budget_hands_off_before_lookup(loop, monkeypatch, delete):
    from subprocess import CompletedProcess
    from baton import handoff

    now = 1_000
    monkeypatch.setattr(handoff, "clock", lambda: now)
    gh = review.pr_helpers.gh
    reads = []

    def unavailable(*args, **kwargs):
        if args[:2] == ("pr", "view") and any("comments,labels" in arg for arg in args):
            reads.append(now)
            if delete and now == 1_360:
                raise RuntimeError("stopped after consuming the last attempt")
            return CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return gh(*args, **kwargs)

    monkeypatch.setattr(review.pr_helpers, "gh", unavailable)
    assert loop.run(fixer="grok", reviewer="claude") == 75
    now = 1_059
    def lookups():   # the owner-action hold reads (ADR 0053) are no lookup of the review's feedback
        return [args for args in loop.gh.calls()
                if args[:2] != ["issue", "view"] and not (args[0] == "api" and args[1].endswith("/parent"))]
    before = len(lookups())
    assert resume_split_review(loop) == 75
    assert len(lookups()) == before
    now = 1_060
    assert resume_split_review(loop) == 75
    now = 1_360
    if delete:
        with pytest.raises(RuntimeError, match="stopped after consuming"):
            resume_split_review(loop)
        env = session.resolve(loop.env)
        path = handoff.retry_path(env, "297", "review_comment_missing", str(PR))
        assert handoff.load_retry(env, "297", "review_comment_missing", str(PR))["attempts"] == 2
        path.unlink()
    assert resume_split_review(loop) == 80
    assert reads == [1_000, 1_060, 1_360]
    assert not loop.fixes and loop.labelled("ready-for-human")
    assert len([args for args in loop.gh.calls() if args[:2] == ["pr", "edit"] and "--add-label" in args
                and "ready-for-human" in args]) == 1


def test_a_live_retry_step_re_runs_the_same_reviewer_once(advised):
    """Category-2 live: review_run_failed may retry the same vendor once, then continue."""
    advised.reviews[:] = ["RESULT: failed boom", "pass"]
    advised.advice = [{"action": "retry_step", "reason": "transient agent failure",
                       "evidence": ["Decision point: review_run_failed"]}]
    assert advised.run(fixer="grok", reviewer="claude") == 0
    assert len(advised.advice_calls) == 1
    assert [a["vendor"] for a in advised.agents if a["role"] == "review"] == ["claude", "claude"]
    assert advised.merged == [PR] and not advised.labelled("ready-for-human")
    assert len(advised.advice_calls) == 1
    assert "review_run_failed" in advised.advice_calls[0]


def test_a_live_alternate_vendor_retry_picks_another_reviewer(advised, monkeypatch):
    advised.reviews[:] = ["RESULT: failed boom", "pass"]
    advised.advice = [{"action": "retry_step_other_vendor", "reason": "try the other pool vendor",
                       "evidence": ["Decision point: review_run_failed"]}]
    assert advised.run(fixer="grok", reviewer="claude") == 0
    reviewers = [a["vendor"] for a in advised.agents if a["role"] == "review"]
    assert reviewers == ["claude", "codex"]
    assert advised.merged == [PR] and not advised.labelled("ready-for-human")


def test_a_pinned_grok_reviewer_cannot_switch_vendors(advised, monkeypatch):
    from baton import advisor

    advised.gh.set(headRefName="owner/issue-1", author={"login": "owner"})
    advised.reviews[:] = ["RESULT: failed boom"]

    def advise(cfg, key, snapshot, actions, **kwargs):
        assert actions == ("handoff", "retry_step")
        return {"action": "retry_step_other_vendor", "reason": "switch", "evidence": []}, {}

    monkeypatch.setattr(advisor, "call_deepseek", advise)
    assert advised.run(fixer="pool", reviewer="grok") == 0
    assert [run["vendor"] for run in advised.agents] == ["grok"]
    assert advised.labelled("ready-for-human")


@pytest.mark.parametrize("action, vendors", [
    ("retry_step", ["claude", "claude"]),
    ("retry_step_other_vendor", ["claude", "codex"]),
])
def test_a_screenshot_retry_dispatches_the_granted_vendor(advised, action, vendors):
    advised.reviews[:] = ["pass"]
    advised.screens[:] = ["RESULT: failed boom", "pass"]
    advised.advice = [{"action": action, "reason": "try the screenshot review again",
                       "evidence": ["Decision point: screenshot_run_failed"]}]
    assert screen_run(advised, reviewer="claude") == 0
    assert [a["vendor"] for a in advised.agents if a["role"] == "screenshot_review"] == vendors
    assert advised.merged == [PR]


def test_screenshot_retry_refuses_changed_evidence(advised, monkeypatch):
    from baton import advisor

    shots = shoot(advised, "01-check-390.png")
    advised.reviews[:] = ["pass"]
    advised.screens[:] = ["RESULT: failed boom"]
    advised.advice = [{"action": "retry_step", "reason": "try again",
                       "evidence": ["Decision point: screenshot_run_failed"]}]
    call = advisor.call_deepseek

    def replace_evidence(*args, **kwargs):
        path = shots / "01-check-390.png"
        path.write_bytes(path.read_bytes() + b"changed")
        return call(*args, **kwargs)

    monkeypatch.setattr(advisor, "call_deepseek", replace_evidence)
    assert screen_run(advised, reviewer="claude") == 0
    assert roles(advised) == ["review", "screenshot_review"]
    assert advised.labelled("ready-for-human") and not advised.merged


def test_a_spent_review_retry_hands_off_on_the_same_reason(advised):
    advised.reviews[:] = ["RESULT: failed boom", "RESULT: failed again"]
    advised.advice = [{"action": "retry_step", "reason": "one more try",
                       "evidence": ["Decision point: review_run_failed"]}]
    assert advised.run(fixer="grok", reviewer="claude") == 0
    assert [a["vendor"] for a in advised.agents if a["role"] == "review"] == ["claude", "claude"]
    assert advised.labelled("ready-for-human") and advised.merged == []
    assert len(advised.advice_calls) == 2   # the retry, then the spent stop with handoff alone


def _defer_review_alternate(advised, monkeypatch, fixer):
    """Fail the claude review, advise another reviewer, and rest codex so the run defers."""
    from baton import advisor
    from baton.common import Deferred

    call = advisor.call_deepseek

    def blocked(*args, **kwargs):
        rest(advised, "codex", 60)
        return call(*args, **kwargs)

    monkeypatch.setattr(advisor, "call_deepseek", blocked)
    advised.reviews[:] = ["RESULT: failed boom", "pass"]
    advised.advice = [{"action": "retry_step_other_vendor", "reason": "try another reviewer",
                       "evidence": ["Decision point: review_run_failed"]}]
    with pytest.raises(Deferred, match="codex"):
        advised.run(fixer=fixer, reviewer="claude")


def test_a_blocked_review_alternate_resumes_before_dispatch(advised, monkeypatch):
    from baton import recovery

    def check_saved():
        env = session.resolve(advised.env)
        record = recovery.load(env, "297", PR)
        assert record["action"] == "retry_step_other_vendor"
        assert record["failed_vendor"] == "claude" and record["selected_vendor"] == "codex"

    _defer_review_alternate(advised, monkeypatch, "grok")
    Path(advised.env["STATE"], "codex-cooldown-until").unlink()
    advised.after["review"] = check_saved
    assert advised.run(fixer="grok", reviewer="claude") == 0
    assert [a["vendor"] for a in advised.agents if a["role"] == "review"] == ["claude", "codex"]
    assert len(advised.advice_calls) == 1


def test_a_deferred_alternate_resumes_when_the_saved_reviewer_is_grok(advised, monkeypatch):
    """The saved reviewer says grok (the alternate's own pin), but the grant was a pool pick."""
    from baton import checkpoint

    _defer_review_alternate(advised, monkeypatch, "pool")
    path = Path(advised.env["STATE"], f"review-pending-{PR}")
    checkpoint.write(path, {**advised.checkpoint(), "reviewer": "grok"})
    Path(advised.env["STATE"], "codex-cooldown-until").unlink()
    assert advised.run(fixer="pool", reviewer="grok") == 0
    assert [a["vendor"] for a in advised.agents if a["role"] == "review"] == ["claude", "codex"]
    assert not advised.labelled("ready-for-human") and advised.merged == [PR]
    assert len(advised.advice_calls) == 1


def test_author_state_stale_grant_ends_in_one_handoff(advised, monkeypatch):
    from baton import recovery

    handoffs = []
    real = review.Review.handoff
    monkeypatch.setattr(review.Review, "handoff",
                        lambda self, reason, title, text, **kw: (
                            None if kw.get("fallback") else handoffs.append(reason),
                            real(self, reason, title, text, **kw))[1])
    monkeypatch.setattr(review.Review, "seed", lambda self: False)
    advised.advice = [{"action": "retry_step", "reason": "transient seed failure",
                       "evidence": ["Decision point: review_author_state_failed"]}]
    real_match = recovery.fingerprint_matches
    seen = {"revalidated": 0, "saved": []}

    def match(record, current):
        seen["revalidated"] += 1
        return real_match(record, current) if not seen["saved"] else False

    real_persist = recovery.persist_grant
    monkeypatch.setattr(recovery, "persist_grant",
                        lambda *a, **k: (seen["saved"].append(1), real_persist(*a, **k))[1])
    monkeypatch.setattr(recovery, "fingerprint_matches", match)
    advised.reviews[:] = ["pass"]
    assert advised.run(fixer="grok", reviewer="claude") == 0
    assert seen["revalidated"] >= 1 and seen["saved"] == [1]   # the grant persisted, then resolve failed
    assert handoffs == ["review_author_state_failed"]
    assert not [a for a in advised.agents if a["role"] == "review"] and advised.merged == []


def test_author_state_retry_reseeds_then_picks_reviewer(advised, monkeypatch):
    advised.advice = [{"action": "retry_step", "reason": "transient seed failure",
                       "evidence": ["Decision point: review_author_state_failed"]}]
    order = []
    attempts = iter([False, True, True])

    def seed(self):
        ok = next(attempts, True)
        order.append("seed-ok" if ok else "seed-fail")
        return ok

    monkeypatch.setattr(review.Review, "seed", seed)
    advised.reviews[:] = ["pass"]
    assert advised.run(fixer="grok", reviewer="claude") == 0
    assert len(advised.advice_calls) == 1 and advised.merged == [PR]
    assert order[:2] == ["seed-fail", "seed-ok"]          # re-seeded before any reviewer was picked
    assert [a["vendor"] for a in advised.agents if a["role"] == "review"] == ["claude"]
    assert recovery_load(advised) is None                 # the executed grant is cleared


def advisor_record(loop, point):
    """The one decision record kept for POINT (its outcome record is another line), parsed from the runner-wide
    decisions file."""
    from baton import advisor
    lines = advisor.records_path(session.resolve(loop.env)).read_text().splitlines()
    [record] = [r for r in map(json.loads, lines) if r.get("kind") == "decision" and r["point"] == point]
    return record


def recovery_load(loop):
    from baton import recovery, session
    return recovery.load(session.resolve(loop.env), "297", PR)


def test_author_state_handoff_advice_ends_in_one_handoff(advised, monkeypatch):
    handoffs = []
    real = review.Review.handoff
    monkeypatch.setattr(review.Review, "handoff",
                        lambda self, reason, title, text, **kw: (
                            None if kw.get("fallback") else handoffs.append(reason),   # fallback: no handoff
                            real(self, reason, title, text, **kw))[1])
    seeds = []
    monkeypatch.setattr(review.Review, "seed", lambda self: seeds.append(1) and False)
    advised.advice = [{"action": "handoff", "reason": "recording authors keeps failing",
                       "evidence": ["Decision point: review_author_state_failed"]}]
    advised.reviews[:] = ["pass"]
    assert advised.run(fixer="grok", reviewer="claude") == 0
    assert handoffs == ["review_author_state_failed"]
    assert len(seeds) == 1 and not [a for a in advised.agents if a["role"] == "review"]
    assert advised.merged == []
    assert len(advised.advice_calls) == 1            # one consultation, for the stop
    assert any("recording authors keeps failing" in c for c in handoff_bodies(advised))   # its recommendation is published


def test_a_failed_reseed_after_the_retry_advice_consults_again_with_handoff_alone(advised, monkeypatch):
    seeds = []
    monkeypatch.setattr(review.Review, "seed", lambda self: seeds.append(1) and False)
    advised.advice = [{"action": "retry_step", "reason": "transient seed failure",
                       "evidence": ["Decision point: review_author_state_failed"]},
                      {"action": "handoff", "reason": "the reseed failed too",
                       "evidence": ["Stop reason: review_author_state_failed"]}]
    advised.reviews[:] = ["pass"]
    assert advised.run(fixer="grok", reviewer="claude") == 0
    assert len(advised.advice_calls) == 2 and "Hand-off text:" in advised.advice_calls[1]
    assert advised.advice_actions[1] == ("handoff",)      # the second consultation offers no further retry
    assert any("the reseed failed too" in c for c in handoff_bodies(advised)) and advised.merged == []


def test_fingerprint_mismatch_on_pending_review_recovery_hands_off(loop, monkeypatch):
    from baton import advisor, recovery
    from baton.config import Advisor
    from baton import session
    monkeypatch.setenv(advisor.KEY, "sk-" + "r" * 24)
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="live"))
    remote = {"state": "OPEN", "headRefOid": "a" * 40, "baseRefName": "main", "headRefName": "cursor/issue-297",
              "body": "Refs #297", "comments": [], "labels": [], "reviews": []}
    monkeypatch.setattr(review.pr_helpers, "view", lambda pr, fields, **kw: dict(remote))
    env = session.resolve(loop.env)
    from baton import hooks as telemetry
    hooks = telemetry.from_env(env, issue="297", pr=PR)
    recovery.persist(env, {
        "action": "retry_step", "failed_vendor": "claude", "exclusions": ["claude"],
        "remaining_budget": {}, "fingerprint": recovery.worker_fingerprint(str(loop.wt), PR, round_s="1"),
        "role": "reviewer", "episode": "297", "item": str(PR), "reason": "review_run_failed", "decision_id": "x",
        "state": "granted", "pinned": False,
    })
    grant = advisor.grant_path(env, "review_run_failed", PR)
    grant.parent.mkdir(parents=True, exist_ok=True)
    grant.write_text("x\n")
    remote["headRefOid"] = "b" * 40
    r = review.Review(env, hooks, PR, loop.wt, issue="297")
    assert r.loop("", fixer="grok", reviewer="claude") == 0
    assert loop.labelled("ready-for-human") and not loop.agents


def test_the_alternate_fixer_cannot_take_the_sole_pool_reviewer(loop, monkeypatch):
    from baton import fix
    loop.env["VENDOR_POOL"] = "claude"
    loop.reviews[:] = ["changes"]
    seen = []
    monkeypatch.setattr(fix, "fix_pr", lambda runner, *a, **k: (seen.append(list(runner.retry_exclusions)), 80)[1])
    loop.run(fixer="grok")
    assert seen and "claude" in seen[0]


@pytest.mark.parametrize("base, compares", [("main", True), ("release", False)])
def test_only_a_review_fix_step_on_a_main_based_pr_compares_failures_with_the_base(loop, monkeypatch, base, compares):
    from baton import fix
    loop.gh.set(baseRefName=base)
    loop.reviews[:] = ["changes"]
    seen = []
    monkeypatch.setattr(fix, "fix_pr", lambda runner, *a, **k: (seen.append(runner.compare_base), 80)[1])
    loop.run(fixer="grok")
    assert seen == [compares]


def test_the_review_loop_hands_the_fix_runner_the_code_reviews_must_fix_section(loop, monkeypatch):
    from baton import fix
    loop.reviews[:] = ["changes"]
    loop.review_text = "## Must fix\n1. wrong colour\n\n## Nits\nnone"
    seen = []
    monkeypatch.setattr(fix, "fix_pr", lambda runner, *a, **k: (seen.append((runner.must_fix, runner.screenshot_must_fix)), 80)[1])
    loop.run(fixer="grok")
    assert seen == [("## Must fix\n1. wrong colour", False)]
