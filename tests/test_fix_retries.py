"""The fix step: live worker retries (#125), review-round retries ranked by quota burn rate (#428), and revalidating a live retry (#417).

Split from tests/test_fix.py (#897); the shared fixtures and helpers stay there.
"""

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from baton import dispatch, fix, quota, session, vendors
from baton.common import Deferred
from test_fix import (  # noqa: F401  (fixtures)
    BODY, COMPLETE, PR, _TASK_REPLY, advance_main, advised_fix, assert_writer_base, fix_worktree, grok_plan,
    move_main, run,
)


def test_a_live_retry_step_re_runs_a_failed_fix(advised_fix):
    advised_fix.advice = [{"action": "retry_step", "reason": "transient worker failure",
                           "evidence": ["Decision point: fix_run_failed"]}]
    advised_fix.agent({"outcome": "RESULT: failed boom", "commit": False},
                      {"outcome": "RESULT: fixed", "commit": True, "reply": "RESULT: fixed"})
    assert advised_fix.fix()["rc"] == 0 and not advised_fix.labelled()
    assert len(advised_fix.agent_calls) == 2
    assert len(advised_fix.advice_calls) == 1
    assert "fix_run_failed" in advised_fix.advice_calls[0][0]


def test_a_live_alternate_does_not_rerun_the_failed_fixer(advised_fix):
    advised_fix.advice = [{"action": "retry_step_other_vendor", "reason": "try another fixer",
                           "evidence": ["Decision point: fix_run_failed"]}]
    advised_fix.agent({"outcome": "RESULT: failed boom", "commit": True},
                      {"outcome": "RESULT: fixed", "commit": True, "reply": "RESULT: fixed"})
    assert advised_fix.fix("claude")["rc"] == 0
    assert [call[0] for call in advised_fix.agent_calls] == ["claude", "codex"]
    assert set((advised_fix.root / "state" / f"pr-{PR}-authors").read_text().split()) == {"claude", "codex"}


# --- review-round retries rank by quota burn rate (#428) -------------------------------------

def headroom(**spare):
    """Record each vendor's weekly reading: SPARE left under its cap, all resetting in a day."""
    now = int(time.time())
    for vendor, left in spare.items():
        cap = session.resolve(os.environ).config.quota.cap_of(vendor)
        quota.record(os.environ["STATE"], vendor, {"seven_day": {"used": cap - left, "resets_at": now + 86400}}, now)


def review_round_fix(run, fixer="claude"):
    """fix.fix_pr as Review.loop runs it for a round's findings; 75 when it deferred."""
    runner = fix.Runner(session.resolve(os.environ), pr=PR, round="1")
    runner.review_round_fix = True
    try:
        return fix.fix_pr(runner, PR, str(run.worktree), fixer, "the reviewer agent (round 1)", "feedback")
    except Deferred:
        return 75


def other_vendor_setup(run):
    """Claude is to fail; contribution counts favour Codex, burn rates favour Grok."""
    run.advice = [{"action": "retry_step_other_vendor", "reason": "try another fixer",
                   "evidence": ["Decision point: fix_run_failed"]}]
    Path(os.environ["STATE"], f"pr-{PR}-contrib").write_text("claude 5\ngrok 100\n")
    headroom(claude=0.9, codex=0.1, grok=0.6)


FAILED = {"outcome": "RESULT: failed boom", "commit": False}
FIXED = {"outcome": "RESULT: fixed", "commit": True, "reply": "RESULT: fixed"}


def vendors_run(run):
    return [call[0] for call in run.agent_calls]


def test_a_review_round_alternate_is_the_burn_rate_leader(advised_fix):
    other_vendor_setup(advised_fix)
    advised_fix.agent(FAILED, grok_plan("RESULT: fixed", commit=True))
    assert review_round_fix(advised_fix) == 0
    assert vendors_run(advised_fix) == ["claude", "grok"]


def test_a_non_review_alternate_is_still_the_contribution_leader(advised_fix):
    other_vendor_setup(advised_fix)
    advised_fix.agent(FAILED, FIXED)
    assert advised_fix.fix("claude")["rc"] == 0
    assert vendors_run(advised_fix) == ["claude", "codex"]


def test_a_review_round_retry_keeps_its_saved_alternate_after_rates_change(advised_fix):
    other_vendor_setup(advised_fix)
    advised_fix.agent(FAILED, {"rc": 75}, grok_plan("RESULT: fixed", commit=True))
    assert review_round_fix(advised_fix) == 75
    headroom(codex=0.9, grok=0.1)
    assert review_round_fix(advised_fix) == 0
    assert vendors_run(advised_fix) == ["claude", "grok", "grok"]
    assert len(advised_fix.advice_calls) == 1


def test_a_review_round_same_vendor_retry_keeps_the_fixer(advised_fix):
    other_vendor_setup(advised_fix)
    headroom(claude=0.1, codex=0.9)
    advised_fix.advice = [{"action": "retry_step", "reason": "transient worker failure",
                           "evidence": ["Decision point: fix_run_failed"]}]
    advised_fix.agent(FAILED, FIXED)
    assert review_round_fix(advised_fix) == 0
    assert vendors_run(advised_fix) == ["claude", "claude"]


