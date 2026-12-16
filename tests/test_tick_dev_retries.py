"""The tick's dev run: failures, handoffs and granted retries.

Split from tests/test_tick.py (#897); the shared fixtures and helpers stay there.
"""

from pathlib import Path
import subprocess

import pytest

from baton import agents, dev, fix, names, recovery, restart, spec, tick
from baton.common import Deferred
from conftest import fake_agent_run, sh
from test_fresh_start import closed_pr
from test_tick import (  # noqa: F401  (fixtures)
    DONE, REAL_VERIFY, _reasons, _watch_handoffs, advised_dev, assert_dev_base, body_of, ctx, devrun, env, fix_ctx,
    implements, issue, move_main, pr_state, rest_pr, set_branch_history,
)


@pytest.mark.parametrize("step, reason", [
    (lambda cwd, out: {**DONE, "outcome": "RESULT: blocked no plan", "reply": "stuck\nRESULT: blocked no plan"}, "dev_blocked"),
    (lambda cwd, out: {**DONE, "outcome": "RESULT: too-large two deploys", "reply": "cut it\nRESULT: too-large two deploys"},
     "dev_too_large"),
    (lambda cwd, out: {**DONE, "outcome": "RESULT: failed boom", "reply": "x"}, "dev_run_failed"),
    (implements(commit=False), "dev_result_invalid"),
    (implements(body="Closes #999\n\nRefs #300"), "dev_task_invalid")])
def test_each_dev_failure_hands_off_once_with_its_reason(devrun, monkeypatch, step, reason):
    seen = _watch_handoffs(monkeypatch)
    devrun.script = [step]
    t, rc = devrun.go()
    assert rc == 80 and _reasons(seen) == [reason]
    assert [t for t, _ in seen["notices"] if "started" not in t] == [seen["notices"][-1][0]]
    assert len(devrun.gh.ran("issue", "edit", "300", "-R", "owner/app", "--remove-label", "agent-wip",
                             "--add-label", "ready-for-human")) == 1


def test_a_dev_verify_retry_still_red_comments_only_its_explanation(advised_dev, monkeypatch):
    advised_dev.action = "retry_step"
    advised_dev.gh.answers["api repos/owner/app/issues/300/comments"] = "[[]]"
    monkeypatch.setattr(fix.Runner, "verify", lambda self, *a, **k: (1, "lint broke", 2))
    advised_dev.script = [implements(), implements(commit=False)]
    seen = _watch_handoffs(monkeypatch)
    advised_dev.go()
    assert _reasons(seen) == ["dev_verify_failed"] and len(advised_dev.advice_calls) == 2
    assert advised_dev.advice_calls[1][1] == ("handoff",)
    writes = [c for c in advised_dev.gh.calls
              if c[:2] == ["issue", "comment"] or c[:2] == ["issue", "edit"] and "ready-for-human" in c]
    assert [c[1] for c in writes] == ["comment", "comment", "edit"]   # explanation, advisor record, label
    assert "baton-handoff" not in body_of(writes[0])


def test_dev_does_not_read_or_record_the_author_range_of_an_untrusted_verify_retry(
        advised_dev, failed_restore, monkeypatch):
    advised_dev.action = "retry_step"
    advised_dev.script = [implements()]
    advised_dev.gh.answers["api repos/owner/app/issues/300/comments"] = "[[]]"
    seen = _watch_handoffs(monkeypatch)
    attempts = advised_dev.path("dev-attempts-300.json")
    before_retry = []

    def verify(runner, wt, base, vendor, kind, number, *, repairs=None, **kwargs):
        if repairs is None:
            return 1, "lint broke", 1
        return REAL_VERIFY(runner, wt, base, vendor, kind, number, repairs=repairs, **kwargs)

    def run(req, real):
        assert req.role == "fix"
        before_retry.append(attempts.read_text())
        (req.cwd / "repair.txt").write_text("repair\n")
        sh(req.cwd, "git", "add", "repair.txt")
        sh(req.cwd, "git", "commit", "-qm", "repair")
        failed_restore.armed = True
        return agents.RunResult(status="success", rc=0, outcome="RESULT: fixed", reply="",
                                usage="", log=str(req.log), cooldown_until=None, model="m", summary="", killed=False)

    real_process = dev.session.run_process

    def process(args, **kwargs):
        if Path(args[0]).name == "verify.sh":
            return subprocess.CompletedProcess(args, 1, "", "lint broke")
        return real_process(args, **kwargs)

    def dispatch_worker(vendor, role, *args, **kwargs):
        if role == "dev":
            return advised_dev.script.pop(0)(args[2], args[4])
        return advised_dev.real_dispatch(vendor, role, *args, **kwargs)

    monkeypatch.setattr(fix.Runner, "verify", verify)
    monkeypatch.setattr(dev.session, "run_process", process)
    monkeypatch.setattr(dev.dispatch, "dispatch", dispatch_worker)
    fake_agent_run(monkeypatch, run)
    advised_dev.go()
    assert failed_restore.detected and not failed_restore.git
    assert _reasons(seen) == ["run_restore_failed"] and len(advised_dev.advice_calls) == 2
    assert before_retry == [attempts.read_text()] and not advised_dev.gh.ran("pr", "create")


