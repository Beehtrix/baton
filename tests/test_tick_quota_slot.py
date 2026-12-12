"""The tick: a PR deferred on quota lends its slot (#99).

Split from tests/test_tick.py (#897); the shared fixtures and helpers stay there.
"""

import json
from pathlib import Path
import subprocess
import time

import pytest

from baton import dev, fix, merge, pick, review, spec, tick
from baton.common import Deferred
from baton.session import resolve as resolve_session
from conftest import in_flight, sh
from test_tick import (  # noqa: F401  (fixtures)
    DONE, QUOTA, checkpoint, ctx, defer_loop, deferred_review, devrun, env, flight, history, implements, issue,
    issues, label_event, label_history, no_vendor_blocked, pr_state, queue, quiet_tick, wip,
)


# --- a PR deferred on quota lends its slot (#99) --------------------------------------------------------------
ORIGINAL_REVIEW_LOOP = tick.Tick.review_loop


def test_a_review_deferred_on_quota_lends_its_slot(ctx, monkeypatch):
    pr_state(ctx)
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11})
    defer_loop(monkeypatch)
    deferred_review(ctx, [11])
    assert ctx.path("slot-deferred-11").exists()
    assert ctx.log().count("lends its agent-wip slot") == 1
    no_vendor_blocked(monkeypatch)
    assert ctx.make().next_issue() == "12"
    deferred_review(ctx, [11])   # a repeat deferral keeps the marker and does not log again
    assert ctx.path("slot-deferred-11").exists()
    assert ctx.log().count("lends its agent-wip slot") == 1
    assert ctx.make().next_issue() == "12"


def test_a_run_in_flight_does_not_make_vendor_selection_wait(ctx):
    pr_state(ctx)
    t = ctx.make()
    with in_flight(t.env.config.paths.state, "claude"):
        chosen = pick.choose(t.env, "reviewer", "", "review", ["claude"], pr="11")
    assert chosen == "claude"


def test_a_lent_slot_starts_nothing_when_every_vendor_is_blocked(ctx, monkeypatch):
    pr_state(ctx)
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11})
    defer_loop(monkeypatch)
    deferred_review(ctx, [11])
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, *a, **k: (_ for _ in ()).throw(Deferred("pool", QUOTA)))
    assert ctx.make().next_issue() == ""
    assert not ctx.path("slot-deferred-12").exists()   # the candidate's own deferral records nothing


def test_the_tick_hands_the_candidate_to_dev_run_while_a_review_is_deferred(ctx, monkeypatch):
    pr_state(ctx)
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11})
    no_vendor_blocked(monkeypatch)
    defer_loop(monkeypatch)
    checkpoint(ctx, pr="11")
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or 80)
    quiet_tick(monkeypatch)
    assert ctx.make().work() == 0
    assert started == ["12"]


def test_an_issue_deferred_after_it_started_leaves_the_tick_to_the_next(ctx, monkeypatch):
    """#323: the pre-check found a vendor, the step's own pick (exclude, models) did not. The
    issue waits alone; the next candidate starts in the same tick."""
    issues(ctx, ready=[issue(12), issue(13)])
    no_vendor_blocked(monkeypatch)
    quiet_tick(monkeypatch)
    started = []

    def run(t, n):
        started.append(n)
        if n == "12":   # what Spec.pick raises when the last reviewer is the only open pool vendor
            raise Deferred("pool", "no vendor can run now; codex: quota codex=blocked(week 100% >= cap 100%)")
        return 80
    monkeypatch.setattr(dev, "run", run)
    assert ctx.make().work() == 0
    assert started == ["12", "13"]
    log = ctx.log()
    assert log.index("DEFERRED: pool no vendor can run now") < log.index("#13: starting")


@pytest.mark.parametrize("rc, done", [(80, 0), (1, 1)])
def test_an_issue_that_ended_or_failed_starts_no_second_one(ctx, monkeypatch, rc, done):
    issues(ctx, ready=[issue(12), issue(13)])
    no_vendor_blocked(monkeypatch)
    quiet_tick(monkeypatch)
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or rc)
    assert ctx.make().work() == done
    assert started == ["12"]


def test_a_deferred_issue_that_fills_the_cap_starts_no_second_one(ctx, monkeypatch):
    issues(ctx, ready=[issue(12), issue(13)])
    no_vendor_blocked(monkeypatch)
    quiet_tick(monkeypatch)
    started = []

    def run(t, n):
        started.append(n)
        flight(ctx, wip=[12], ready=[issue(13)], prs={12: 30})   # it opened its PR, then deferred
        raise Deferred("codex", "cooldown until epoch 1999999999")
    monkeypatch.setattr(dev, "run", run)
    assert ctx.make().work() is None
    assert started == ["12"]
    assert "not starting new work" in ctx.log()


def test_a_manual_run_ends_with_its_deferral(ctx, monkeypatch):
    issues(ctx, ready=[issue(12), issue(13)])
    no_vendor_blocked(monkeypatch)
    quiet_tick(monkeypatch)
    started = []

    def run(t, n):
        started.append(n)
        raise Deferred("pool", "no vendor can run now")
    monkeypatch.setattr(dev, "run", run)
    monkeypatch.setattr(tick.Tick, "forced_issue", lambda self: "12")
    assert ctx.make("12").work() == 75
    assert started == ["12"]