def reviewed_by(run, vendor, reviewed_model="", fixer="claude"):
    """review_round_fix for a round VENDOR reviewed on REVIEWED_MODEL."""
    runner = fix.Runner(session.resolve(os.environ), pr=PR, round="1")
    runner.review_round_fix = True
    runner.round_reviewer, runner.reviewed_model = vendor, reviewed_model
    return fix.fix_pr(runner, PR, str(run.worktree), fixer, "the reviewer agent (round 1)", "feedback")


def test_a_review_round_alternate_is_not_the_rounds_reviewer(advised_fix):
    other_vendor_setup(advised_fix)
    advised_fix.agent(FAILED, FIXED)
    assert reviewed_by(advised_fix, "grok") == 0
    assert vendors_run(advised_fix) == ["claude", "codex"]


@pytest.mark.parametrize("reviewer, expected", [("claude", "opus"), ("codex", "sonnet")])
def test_a_reviewer_that_fixes_its_own_round_runs_on_another_model(advised_fix, monkeypatch, reviewer, expected):
    """Claude fixes after a Sonnet review: its own review needs another model, Codex's keeps the route."""
    models = []
    run_agent = fix.dispatch.dispatch

    def record(vendor, role, *args, **kwargs):
        models.append(dispatch.configure(vendor, role, args[5])[0])
        return run_agent(vendor, role, *args, **kwargs)

    monkeypatch.setattr(fix.dispatch, "dispatch", record)
    advised_fix.agent(FIXED)
    assert reviewed_by(advised_fix, reviewer, "sonnet") == 0
    assert models == [expected]


@pytest.mark.parametrize("reviewed, expected", [("sonnet", "haiku"), ("opus", "sonnet haiku")])
def test_a_reviewer_fixing_its_own_round_cannot_fall_back_to_the_review_model(advised_fix, monkeypatch, reviewed,
                                                                              expected):
    """A capacity retry takes a fallback model, which must also differ from the review's."""
    fallbacks = []
    run_agent = fix.dispatch.dispatch

    def record(vendor, role, *args, **kwargs):
        run_env = args[5]
        claude = replace(run_env.config.vendor("claude"), fallback_models=("sonnet", "haiku"))
        run_env.config = replace(run_env.config, vendors=tuple(
            claude if v.id == "claude" else v for v in run_env.config.vendors))
        fallbacks.append(dispatch.configure(vendor, role, run_env)[3]["fallback_models"])
        return run_agent(vendor, role, *args, **kwargs)

    monkeypatch.setattr(fix.dispatch, "dispatch", record)
    advised_fix.agent(FIXED)
    assert reviewed_by(advised_fix, "claude", reviewed) == 0
    assert fallbacks == [expected]


def test_another_configured_fix_route_is_used_before_the_review_model_again():
    loaded = session.resolve(os.environ).config
    routes = tuple((name, vendor, replace(route, model="sonnet"))
                   for name, vendor, route in loaded.models.routes if vendor == "claude" and name != "fix_followup")
    routes += (("fix_followup", "claude", replace(loaded.models.route("fix", "claude"), model="opus")),)
    claude = replace(loaded.vendor("claude"), fallback_models=())
    configured = replace(loaded, models=replace(loaded.models, routes=routes),
                         vendors=tuple(claude if v.id == "claude" else v for v in loaded.vendors))
    assert vendors.reviewer_fix_model("claude", "sonnet", config=configured) == "opus"


def test_a_review_round_partial_push_replays_under_its_recorded_fixer(advised_fix, monkeypatch):
    from baton import common, handoff

    now = [1_000]
    monkeypatch.setattr(handoff, "clock", lambda: now[0])

    def flaky_push(wt, ref, **kwargs):
        if now[0] < 1_060:
            return common.PushResult(False, transient=True, detail="connection refused")
        result = common.push(wt, ref, **kwargs)
        advised_fix.fake_gh.set(headRefOid=advised_fix.remote_head())
        return result

    monkeypatch.setattr(fix, "push", flaky_push)
    headroom(claude=0.9, codex=0.1, grok=0.05)
    advised_fix.advice = [{"action": "retry_step", "reason": "transient worker failure",
                           "evidence": ["Decision point: fix_run_failed"]}]
    advised_fix.agent({"outcome": "RESULT: failed boom"}, {})
    assert review_round_fix(advised_fix, "codex") == 75
    now[0] = 1_060
    assert review_round_fix(advised_fix, "codex") == 0
    assert vendors_run(advised_fix) == ["codex", "codex"]


