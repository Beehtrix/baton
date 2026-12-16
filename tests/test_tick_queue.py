"""The tick: priority labels (#194), the serve resume bar (#301, ADR 0012), and the maintenance drain (#337).

Split from tests/test_tick.py (#897); the shared fixtures and helpers stay there.
"""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from conftest import runner_log
from baton import codex_cli, dev, fix, handoff, merge, review, spec, tick
from baton.common import Deferred, MAINTENANCE_PREFIX
from conftest import sh
from test_tick import (  # noqa: F401  (fixtures)
    BIN, DONE, LOGIN, QUOTA, REAL_VERIFY, checkpoint, ctx, defer_loop, deferred_review, devrun, env, flight,
    implements, issue, issues, label_event, label_history, no_vendor_blocked, numbered, pr_json, pr_state, queue,
    quiet_tick,
)


@pytest.mark.parametrize("specs, expected", [
    ([(5, "P1"), (9, "P0")], [9, 5]),
    ([(5,), (9, "P1")], [9, 5]),
    ([(5, "P3"), (9,)], [5, 9]),
    ([(5, "P2"), (9, "P1", "P3")], [9, 5]),
    ([(9, "P1"), (5, "P1"), (7,), (3, "P2")], [5, 9, 3, 7]),
    ([(3,), (5, "p1"), (9, "p0")], [9, 5, 3]),
    ([(3,), (5, "P4"), (9, "priority:P0"), (10, "P1")], [10, 3, 5, 9]),
])
def test_candidates_are_ordered_by_priority_then_number(ctx, specs, expected):
    issues(ctx, ready=numbered(*specs))
    assert ctx.make().candidates() == expected


def test_p3_is_picked_before_an_issue_with_no_priority_label(ctx, monkeypatch):
    issues(ctx, ready=numbered((5,), (9, "P3")))
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    assert ctx.make().next_issue() == "9"


def test_a_priority_candidate_beyond_the_first_50_listed_issues_comes_first(ctx):
    ready = numbered(*[(n,) for n in range(100, 160)], (160, "P1"))
    issues(ctx, ready=ready)

    def answer(args):   # like gh: no more than --limit
        listed = ready if "ready-for-agent" in args else []
        return listed[:int(args[args.index("--limit") + 1])]
    ctx.gh.answers["issue list"] = answer
    assert ctx.make().candidates()[:2] == [160, 100]
    assert all("blockedBy" in c[-1] for c in ctx.gh.ran("issue", "list"))


@pytest.mark.parametrize("lower", ["review", "fix", "push", "spec"])
def test_a_new_p0_issue_starts_ahead_of_lower_priority_work_and_the_cap(ctx, queue, lower):
    queue.setup(ready=numbered((12,), (20, "p0")), p0=[20], wip=[5], prs=[(11, 5)],
                fix=[(13, 6)] if lower == "fix" else [])
    if lower == "review":
        queue.checkpoint(11, 5)
    elif lower == "push":
        queue.push(11, 5)
    elif lower == "spec":
        queue.spec(5)
    queue.run()
    assert queue.ran == ["dev 20"]
    assert "#20: starting (P0), ahead of lower-priority work; max_pending_prs not applied" in ctx.log()


def test_in_flight_p0_work_runs_before_a_new_p0_issue(ctx, queue):
    queue.setup(ready=numbered((12,), (20, "P0")), p0=[20, 21, 22, 23, 24], wip=[5, 21],
                prs=[(11, 5), (31, 21), (32, 22)], fix=[(13, 6), (33, 23)], review=[(40, 24)])
    queue.checkpoint(11, 5)
    queue.checkpoint(31, 21)
    queue.push(32, 22)
    queue.spec(24)
    queue.defer = {"review 31", "push 32", "fix 33", "dev 24", "dev 20"}
    queue.run()
    # P0 in flight, the new P0, then today's order; nothing is tried twice and agent-review stays below P0.
    assert queue.ran == ["review 31", "push 32", "fix 33", "dev 24", "dev 20", "review 11"]