@pytest.mark.parametrize("cap, wip, deferred, started", [
    (1, [5, 6], [5, 6], False),        # two deferred issues fill cap + 1
    (2, [5, 6], [5], True),            # one deferred of two lets a third start
    (2, [5, 6, 7], [5, 6, 7], False),  # three in flight block even when all are deferred
    (1, [5], [], False),               # no deferral: the slot is held
])
def test_the_slots_lent_are_bounded(ctx, monkeypatch, cap, wip, deferred, started):
    pr_state(ctx)
    prs = {n: 10 + n for n in wip}
    flight(ctx, wip=wip, ready=[issue(12)], prs=prs)
    no_vendor_blocked(monkeypatch)
    defer_loop(monkeypatch)

    def view(args):
        if "--jq" in args:
            return "OPEN\n"
        return {"state": "OPEN", "headRefName": f"agent/issue-{int(args[2]) - 10}", "labels": []}
    ctx.gh.answers["pr view"] = view
    for n in deferred:
        checkpoint(ctx, pr=str(10 + n))
    ctx.make(MAX_PENDING_PRS=str(cap)).pending_reviews()
    assert {p.name for p in ctx.path(".").glob("slot-deferred-*")} == {f"slot-deferred-{10 + n}" for n in deferred}
    assert (ctx.make(MAX_PENDING_PRS=str(cap)).next_issue() == "12") is started


def test_the_cap_log_names_issues_prs_states_and_reasons(ctx, monkeypatch):
    pr_state(ctx)
    flight(ctx, wip=[5, 6], ready=[issue(12)], prs={5: 11, 6: 12})
    defer_loop(monkeypatch)
    deferred_review(ctx, [11])
    assert ctx.make().next_issue() == ""
    log = ctx.log()
    assert "2 issue(s) still waiting on review (agent-wip), cap 1, 1 deferred, total limit 2 reached" in log
    assert f"#5: PR #11 deferred (pool {QUOTA})" in log and "#6: PR #12 in review" in log


def test_a_resumed_review_that_completes_returns_the_slot(ctx, monkeypatch):
    pr_state(ctx)
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11})
    no_vendor_blocked(monkeypatch)
    defer_loop(monkeypatch)
    deferred_review(ctx, [11])
    assert ctx.path("slot-deferred-11").exists()
    monkeypatch.setattr(tick.Tick, "review_loop", lambda self, *a, **k: 0)
    ctx.make().pending_reviews()
    assert not ctx.path("slot-deferred-11").exists()
    assert ctx.make().next_issue() == ""   # the PR still counts, and is no longer deferred


def test_a_handoff_returns_the_slot(ctx, monkeypatch):
    pr_state(ctx)
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11})
    no_vendor_blocked(monkeypatch)
    defer_loop(monkeypatch)
    deferred_review(ctx, [11])
    t = ctx.make()

    def handoff():
        t.active["pr"] = "11"
        return 80
    assert t.item(handoff) == 80
    assert not ctx.path("slot-deferred-11").exists()
    assert ctx.make().next_issue() == ""


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_checkpoint_of_a_finished_pr_returns_the_slot(ctx, monkeypatch, state):
    pr_state(ctx)
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11})
    defer_loop(monkeypatch)
    deferred_review(ctx, [11])
    pr_state(ctx, state)
    ctx.make().pending_reviews()
    assert not ctx.path("slot-deferred-11").exists() and not ctx.path("review-pending-11").exists()


@pytest.mark.parametrize("skip", ["other-pr", "lookup-failed"])
def test_a_checkpoint_that_does_not_resume_keeps_its_loan(ctx, monkeypatch, skip):
    pr_state(ctx)
    defer_loop(monkeypatch)
    deferred_review(ctx, [11])
    assert ctx.path("slot-deferred-11").exists()
    if skip == "lookup-failed":
        ctx.gh.fails.add("pr view")
    args = ("review", "12") if skip == "other-pr" else ()
    assert ctx.make(*args).pending_reviews() is None
    assert ctx.path("slot-deferred-11").exists()
    assert ctx.path("review-pending-11").exists()


def test_failed_wip_listing_blocks_admission(ctx, monkeypatch):
    pr_state(ctx)
    flight(ctx, wip=[5, 6], ready=[issue(12)], prs={5: 11, 6: 13})
    defer_loop(monkeypatch)
    deferred_review(ctx, [11])
    no_vendor_blocked(monkeypatch)
    answer = ctx.gh.answers["issue list"]
    ctx.gh.answers["issue list"] = lambda args: (
        subprocess.CompletedProcess(args, 1, "", "boom") if "agent-wip" in args else answer(args))
    assert ctx.make().next_issue() == ""
    assert ctx.path("slot-deferred-11").exists()
    ctx.gh.answers["issue list"] = answer
    assert ctx.make().next_issue() == ""


def test_a_live_pr_beyond_the_first_page_keeps_its_loan(ctx, monkeypatch):
    pr_state(ctx)
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11})
    defer_loop(monkeypatch)
    deferred_review(ctx, [11])
    no_vendor_blocked(monkeypatch)
    newer = [{"number": n, "head": {"ref": f"feature/{n}"}, "labels": []} for n in range(100, 200)]
    older = {"number": 11, "head": {"ref": "agent/issue-5"}, "labels": []}
    ctx.gh.answers["pr list"] = [{**p, "headRefName": p["head"]["ref"]} for p in newer]
    ctx.gh.answers["api repos/owner/app/pulls?state=open&per_page=100"] = [newer, [older]]
    assert ctx.make().next_issue() == "12"
    assert ctx.path("slot-deferred-11").exists()


