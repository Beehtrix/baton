"""The spec step: comment posts and their category-1 retries (#151).

Split from tests/test_spec.py (#897); the shared fixtures and helpers stay there.
"""

import json
import re
from pathlib import Path
import subprocess

import pytest

from baton import dev, handoff, session, spec, tick
from baton.common import Deferred
from test_spec import (  # noqa: F401  (fixtures)
    ACCEPT, CHANGES, GATED, N, RUNNER_FORMS, VERDICT_BODY, post_as, _flaky_calls, _spec_clock, advised, comments_down, defers, gated, loop,
    refused, reviser, spec_handoffs,
)


# --- spec comment posts: category-1 retries (#151) ---------------------------------------------

def test_a_transient_spec_review_comment_post_defers_then_recovers_without_a_second_worker(loop, monkeypatch):
    """spec_review_comment_post_failed: no early replay, one worker, landed after 60s (#151)."""
    from baton import handoff

    clock = _spec_clock(monkeypatch)
    posts = []
    loop.gh.comments = []
    loop.script = [CHANGES, reviser(), ACCEPT]

    _flaky_calls(monkeypatch, clock, posts, ("issue", "comment"))
    with pytest.raises(Deferred, match="spec_review_comment_post_failed"):
        loop.run()
    assert [run["role"] for run in loop.runs] == ["spec_review"]
    assert not loop.gh.posted("<!-- baton-spec-review")
    saved = handoff.load_retry(session.resolve(loop.env), N, "spec_review_comment_post_failed")
    assert saved["attempts"] == 0 and saved["continuation"]["body"].startswith("<!-- baton-spec-review round=1")
    clock["now"] = 1_059
    before = len(posts)
    with pytest.raises(Deferred, match="spec_review_comment_post_failed"):
        loop.run()
    assert len(posts) == before and [run["role"] for run in loop.runs] == ["spec_review"]
    clock["now"] = 1_060
    assert loop.run() is True
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec", "spec_review"]
    assert 1_000 in posts and 1_060 in posts
    assert len(loop.gh.posted("<!-- baton-spec-review round=1 by=")) == 1
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_review_comment_post_failed.json"))


@pytest.mark.parametrize("kind", ["review", "reply"])
def test_tick_exhausts_a_waiting_spec_post_across_both_delays(loop, monkeypatch, spec_handoffs, kind):
    clock = _spec_clock(monkeypatch)
    reason = handoff.SPEC_REVIEW_POST if kind == "review" else handoff.SPEC_REPLY_POST
    marker = f"<!-- baton-spec-{kind} round=1"
    loop.gh.labels = {"ready-for-agent", "needs-triage"}
    loop.script = [CHANGES, reviser()] if kind == "reply" else [CHANGES]
    roles = ["spec_review", "spec"] if kind == "reply" else ["spec_review"]
    call, writes = spec.pr_helpers.call, []

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and args[-1].startswith(marker):
            writes.append(clock["now"])
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    expected = []
    for now in (1_000, 1_059, 1_060, 1_359, 1_360, 1_660):
        clock["now"] = now
        # Only the initial selection is forced. The timer must discover the pending post.
        tick.Tick(loop.env, argv=(N,) if now == 1_000 else ()).run()
        if now in (1_000, 1_060, 1_360):
            expected.extend([now] * 4)
        assert writes == expected
        assert [run["role"] for run in loop.runs] == roles
    spec_handoffs(reason)
    assert "ready-for-human" in loop.gh.labels
    assert not list(Path(loop.env["STATE"]).glob(f"handoff-*-*{reason}.json"))


@pytest.mark.parametrize("kind", ["review", "reply"])
@pytest.mark.parametrize("form", RUNNER_FORMS)
def test_a_lost_spec_comment_response_is_recognized_without_a_second_write(loop, monkeypatch, kind, form):
    post_as(loop, monkeypatch, form)
    call, writes = spec.pr_helpers.call, []
    marker = f"<!-- baton-spec-{kind} round=1"
    loop.script = [CHANGES, reviser(), ACCEPT]

    def write_then_fail(*args, input=None, limit=None):
        result = call(*args, input=input, limit=limit)
        if args[:2] == ("issue", "comment") and args[-1].startswith(marker):
            writes.append(args[-1])
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return result

    monkeypatch.setattr(spec.pr_helpers, "call", write_then_fail)
    assert loop.run() is True
    assert len(writes) == 1 and loop.gh.posted(marker) == writes
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec", "spec_review"]
    assert not list(Path(loop.env["STATE"]).glob("handoff-retry-*"))