def test_a_deferred_p0_item_is_not_tried_again_in_the_tick(ctx, queue):
    queue.setup(ready=numbered((12,), (20, "P0")), p0=[20, 21], prs=[(31, 21)])
    queue.checkpoint(31, 21)
    queue.defer = {"review 31", "dev 20"}
    queue.run()
    assert queue.ran == ["review 31", "dev 20", "dev 12"]
    assert "#12: starting (no priority)" in ctx.log()


def test_a_review_left_by_a_deferred_p0_start_is_not_retried_in_the_tick(ctx, queue, monkeypatch):
    queue.setup(ready=numbered((20, "P0")), p0=[20])

    def opens_a_pr(t, n):
        queue.ran.append(f"dev {n}")
        queue.checkpoint(50, n)
        t.active["pr"] = "50"
        raise Deferred("pool", QUOTA)
    monkeypatch.setattr(tick.dev, "run", opens_a_pr)
    queue.run()
    assert queue.ran == ["dev 20"]


def test_pending_openings_run_before_p0_work(ctx, queue):
    queue.setup(ready=numbered((20, "P0")), p0=[20, 21], prs=[(31, 21)])
    queue.checkpoint(31, 21)
    ctx.path("pr-opening-3.json").write_text("{}")
    queue.run()
    assert queue.ran == ["opening"]


@pytest.mark.parametrize("probe", ["empty", "fails"])
def test_without_a_p0_issue_the_order_is_todays(ctx, queue, probe):
    queue.setup(ready=numbered((12,), (14, "P1")), prs=[(11, 5)], fix=[(13, 6)])
    queue.checkpoint(11, 5)
    queue.defer = {"review 11", "fix 13"}
    if probe == "fails":
        listed = ctx.gh.answers["issue list"]
        ctx.gh.answers["issue list"] = lambda args: (
            subprocess.CompletedProcess(args, 1, "", "boom") if "P0" in args else listed(args))
    queue.run()
    assert queue.ran == ["review 11", "fix 13", "dev 14"]
    assert "#14: starting (P1)" in ctx.log()
    assert ("could not list open P0 issues" in ctx.log()) == (probe == "fails")


@pytest.mark.parametrize("how", ["vendor", "payload", "read-defers", "item"])
def test_a_p0_that_cannot_run_does_not_stall_lower_priority_work(ctx, queue, monkeypatch, how):
    queue.setup(ready=numbered((20, "P0")), p0=[20], prs=[(11, 5)])
    queue.checkpoint(11, 5)
    reads = []

    def payload(self):
        reads.append(self.issue)
        if how == "read-defers":
            raise Deferred("handoff-retry", "spec_comments_read_failed")
        return None if how == "payload" else {"comments": []}
    monkeypatch.setattr(spec.Spec, "issue_payload", payload)
    if how == "vendor":
        monkeypatch.setattr(tick.Tick, "pick_vendor",
                            lambda self, *a, **k: (_ for _ in ()).throw(Deferred("pool", QUOTA)))
    queue.defer = {"dev 20"}
    queue.run()
    assert queue.ran == (["dev 20"] if how == "item" else []) + ["review 11"]
    assert reads == ["20"]


def test_a_deferred_p0_goes_on_to_the_next_p0(ctx, queue):
    queue.setup(ready=numbered((22, "P0"), (20, "P0")), p0=[20, 21, 22, 23], fix=[(31, 21), (33, 23)])
    queue.defer = {"fix 31", "fix 33", "dev 20"}
    queue.run()
    assert queue.ran == ["fix 31", "fix 33", "dev 20", "dev 22"]