def test_wip_issues_beyond_the_first_page_count_toward_the_cap(ctx, monkeypatch):
    numbers = list(range(100, 201))
    flight(ctx, wip=numbers[:100], ready=[issue(12)], prs={n: n + 1000 for n in numbers})
    no_vendor_blocked(monkeypatch)
    ctx.gh.answers["api repos/owner/app/issues?state=open&labels=agent-wip&per_page=100"] = [
        [{"number": n} for n in numbers[:100]], [{"number": numbers[-1]}]]
    assert ctx.make(MAX_PENDING_PRS="101").next_issue() == ""


def test_an_agent_fix_deferred_in_vendor_selection_lends_its_slot(ctx, monkeypatch):
    pr_state(ctx)
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11}, in_review=False)
    ctx.gh.answers["pr list"] = lambda args: [{"number": 11, "headRefName": "agent/issue-5", "labels": []}]
    Path(ctx.env["WT_ROOT"], "agent-5").mkdir(parents=True)
    monkeypatch.setattr(tick.session, "run_process", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(tick.review, "human_feedback",
                        lambda *a: review.HumanFeedback(owner="please fix", findings=""))
    monkeypatch.setattr(tick.vendors, "seed_authors", lambda *a: 0)
    monkeypatch.setattr(tick.vendors, "seed_contrib", lambda *a: [])
    t = ctx.make()
    for vendor in t.all_vendors():
        cooldown = Path(t.env.config.paths.state, f"{vendor}-cooldown-until")
        cooldown.write_text(f"{int(time.time()) + 3600}\n")
    assert t.item(lambda: t.fix_item("11", "agent/issue-5")) == 75
    assert ctx.path("slot-deferred-11").exists()
    no_vendor_blocked(monkeypatch)
    assert ctx.make().next_issue() == "12"
    # closure of the PR with no review checkpoint: the next admission discards the marker and releases the issue
    flight(ctx, wip=[5], ready=[issue(12)], prs={})
    history(ctx, 5, closed=[11])
    assert ctx.make().next_issue() == "12"
    assert not ctx.path("slot-deferred-11").exists()


def test_a_handoff_clears_an_agent_fix_marker(ctx, monkeypatch):
    pr_state(ctx)
    t = ctx.make()
    t.active = {"pr": ""}
    ctx.path("slot-deferred-11").write_text(json.dumps({"vendor": "pool", "reason": QUOTA}))
    assert t.item(lambda: t.active.update(pr="11") or 80) == 80
    assert not ctx.path("slot-deferred-11").exists()


def defer_inside_review(monkeypatch):
    monkeypatch.setattr(tick.Tick, "review_loop", ORIGINAL_REVIEW_LOOP)

    def defer(self, *args):
        raise Deferred("codex", QUOTA)

    monkeypatch.setattr(review.Review, "loop", defer)


def test_the_first_review_after_opening_a_pr_can_lend_the_slot(devrun, monkeypatch):
    pr_state(devrun, branch="agent/issue-300")
    devrun.gh.answers["issue view"].update(title="A title", body="A body")
    flight(devrun, wip=[300], ready=[issue(12)], prs={300: 301})
    defer_inside_review(monkeypatch)
    devrun.script = [implements()]
    _, rc = devrun.go()
    assert rc == 75
    assert devrun.gh.ran("pr", "create")
    assert not devrun.gh.ran("issue", "edit", "300", "-R", "owner/app", "--remove-label", "agent-wip")
    assert devrun.path("slot-deferred-301").exists()
    assert devrun.make().next_issue() == "12"


@pytest.mark.parametrize("how", ["maintenance", "candidate", "closed", "no-wip"])
def test_other_deferrals_leave_no_marker(ctx, monkeypatch, how):
    pr_state(ctx)
    t = ctx.make()
    if how == "maintenance":
        defer_loop(monkeypatch, "maintenance: reboot", "codex")
        checkpoint(ctx, pr="11")
        ctx.make().pending_reviews()
    elif how == "candidate":
        flight(ctx, wip=[], ready=[issue(12)])
        monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
        monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, *a, **k: (_ for _ in ()).throw(Deferred("pool", QUOTA)))
        assert t.next_issue() == ""
    elif how == "closed":
        pr_state(ctx, "CLOSED")
        defer_inside_review(monkeypatch)
        assert t.item(lambda: t.review_loop("11", "/wt", "n")) == 75
    else:
        ctx.gh.answers["issue view"]["labels"] = []
        defer_loop(monkeypatch)
        checkpoint(ctx, pr="11")
        ctx.make().pending_reviews()
    assert not list(ctx.path(".").glob("slot-deferred-*"))