@pytest.mark.parametrize(("fixer", "action", "next_fixer"), [
    ("claude", "retry_step", "claude"),
    ("codex", "retry_step_other_vendor", "claude"),
])
def test_a_due_partial_push_resumes_live_recovery(advised_fix, monkeypatch, fixer, action, next_fixer):
    from baton import common, handoff

    now, pushes = [1_000], []
    monkeypatch.setattr(handoff, "clock", lambda: now[0])

    def flaky_push(wt, ref, **kwargs):
        pushes.append(now[0])
        if now[0] < 1_060:
            return common.PushResult(False, transient=True, detail="connection refused")
        result = common.push(wt, ref, **kwargs)
        advised_fix.fake_gh.set(headRefOid=advised_fix.remote_head())
        return result

    monkeypatch.setattr(fix, "push", flaky_push)
    advised_fix.advice = [{"action": action, "reason": "transient worker failure",
                           "evidence": ["Decision point: fix_run_failed"]}]
    advised_fix.agent({"outcome": "RESULT: failed boom"}, {})
    assert advised_fix.fix(fixer, feedback="Keep the original findings")["rc"] == 75
    assert pushes == [1_000] and not advised_fix.advice_calls

    now[0] = 1_060
    result = advised_fix.fix(fixer, feedback="")
    assert result["rc"] == 0 and advised_fix.pushed() and not advised_fix.labelled()
    assert result["authors"] == list(dict.fromkeys([fixer, next_fixer]))
    assert pushes == [1_000, 1_060, 1_060]
    assert [call[0] for call in advised_fix.agent_calls] == [fixer, next_fixer]
    assert len(advised_fix.advice_calls) == 1
    assert "Keep the original findings" in advised_fix.prompts[1]


@pytest.mark.parametrize("interrupted", [False, True])
def test_a_landed_grok_partial_push_runs_live_recovery(advised_fix, monkeypatch, interrupted):
    from baton import common, handoff

    pushes = []

    def push(wt, ref, **kwargs):
        pushes.append(ref)
        result = common.push(wt, ref, **kwargs)
        advised_fix.fake_gh.set(headRefOid=advised_fix.remote_head())
        return result

    monkeypatch.setattr(fix, "push", push)
    advised_fix.advice = [{"action": "retry_step", "reason": "transient worker failure",
                           "evidence": ["Decision point: fix_run_failed"]}]
    advised_fix.agent(grok_plan("RESULT: failed boom", outcome="RESULT: failed boom"),
                      grok_plan("RESULT: fixed"))
    if interrupted:
        restore = handoff.restore_retry

        def stop_after_landing(env, episode, reason, item, pending):
            restore(env, episode, reason, item, pending)
            if pending.get("phase") == "landed":
                raise InterruptedError("stopped after landing")

        with monkeypatch.context() as patch:
            patch.setattr(handoff, "restore_retry", stop_after_landing)
            with pytest.raises(InterruptedError, match="stopped after landing"):
                advised_fix.fix("grok")
        assert advised_fix.pushed() and len(pushes) == 1 and not advised_fix.advice_calls

    assert advised_fix.fix("grok")["rc"] == 0 and advised_fix.pushed() and not advised_fix.labelled()
    assert [call[0] for call in advised_fix.agent_calls] == ["grok", "grok"]
    assert len(pushes) == 2 and len(advised_fix.advice_calls) == 1
    advised_fix.agent(grok_plan("RESULT: fixed"))
    assert advised_fix.fix("grok", feedback="Next review round")["rc"] == 0
    assert len(advised_fix.agent_calls) == 3 and not advised_fix.labelled()


def test_alternate_fixer_uses_the_grok_adapter(advised_fix, monkeypatch):
    monkeypatch.setenv("VENDOR_POOL", "claude")
    advised_fix.advice = [{"action": "retry_step_other_vendor", "reason": "try Grok",
                           "evidence": ["Decision point: fix_run_failed"]}]
    advised_fix.agent({"outcome": "RESULT: failed boom", "commit": False},
                      grok_plan("RESULT: fixed", commit=True))
    result = advised_fix.fix("claude")
    assert result["rc"] == 0 and result["fixer"] == "grok"
    assert [call[0] for call in advised_fix.agent_calls] == ["claude", "grok"]
    assert "grok-fix" in advised_fix.agent_calls[1][2]


def test_a_verification_retry_after_deferral_uses_the_saved_budget(advised_fix, monkeypatch):
    from baton.common import Deferred

    advised_fix.verify_script("lint broke", "lint broke", "lint broke", "pass")
    advised_fix.advice = [{"action": "retry_step", "reason": "flaky local check",
                           "evidence": ["Decision point: fix_verify_failed"]}]
    advised_fix.agent({"commit": True}, {"commit": True}, {"commit": True})
    main = advance_main(advised_fix)
    verify = fix.Runner.verify

    def defer_retry(self, *args, **kwargs):
        if kwargs.get("repairs") == 0 and len(advised_fix.agent_calls) == 3 and not defer_retry.used:
            defer_retry.used = True
            raise Deferred("claude", "short block")
        return verify(self, *args, **kwargs)

    defer_retry.used = False
    monkeypatch.setattr(fix.Runner, "verify", defer_retry)
    assert advised_fix.fix()["rc"] == 75
    move_main(advised_fix)
    assert advised_fix.fix()["rc"] == 0
    assert len(advised_fix.agent_calls) == 3
    assert len(advised_fix.advice_calls) == 1
    assert_writer_base(advised_fix, main)