@pytest.mark.parametrize("skip", ["open-pr", "pending-spec", "blocked", "unauthorized", "pr-list-fails"])
def test_the_p0_start_keeps_the_filters(ctx, queue, skip):
    ready = numbered((20, "P0"))
    if skip == "blocked":
        ready = [issue(20, labels=["ready-for-agent", "P0"], blocked_by=[(2, "OPEN")])]
    queue.setup(ready=ready, p0=[20], prs=[(31, 20)] if skip == "open-pr" else [])
    if skip == "pending-spec":
        queue.spec(20)
        ctx.gh.answers["issue view"] = {"state": "OPEN", "labels": [{"name": "ready-for-human"}]}
    if skip == "unauthorized":
        label_history(ctx, 20, [label_event(1, "collaborator")])
    if skip == "pr-list-fails":
        listed = ctx.gh.answers["pr list"]
        ctx.gh.answers["pr list"] = lambda args: (
            subprocess.CompletedProcess(args, 1, "", "boom") if "--label" not in args and "merged" not in args
            else listed(args))
    queue.run()
    assert queue.ran == []


def test_open_p0_prs_count_toward_the_cap(ctx, queue):
    queue.setup(ready=numbered((12,)), p0=[5], wip=[5], prs=[(11, 5)])
    queue.run()
    assert queue.ran == []
    assert "not starting new work" in ctx.log()


def test_a_forced_issue_has_no_p0_pass_and_logs_its_priority(ctx, queue):
    queue.setup(ready=numbered((20, "P0")), p0=[20])
    no_blockers = {"nodes": [], "totalCount": 0}
    ctx.gh.answers["issue view"] = {"blockedBy": no_blockers, "author": {"login": "owner"},
                                    "labels": [{"name": n} for n in ("ready-for-agent", "p1")]}
    label_history(ctx, 7, [label_event(1, "owner")])
    ctx.gh.answers["pr list"] = lambda args: [] if "--head" not in args else ""
    queue.run("7")
    assert queue.ran == ["dev 7"]
    assert "#7: starting (P1)" in ctx.log()
    assert not [c for c in ctx.gh.ran("issue", "list") if "P0" in c]


def test_a_serve_assigned_issue_starts_only_that_issue(ctx, queue):
    queue.setup(ready=numbered((12,), (20, "P1")))
    t = ctx.make()
    t.env.runtime.assign_issue = "12"   # not the one the tick would pick itself
    t.env.runtime.serve_child = True
    assert t.work() == 0
    assert queue.ran == ["dev 12"]


def test_a_vendor_deferred_serve_assignment_starts_no_other_issue_and_exits_81(ctx, queue, monkeypatch):
    queue.setup(ready=numbered((12,), (20, "P1")))

    def pick_vendor(self, *args, issue="", **kwargs):
        if str(issue) == "12":
            raise Deferred("pool", QUOTA)
        return "codex"
    monkeypatch.setattr(tick.Tick, "pick_vendor", pick_vendor)
    t = ctx.make()
    t.env.runtime.assign_issue = "12"
    t.env.runtime.serve_child = True
    assert t.pass_() == 81
    assert queue.ran == []


@pytest.mark.parametrize("mode", ["assign", "no-new"])
def test_a_serve_assigned_child_removes_stale_slot_markers(ctx, queue, mode):
    queue.setup(ready=numbered((12,)))
    marker = ctx.path("slot-deferred-99")
    marker.write_text('{"vendor": "codex", "reason": "cooldown"}')
    t = ctx.make()
    if mode == "assign":
        t.env.runtime.assign_issue = "12"
    else:
        t.env.runtime.no_new_issue = True
    t.env.runtime.serve_child = True
    t.work()
    assert not marker.exists()


def test_a_serve_no_new_issue_child_starts_no_new_issue(ctx, queue):
    queue.setup(ready=numbered((12,), (20, "P1")))
    t = ctx.make()
    t.env.runtime.no_new_issue = True
    t.env.runtime.serve_child = True
    assert t.work() is None
    assert queue.ran == []


def test_an_ineligible_serve_assignment_starts_nothing(ctx, queue):
    queue.setup(ready=numbered((12,)))
    t = ctx.make()
    t.env.runtime.assign_issue = "99"
    t.env.runtime.serve_child = True
    assert t.work() is None
    assert queue.ran == []