def test_a_github_description_update_failure_does_not_lend_a_slot(ctx, monkeypatch):
    from baton import handoff
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(fix.pr_helpers, "sleep", lambda *_: None)
    pr_state(ctx)
    body = "<!-- baton-task issue=5 completion=partial -->\n\nRefs #5\n\n## Manual checks\nnone\n"
    original_view = ctx.gh.answers["pr view"]
    feedback = "<!-- baton-review round=1 by=claude -->\nFix"
    head = sh(ctx.repo, "git", "rev-parse", "HEAD")

    def view_pr(args):
        fields = args[args.index("--json") + 1] if "--json" in args else ""
        if fields == "body":
            return body
        if fields == "headRefName,body":
            return {"headRefName": "agent/issue-5", "body": body}
        if fields == "state,labels,headRefOid,body,headRefName":
            return {"state": "OPEN", "labels": [{"name": "agent-fix"}], "headRefOid": head, "body": body,
                    "headRefName": "agent/issue-5"}
        if fields == "headRefOid":
            return {"headRefOid": head}
        if "comments" in fields:
            return {"comments": [{"author": {"login": "owner"}, "body": feedback}], "state": "OPEN",
                    "headRefName": "agent/issue-5", "headRefOid": head, "body": body, "baseRefName": "main"}
        return original_view(args)

    ctx.gh.answers["pr view"] = view_pr
    ctx.gh.answers["pr edit"] = lambda args: (
        subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable") if "--body-file" in args else "")
    ctx.gh.answers["issue view"] = {"state": "OPEN", "labels": [{"name": "agent-wip"}]}
    ctx.path("pr-body-base-11").write_text(body)
    ctx.path("pr-11-fix-owner").write_text(json.dumps({"fixer": "grok", "base": head}))
    ctx.path("grok-fix-base-11").write_text(head + "\n")
    ctx.path("grok-fix-task-11").write_text("\n\n")   # the saved request a resume reads
    Path(ctx.env["CTX"], "pr-11-body.md").write_text(body + "\n## Summary\nCorrected description.\n")
    checkpoint(ctx, pr="11", step="fix", wt=str(ctx.repo), ISSUE="5", fix_head=head, feedback=feedback)
    monkeypatch.setattr(tick.Tick, "review_loop", ORIGINAL_REVIEW_LOOP)
    monkeypatch.setattr(pick, "choose", lambda *args, **kwargs: "grok")
    assert ctx.make().pending_reviews() is None
    assert "PR #11: description update deferred after GitHub failure" in ctx.log()
    assert not ctx.path("slot-deferred-11").exists()


@pytest.mark.parametrize("route", ["review", "owner", "switch", "switch-no-commit", "switch-review"])
def test_a_second_tick_finishes_a_deferred_description_edit(ctx, worktree, monkeypatch, request, route):
    from baton import handoff
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(fix.pr_helpers, "sleep", lambda *_: None)
    pr = "11"
    original = ("<!-- baton-task issue=297 completion=partial -->\n\nRefs #297\n\n"
                "## Summary\nOld.\n\n## Checks to verify\nnone\n")
    live = original
    resumes_review = route in ("review", "switch-review")
    labelled = not resumes_review
    fail_edit = True
    switched = False
    agent_calls, verified, reviewed, handoffs = [], [], [], []
    comments = [{"author": {"login": "owner"}, "createdAt": "2026-11-20T00:00:01Z",
                 "body": "Revise the description."}]
    if resumes_review:
        comments[0]["body"] = "<!-- baton-review round=1 by=claude -->\nRevise the description."
    remote_before = sh(worktree.origin, "git", "rev-parse", worktree.branch)

    def view(args):
        oid = sh(worktree.origin, "git", "rev-parse", worktree.branch)
        if "--jq" in args:
            jq = args[-1]
            if jq == ".body":
                return live
            if jq == ".headRefName":
                return worktree.branch
            if jq == ".headRefOid":
                return oid
            return "OPEN"
        fields = args[args.index("--json") + 1] if "--json" in args else ""
        data = {"body": live, "headRefName": worktree.branch, "state": "OPEN", "comments": comments,
                "headRefOid": oid, "baseRefName": "main",
                "labels": [{"name": "agent-fix"}] if labelled else []}
        if fields:
            return {k: data[k] for k in fields.split(",") if k in data}
        return data

    def edit(args):
        nonlocal live, labelled
        if "--body-file" in args:
            if fail_edit:
                # Transient miss: do not write, so the shared budget defers (#151 section 5).
                return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
            live = Path(args[args.index("--body-file") + 1]).read_text()
        if "--remove-label" in args and "agent-fix" in args:
            labelled = False
        if "--add-label" in args and "ready-for-human" in args:
            handoffs.append(args)
        return ""

    def agent(vendor, role, prompt, tag, cwd, settings, output, env, hooks, **_):
        agent_calls.append(vendor)
        if vendor == "grok":
            if agent_calls == ["grok", "codex", "grok"]:
                return {**DONE, "outcome": "RESULT: fixed",
                        "reply": "## Checks to verify\nnone\n\nRESULT: fixed"}
            if route != "switch-no-commit":
                (Path(cwd) / "grok.txt").write_text("Grok's fix.\n")
                sh(cwd, "git", "add", "grok.txt")
                sh(cwd, "git", "commit", "-q", "-m", "Grok fix")
            Path(ctx.env["CTX"], f"pr-{pr}-body.md").write_text(original.replace("Old.", "Revised."))
            return {**DONE, "outcome": "RESULT: fixed",
                    "reply": "## Checks to verify\nnone\n\nTASK: complete\nRESULT: fixed"}
        assert vendor == "codex"
        assert Path(ctx.env["CTX"], f"pr-{pr}-description.md").read_text().rstrip("\n") == live.rstrip("\n")
        Path(f"{output}.body").write_text(live)
        if route in ("switch", "switch-review"):
            Path(output).write_text("## Checks to verify\nnone\n\nRESULT: fixed\n")
            request.addfinalizer(lambda: Path(output).unlink(missing_ok=True))
        if route == "switch-review":
            (Path(cwd) / "codex.txt").write_text("Codex's fix.\nAnother line.\n")
            sh(cwd, "git", "add", "codex.txt")
            sh(cwd, "git", "commit", "-q", "-m", "Codex fix")
        return {**DONE, "outcome": "RESULT: fixed", "reply": "RESULT: fixed"}

    def comment(args):
        comments.append({"author": {"login": "owner"}, "createdAt": "2026-11-20T00:00:02Z",
                         "body": args[args.index("--body") + 1]})
        return ""

    ctx.gh.answers["pr view"] = view
    ctx.gh.answers["pr edit"] = edit
    ctx.gh.answers["pr comment"] = comment
    ctx.gh.answers["issue view"] = {"state": "OPEN", "labels": [{"name": "agent-wip"}]}
    ctx.gh.answers[f"api repos/owner/app/issues/{pr}/comments"] = lambda args: [[
        {**row, "user": row["author"], "id": i} for i, row in enumerate(comments, 1)]]
    for endpoint in ("reviews", "comments"):
        # Empty list (not [[]]): paginated flattens one JSON value, so [[]] yields a list row.
        ctx.gh.answers[f"api repos/owner/app/pulls/{pr}/{endpoint}"] = []
    ctx.gh.answers["pr list"] = lambda args: (
        [{"number": int(pr), "headRefName": worktree.branch}] if labelled and "agent-fix" in args else [])
    monkeypatch.setattr(review, "read_rows", lambda repo, route, number, resource: (
        [{"user": c["author"], "body": c["body"], "created_at": c["createdAt"]} for c in comments]
        if route == "issues" else []))
    monkeypatch.setattr(review, "agent_review", lambda *args: "Revise the description.")
    monkeypatch.setattr(pick, "choose", lambda *args, **kwargs: (
        "codex" if switched and "codex" not in agent_calls else "grok"))
    monkeypatch.setattr(fix.dispatch, "dispatch", agent)
    monkeypatch.setattr(fix.Runner, "verify", lambda self, wt, *args: verified.append(sh(wt, "git", "rev-parse", "HEAD")) or (0, "", 0))
    monkeypatch.setattr(merge.Merger, "merge_or_handoff", lambda *args: reviewed.append(True))
    monkeypatch.setattr(review.Review, "review_vendor", lambda self, reviewer: "claude")
    def passing_review(self, round, note, reviewer):
        self.save_binding(reviewed_head=sh(self.wt, "git", "rev-parse", "HEAD"))
        return "REVIEW: pass"

    monkeypatch.setattr(review.Review, "run_review", passing_review)
    if route == "switch-review":
        def review_with_changes(self, round, note, reviewer):
            comments.append({"author": {"login": "owner"}, "createdAt": "2026-11-20T00:00:02Z",
                             "body": f"<!-- baton-review round={round} by={reviewer} -->\nRevise the description."})
            head = sh(self.wt, "git", "rev-parse", "HEAD")
            self.save_binding(reviewed_head=head, base_branch="main", reviewed_issue="297", verdict_round=str(round))
            self.capture_feedback(comments[-1]["body"], "verdict_digest")
            return "REVIEW: changes"

        monkeypatch.setattr(review.Review, "run_review", review_with_changes)
    if resumes_review:
        checkpoint(ctx, pr=pr, step="fix", wt=str(worktree.wt), ISSUE="297", fix_head=remote_before,
                   feedback=comments[0]["body"], extra="1" if route == "switch-review" else "")
    monkeypatch.setattr(tick.Tick, "review_loop", ORIGINAL_REVIEW_LOOP)

    assert ctx.make().run() == 0, ctx.log()
    fix_head = sh(worktree.wt, "git", "rev-parse", "HEAD")
    assert agent_calls == ["grok"] and not verified and not handoffs
    assert sh(worktree.origin, "git", "rev-parse", worktree.branch) == remote_before
    assert ctx.path(f"grok-fix-task-{pr}").is_file()
    if resumes_review:
        assert ctx.path(f"review-pending-{pr}").is_file()
    else:
        assert labelled
    assert live == original
    assert "description update deferred after GitHub failure" in ctx.log()

    fail_edit = False
    switched = route.startswith("switch")
    clock["now"] = 1_060
    before_log = len(ctx.log().splitlines())
    assert ctx.make().run() == 0, "\n".join(ctx.log().splitlines()[before_log:])
    # A commit still to push takes the shared push budget after the description lands (#151).
    pending_push = list(ctx.path(".").glob("handoff-*-fix_push_failed.json"))
    if pending_push:
        clock["now"] = 1_120
        assert ctx.make().run() == 0, "\n".join(ctx.log().splitlines()[before_log:])
    new_log = "\n".join(ctx.log().splitlines()[before_log:])
    assert "completion=complete" in live and "Closes #297" in live and "Revised." in live, (live, new_log)
    if route == "switch-no-commit":
        # Description text change counts as progress; no second worker is required.
        assert agent_calls == ["grok"] and not verified
        assert not ctx.path(f"grok-fix-task-{pr}").exists()
        return
    if route == "switch":
        # Commit + description text change: one vendor finishes; no switch (#151 section 5).
        assert agent_calls == ["grok"], (agent_calls, new_log)
        assert sh(worktree.origin, "git", "rev-parse", worktree.branch) == fix_head
        assert not handoffs and verified == [fix_head], (handoffs, new_log)
        assert reviewed or ctx.loops
        assert ctx.path(f"pr-{pr}-contrib").read_text().splitlines() == ["claude 1", "grok 1"]
        assert not labelled and not ctx.path(f"review-pending-{pr}").exists()
        assert not ctx.path(f"grok-fix-task-{pr}").exists()
        return
    if route == "switch-review":
        # After the description lands, review changes picks codex; another changes hits the round limit.
        assert "codex" in agent_calls, (agent_calls, new_log)
        assert handoffs, (handoffs, new_log)
        assert "claude 1" in ctx.path(f"pr-{pr}-contrib").read_text()
        assert "grok 1" in ctx.path(f"pr-{pr}-contrib").read_text()
        assert not ctx.path(f"grok-fix-task-{pr}").exists()
        return
    expected_agents = ["grok"]
    assert agent_calls == expected_agents, (agent_calls, new_log)
    assert sh(worktree.origin, "git", "rev-parse", worktree.branch) == fix_head
    assert not labelled and not ctx.path(f"review-pending-{pr}").exists()
    assert not ctx.path(f"grok-fix-task-{pr}").exists()
    assert not ctx.path(f"owner-fix-feedback-{pr}").exists()
    assert not handoffs and verified == [fix_head], (handoffs, new_log)
    assert reviewed or ctx.loops


def test_tick_discards_a_directory_request_after_a_fix_needs_info(ctx, worktree, monkeypatch, macos_unlink):
    request = Path(ctx.env["CTX"], "pr-11-body.md")

    def agent(*args, **_):
        request.mkdir()
        (request / "draft").write_text("Unfinished.")
        return {**DONE, "outcome": "RESULT: needs-info", "reply": "1. Which option?"}

    monkeypatch.setattr(fix.dispatch, "dispatch", agent)
    ctx.gh.answers["pr view"] = {"headRefName": "cursor/issue-297"}
    runner = ctx.make()
    assert runner.item(lambda: runner.fix_pr("11", str(worktree.wt), "grok", "owner", "feedback")) == 1
    assert not request.exists() and "Grok PR #11 has questions" in ctx.log()


def test_a_relabelled_pr_cannot_use_an_old_marker(ctx, monkeypatch):
    pr_state(ctx)
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11})
    defer_loop(monkeypatch)
    deferred_review(ctx, [11])
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11}, labels={11: ["ready-for-human"]})
    no_vendor_blocked(monkeypatch)
    assert ctx.make().next_issue() == "12"
    assert not ctx.path("slot-deferred-11").exists()
    flight(ctx, wip=[5], ready=[issue(12)], prs={5: 11})   # back in the agents' hands, no deferral on record
    assert ctx.make().next_issue() == ""
    assert "deferred (" not in ctx.log().rsplit("not starting new work", 1)[1]