def test_a_failed_dev_verify_note_still_labels_and_notifies(advised_dev, monkeypatch):
    advised_dev.action = "retry_step"
    advised_dev.gh.answers["api repos/owner/app/issues/300/comments"] = "[[]]"
    advised_dev.gh.fails.add("issue comment")
    monkeypatch.setattr(fix.Runner, "verify", lambda self, *a, **k: (1, "lint broke", 2))
    advised_dev.script = [implements(), implements(commit=False)]
    seen = _watch_handoffs(monkeypatch)
    advised_dev.go()
    assert _reasons(seen) == ["dev_verify_failed"]
    assert [title for title, _ in seen["notices"] if "verification failed" in title] == [
        "#300: local CI verification failed"]
    writes = [c for c in advised_dev.gh.calls
              if c[:2] == ["issue", "comment"] or c[:2] == ["issue", "edit"] and "ready-for-human" in c]
    assert [c[1] for c in writes] == ["comment", "comment", "edit"]   # failed note, failed record, label
    assert "#300: could not post the verification failure note" in advised_dev.log()


def test_dev_retry_does_not_publish_the_previous_description(advised_dev, monkeypatch):
    def failed(cwd, output):
        implements()(cwd, output)
        return {**DONE, "outcome": "RESULT: failed after committing"}

    advised_dev.script = [failed, lambda cwd, output: dict(DONE)]
    seen = _watch_handoffs(monkeypatch)
    _, rc = advised_dev.go()
    assert rc == 80 and not advised_dev.gh.ran("pr", "create")
    assert [attempt["vendor"] for attempt in advised_dev.runs] == ["codex", "claude"]
    assert _reasons(seen) == ["dev_result_invalid"]
    codex, claude = (attempt["prompt"] for attempt in advised_dev.runs)
    # #463: only the Claude run carries the shared shell-denial instructions, once.
    assert claude.count("A command refused for its form") == 1 and "Don't infer the runner from habit" in claude
    assert "A command refused for its form" not in codex and "Don't infer the runner" not in codex
    assert "Shell commands: keep them simple, one command per call." in codex and "{{" not in codex


def test_dev_retry_keeps_all_attempt_authors(advised_dev):
    def failed(cwd, output):
        implements()(cwd, output)
        return {**DONE, "outcome": "RESULT: failed after committing"}

    def second(cwd, output):
        Path(cwd, "second.txt").write_text("second\n")
        sh(cwd, "git", "add", "-A")
        sh(cwd, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "more")
        return implements(commit=False)(cwd, output)

    advised_dev.script = [failed, second]
    _, rc = advised_dev.go()
    assert rc == 80 and advised_dev.gh.ran("pr", "create")
    assert set(advised_dev.path("pr-301-authors").read_text().split()) == {"codex", "claude"}


def test_dev_attempt_without_a_commit_is_not_an_author(advised_dev):
    advised_dev.script = [lambda cwd, output: {**DONE, "outcome": "RESULT: failed boom"}, implements()]
    _, rc = advised_dev.go()
    assert rc == 80 and advised_dev.gh.ran("pr", "create")
    assert advised_dev.path("pr-301-authors").read_text().split() == ["claude"]