def test_a_landed_task_write_keeps_the_granted_verification_budget(advised_fix, monkeypatch):
    from baton.common import Deferred

    advised_fix.fake_gh.set(body=BODY)
    advised_fix.verify_script("lint broke", "lint broke", "lint broke", "pass")
    advised_fix.advice = [{"action": "retry_step", "reason": "transient verification",
                           "evidence": ["Decision point: fix_verify_failed"]}]
    advised_fix.agent(_TASK_REPLY, {"commit": True}, {"commit": True})
    verify = fix.Runner.verify
    budgets = []

    def defer_once(self, *args, **kwargs):
        budgets.append(kwargs.get("repairs"))
        if len(budgets) == 2:
            raise Deferred("claude", "short block")
        return verify(self, *args, **kwargs)

    monkeypatch.setattr(fix.Runner, "verify", defer_once)
    assert advised_fix.fix()["rc"] == 75
    assert "completion=complete" in advised_fix.body() and advised_fix.pushed_new
    # The review loop resumes pending metadata without fetching the worker's original prompt.
    assert advised_fix.fix(feedback="")["rc"] == 0 and advised_fix.pushed()
    assert budgets == [None, 0, 0]
    assert len(advised_fix.agent_calls) == 3


def _retry_then_block_in_verify(advised_fix, monkeypatch):
    """A granted retry commits; the verification after it is cut short by a short block."""
    from baton.common import Deferred

    advised_fix.advice = [{"action": "retry_step", "reason": "transient worker failure",
                           "evidence": ["Decision point: fix_run_failed"]}]
    advised_fix.agent({"outcome": "RESULT: failed boom", "commit": False},
                      {"outcome": "RESULT: fixed", "commit": True, "reply": "RESULT: fixed"})
    verify = fix.Runner.verify
    calls = []

    def verify_once_blocked(self, *args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise Deferred("claude", "short block")
        return verify(self, *args, **kwargs)

    monkeypatch.setattr(fix.Runner, "verify", verify_once_blocked)
    return calls


def test_a_deferral_after_the_retry_committed_continues_without_a_replay(advised_fix, monkeypatch):
    _retry_then_block_in_verify(advised_fix, monkeypatch)
    assert advised_fix.fix()["rc"] == 75
    assert advised_fix.fix()["rc"] == 0 and not advised_fix.labelled()
    assert len(advised_fix.agent_calls) == 2 and len(advised_fix.advice_calls) == 1


def test_a_restart_after_the_retry_was_dispatched_hands_off_instead_of_dispatching_again(advised_fix, monkeypatch):
    calls = _retry_then_block_in_verify(advised_fix, monkeypatch)
    monkeypatch.setattr(fix.Runner, "verify", lambda self, *a, **k: calls.append(a) or (_ for _ in ()).throw(
        RuntimeError("killed")))
    with pytest.raises(RuntimeError):
        advised_fix.fix()
    reasons = []
    handoff = fix.Runner.handoff
    monkeypatch.setattr(fix.Runner, "handoff", lambda self, pr, reason, *a, **k: reasons.append(reason) or handoff(self, pr, reason, *a, **k))
    assert advised_fix.fix()["rc"] == 1 and advised_fix.labelled()
    assert reasons == ["fix_run_failed"]
    assert len(advised_fix.agent_calls) == 2 and len(advised_fix.advice_calls) == 1


def test_a_restart_after_a_verify_retry_dispatched_hands_off_with_the_saved_reason(advised_fix, monkeypatch):
    advised_fix.verify_script("lint broke")
    advised_fix.advice = [{"action": "retry_step", "reason": "flaky local check",
                           "evidence": ["Decision point: fix_verify_failed"]}]
    advised_fix.agent({"commit": True}, {"commit": True}, {"commit": True})
    verify = fix.Runner.verify

    def die_in_retry(self, *args, **kwargs):
        if kwargs.get("repairs") == 0:
            raise RuntimeError("killed")
        return verify(self, *args, **kwargs)

    monkeypatch.setattr(fix.Runner, "verify", die_in_retry)
    with pytest.raises(RuntimeError):
        advised_fix.fix()
    monkeypatch.setattr(fix.Runner, "verify", verify)
    reasons = []
    handoff = fix.Runner.handoff
    monkeypatch.setattr(fix.Runner, "handoff", lambda self, pr, reason, *a, **k: reasons.append(reason) or handoff(self, pr, reason, *a, **k))
    assert advised_fix.fix()["rc"] == 1 and advised_fix.labelled()
    assert reasons == ["fix_verify_failed"]


def test_a_verification_retry_checks_the_base_it_failed_on(advised_fix, monkeypatch):
    from baton.common import git
    from baton.common import Deferred

    advised_fix.verify_script("lint broke", "lint broke", "lint broke", "pass")
    advised_fix.advice = [{"action": "retry_step", "reason": "flaky local check",
                           "evidence": ["Decision point: fix_verify_failed"]}]
    advised_fix.agent({"commit": True}, {"commit": True}, {"commit": True})
    verify, bases = fix.Runner.verify, []

    def spy(self, wt, base, *args, **kwargs):
        bases.append(base)
        if kwargs.get("repairs") == 0 and not spy.used:
            spy.used = True
            raise Deferred("claude", "short block")
        return verify(self, wt, base, *args, **kwargs)

    spy.used = False
    monkeypatch.setattr(fix.Runner, "verify", spy)
    git(advised_fix.worktree, "update-ref", "refs/remotes/origin/main", "HEAD")
    original = git(advised_fix.worktree, "rev-parse", "origin/main")
    assert advised_fix.fix()["rc"] == 75
    tree = git(advised_fix.worktree, "rev-parse", "origin/main^{tree}")
    tip = git(advised_fix.worktree, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit-tree", tree,
              "-p", "origin/main", "-m", "main moved")
    git(advised_fix.worktree, "update-ref", "refs/remotes/origin/main", tip)
    assert advised_fix.fix()["rc"] == 0
    assert bases[1:] == [original, original]   # both the deferred and the resumed retry


@pytest.mark.parametrize("reason", ["fix_no_commit", "fix_task_invalid"])
def test_grok_retry_replaces_the_saved_request(advised_fix, monkeypatch, reason):
    advised_fix.advice = [{"action": "retry_step", "reason": "correct the request",
                           "evidence": [f"Decision point: {reason}"]}]
    if reason == "fix_task_invalid":
        calls = iter([(2, False, "invalid task relation"), (0, False, "")])
        monkeypatch.setattr(fix.Runner, "write_task", lambda *a, **k: next(calls))
        attempt = grok_plan("TASK: partial\nRESULT: fixed", commit=False)
    else:
        attempt = grok_plan("RESULT: fixed", request=BODY, commit=False)
    advised_fix.agent(attempt, grok_plan("RESULT: fixed", commit=True))
    assert advised_fix.fix("grok")["rc"] == 0
    assert [call[0] for call in advised_fix.agent_calls] == ["grok", "grok"]
    if reason == "fix_task_invalid":
        assert "Validation error: invalid task relation" in next(
            (p.read_text() for p in (advised_fix.root / "ctx").glob(f"pr-{PR}-grok-fix-*.md")
             if "Validation error" in p.read_text()), "")


@pytest.mark.parametrize("enabled", [True, False])
def test_observe_records_a_recommendation_without_rerunning(advised_fix, monkeypatch, enabled):
    from baton import advisor
    from baton.config import Advisor

    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="observe"))
    if not enabled:
        from dataclasses import replace

        from baton import session
        configured = session.resolve(os.environ)
        opted_out = replace(configured, repo=replace(configured.repo, advisor=False))
        args = type("Args", (), {"pr": PR, "wt": str(advised_fix.worktree), "fixer": "claude",
                                  "source": "reviewer", "head": ""})
    advised_fix.advice = [{"action": "retry_step", "reason": "transient",
                           "evidence": ["Decision point: fix_run_failed"]}]
    advised_fix.agent({"outcome": "RESULT: failed boom", "commit": False})
    result = advised_fix.fix() if enabled else fix.run("pr", args, opted_out, "feedback")
    assert result["rc"] == 1 and advised_fix.labelled()
    assert len(advised_fix.agent_calls) == 1
    assert len(advised_fix.advice_calls) == int(enabled)