# --- the serve resume bar (#301, ADR 0012) -------------------------------------------------------------
def barred(ctx, queue, monkeypatch, bar, prs=(), specs=(), priorities=None):
    """A --resume-rank BAR child. PRS: {number: (issue, *labels)}; PRIORITIES: {open issue: label},
    None when their labels cannot be listed."""
    queue.setup()
    rows = [{"number": pr, "headRefName": f"agent/issue-{n}", "labels": [{"name": x} for x in labels]}
            for pr, (n, *labels) in dict(prs).items()]
    ctx.gh.answers["pr list"] = lambda args: ([] if "merged" in args else
                                              [r for r in rows if "--label" not in args
                                               or {"name": args[args.index("--label") + 1]} in r["labels"]])
    listed = ctx.gh.answers["issue list"]

    def issue_list(args):
        if "--label" in args or "number,labels" not in args:
            return listed(args)
        if priorities is None:
            return "broken"
        return [{"number": n, "labels": [{"name": p}] if p else []} for n, p in priorities.items()]
    ctx.gh.answers["issue list"] = issue_list
    for n in specs:
        queue.spec(n)
    t = ctx.make()
    t.env.runtime.serve_child = t.env.runtime.no_new_issue = True
    t.env.runtime.resume_rank = bar
    return t


@pytest.mark.parametrize("kind, ran", [
    ("review-pending", "review 12"), ("agent-review", "review 12"), ("agent-fix", "fix 12"),
    ("spec", "dev 6")])
def test_a_barred_child_resumes_only_items_at_the_bar_or_better(ctx, queue, monkeypatch, kind, ran):
    labels = (kind,) if kind.startswith("agent-") else ()
    prs = {} if kind == "spec" else {11: (5, *labels), 12: (6, *labels)}
    t = barred(ctx, queue, monkeypatch, 1, prs, specs=(5, 6) if kind == "spec" else (),
               priorities={5: "P3", 6: "P1"})
    if kind == "review-pending":
        queue.checkpoint(11, 5)
        queue.checkpoint(12, 6)
    elif kind == "agent-review":
        ctx.gh.answers["pr view"] = lambda args: pr_json(branch=f"agent/issue-{prs[int(args[2])][0]}")
        monkeypatch.setattr(tick.Tick, "pr_worktree", lambda *args: "/wt")
    t.work()
    assert queue.ran == [ran]
    if kind == "review-pending":
        assert ctx.path("review-pending-11").exists()


@pytest.mark.parametrize("priorities", [{5: "P3"}, None])
def test_a_barred_child_with_nothing_allowed_exits_81(ctx, queue, monkeypatch, priorities):
    t = barred(ctx, queue, monkeypatch, 1, {11: (5,), 13: (5, "agent-review"), 14: (5, "agent-fix")},
               specs=(5,), priorities=priorities)
    queue.checkpoint(11, 5)
    t.env.runtime.no_new_issue = False   # the bar alone makes the child assigned
    assert t.pass_() == 81
    assert queue.ran == []
    assert not ctx.gh.ran("pr", "edit")


@pytest.mark.parametrize("never, ran", [("push", "push 11"), ("opening", "opening"), ("post", "review 11")])
def test_a_barred_child_still_runs_never_preempted_items(ctx, queue, monkeypatch, never, ran):
    t = barred(ctx, queue, monkeypatch, 0, {11: (5,)}, priorities={5: "P3"})
    if never == "push":
        queue.push(11, 5)
    elif never == "opening":
        ctx.path("pr-opening-5.json").write_text("{}")
    else:
        checkpoint(ctx, pr="11", ISSUE="5", post_waiting="1")
    t.work()
    assert queue.ran == [ran]