def _commit(cwd, name):
    Path(cwd, name).write_text(f"{name}\n")
    sh(cwd, "git", "add", "-A")
    sh(cwd, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", name)


def _defers(cwd, output):
    return {**DONE, "rc": 75, "defer": "short block"}


def test_dev_keeps_the_contribution_of_a_run_that_committed_and_deferred(devrun, monkeypatch):
    """Advisor off: the commit of a deferred run still counts for its author when another vendor finishes."""
    vendors_ = iter(["codex", "claude"])
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, role, mode, cands, **k: next(vendors_))

    def commits_and_defers(cwd, output):
        _commit(cwd, "first.txt")
        return _defers(cwd, output)

    def finishes(cwd, output):
        _commit(cwd, "second.txt")
        return implements(commit=False)(cwd, output)

    devrun.script = [commits_and_defers, finishes]
    assert devrun.go()[1] == 75
    assert devrun.go()[1] == 80 and devrun.gh.ran("pr", "create")
    assert set(devrun.path("pr-301-authors").read_text().split()) == {"codex", "claude"}
    owners = {row.split()[0] for row in devrun.path("pr-301-contrib").read_text().splitlines()}
    assert owners == {"codex", "claude"}   # the retained commit has its own row


@pytest.mark.parametrize("commit", [True, False])
def test_dev_deferral_after_a_granted_worker_finished_continues(advised_dev, monkeypatch, commit):
    advised_dev.action = "retry_step"
    seen = _watch_handoffs(monkeypatch)

    def failed(cwd, output):
        _commit(cwd, "first.txt")
        return {**DONE, "outcome": "RESULT: failed after committing"}

    def retry(cwd, output):
        if commit:
            _commit(cwd, "second.txt")
        return implements(commit=False)(cwd, output)

    advised_dev.script = [failed, retry]
    calls = []

    def verify(self, *args, **kwargs):
        calls.append((args, advised_dev.body.read_text()))
        if len(calls) == 1:
            raise Deferred("codex", "short block")
        return 0, "", 0

    monkeypatch.setattr(fix.Runner, "verify", verify)
    assert advised_dev.go()[1] == 75
    advised_dev.body.unlink()
    move_main(advised_dev)
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda *a, **kw: pytest.fail("picked a dev worker"))
    assert advised_dev.go()[1] == 80 and advised_dev.gh.ran("pr", "create")
    assert len(advised_dev.runs) == 2 and len(advised_dev.advice_calls) == 1   # the worker did not run again
    assert calls[0] == calls[1]
    assert_dev_base(advised_dev, calls[0][0][1], "tick")
    assert _reasons(seen) == []


def test_dev_worker_retry_survives_main_advancing_during_the_block(advised_dev, monkeypatch):
    advised_dev.action = "retry_step"
    seen = _watch_handoffs(monkeypatch)
    advised_dev.script = [lambda cwd, output: {**DONE, "outcome": "RESULT: failed boom"},
                         lambda cwd, out: {**_defers(cwd, out), "no_cli_started": True}, implements()]
    assert advised_dev.go()[1] == 75
    _, wt = names.for_issue(Path(advised_dev.env["WT_ROOT"]), "300")
    tree = sh(wt, "git", "rev-parse", "origin/main^{tree}")
    tip = sh(wt, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit-tree", tree,
             "-p", "origin/main", "-m", "main moved")
    sh(wt, "git", "update-ref", "refs/remotes/origin/main", tip)
    assert advised_dev.go()[1] == 80 and advised_dev.gh.ran("pr", "create")
    assert _reasons(seen) == [] and len(advised_dev.runs) == 3