@pytest.mark.parametrize("failure", ["unreadable PR", "changed PR head", "provider error", "invalid reply"])
def test_fix_retry_requires_fresh_pr_state_and_valid_advice(advised_fix, monkeypatch, failure):
    from baton import advisor

    if failure == "unreadable PR":
        monkeypatch.setattr(fix.pr_helpers, "view", lambda *a, **k: None)
    advised_fix.advice = [{"action": "retry_step", "reason": "transient",
                           "evidence": ["Decision point: fix_run_failed"]}]
    if failure == "changed PR head":
        original = advisor.call_deepseek

        def new_head(*args, **kwargs):
            advised_fix.fake_gh.set(headRefOid="b" * 40)
            return original(*args, **kwargs)

        monkeypatch.setattr(advisor, "call_deepseek", new_head)
    if failure in ("provider error", "invalid reply"):
        def invalid(*args, **kwargs):
            advised_fix.advice_calls.append((args[2], args[3]))
            if failure == "provider error":
                raise OSError("provider unavailable")
            return {"action": "retry_step", "reason": None, "evidence": "bad"}, {}
        monkeypatch.setattr(advisor, "call_deepseek", invalid)
    advised_fix.agent({"outcome": "RESULT: failed boom", "commit": False})
    assert advised_fix.fix()["rc"] == 1 and advised_fix.labelled()
    assert len(advised_fix.agent_calls) == len(advised_fix.advice_calls) == 1


def test_a_live_verify_retry_rechecks_within_the_same_budget(advised_fix):
    advised_fix.verify_script("lint broke", "lint broke", "lint broke", "pass")
    advised_fix.advice = [{"action": "retry_step", "reason": "flaky local check",
                           "evidence": ["Decision point: fix_verify_failed"]}]
    advised_fix.agent({"commit": True, "reply": "RESULT: fixed"},
                      {"outcome": "RESULT: fixed", "commit": True},
                      {"outcome": "RESULT: fixed", "commit": True})
    assert advised_fix.fix()["rc"] == 0 and not advised_fix.labelled()
    assert len(advised_fix.advice_calls) == 1
    assert "fix_verify_failed" in advised_fix.advice_calls[0][0]
    assert "repairs 2 of 2" in advised_fix.advice_calls[0][0]
    assert advised_fix.advice_calls[0][1] == ("handoff", "retry_step")