@pytest.mark.parametrize("kind", ["review", "reply"])
@pytest.mark.parametrize("failure", ["edited", "closed", "permanent"])
def test_a_spec_post_stops_on_changed_input_closure_or_permanent_failure(loop, monkeypatch, spec_handoffs,
                                                                        kind, failure):
    clock = _spec_clock(monkeypatch)
    call, writes = spec.pr_helpers.call, []
    reason = handoff.SPEC_REVIEW_POST if kind == "review" else handoff.SPEC_REPLY_POST
    marker = f"<!-- baton-spec-{kind} round=1"
    loop.script = [CHANGES, reviser()] if kind == "reply" else [CHANGES]

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and args[-1].startswith(marker):
            writes.append(clock["now"])
            stderr = "HTTP 401: Bad credentials" if failure == "permanent" else "HTTP 503 unavailable"
            return subprocess.CompletedProcess(args, 1, "", stderr)
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    if failure == "permanent":
        assert loop.run() is False
        assert writes == [1_000]
    else:
        with pytest.raises(Deferred, match=reason):
            loop.run()
        if failure == "closed":
            loop.gh.issue_state = "CLOSED"
        else:
            loop.gh.body = "Owner changed the body while the post waited."
        clock["now"] = 1_060
        assert loop.run() is False
        assert writes == [1_000] * 4
    spec_handoffs(None if failure == "closed" else reason)
    assert not loop.gh.posted(marker)
    assert not list(Path(loop.env["STATE"]).glob(f"handoff-*-*{reason}.json"))


@pytest.mark.parametrize("damage", ["malformed JSON", "invalid binding", "missing retry", "missing waiting"])
def test_a_damaged_spec_review_post_fails_closed_through_tick(loop, monkeypatch, spec_handoffs, damage):
    clock = _defer_review_post(loop, monkeypatch, script=[CHANGES])
    reason = "spec_review_comment_post_failed"
    for path in Path(loop.env["STATE"]).glob(f"handoff-*-*{reason}.json"):
        if damage == "malformed JSON":
            path.write_text("{not-json")
        elif damage == "invalid binding":
            record = json.loads(path.read_text())
            record["continuation"]["comment_ids"] = ["invalid"]
            path.write_text(json.dumps(record))
        elif path.name.startswith("handoff-" + damage.removeprefix("missing ")):
            path.unlink()
    clock["now"] = 1_060
    tick.Tick(loop.env).run()
    spec_handoffs(reason)
    assert [run["role"] for run in loop.runs] == ["spec_review"]
    assert not loop.gh.posted("<!-- baton-spec-review")
    assert handoff.load_retry(session.resolve(loop.env), N, reason) is None


def test_a_transient_spec_reply_post_defers_then_recovers_without_a_second_worker(loop, monkeypatch):
    """spec_reply_post_failed: no early replay, one reviser, landed after 60s (#151)."""
    from baton import handoff

    clock = _spec_clock(monkeypatch)
    posts = []
    loop.gh.comments = []
    loop.script = [CHANGES, reviser(), ACCEPT]

    _flaky_calls(monkeypatch, clock, posts, ("issue", "comment"), body=lambda text: "<!-- baton-spec-reply" in text)
    with pytest.raises(Deferred, match="spec_reply_post_failed"):
        loop.run()
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec"]
    assert loop.gh.posted("<!-- baton-spec-review") and not loop.gh.posted("<!-- baton-spec-reply")
    saved = handoff.load_retry(session.resolve(loop.env), N, "spec_reply_post_failed")
    assert saved["attempts"] == 0 and saved["continuation"]["body"].startswith("<!-- baton-spec-reply round=1")
    clock["now"] = 1_059
    before = len(posts)
    with pytest.raises(Deferred, match="spec_reply_post_failed"):
        loop.run()
    assert len(posts) == before and [run["role"] for run in loop.runs] == ["spec_review", "spec"]
    clock["now"] = 1_060
    assert loop.run() is True
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec", "spec_review"]
    assert set(posts) == {1_000, 1_060}
    assert len(loop.gh.posted("<!-- baton-spec-reply round=1 by=")) == 1
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_reply_post_failed.json"))