@pytest.mark.parametrize("condition", ["launched", "uncertain", "legacy", "closed", "missing"])
def test_a_saved_dev_grant_hands_off_without_setup_or_replay(advised_dev, monkeypatch, condition):
    advised_dev.action = "retry_step"
    seen = _watch_handoffs(monkeypatch)

    def failed(cwd, output):
        _commit(cwd, "first.txt")
        return {**DONE, "outcome": "RESULT: failed after committing"}

    def deferred(cwd, output):
        result = _defers(cwd, output)
        if condition != "uncertain":
            result["no_cli_started"] = condition != "launched"
        return result

    if condition == "closed":
        closed_head = closed_pr(advised_dev)
        set_branch_history(advised_dev, "agent/issue-300", [[rest_pr(146, "agent/issue-300", state="open", sha=closed_head)]])
    advised_dev.script = [failed, deferred]
    assert advised_dev.go()[1] == 75
    _, wt = names.for_issue(Path(advised_dev.env["WT_ROOT"]), "300")
    head = sh(wt, "git", "rev-parse", "HEAD")
    if condition == "legacy":
        env = advised_dev.make().env
        record = recovery.load(env, "300", "300")
        record.pop("no_cli_started", None)
        recovery.persist(env, record)
    elif condition == "closed":
        set_branch_history(advised_dev, "agent/issue-300", [[rest_pr(146, "agent/issue-300", sha=closed_head)]])
    elif condition == "missing":
        sh(advised_dev.repo, "git", "worktree", "remove", str(wt))

    def unexpected(*args):
        pytest.fail("ordinary worktree setup ran before recovery validation")

    monkeypatch.setattr(restart, "fresh_start", unexpected)
    monkeypatch.setattr(dev, "setup_worktree", unexpected)
    assert advised_dev.go()[1] == 80
    assert _reasons(seen) == ["dev_run_failed"]
    assert len(advised_dev.runs) == 2 and advised_dev.advice_calls[-1][1] == ("handoff",)
    expected = {"closed": "closed PR", "missing": "missing", "legacy": "outcome is unknown"}
    assert expected.get(condition, "outcome is unknown") in seen["notices"][-1][1]
    assert wt.is_dir() is (condition != "missing")
    if wt.is_dir():
        assert (wt / "first.txt").read_text() == "first.txt\n"
        assert sh(wt, "git", "rev-parse", "HEAD") == head


def test_dev_blocked_after_a_granted_retry_hands_off_once(advised_dev, monkeypatch):
    advised_dev.action = "retry_step"
    seen = _watch_handoffs(monkeypatch)
    advised_dev.script = [lambda cwd, output: {**DONE, "outcome": "RESULT: failed boom"},
                          lambda cwd, output: {**DONE, "outcome": "RESULT: blocked no plan", "reply": "stuck"}]
    assert advised_dev.go()[1] == 80
    assert _reasons(seen) == ["dev_blocked"] and len(advised_dev.advice_calls) == 2
    assert advised_dev.advice_calls[1][1] == ("handoff",) and len(advised_dev.runs) == 2


def test_dev_verification_retry_resumes_after_deferral(advised_dev, monkeypatch):
    monkeypatch.setattr(spec, "verdict_plan", lambda *a, **k: "<!-- baton-verdict: accept by=claude -->\nPlan")
    advised_dev.action = "retry_step"
    advised_dev.script = [implements()]
    calls = []

    def verify(self, *args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return 1, "lint broke\nLast 200 lines:\nraw excerpt", 2
        if len(calls) == 2:
            raise Deferred("codex", "short block")
        return 0, "", 2

    monkeypatch.setattr(fix.Runner, "verify", verify)
    main = sh(advised_dev.repo, "git", "rev-parse", "origin/main").strip()
    assert advised_dev.go()[1] == 75
    move_main(advised_dev)
    assert advised_dev.go()[1] == 80
    assert_dev_base(advised_dev, main, "tick")
    assert len(advised_dev.runs) == len(advised_dev.advice_calls) == 1
    assert calls[1:] == [{"repairs": 0, "repairs_before": 2}] * 2
    assert "raw excerpt" not in advised_dev.advice_calls[0][0]
    assert advised_dev.gh.ran("pr", "create")


def test_dev_retry_hands_off_when_the_owner_withdraws_authorization(advised_dev, monkeypatch):
    from baton import advisor

    call = advisor.call_deepseek

    def withdraw(*args, **kwargs):
        advised_dev.gh.answers["issue view"]["labels"] = []
        advised_dev.gh.answers["api repos/owner/app/issues/300/events?per_page=100"] = [[]]
        return call(*args, **kwargs)

    monkeypatch.setattr(advisor, "call_deepseek", withdraw)
    advised_dev.script = [lambda cwd, output: {**DONE, "outcome": "RESULT: failed"}]
    assert advised_dev.go()[1] == 80
    assert len(advised_dev.runs) == len(advised_dev.advice_calls) == 1
    assert not advised_dev.gh.ran("pr", "create")


def test_dirty_fix_worktree_hands_off_without_advisor(ctx, monkeypatch):
    from baton import advisor
    from baton.config import Advisor
    pr_state(ctx)
    ctx.gh.answers["pr list"] = lambda args: (
        [{"number": 11, "headRefName": "agent/issue-5"}] if "agent-fix" in args else [])
    wt = Path(ctx.env["WT_ROOT"], "agent-5")
    wt.mkdir(parents=True)
    sh(wt, "git", "init", "-q", "-b", "agent/issue-5")
    sh(wt, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
       "commit", "-q", "--allow-empty", "-m", "base")
    sh(wt, "git", "update-ref", "refs/remotes/origin/agent/issue-5", "HEAD")
    (wt / "stray.txt").write_text("local changes")
    ctx.gh.answers["pr view"] = {
        "state": "OPEN", "headRefOid": sh(wt, "git", "rev-parse", "HEAD"), "baseRefName": "main",
        "headRefName": "agent/issue-5", "labels": [{"name": "agent-fix"}],
        "body": "Refs #5", "comments": [], "reviews": [],
    }
    seen = _watch_handoffs(monkeypatch)
    calls = []
    monkeypatch.setenv(advisor.KEY, "sk-" + "d" * 24)
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="live"))
    monkeypatch.setattr(advisor, "call_deepseek", lambda *a, **k: calls.append(1) or ({"action": "handoff"}, {}))
    real = tick.session.run_process

    def process(args, **kwargs):
        if "--ff-only" in args:
            return subprocess.CompletedProcess(args, 1, "", "")
        return real(args, **kwargs)

    monkeypatch.setattr(tick.session, "run_process", process)
    assert ctx.make().run() == 0
    assert len(calls) == 1 and _reasons(seen) == ["fix_worktree_diverged"]   # handoff-alone consultation