def test_a_closed_issue_with_agent_wip_cannot_lend_a_slot(ctx, monkeypatch):
    pr_state(ctx)
    ctx.gh.answers["issue view"]["state"] = "CLOSED"
    defer_loop(monkeypatch)
    deferred_review(ctx, [11])
    assert not ctx.path("slot-deferred-11").exists()
    assert "lends its agent-wip slot" not in ctx.log()


def test_a_pr_waiting_for_the_owner_does_not_hold_up_new_work(ctx, monkeypatch):
    issues(ctx, ready=[issue(12)], pending=1)
    ctx.gh.answers["pr list"] = [{"headRefName": "agent/issue-0", "labels": [{"name": "ready-for-human"}]}]
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    assert ctx.make().next_issue() == "12"


def test_a_pr_still_in_review_holds_up_new_work(ctx):
    issues(ctx, ready=[issue(12)], pending=1)
    ctx.gh.answers["pr list"] = [{"number": 30, "headRefName": "agent/issue-0", "labels": []}]
    ctx.path("review-pending-30").write_text("x")
    assert ctx.make().next_issue() == ""


def test_an_issue_no_vendor_can_run_is_skipped_for_the_next(ctx, monkeypatch):
    issues(ctx, ready=[issue(12), issue(13)])
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    calls = iter([Deferred("pool", "no vendor can run now"), None])

    def pick_vendor(self, *a, **k):
        if err := next(calls):
            raise err
        return "claude"
    monkeypatch.setattr(tick.Tick, "pick_vendor", pick_vendor)
    assert ctx.make().next_issue() == "13"
    assert "DEFERRED: pool no vendor can run now" in ctx.log()