def test_tick_resumes_a_saved_review_in_a_detached_worktree_and_pushes_to_head_branch(
    gh, worktree, tmp_path, monkeypatch,
):
    """#304: Tick.run resumes a saved review whose reused worktree is detached and pushes the fix to headRefName."""
    from baton import checkpoint as cp

    branch = "agent/issue-125"
    pr = "156"
    wt = worktree.wt
    origin = worktree.origin
    sh(wt, "git", "checkout", "-q", "-b", branch)
    sh(wt, "git", "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    base_head = sh(wt, "git", "rev-parse", "HEAD")
    sh(wt, "git", "checkout", "-q", "--detach")

    selfdir = tmp_path / "self"
    selfdir.mkdir()
    for path in BIN.iterdir():
        if path.is_file():
            (selfdir / path.name).symlink_to(path)
    (selfdir / "verify.sh").unlink()
    verify = selfdir / "verify.sh"
    verify.write_text("#!/bin/sh\necho 'Verification passed'\n")
    verify.chmod(0o755)

    for name in ("VERIFY_HOOK", "GATE_HOOK", "CI_COMMAND"):
        monkeypatch.delenv(name, raising=False)
    for name in ("state", "ctx", "logs", "home", "worktrees"):
        (tmp_path / name).mkdir(exist_ok=True)
    env = {
        "PATH": os.environ["PATH"], "FAKE_GH": os.environ["FAKE_GH"],
        "STATE": str(tmp_path / "state"), "CTX": str(tmp_path / "ctx"), "LOGS": str(tmp_path / "logs"),
        "GH_REPO": "owner/app", "OWNER": "owner", "SELF_DIR": str(selfdir), "VENDOR_POOL": "claude codex",
        "CURSOR_BRANCH_RE": "^cursor/", "CURSOR_LOGIN_RE": LOGIN, "WT_ROOT": str(tmp_path / "worktrees"),
        "REPO_DIR": str(worktree.repo), "HOME": str(tmp_path / "home"), "CROSS_REVIEW": "1",
        "MAX_REVIEW_ROUNDS": "2", "MAX_VERIFY_FIXES": "2", "AUTO_MERGE": "0",
    }
    monkeypatch.setenv("HOME", env["HOME"])
    monkeypatch.setenv("LOGS", env["LOGS"])
    monkeypatch.setenv("GH_REPO", env["GH_REPO"])

    feedback = "## Must fix\n1. Fix it.\n\nREVIEW: changes"
    posted = f"<!-- baton-review round=1 by=codex -->\n{feedback}"
    gh.set(
        headRefName=branch, baseRefName="main", author={"login": "owner"}, title="Fix",
        body="<!-- baton-task issue=125 completion=complete -->\n\nCloses #125\n\n## Checks to verify\nnone\n",
        comments=[{"id": 1, "author": {"login": "owner"}, "body": posted}],
        reviews=[], labels=[], state="OPEN", headRefOid=base_head,
    )
    cp.write(Path(env["STATE"], f"review-pending-{pr}"), {
        "pr": pr, "wt": str(wt), "note": "n", "fixer": "claude", "reviewer": "codex",
        "round": 1, "step": "fix", "fix_head": base_head, "ISSUE": "125",
        "reviewed_head": base_head, "base_branch": "main", "reviewed_issue": "125",
        "verdict_round": 1, "verdict_digest": hashlib.sha256(posted.encode()).hexdigest(),
    })

    def stub_dispatch(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None, **_):
        if role == "fix":
            Path(cwd, "fix.txt").write_text("fixed\n")
            sh(cwd, "git", "add", "-A")
            sh(cwd, "git", "commit", "-q", "-m", "fix")
            if output:
                Path(output).write_text("## Must fix\n1. adopted — fix.txt — fixed it\n\n"
                                        "## Checks to verify\nnone\n\nRESULT: fixed\n")
            return {"rc": 0, "status": "success", "outcome": "RESULT: fixed", "reply": "RESULT: fixed",
                    "model": "claude-test", "defer": ""}
        if role == "review":
            if output:
                Path(output).write_text("Looks good.\n\nREVIEW: pass\n")
            return {"rc": 0, "status": "success", "outcome": "REVIEW: pass", "reply": "REVIEW: pass",
                    "model": "codex-test", "defer": ""}
        raise AssertionError(f"unexpected role {role}")

    real_push = fix.push

    def push_and_sync(*args, **kwargs):
        res = real_push(*args, **kwargs)
        if res:
            gh.set(headRefOid=sh(origin, "git", "rev-parse", branch))
        return res

    monkeypatch.setattr(fix, "push", push_and_sync)
    monkeypatch.setattr(fix.dispatch, "dispatch", stub_dispatch)
    monkeypatch.setattr(review.dispatch, "dispatch", stub_dispatch)
    monkeypatch.setattr(merge.Merger, "merge_or_handoff", lambda self, *a, **k: 0)

    t = tick.Tick(env, (), run_sh="python -m baton")
    assert t.run() == 0
    log = runner_log(env["LOGS"])
    new_head = sh(wt, "git", "rev-parse", "HEAD")
    assert new_head != base_head, log
    assert sh(origin, "git", "rev-parse", branch) == new_head, log
    assert not any(c[:2] == ["pr", "edit"] and "ready-for-human" in c for c in gh.calls()), log


# --- maintenance drain while a tick holds its lock (#337) ---------------------------------------------

def set_maintenance(ctx, reason="reboot", expires=None):
    Path(ctx.env["STATE"], "maintenance").write_text(
        json.dumps({"expires": expires if expires is not None else time.time() + 600,
                    "reason": reason, "id": "t"}))


def test_a_tick_stops_before_the_next_issue_when_maintenance_turns_on(ctx, monkeypatch):
    """Two runnable issues: the flag is set while the first runs; the second never starts."""
    issues(ctx, ready=[issue(12), issue(13)])
    no_vendor_blocked(monkeypatch)
    quiet_tick(monkeypatch)
    started, next_calls = [], []
    original_next = tick.Tick.next_issue

    def run(t, n):
        started.append(n)
        set_maintenance(ctx, "owner reboot")
        raise Deferred("pool", "quota exhausted")

    def next_issue(self):
        found = original_next(self)
        next_calls.append(found)
        return found

    monkeypatch.setattr(dev, "run", run)
    monkeypatch.setattr(tick.Tick, "next_issue", next_issue)
    assert ctx.make().work() == 0
    assert started == ["12"]
    assert next_calls == ["12"]
    assert "maintenance (owner reboot): tick stops before the next item" in ctx.log()


def maintenance_defers_dev(ctx, monkeypatch):
    """Issue 12 is ready, and its dev run defers because maintenance starts."""
    issues(ctx, ready=[issue(12)])
    no_vendor_blocked(monkeypatch)
    quiet_tick(monkeypatch)

    def run(t, n):
        set_maintenance(ctx, "deploy")
        raise Deferred("codex", f"{MAINTENANCE_PREFIX}deploy")

    monkeypatch.setattr(dev, "run", run)
    return ctx.make()


def test_pass_returns_0_when_the_items_next_step_defers_for_maintenance(ctx, monkeypatch):
    t = maintenance_defers_dev(ctx, monkeypatch)
    assert t.pass_() == 0
    assert "maintenance (deploy): tick stops before the next item" in ctx.log()


def test_an_assigned_serve_child_returns_0_not_81_when_maintenance_defers(ctx, monkeypatch):
    t = maintenance_defers_dev(ctx, monkeypatch)
    t.env.runtime.assign_issue = "12"
    t.env.runtime.serve_child = True
    assert t.pass_() == 0


def test_pick_review_does_nothing_while_draining(ctx, monkeypatch):
    set_maintenance(ctx, "reboot")
    ctx.gh.answers["pr list"] = [{"number": 4}]
    ctx.gh.answers["pr view"] = pr_json()
    notified = []
    monkeypatch.setattr(tick.Tick, "notify", lambda self, *a, **k: notified.append(a))
    assert ctx.make().pick_review() == 0
    assert not ctx.gh.ran("pr", "edit") and notified == [] and not ctx.loops
    assert "maintenance (reboot): tick stops before the next item" in ctx.log()


def test_dev_run_defers_for_maintenance_before_a_worktree_or_started_notice(devrun, monkeypatch):
    set_maintenance(devrun, "reboot")
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "<!-- baton-verdict: accept by=codex -->\nplan")
    setups, picks, notices = [], [], []
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: setups.append(a) or ("", True))
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, *a, **k: picks.append(a) or "codex")
    monkeypatch.setattr(tick.Tick, "notify", lambda self, *a, **k: notices.append(a))
    t, rc = devrun.go()
    assert rc == 75
    assert setups == [] and picks == [] and notices == []
    assert not Path(devrun.env["WT_ROOT"], "agent-300").exists()
    assert not devrun.gh.ran("issue", "edit", "300", "-R", "owner/app", "--add-label", "agent-wip")
    assert f"DEFERRED: maintenance {MAINTENANCE_PREFIX}reboot" in devrun.log()