def _defer_review_post(loop, monkeypatch, *, script=None):
    """Run one round whose review post fails transiently; return the clock."""
    clock = _spec_clock(monkeypatch)
    loop.gh.comments = []
    loop.script = script or [CHANGES, reviser(), ACCEPT]

    comments_down(monkeypatch, clock)
    with pytest.raises(Deferred, match="spec_review_comment_post_failed"):
        loop.run()
    return clock


@pytest.mark.parametrize("forced", [False, True])
def test_a_waiting_post_touches_nothing_before_it_is_due(loop, monkeypatch, forced):
    clock = _defer_review_post(loop, monkeypatch)
    clock["now"] = 1_059
    before = len(loop.gh.calls)
    tick.Tick(loop.env, argv=(N,) if forced else ()).run()
    assert [call for call in loop.gh.calls[before:] if call[:1] == ["issue"] and N in call] == []


def test_tick_resume_does_not_clear_a_pause_added_before_claim(loop, monkeypatch):
    clock = _defer_review_post(loop, monkeypatch)
    loop.gh.labels.discard("ready-for-human")
    worktree = spec.Spec.worktree

    def pause_before_claim(self):
        loop.gh.labels.add("ready-for-human")
        return worktree(self)

    monkeypatch.setattr(spec.Spec, "worktree", pause_before_claim)
    clock["now"] = 1_060
    tick.Tick(loop.env, argv=(N,)).run()
    assert "ready-for-human" in loop.gh.labels
    assert len(loop.gh.posted("<!-- baton-spec-review")) == 1


def test_a_moved_adr_head_or_pr_during_the_wait_hands_off_without_a_write(loop, monkeypatch):
    clock = _defer_review_post(loop, monkeypatch)
    loop.gh.adr_pr, clock["now"] = "88", 1_060   # a PR appeared while the post waited
    assert loop.run() is False
    assert not loop.gh.posted("<!-- baton-spec-review")
    assert "ready-for-human" in loop.gh.labels and [run["role"] for run in loop.runs] == ["spec_review"]


def test_a_pause_during_the_wait_keeps_the_saved_post_and_writes_nothing(loop, monkeypatch):
    from baton import handoff

    clock = _defer_review_post(loop, monkeypatch)
    loop.gh.labels.add("ready-for-human")
    clock["now"] = 1_060
    before = len(loop.gh.calls)
    with pytest.raises(Deferred):
        loop.run()
    writes = [c for c in loop.gh.calls[before:] if tuple(c[:2]) in (("issue", "comment"), ("issue", "edit"))]
    assert writes == []
    assert handoff.load_retry(session.resolve(loop.env), N, "spec_review_comment_post_failed")


def test_a_verdict_without_the_acceptance_labels_does_not_supersede_the_post(loop, monkeypatch):
    clock = _defer_review_post(loop, monkeypatch, script=[CHANGES, reviser(), ACCEPT])
    loop.gh._comment(f"<!-- baton-verdict: accept by=claude -->\n{VERDICT_BODY}")
    loop.gh.labels.add("ready-for-agent")  # needs-triage was not removed
    clock["now"] = 1_060
    assert loop.run() is True
    assert len(loop.gh.posted("<!-- baton-spec-review")) == 1


def test_a_completed_accept_after_an_adr_merge_supersedes_the_stale_post(loop, monkeypatch):
    loop.gh.adr_pr = "77"
    clock = _defer_review_post(loop, monkeypatch)
    loop.gh._comment(f"<!-- baton-verdict: accept by=claude -->\n{VERDICT_BODY}")
    loop.gh.adr_pr, loop.gh.pr_state = "", "MERGED"
    loop.gh.body = "Accepted body"
    loop.gh.labels = {"ready-for-agent"}
    clock["now"] = 1_060
    assert loop.run() is False
    assert not loop.gh.posted("<!-- baton-spec-review")
    assert loop.gh.labels == {"ready-for-agent"}
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_review_comment_post_failed.json"))