def test_a_live_verify_retry_still_red_hands_off_without_a_fresh_budget(advised_fix):
    advised_fix.verify_script("lint broke")
    advised_fix.advice = [{"action": "retry_step", "reason": "flaky local check",
                           "evidence": ["Decision point: fix_verify_failed"]}]
    advised_fix.agent({"commit": True, "reply": "RESULT: fixed"},
                      {"outcome": "RESULT: fixed", "commit": True},
                      {"outcome": "RESULT: fixed", "commit": True})
    assert advised_fix.fix()["rc"] == 1 and advised_fix.labelled()
    assert len(advised_fix.agent_calls) == 3 and len(advised_fix.advice_calls) == 1


def assert_only_the_verify_failure_explains(run):
    """One `fix_verify_failed` hand-off: the caller's comment, then the labels, and no hand-off comment."""
    order = ["explained" if c[:2] == ["pr", "comment"] and "baton-verify-failed" in c[c.index("--body") + 1] else "labelled"
             for c in run.fake_gh.calls()
             if (c[:2] == ["pr", "comment"] and "baton-verify-failed" in c[c.index("--body") + 1])
             or (c[:2] == ["pr", "edit"] and "ready-for-human" in c)]
    assert order == ["explained", "labelled"]
    assert not any("baton-handoff" in arg for c in run.fake_gh.calls() for arg in c)
    assert any("Reason fix_verify_failed" in line for line in run.runner_log() + run.notified)


@pytest.fixture
def verify_handoff(advised_fix, monkeypatch):
    advised_fix.notified = []
    monkeypatch.setattr(fix.notify, "notify",
                        lambda title, text="": advised_fix.notified.append(text))
    advised_fix.verify_script("lint broke")
    advised_fix.advice = [{"action": "retry_step", "reason": "flaky local check",
                           "evidence": ["Decision point: fix_verify_failed"]}]
    return advised_fix


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_verify_retry_still_red_comments_only_the_failure(verify_handoff, fixer):
    reply = "## Checks to verify\nnone\n\nRESULT: fixed"
    verify_handoff.agent(grok_plan(reply) if fixer == "grok" else {"reply": "RESULT: fixed"}, {}, {})
    assert verify_handoff.fix(fixer)["rc"] == 1
    assert_only_the_verify_failure_explains(verify_handoff)


def test_a_progressed_fix_still_red_comments_only_the_failure(advised_fix, verify_handoff, monkeypatch):
    _retry_then_block_in_verify(advised_fix, monkeypatch)
    advised_fix.agent({"outcome": "RESULT: failed boom", "commit": False},
                      {"reply": "RESULT: fixed"}, {}, {})
    assert advised_fix.fix()["rc"] == 75
    assert advised_fix.fix()["rc"] == 1
    assert_only_the_verify_failure_explains(advised_fix)


def test_a_resumed_verification_still_red_comments_only_the_failure(verify_handoff, monkeypatch):
    from baton.common import Deferred

    verify_handoff.agent({"reply": "RESULT: fixed"}, {}, {})
    verify = fix.Runner.verify
    blocked = []

    def defer_once(self, *args, **kwargs):
        if kwargs.get("repairs") == 0 and not blocked:
            blocked.append(True)
            raise Deferred("claude", "short block")
        return verify(self, *args, **kwargs)

    monkeypatch.setattr(fix.Runner, "verify", defer_once)
    assert verify_handoff.fix()["rc"] == 75
    assert verify_handoff.fix()["rc"] == 1
    assert_only_the_verify_failure_explains(verify_handoff)


def test_a_live_handoff_advice_at_fix_verify_hands_off(advised_fix):
    advised_fix.verify_script("lint broke")
    advised_fix.advice = [{"action": "handoff", "reason": "needs a human",
                           "evidence": ["Decision point: fix_verify_failed"]}]
    advised_fix.agent({"commit": True, "reply": "RESULT: fixed"},
                      {"outcome": "RESULT: fixed", "commit": True},
                      {"outcome": "RESULT: fixed", "commit": True})
    assert advised_fix.fix()["rc"] == 1 and advised_fix.labelled()
    assert len(advised_fix.agent_calls) == 3 and len(advised_fix.advice_calls) == 1


def test_verify_still_red_with_zero_remaining_rechecks_once(run):
    """Point 12: remaining budget 0 means one recheck only, no repair agent; rounds keep prior count."""
    run.verify_script("lint broke")
    from baton import hooks as telemetry, session
    env = session.resolve(os.environ)
    runner = fix.Runner(env, pr=PR, hooks=telemetry.from_env(env, pr=PR))
    rc, failure, rounds = runner.verify(str(run.worktree), "origin/main", "claude", "pr", PR,
                                        repairs=0, repairs_before=2)
    assert (rc, failure, rounds) == (1, "lint broke", 2)
    assert run.agent_calls == []