def test_a_maintenance_deferral_of_a_fix_does_not_lend_a_slot(ctx, monkeypatch):
    pr_state(ctx)
    flight(ctx, wip=[5], ready=[], prs={5: 11})
    set_maintenance(ctx, "reboot")
    defer_loop(monkeypatch, reason=f"{MAINTENANCE_PREFIX}reboot", vendor="codex")
    deferred_review(ctx, [11])
    assert not ctx.path("slot-deferred-11").exists()
    assert "lends its agent-wip slot" not in ctx.log()


def gate_dispatch(devrun, monkeypatch):
    """The devrun agent stub behind dispatch's maintenance gate; returns the (role, continues_step) calls."""
    inner, seen = dev.dispatch.dispatch, []

    def gated(vendor, role, *args, continues_step=False, **kwargs):
        reason = tick.maintenance.admit(devrun.env["STATE"], None, acquire=False).reason
        if reason and not continues_step:
            return {"rc": 75, "status": "deferred", "outcome": "", "reply": None, "model": "",
                    "defer": f"{MAINTENANCE_PREFIX}{reason}"}
        seen.append((role, continues_step))
        return inner(vendor, role, *args, **kwargs)

    monkeypatch.setattr(dev.dispatch, "dispatch", gated)
    return seen


def test_verify_repair_still_dispatches_during_maintenance_and_the_pr_opens(devrun, monkeypatch):
    """#337: the worker finishes as maintenance turns on; its verify.sh repair finishes the step."""
    seen = gate_dispatch(devrun, monkeypatch)
    monkeypatch.setattr(fix.Runner, "verify", REAL_VERIFY)
    monkeypatch.setattr(fix.Runner, "e2e_gate", lambda self, kind, number: "")
    real_run, attempts = fix.session.run_process, []

    def run_process(cmd, *args, **kwargs):
        if Path(str(cmd[0])).name == "verify.sh":
            attempts.append(cmd)
            if len(attempts) == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "tests failed")
            return subprocess.CompletedProcess(cmd, 0, "Verification passed\n", "")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(fix.session, "run_process", run_process)
    worker = implements()

    def worker_then_maintenance(cwd, output):
        out = worker(cwd, output)
        set_maintenance(devrun, "reboot")
        return out

    def repair(cwd, output):
        Path(output).write_text("RESULT: fixed\n")
        return {**DONE, "outcome": "RESULT: fixed", "reply": "RESULT: fixed"}

    devrun.script = [worker_then_maintenance, repair]
    devrun.go()
    assert seen == [("dev", False), ("fix", True)]
    assert len(attempts) == 2 and devrun.gh.ran("pr", "create")