def test_a_newer_round_of_the_other_kind_during_the_wait_hands_off(loop, monkeypatch):
    clock = _defer_review_post(loop, monkeypatch)
    loop.gh._comment("<!-- baton-spec-reply round=1 by=claude -->\nsomeone else revised")
    clock["now"] = 1_060
    assert loop.run() is False
    assert not loop.gh.posted("<!-- baton-spec-review")


def test_a_permanent_lookup_failure_on_resume_hands_off_directly(loop, monkeypatch):
    clock = _defer_review_post(loop, monkeypatch)
    call = spec.pr_helpers.call

    def denied(*args, input=None, limit=None):
        if args[:2] == ("api", "graphql"):
            return subprocess.CompletedProcess(args, 1, "", "HTTP 401: Bad credentials")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", denied)
    clock["now"] = 1_060
    assert loop.run() is False
    assert not loop.gh.posted("<!-- baton-spec-review") and "ready-for-human" in loop.gh.labels


def test_a_transient_input_read_before_the_worker_defers_without_a_handoff(loop, monkeypatch):
    _spec_clock(monkeypatch)
    loop.gh.labels.discard("ready-for-human")
    call = spec.pr_helpers.call

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("api", "graphql"):
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    loop.script = [CHANGES]
    with pytest.raises(Deferred):
        loop.run()
    assert "ready-for-human" not in loop.gh.labels and loop.runs == []


@pytest.mark.parametrize("kind", ["review", "reply"])
def test_tick_exhausts_one_comment_read_budget_after_a_spec_post(loop, monkeypatch, spec_handoffs, kind):
    clock = _spec_clock(monkeypatch)
    loop.gh.labels = {"ready-for-agent", "needs-triage"}
    if kind == "reply":
        loop.gh._comment("<!-- baton-spec-review round=1 by=claude -->\nFix the step")
    loop.script = [CHANGES if kind == "review" else reviser()]
    call = spec.pr_helpers.call
    reads = []

    def unavailable(*args, input=None, limit=None):
        if (args[:2] == ("api", "graphql")
                or args[:2] == ("issue", "view") and "title,body,comments" in args
                or args[0] == "api" and args[1].endswith(f"/issues/{N}/comments")):
            reads.append(clock["now"])
            if clock["now"] > 1_000 or loop.gh.posted(f"<!-- baton-spec-{kind}"):
                # Model a transient failure after the initial worker's successful post.
                # The legacy role-selection read can still succeed, masking the failed read.
                if "title,body,comments" not in args:
                    return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    expected = [1_000] * 6  # selection, reconcile, and four calls with the fresh read's gh backoff
    for now in (1_000, 1_059, 1_060, 1_359, 1_360):
        clock["now"] = now
        tick.Tick(loop.env, argv=(N,)).run()
        if now in (1_060, 1_360):
            expected.extend([now] * 4)
        if now == 1_360:
            expected.extend([now] * 4)   # the handoff reads the history before it comments (#391)
        assert reads == expected
        assert [run["role"] for run in loop.runs] == ["spec_review" if kind == "review" else "spec"]
    spec_handoffs("spec_comments_read_failed")
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_comments_read_failed.json"))


def test_a_deferred_reply_keeps_the_loops_limit_and_leaves_no_temp_files(loop, monkeypatch):
    from baton import handoff

    _spec_clock(monkeypatch)
    call = spec.pr_helpers.call
    loop.gh.comments = []
    loop.script = [CHANGES, reviser()]

    def unavailable(*args, input=None, limit=None):
        body = args[args.index("--body") + 1] if "--body" in args else ""
        if args[:2] == ("issue", "comment") and "<!-- baton-spec-reply" in body:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    with pytest.raises(Deferred, match="spec_reply_post_failed"):
        loop.run()
    limit = max(int(session.resolve(loop.env).config.scheduling.max_spec_rounds or 3), 2)
    saved = handoff.load_retry(session.resolve(loop.env), N, "spec_reply_post_failed")
    assert saved["continuation"]["max_rounds"] == limit
    assert not list(Path(loop.env["STATE"], "scratch").glob(f"spec-{N}-1.*"))