@pytest.mark.parametrize("fixer", ["claude", "codex"])
def test_a_checks_only_reply_posts_no_fix_comment(run, fixer):
    run.agent({"file": "## Checks to verify\nnone\n\nRESULT: fixed\n"})
    assert run.fix(fixer)["rc"] == 0
    assert run.comments() == []


# --- Revalidating a live retry of a failed fix (#417) -----------------------------------------

STALE = "stale snapshot: the state changed before acting"
PARTIAL = "我先看一下这个分支的改"
OWNER_COMMENT = {"author": {"login": "o"}, "body": "please do it differently", "createdAt": "2026-11-29T10:00:00Z"}
HUMAN = [{"name": "ready-for-human"}]


def _failed_grok(reply=PARTIAL):
    return grok_plan(reply, outcome="RESULT: failed rc=1 (log x)", commit=False)


def _fixed():
    return {"commit": True, "reply": "RESULT: fixed", "file": "done\n\nRESULT: fixed\n"}


def _advise(monkeypatch, action="retry_step_other_vendor", during=lambda: None):
    """The advisor answers ACTION; DURING() happens between the first binding and revalidation."""
    from baton import advisor

    def call(cfg, key, snapshot, actions, **_):
        during()
        return {"action": action, "reason": "transient", "evidence": ["Decision point: fix_run_failed"]}, {}
    monkeypatch.setattr(advisor, "call_deepseek", call)


def _while_running(run, monkeypatch, change):
    """CHANGE() happens during the first agent run: after the run starts, before the first binding."""
    def stub(*args, **kwargs):
        if not run.agent_calls:
            change()
        return run.dispatch_agent(*args, **kwargs)
    monkeypatch.setattr(fix.dispatch, "dispatch", stub)


def _decision(run):
    from baton import advisor, session
    rows = [json.loads(line) for line in advisor.records_path(session.resolve(os.environ)).read_text().splitlines()]
    return [row for row in rows if row["kind"] == "decision"][-1]


def _assert_handoff(run, failure):
    assert run.labelled() and len(run.agent_calls) == 1
    assert _decision(run)["failure"] == failure and _decision(run)["executed"] == "handoff"
    assert any(f"executed=handoff failure={failure}" in line for line in run.runner_log())


def _owner_comments(run):
    run.fake_gh.set(comments=[*run.fake_gh.pr.get("comments", []), OWNER_COMMENT])


def test_a_run_without_a_result_line_posts_nothing_and_the_alternate_fixer_runs(advised_fix, monkeypatch):
    _advise(monkeypatch)
    advised_fix.agent(_failed_grok(), _fixed())
    assert advised_fix.fix("grok")["rc"] == 0 and not advised_fix.labelled()
    assert len(advised_fix.agent_calls) == 2 and advised_fix.agent_calls[1][0] != "grok"
    assert not any(PARTIAL in body for body in advised_fix.comments())
    assert not any(PARTIAL in line for line in advised_fix.runner_log())


@pytest.mark.parametrize("mode", ["handoff", "off"])
@pytest.mark.parametrize("commit", [False, True])
def test_a_handoff_after_a_run_without_a_result_line_carries_the_partial_reply(advised_fix, monkeypatch, mode, commit):
    from baton import advisor
    from baton.config import Advisor

    secret = os.environ[advisor.KEY]
    if mode == "off":
        monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, mode="off"))
    else:
        _advise(monkeypatch, "handoff")
    advised_fix.agent({**_failed_grok(f"{PARTIAL}\nusing {secret}\n" + "x" * 5000), "commit": commit})
    assert advised_fix.fix("grok")["rc"] == 1 and advised_fix.labelled()
    assert not any("baton-fix" in body for body in advised_fix.comments())
    [note] = [line for line in advised_fix.runner_log() if "Reason fix_run_failed" in line]
    assert PARTIAL in note and "[redacted]" in note and secret not in note and len(note) < 2000


def test_a_reply_with_an_explicit_failed_result_is_still_posted(run):
    run.agent(_failed_grok("I could not do it.\n\nRESULT: failed tests broke"))
    assert run.fix("grok")["rc"] == 1
    [body] = run.comments()
    assert "baton-fix" in body.split("\n")[0] and body.split("\n")[1:] == ["I could not do it."]


@pytest.mark.parametrize("when", ["after the first binding", "on the first binding"])
def test_an_owner_comment_is_a_stale_snapshot(advised_fix, monkeypatch, when):
    comment = lambda: _owner_comments(advised_fix)  # noqa: E731
    if when == "on the first binding":
        _while_running(advised_fix, monkeypatch, comment)
        _advise(monkeypatch)
    else:
        _advise(monkeypatch, during=comment)
    advised_fix.agent(_failed_grok())
    assert advised_fix.fix("grok")["rc"] == 1
    _assert_handoff(advised_fix, STALE)