def test_a_spec_accepted_during_maintenance_starts_dev_after_it_ends_without_a_resume_note(devrun, monkeypatch):
    plans, specs, notices = [""], [], []
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: plans[0])
    monkeypatch.setattr(tick.Tick, "notify", lambda self, title, *a: notices.append(title))

    def spec_loop(self, issue, session=None):
        specs.append(issue)
        plans[0] = "the agreed plan"
        set_maintenance(devrun, "reboot")
        return True

    monkeypatch.setattr(tick.Tick, "spec_loop", spec_loop)
    assert devrun.go()[1] == 75
    assert devrun.runs == [] and notices == []
    # The usual deferral cleanup may drop agent-wip; ready-for-agent stays and nothing is added.
    assert all(c[5:] == ["--remove-label", "agent-wip"] for c in devrun.gh.ran("issue", "edit", "300"))
    assert not Path(devrun.env["WT_ROOT"], "agent-300").exists()
    Path(devrun.env["STATE"], "maintenance").unlink()
    devrun.script = [implements()]
    devrun.go()
    assert specs == ["300"]
    assert [run["role"] for run in devrun.runs] == ["dev"]
    assert dev.RESUME_NOTE not in devrun.runs[0]["prompt"]
    assert "#300 started (codex)" in notices


def test_a_p0_tick_does_not_look_at_the_next_issue_once_maintenance_is_on(ctx, monkeypatch):
    issues(ctx, ready=[issue(12, labels=["ready-for-agent", "P0"]), issue(13, labels=["ready-for-agent", "P0"])])
    no_vendor_blocked(monkeypatch)
    quiet_tick(monkeypatch)
    picked, started = [], []
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, *a, **k: picked.append(k.get("issue")) or "codex")

    def run(t, n):
        started.append(n)
        set_maintenance(ctx, "reboot")
        return 0

    monkeypatch.setattr(dev, "run", run)
    assert ctx.make().work() == 0
    assert (started, picked) == (["12"], ["12"])
    assert ctx.log().count("maintenance (reboot): tick stops before the next item") == 1