@pytest.mark.parametrize("action", ["handoff", "extra_round"])
def test_the_limit_advisor_sees_the_issue_body_on_a_resumed_post(advised, monkeypatch, action):
    clock = _spec_clock(monkeypatch)
    call = spec.pr_helpers.call
    advised.gh.comments = []
    advised.advice = [{"action": action, "reason": "one wording point left", "evidence": []}]
    advised.script = [CHANGES, reviser(), CHANGES, reviser(), CHANGES]
    if action == "extra_round":
        advised.script.extend((reviser(), CHANGES))

    def unavailable(*args, input=None, limit=None):
        body = args[args.index("--body") + 1] if "--body" in args else ""
        if args[:2] == ("issue", "comment") and "baton-spec-review round=3" in body and clock["now"] < 1_060:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    defers(advised.run, monkeypatch, unavailable)
    clock["now"] = 1_060
    assert advised.run() is False
    snapshot, *later = advised.advice_calls   # a granted round reaches the cap: one more call, handoff alone
    assert len(later) == (1 if action == "extra_round" else 0)
    assert advised.gh.body.strip().splitlines()[0] in snapshot
    assert len(advised.runs) == (7 if action == "extra_round" else 5)
    assert "ready-for-human" in advised.gh.labels


def test_tick_resumes_a_reply_then_accepts_and_enters_dev(loop, monkeypatch):
    clock = _spec_clock(monkeypatch)
    call, writes, started = spec.pr_helpers.call, [], []
    loop.script = [CHANGES, reviser(model="model-v"), ACCEPT]
    payloads = []

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and args[-1].startswith("<!-- baton-spec-reply"):
            writes.append(clock["now"])
            payloads.append(args[-1])
            if clock["now"] < 1_360:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    monkeypatch.setattr(dev, "setup_worktree", lambda t, wt, branch, issue: (started.append(issue) or "", False))
    with pytest.raises(Deferred, match="spec_reply_post_failed"):
        loop.run()
    for now in (1_060, 1_359):
        clock["now"] = now
        tick.Tick(loop.env).run()
        assert started == []
    clock["now"] = 1_360
    tick.Tick(loop.env).run()
    assert started == [N]
    assert writes == [1_000] * 4 + [1_060] * 4 + [1_360]
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec", "spec_review"]
    assert len(set(payloads)) == 1 and re.match(r"<!-- baton-spec-reply round=1 by=\w+ model=model-v -->\n", payloads[0])
    assert len(loop.gh.posted("<!-- baton-spec-reply")) == 1
    assert len(loop.gh.posted("<!-- baton-verdict: accept")) == 1
    assert "ready-for-agent" in loop.gh.labels and "needs-triage" not in loop.gh.labels


@pytest.mark.parametrize("interrupted", [False, True])
def test_tick_resumes_a_questions_reply_to_its_owner_handoff(loop, monkeypatch, spec_handoffs, interrupted):
    clock = _spec_clock(monkeypatch)
    call = spec.pr_helpers.call
    marker = "<!-- baton-spec-reply round=1 human by="
    loop.script = [CHANGES, reviser("which one?", outcome="SPEC: human")]

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and args[-1].startswith(marker) and clock["now"] < 1_060:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    defers(loop.run, monkeypatch, unavailable, "spec_reply_post_failed")
    clock["now"] = 1_060
    if interrupted:
        original = spec.Spec.handoff

        def stop_before_handoff(self, why, reason, **kwargs):
            if reason == "spec_questions":
                raise InterruptedError("runner stopped before the questions handoff")
            return original(self, why, reason, **kwargs)

        with monkeypatch.context() as restart:
            restart.setattr(spec.Spec, "handoff", stop_before_handoff)
            assert tick.Tick(loop.env).run() == 1
        assert len(loop.gh.posted(marker)) == 1
        spec_handoffs()
    tick.Tick(loop.env).run()
    reply, = loop.gh.posted(marker)
    assert reply.endswith("which one?")
    spec_handoffs("spec_questions")
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec"]