def test_an_issue_blocked_by_an_open_issue_is_not_a_candidate(ctx):
    issues(ctx, ready=[issue(12, blocked_by=[(10, "OPEN"), (11, "CLOSED")]), issue(13, blocked_by=[(11, "CLOSED")]),
                       issue(14)])
    assert ctx.make().candidates() == [13, 14]
    assert "#12: skipped; blocked by #10" in ctx.log()


def test_blockers_github_did_not_list_count_as_open(ctx):
    item = issue(12, blocked_by=[(11, "CLOSED")])
    item["blockedBy"]["totalCount"] = 2
    issues(ctx, ready=[item])
    assert ctx.make().candidates() == []
    assert "#12: skipped; blocked by #?" in ctx.log()


@pytest.mark.parametrize("labels", [("ready-for-agent",), ("ready-for-agent", "claude-found")])
@pytest.mark.parametrize("nodes", [[(62, "OPEN")], [(62, "OPEN"), (63, "OPEN"), (64, "CLOSED")]])
def test_a_forced_blocked_issue_is_refused(ctx, capsys, nodes, labels):
    ctx.gh.answers["issue view"] = {"labels": [{"name": n} for n in labels], "author": {"login": "owner"},
                                    "blockedBy": {"nodes": [{"number": n, "state": s} for n, s in nodes],
                                                  "totalCount": len(nodes)}}
    label_history(ctx, 7, [label_event(1, "owner")])
    ctx.gh.answers["pr list"] = ""
    names = " ".join(f"#{n}" for n, s in nodes if s == "OPEN")
    line = f"#7 is blocked by {names}; it is not run until they close"
    with pytest.raises(tick.Stop) as stop:
        ctx.make("7").forced_issue()
    assert stop.value.rc == 2
    assert line in capsys.readouterr().err and line in ctx.log()