@pytest.mark.parametrize("stale", [False, True])
def test_worktree_retry_checks_the_pr_before_retrying(ctx, worktree, monkeypatch, stale):
    from baton import advisor
    from baton.config import Advisor

    fix_ctx(ctx, worktree, monkeypatch)
    head = sh(worktree.wt, "git", "rev-parse", "HEAD")
    pr = {"state": "OPEN", "headRefOid": head, "baseRefName": "main",
          "headRefName": "cursor/issue-297", "labels": [{"name": "agent-fix"}],
          "body": "Refs #297", "comments": [], "reviews": []}
    ctx.gh.answers["pr view"] = lambda args: dict(pr)
    monkeypatch.setenv(advisor.KEY, "sk-" + "d" * 24)
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="live"))

    def advise(*args, **kwargs):
        if stale:
            pr["state"] = "CLOSED"
        return {"action": "retry_step", "reason": "transient",
                "evidence": ["Decision point: fix_worktree_diverged"]}, {}

    monkeypatch.setattr(advisor, "call_deepseek", advise)
    real, merges = tick.session.run_process, []

    def process(args, **kwargs):
        if "--ff-only" in args:
            merges.append(args)
            if len(merges) == 1:
                return subprocess.CompletedProcess(args, 1, "", "transient")
        return real(args, **kwargs)

    monkeypatch.setattr(tick.session, "run_process", process)
    assert ctx.make().pick_fix() == 0
    assert len(merges) == (1 if stale else 2)
    assert bool(ctx.loops) is not stale


def test_a_diverged_fix_worktree_hands_off_once_with_its_reason(ctx, monkeypatch):
    pr_state(ctx)
    ctx.gh.answers["pr list"] = lambda args: (
        [{"number": 11, "headRefName": "agent/issue-5"}] if "agent-fix" in args else [])
    Path(ctx.env["WT_ROOT"], "agent-5").mkdir(parents=True)
    seen = _watch_handoffs(monkeypatch)

    def process(args, **kwargs):
        return subprocess.CompletedProcess(args, 1 if "--ff-only" in args else 0, "", "")

    monkeypatch.setattr(tick.session, "run_process", process)
    assert ctx.make().run() == 0
    assert _reasons(seen) == ["fix_worktree_diverged"]
    assert [title for title, _ in seen["notices"]] == ["PR #11 needs you"]
    edits = [c for c in ctx.gh.ran("pr", "edit", "11") if "--add-label" in c and "ready-for-human" in c]
    assert edits == [["pr", "edit", "11", "-R", "owner/app", "--remove-label", "agent-fix",
                      "--add-label", "ready-for-human"]]