def test_tick_replays_a_refused_accept_as_a_review_comment(gated, monkeypatch):
    clock = _spec_clock(monkeypatch)
    call = spec.pr_helpers.call
    broken = GATED.replace("## Manual checks\n", "## Notes\n")
    gated.script = [CHANGES, reviser(body=broken), ACCEPT, reviser(body=GATED), ACCEPT]

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and "accept refused" in args[-1] and clock["now"] < 1_060:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    monkeypatch.setattr(dev, "setup_worktree", lambda *args: ("", False))
    with pytest.raises(Deferred, match="spec_review_comment_post_failed"):
        gated.run()
    clock["now"] = 1_060
    tick.Tick(gated.env).run()
    note, = refused(gated)
    assert note.startswith("<!-- baton-spec-review round=2") and "## Checks to verify" in note
    assert [run["role"] for run in gated.runs] == ["spec_review", "spec", "spec_review", "spec", "spec_review"]
    assert len(gated.gh.posted("<!-- baton-verdict: accept")) == 1


def test_tick_does_not_replay_or_accept_an_untrusted_identical_reply(loop, monkeypatch, spec_handoffs):
    clock = _spec_clock(monkeypatch)
    call, written = spec.pr_helpers.call, []
    loop.script = [CHANGES, reviser()]
    loop.gh.comment_page_size = 1  # the identical reply is on the second page

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and args[-1].startswith("<!-- baton-spec-reply"):
            written.append(args[-1])
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    with pytest.raises(Deferred, match="spec_reply_post_failed"):
        loop.run()
    loop.gh._comment(written[0], author="someone-else")
    clock["now"] = 1_060
    tick.Tick(loop.env).run()
    assert written == [written[0]] * 4
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec"]
    spec_handoffs("spec_reply_post_failed")


def test_tick_cannot_grant_a_third_attempt_after_an_interrupted_write(loop, monkeypatch, spec_handoffs):
    clock = _spec_clock(monkeypatch)
    call, writes = spec.pr_helpers.call, []
    loop.script = [CHANGES]

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and args[-1].startswith("<!-- baton-spec-review"):
            writes.append(clock["now"])
            if clock["now"] == 1_360:
                raise InterruptedError("runner stopped while trying to post")
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    with pytest.raises(Deferred, match="spec_review_comment_post_failed"):
        loop.run()
    clock["now"] = 1_060
    tick.Tick(loop.env).run()
    clock["now"] = 1_360
    assert tick.Tick(loop.env).run() == 1
    assert "ready-for-human" not in loop.gh.labels
    clock["now"] = 1_660
    tick.Tick(loop.env).run()
    assert writes == [1_000] * 4 + [1_060] * 4 + [1_360]
    assert [run["role"] for run in loop.runs] == ["spec_review"]
    spec_handoffs("spec_review_comment_post_failed")


def test_a_stop_before_the_limit_decision_keeps_the_saved_post(loop, monkeypatch):
    clock = _spec_clock(monkeypatch)
    loop.script = [CHANGES, reviser(), CHANGES, reviser(), CHANGES]
    call, at_limit = spec.pr_helpers.call, spec.Spec.at_limit
    post_times = []

    def unavailable(*args, input=None, limit=None):
        body = args[args.index("--body") + 1] if "--body" in args else ""
        if args[:2] == ("issue", "comment") and body.startswith("<!-- baton-spec-review round=3"):
            post_times.append(clock["now"])
            if clock["now"] < 1_360:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    def stopped(self, *args):
        raise InterruptedError("runner stopped before the limit decision")

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    monkeypatch.setattr(spec.Spec, "at_limit", stopped)
    for now in (1_000, 1_060):
        clock["now"] = now
        with pytest.raises(Deferred, match="spec_review_comment_post_failed"):
            loop.run()
    clock["now"] = 1_360
    with pytest.raises(InterruptedError):
        loop.run()
    assert len(loop.gh.posted("<!-- baton-spec-review round=3")) == 1
    assert handoff.load_retry(session.resolve(loop.env), N, "spec_review_comment_post_failed")["attempts"] == 2

    monkeypatch.setattr(spec.Spec, "at_limit", at_limit)
    assert loop.run() is False
    assert "handoff spec_limit " in loop.log()
    assert "handoff spec_review_comment_post_failed " not in loop.log()
    assert post_times == [1_000] * 4 + [1_060] * 4 + [1_360]
    assert len(loop.runs) == 5