def test_a_forced_issue_with_only_closed_blockers_runs(ctx):
    ctx.gh.answers["issue view"] = {"labels": [{"name": "ready-for-agent"}], "author": {"login": "owner"},
                                    "blockedBy": {"nodes": [{"number": 62, "state": "CLOSED"}], "totalCount": 1}}
    label_history(ctx, 7, [label_event(1, "owner")])
    ctx.gh.answers["pr list"] = ""
    assert ctx.make("7").forced_issue() == "7"


def blocked_view(ctx, blockers, labels=("ready-for-agent",)):
    """A manual run's issue view: LABELS and BLOCKERS as (number, state, labels)."""
    ctx.gh.answers["issue view"] = {
        "labels": [{"name": n} for n in labels], "author": {"login": "owner"},
        "blockedBy": {"nodes": [{"number": n, "state": s, "labels": [{"name": x} for x in names]}
                                for n, s, names in blockers], "totalCount": len(blockers)}}
    label_history(ctx, 7, [label_event(1, "owner")])
    ctx.gh.answers["pr list"] = lambda args: "" if "--head" in args else []


@pytest.mark.parametrize("blockers", [
    [(62, "OPEN", [])],                                   # an ordinary open blocker
    [(62, "OPEN", ["decision"])],                         # an open decision issue
    [(61, "CLOSED", ["decision"]), (62, "OPEN", ["decision"])]])
def test_the_positional_run_does_not_start_an_issue_with_an_open_blocker(ctx, queue, capsys, blockers):
    blocked_view(ctx, blockers)
    assert queue.run("7") == 2
    assert queue.ran == [] and "#7 is blocked by #62" in capsys.readouterr().err


def test_the_positional_run_starts_an_issue_whose_blockers_are_all_closed(ctx, queue):
    blocked_view(ctx, [(61, "CLOSED", ["decision"]), (62, "CLOSED", [])])
    queue.run("7")
    assert queue.ran == ["dev 7"]


def test_an_inherited_issue_with_an_open_blocker_is_not_started(ctx, queue, monkeypatch, capsys):
    monkeypatch.setattr(tick.Tick, "child_authorized", lambda self, issue: True)   # its parent is authorized
    blocked_view(ctx, [(62, "OPEN", ["decision"])], labels=())
    assert queue.run("7") == 2
    assert queue.ran == [] and "#7 is blocked by #62" in capsys.readouterr().err


def test_an_unreadable_issue_view_does_not_admit_an_inherited_manual_run(ctx, queue, monkeypatch, capsys):
    monkeypatch.setattr(tick.Tick, "child_authorized", lambda self, issue: True)   # the parent read still works
    blocked_view(ctx, [(62, "OPEN", ["decision"])], labels=())
    ctx.gh.fails.add("issue view")
    assert queue.run("7") == 2
    assert queue.ran == [] and "its labels and blockers cannot be read" in capsys.readouterr().err


@pytest.mark.parametrize("blocked_by", [None, "missing", {}, {"nodes": None}])
def test_a_view_without_blocker_metadata_does_not_admit_an_inherited_manual_run(ctx, queue, monkeypatch, capsys,
                                                                               blocked_by):
    monkeypatch.setattr(tick.Tick, "child_authorized", lambda self, issue: True)
    blocked_view(ctx, [], labels=())
    if blocked_by == "missing":
        del ctx.gh.answers["issue view"]["blockedBy"]
    else:
        ctx.gh.answers["issue view"]["blockedBy"] = blocked_by
    assert queue.run("7") == 2
    assert queue.ran == [] and "its labels and blockers cannot be read" in capsys.readouterr().err


def test_a_spec_in_review_considers_all_vendors(ctx, monkeypatch):
    issues(ctx, ready=[issue(12)])
    ctx.gh.answers["issue view"] = {"title": "T", "body": "B", "comments": [
        {"author": {"login": "owner"}, "body": "<!-- baton-spec-review round=1 by=claude -->"}
    ]}
    seen = []
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, role, mode, cands, **k: seen.append(cands) or "claude")
    assert ctx.make().next_issue() == "12"
    assert seen == [["claude", "codex", "grok"]]