@pytest.mark.parametrize("when", ["before revalidation", "at run start"])
def test_a_handoff_label_is_a_stale_snapshot(advised_fix, monkeypatch, when):
    add = lambda: advised_fix.fake_gh.set(labels=HUMAN)  # noqa: E731
    if when == "at run start":
        add()
        _advise(monkeypatch)
    else:
        _advise(monkeypatch, during=add)
    advised_fix.agent(_failed_grok())
    assert advised_fix.fix("grok")["rc"] == 1
    _assert_handoff(advised_fix, STALE)


def _break_reads(monkeypatch, broken, how):
    """While BROKEN is non-empty, the PR state read fails the way production does."""
    from baton import pr as pr_helpers
    real = pr_helpers.gh

    def gh(*args, **kwargs):
        if broken and args[:2] == ("pr", "view") and any("headRefOid,state" in str(arg) for arg in args):
            if how == "raise":
                raise RuntimeError(f"token {os.environ['DEEPSEEK_API_KEY']}")
            return subprocess.CompletedProcess(args, 1 if how == "exit" else 0, "" if how == "exit" else "{oops", "")
        return real(*args, **kwargs)
    monkeypatch.setattr(pr_helpers, "gh", gh)


@pytest.mark.parametrize(("how", "failure"), [
    ("exit", "revalidation unavailable: the PR read failed or was malformed"),
    ("malformed", "revalidation unavailable: the PR read failed or was malformed"),
    ("raise", "revalidation error: RuntimeError"),
])
def test_an_unreadable_or_raising_revalidation_is_not_a_stale_snapshot(advised_fix, monkeypatch, how, failure):
    broken = []
    _break_reads(monkeypatch, broken, how)
    _advise(monkeypatch, during=lambda: broken.append(True))
    advised_fix.agent(_failed_grok())
    assert advised_fix.fix("grok")["rc"] == 1
    _assert_handoff(advised_fix, failure)


@pytest.mark.parametrize(("labels", "failure"), [
    ([], "revalidation unavailable: the worktree is dirty"),
    (HUMAN, STALE),
])
def test_a_found_difference_wins_over_a_dirty_worktree(advised_fix, monkeypatch, labels, failure):
    def during():
        (advised_fix.worktree / "stray.txt").write_text("x\n")
        advised_fix.fake_gh.set(labels=labels)
    _advise(monkeypatch, during=during)
    advised_fix.agent(_failed_grok())
    assert advised_fix.fix("grok")["rc"] == 1
    _assert_handoff(advised_fix, failure)


def test_a_failed_read_at_run_start_is_unavailable(advised_fix, monkeypatch):
    broken = [True]
    _break_reads(monkeypatch, broken, "exit")
    _while_running(advised_fix, monkeypatch, broken.clear)
    _advise(monkeypatch)
    advised_fix.agent(_failed_grok())
    assert advised_fix.fix("grok")["rc"] == 1
    _assert_handoff(advised_fix, "revalidation unavailable: no retry start to compare with")


def test_the_runners_own_late_comment_does_not_hide_why_nothing_could_be_compared(advised_fix, monkeypatch):
    visible = []
    _late_comment(monkeypatch, visible)

    def during():
        visible.append(True)
        (advised_fix.worktree / "stray.txt").write_text("x\n")
    _advise(monkeypatch, during=during)
    advised_fix.agent(_failed_grok("No luck.\n\nRESULT: failed tests broke"))
    assert advised_fix.fix("grok")["rc"] == 1
    _assert_handoff(advised_fix, "revalidation unavailable: the worktree is dirty")


def _late_comment(monkeypatch, visible):
    """GitHub shows the runner's own fix comment only once VISIBLE is non-empty."""
    from baton import pr as pr_helpers
    real = pr_helpers.view

    def view(pr, fields):
        data = real(pr, fields)
        if not visible and data and "comments" in data:
            data["comments"] = [c for c in data["comments"] if "baton-fix" not in c["body"]]
        return data
    monkeypatch.setattr(pr_helpers, "view", view)


@pytest.mark.parametrize("beside", ["nothing", "an owner comment", "a description edit", "a second copy"])
def test_the_runners_own_late_comment_is_not_stale_but_anything_beside_it_is(advised_fix, monkeypatch, beside):
    visible = []
    _late_comment(monkeypatch, visible)

    def during():
        visible.append(True)
        if beside == "an owner comment":
            _owner_comments(advised_fix)
        elif beside == "a description edit":
            advised_fix.fake_gh.set(body=advised_fix.body() + "\nedited")
        elif beside == "a second copy":
            comments = advised_fix.fake_gh.pr["comments"]
            advised_fix.fake_gh.set(comments=[*comments, {**comments[-1], "createdAt": "2026-11-29T11:00:00Z"}])
    _advise(monkeypatch, during=during)
    advised_fix.agent(_failed_grok("No luck.\n\nRESULT: failed tests broke"), _fixed())
    result = advised_fix.fix("grok")
    if beside == "nothing":
        assert result["rc"] == 0 and not advised_fix.labelled() and len(advised_fix.agent_calls) == 2
    else:
        assert result["rc"] == 1
        _assert_handoff(advised_fix, STALE)