def _stopped_after_a_landed_post(loop, monkeypatch, healthy_at):
    """Land the third review post, stop before the limit decision, then fail GraphQL reads until HEALTHY_AT."""
    clock = _spec_clock(monkeypatch)
    loop.script = [CHANGES, reviser(), CHANGES, reviser(), CHANGES]
    call, at_limit = spec.pr_helpers.call, spec.Spec.at_limit
    reads = []

    def unavailable(*args, input=None, limit=None):
        body = args[args.index("--body") + 1] if "--body" in args else ""
        if args[:2] == ("issue", "comment") and body.startswith("<!-- baton-spec-review round=3"):
            if clock["now"] < 1_360:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        if args[:2] == ("api", "graphql") and clock["now"] >= 1_361:
            reads.append(clock["now"])
            if clock["now"] < healthy_at:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    def stopped(self, *args):
        raise InterruptedError("runner stopped before the limit decision")

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    monkeypatch.setattr(spec.Spec, "at_limit", stopped)
    for now in (1_000, 1_060):
        clock["now"] = now
        with pytest.raises(Deferred, match="spec_review_comment_post_failed"):
            loop.run()
    clock["now"] = 1_360
    with pytest.raises(InterruptedError):
        loop.run()
    monkeypatch.setattr(spec.Spec, "at_limit", at_limit)
    return clock, reads


def test_a_transient_read_after_a_confirmed_post_waits_and_recovers(loop, monkeypatch):
    clock, reads = _stopped_after_a_landed_post(loop, monkeypatch, healthy_at=1_420)
    clock["now"] = 1_361
    with pytest.raises(Deferred, match="spec_review_comment_post_failed"):
        loop.run()
    clock["now"] = 1_400
    tick.Tick(loop.env).run()
    assert reads == [1_361]
    clock["now"] = 1_421
    tick.Tick(loop.env).run()
    assert "handoff spec_limit " in loop.log()
    assert "handoff spec_review_comment_post_failed " not in loop.log()
    assert len(loop.gh.posted("<!-- baton-spec-review round=3")) == 1


def test_a_persistent_read_failure_after_a_confirmed_post_hands_off_once(loop, monkeypatch):
    clock, reads = _stopped_after_a_landed_post(loop, monkeypatch, healthy_at=10_000)
    clock["now"] = 1_361
    with pytest.raises(Deferred, match="spec_review_comment_post_failed"):
        loop.run()
    for now in (1_420, 1_421, 1_700, 1_721):
        clock["now"] = now
        tick.Tick(loop.env).run()
    assert reads == [1_361, 1_421, 1_721]
    assert loop.log().count("handoff spec_review_comment_post_failed ") == 1
    assert len(loop.gh.posted("<!-- baton-spec-review round=3")) == 1


def test_a_restart_after_the_last_failed_read_hands_off_without_another_read(loop, monkeypatch):
    clock, reads = _stopped_after_a_landed_post(loop, monkeypatch, healthy_at=10_000)
    clock["now"] = 1_361
    with pytest.raises(Deferred, match="spec_review_comment_post_failed"):
        loop.run()
    handoff = spec.Spec.handoff

    def crashing(self, text, reason, **kwargs):
        if reason == "spec_review_comment_post_failed":
            monkeypatch.setattr(spec.Spec, "handoff", handoff)
            raise InterruptedError("runner stopped before the handoff")
        return handoff(self, text, reason, **kwargs)

    for now in (1_421, 1_721):
        clock["now"] = now
        if now == 1_721:
            monkeypatch.setattr(spec.Spec, "handoff", crashing)
        tick.Tick(loop.env).run()   # the tick contains the crash; the handoff never happened
    assert "handoff spec_review_comment_post_failed " not in loop.log()
    for now in (2_100, 2_200):
        clock["now"] = now
        tick.Tick(loop.env).run()
    assert reads == [1_361, 1_421, 1_721]
    assert loop.log().count("handoff spec_review_comment_post_failed ") == 1