def test_an_expired_maintenance_flag_does_not_stop_the_tick(ctx, monkeypatch):
    issues(ctx, ready=[issue(12)])
    no_vendor_blocked(monkeypatch)
    quiet_tick(monkeypatch)
    set_maintenance(ctx, "old", expires=time.time() - 10)
    monkeypatch.setattr(dev, "run", lambda t, n: 80)
    assert ctx.make().work() == 0
    assert "tick stops before the next item" not in ctx.log()


def test_dev_discards_the_interrupted_edits_when_the_resume_is_unavailable(devrun, monkeypatch, tmp_path):
    monkeypatch.setattr(tick.Tick, "has_alternate", lambda self, role, cands, ineligible, env=None: False)
    def dispatched(*args, **kwargs):
        out = devrun.real_dispatch(*args, **kwargs)
        if kwargs.get("recovery") == "resume":
            assert out["rc"] == 75
            out["outcome"] = "RESULT: failed THE-UNAVAILABLE-RESUME"
        return out

    monkeypatch.setattr(dev.dispatch, "dispatch", dispatched)
    monkeypatch.setattr(codex_cli, "preflight", lambda *_: None)
    monkeypatch.setattr(handoff, "DELAYS", (0, 300))
    session_id = "88d4584c-1dfa-48c0-abfe-b38f73f927da"
    codex_home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    rollout = codex_home / "sessions" / f"rollout-test-{session_id}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(json.dumps({"type": "turn_context", "payload": {"model": "gpt-pinned"}}) + "\n")
    commands = []

    def codex(cmd, log, minutes, env, cwd=None):
        commands.append(cmd)
        wt = Path(cwd or cmd[cmd.index("-C") + 1])
        started = json.dumps({"type": "thread.started", "thread_id": session_id}) + "\n"
        if len(commands) == 1:
            log.write_text(started)
            (wt / "partial.txt").write_text("work left by the first invocation\n")
            return 1
        log.write_text(started + json.dumps(
            {"type": "error", "message": "Selected model is at capacity. Please try a different model."}) + "\n")
        return 1

    monkeypatch.setattr(codex_cli, "run_cli", codex)
    _, rc = devrun.go()
    assert rc == 80   # the interruption hands off: no other vendor is eligible
    assert not devrun.gh.ran("issue", "comment")   # an interrupted run posts no failure note
    assert len(commands) == 2 and "resume" in commands[1]
    wt = Path(devrun.env["WT_ROOT"], "agent-300")
    assert not (wt / "partial.txt").exists() and sh(wt, "git", "status", "--porcelain") == ""
    patch, = Path(devrun.env["LOGS"]).glob("*.uncommitted.patch")
    assert "work left by the first invocation" in patch.read_text()
    assert not list(wt.glob(".baton-codex-*"))
    assert not devrun.gh.ran("pr", "create")