def test_revision_admission_yields_when_agy_is_free_and_pool_is_blocked(ctx, monkeypatch):
    """Tick.runnable: pool revisers blocked, agy (extra) holds reviser and is free (#324)."""
    from contextvars import ContextVar
    from dataclasses import replace
    from baton import config, session
    from conftest import full_text
    from test_agy import with_agy_reviser

    issues(ctx, ready=[issue(12)])
    ctx.gh.answers["issue view"] = {"title": "T", "body": "B", "comments": [
        {"author": {"login": "owner"}, "body": "<!-- baton-spec-review round=1 by=claude -->"}
    ]}
    t = ctx.make()
    path = Path(ctx.env["CTX"], "agy-reviser.toml")
    path.write_text(with_agy_reviser(full_text()))
    loaded = config.load(path, home=Path(ctx.env["HOME"]))
    cfg = replace(t.env.config, vendors=loaded.vendors, models=loaded.models,
                  quota=replace(t.env.config.quota, vendor_pool=loaded.quota.vendor_pool,
                                vendor_extra=loaded.quota.vendor_extra, caps=loaded.quota.caps,
                                five_hour_maxes=loaded.quota.five_hour_maxes))
    t.env = replace(t.env, config=cfg)
    monkeypatch.setattr(session, "resolve", resolve_session)
    monkeypatch.setattr(session, "_active", ContextVar("test_session", default=t.env))
    for vendor in ("claude", "codex"):
        (t.runner_state / f"{vendor}-cooldown-until").write_text(str(t.now + 3600))
    assert t.next_issue() == "12"
    assert "DEFERRED" not in ctx.log()


@pytest.mark.parametrize("plan", [{"parent": 12, "pieces": [], "created": []}, {"parent": 12, "created": [12, 13]}, "{not json"])
def test_a_leftover_split_plan_no_longer_holds_the_parent(ctx, plan):
    """The runner reads no `split-plan-N` file: a parent whose sub-issues are closed is developed (#679)."""
    from test_inherit import leftover

    issues(ctx, ready=[issue(12)])
    ctx.gh.answers["issue view"] = {"title": "T", "body": "B", "comments": []}
    t = ctx.make()
    leftover(t.state, "split-plan-12", plan)
    assert t.next_issue() == "12"


NEEDS_LABEL = "needs the ready-for-agent label"


@pytest.mark.parametrize("labels, pr, ok, message", [
    (["ready-for-agent"], "", True, ""), (["claude-found", "needs-triage"], "", False, NEEDS_LABEL),
    (["claude-found"], "", False, NEEDS_LABEL), (["needs-triage"], "", False, NEEDS_LABEL),
    (["ready-for-agent"], "5", False, "")])
def test_a_forced_issue_needs_a_label_and_no_pr(ctx, capsys, labels, pr, ok, message):
    ctx.gh.answers["issue view"] = {"labels": [{"name": n} for n in labels], "author": {"login": "owner"},
                                    "blockedBy": {"nodes": [], "totalCount": 0}}
    label_history(ctx, 7, [label_event(1, "owner")])
    ctx.gh.answers["pr list"] = pr
    t = ctx.make("7")
    if ok:
        assert t.forced_issue() == "7"
    else:
        with pytest.raises(tick.Stop) as stop:
            t.forced_issue()
        assert stop.value.rc == 2 and message in capsys.readouterr().err


@pytest.mark.parametrize("labels, message", [
    (("needs-verify", "ready-for-agent"), "needs-verify"), (("needs-verify", "claude-found"), "needs-verify"),
    (("decision", "ready-for-agent"), "a decision issue is closed by its ADR PR and is never run")])
def test_a_forced_held_issue_is_refused(ctx, capsys, labels, message):
    ctx.gh.answers["issue view"] = {"labels": [{"name": n} for n in labels], "author": {"login": "owner"},
                                    "blockedBy": {"nodes": [], "totalCount": 0}}
    label_history(ctx, 7, [label_event(1, "owner")])
    ctx.gh.answers["pr list"] = ""
    with pytest.raises(tick.Stop) as stop:
        ctx.make("7").forced_issue()
    assert stop.value.rc == 2 and message in capsys.readouterr().err


@pytest.mark.parametrize("actor", ["collaborator", ""])
def test_manual_issue_execution_requires_the_owner_label_too(ctx, actor, capsys):
    ctx.gh.answers["issue view"] = {"labels": [{"name": "ready-for-agent"}], "author": {"login": "contributor"},
                                    "blockedBy": {"nodes": [], "totalCount": 0}}
    label_history(ctx, 7, [label_event(1, actor)])
    with pytest.raises(tick.Stop) as stop:
        ctx.make("7").forced_issue()
    assert stop.value.rc == 2 and "cannot verify owner authorization" in capsys.readouterr().err


@pytest.mark.parametrize("login", ["contributor", "grok[bot]", "grok", "app/grok"])
@pytest.mark.parametrize("labels", [("claude-found",), ("claude-found", "needs-triage")])
def test_manual_execution_cannot_use_scanner_labels_for_external_issues(ctx, capsys, labels, login):
    ctx.gh.answers["issue view"] = {"labels": [{"name": n} for n in labels],
                                    "author": {"login": login},
                                    "blockedBy": {"nodes": [], "totalCount": 0}}
    with pytest.raises(tick.Stop) as stop:
        ctx.make("7").forced_issue()
    assert stop.value.rc == 2 and NEEDS_LABEL in capsys.readouterr().err


def test_a_forced_pr_or_review_skips_the_issue_pick(ctx):
    assert ctx.make("pr", "5").pick_issue() is None and ctx.make("review", "5").pick_issue() is None
