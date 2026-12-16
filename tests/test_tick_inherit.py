"""The tick's use of inherited authorization for native sub-issues (#482): assignment, fresh-start
recheck, manual entry and dev recovery."""
import pytest
from test_inherit import child_body, leftover, leftover_plan
from test_tick import checkpoint, ctx, env, issue, issues, label_event, label_history, queue  # noqa: F401 (fixtures)

from baton import dev, spec, tick


def inherited_world(ctx, monkeypatch, author="owner", attached_by="owner", parent_by="owner", body="scope"):
    """Parent 7 (labelled by PARENT_BY) with the open sub-issue 11."""
    issues(ctx, ready=[issue(7, labels=["ready-for-agent"])])
    label_history(ctx, 7, [label_event(1, parent_by)])
    base = "api repos/owner/app/issues"
    ctx.gh.answers[f"{base}/7/sub_issues?per_page=100"] = [[{"number": 11, "state": "open"}]]
    ctx.gh.answers[f"{base}/11/parent"] = {"number": 7}
    ctx.gh.answers[f"{base}/11/timeline?per_page=100"] = [[
        {"event": "parent_issue_added", "actor": {"login": attached_by}}]]
    ctx.gh.answers["issue view"] = lambda args: {
        "number": 11, "author": {"login": author}, "body": body, "labels": [], "state": "OPEN",
        "blockedBy": {"nodes": [], "totalCount": 0}}
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")


def test_a_supervisor_assignment_of_an_inherited_child_starts_and_a_foreign_one_does_not(ctx, monkeypatch):
    inherited_world(ctx, monkeypatch)
    assert ctx.make().assigned_ready("11")
    inherited_world(ctx, monkeypatch, author="stranger")
    assert not ctx.make().assigned_ready("11")


def test_a_fresh_start_rechecks_the_parents_label_but_a_resume_does_not(ctx, monkeypatch):
    inherited_world(ctx, monkeypatch)
    started = []
    monkeypatch.setattr(dev, "run", lambda t, n: started.append(n) or 80)
    t = ctx.make()
    assert t.candidates() == [11]
    label_history(ctx, 7, [label_event(1, "owner"), label_event(2, "owner", "unlabeled")])   # the parent lost it
    assert t.start("11") is None and started == []
    assert "no longer inherits #7" in ctx.log()
    monkeypatch.setattr(tick.Tick, "has_saved_runs", lambda self, issue: True)
    t.start("11")
    assert started == ["11"]


def test_a_forced_run_takes_an_inherited_child_and_refuses_a_foreign_one(ctx, monkeypatch, capsys):
    inherited_world(ctx, monkeypatch)
    ctx.gh.answers["pr list"] = ""   # no open PR on its branch
    assert ctx.make("11").forced_issue() == "11"
    inherited_world(ctx, monkeypatch, attached_by="stranger")
    ctx.gh.answers["pr list"] = ""
    with pytest.raises(tick.Stop):
        ctx.make("11").forced_issue()
    assert "needs the ready-for-agent label" in capsys.readouterr().err


def test_a_tick_with_an_incomplete_split_plan_on_disk_creates_no_issue_and_attaches_no_sub_issue(ctx):
    t = ctx.make()
    ctx.gh.answers["api repos/owner/app/issues/7"] = {"number": 7, "state": "open", "user": {"login": "owner"}}
    ctx.gh.answers["api user"] = {"login": "owner"}
    # a creation would succeed, so only the policy stops it
    ctx.gh.answers["api repos/owner/app/issues"] = {"number": 11, "id": 1011}
    ctx.gh.answers["issue create"] = "https://github.com/owner/app/issues/11"
    leftover_plan(t.state, parent=7, complete=False, created=[], pieces=[
        {"id": "a", "title": "A", "scope": "do a", "acceptance": ["- [ ] one"], "touches": ["x.py"], "depends_on": []}])
    t.pick_issue()
    write_endpoints = {"repos/owner/app/issues", "repos/owner/app/issues/7/sub_issues"}
    assert not [
        call for call in ctx.gh.calls
        if call[:2] == ["issue", "create"]
        or (call[:1] == ["api"] and call[1] in write_endpoints and call[2:4] == ["-X", "POST"])
    ]


@pytest.mark.parametrize("attached_by, bound", [("owner", True), ("stranger", False)])
def test_dev_recovery_binds_an_inherited_child_without_its_own_label(ctx, monkeypatch, attached_by, bound):
    inherited_world(ctx, monkeypatch, attached_by=attached_by)
    monkeypatch.setattr(dev.spec, "read_issue", lambda env, issue, **kw: ({"labels": []}, False))
    monkeypatch.setattr(dev, "issue_binding", lambda wt, issue, branch, fresh: "binding")
    t = ctx.make()
    assert dev.live_issue_binding(t, t.env, "/wt", "11", "agent/issue-11") == ("binding" if bound else None)


def marked_world(ctx, monkeypatch):
    """Parent 7 owner-authorized, with the open sub-issue 11 whose body carries a `baton-split-child` marker
    and with a matching complete plan and child file left in the state directory."""
    inherited_world(ctx, monkeypatch, body=child_body(repo="owner/app"))
    t = ctx.make()
    leftover_plan(t.state, parent="7")
    leftover(t.state, "split-child-11", {"repo": "owner/app", "parent": 7, "piece": "a"})
    return t


def test_a_marked_child_with_leftover_records_is_admitted_nowhere(ctx, monkeypatch):
    t = marked_world(ctx, monkeypatch)
    assert not t.child_authorized("11") and not t.child_authorized(11)
    assert not t.assigned_ready("11")
    assert t.candidates() == []
    ctx.gh.answers["pr list"] = ""
    with pytest.raises(tick.Stop):
        ctx.make("11").forced_issue()
    monkeypatch.setattr(dev.spec, "read_issue", lambda env, issue, **kw: ({"labels": []}, False))
    monkeypatch.setattr(dev, "issue_binding", lambda wt, issue, branch, fresh: "binding")
    assert dev.live_issue_binding(t, t.env, "/wt", "11", "agent/issue-11") is None


@pytest.fixture
def interrupted(ctx, monkeypatch):
    """The started issue numbers, with a dev runner stub and a saved interrupted run of issue 11."""
    started = []
    monkeypatch.setattr(dev, "run", lambda tick, n: started.append(n) or 80)
    monkeypatch.setattr(tick.Tick, "has_saved_runs", lambda self, issue: str(issue) == "11")
    (ctx.make().state / "dev-interrupted-11.json").write_text("{}")
    return started


def test_a_saved_run_of_an_inherited_child_resumes_after_its_parent_lost_the_label(ctx, monkeypatch, interrupted):
    inherited_world(ctx, monkeypatch)
    label_history(ctx, 7, [label_event(1, "owner"), label_event(2, "owner", "unlabeled")])
    ctx.make().pick_issue()
    assert interrupted == ["11"]


def test_a_marked_child_with_a_saved_run_is_not_resumed_through_pick_issue(ctx, monkeypatch, interrupted):
    t = marked_world(ctx, monkeypatch)
    assert not t.resumable_child("11") and t.saved_child_runs() == []
    t.pick_issue()
    assert interrupted == []


def prioritized_world(ctx, monkeypatch, parent_labels, *, wip=()):
    """Parent 7 with the labels PARENT_LABELS and its unlabelled sub-issue 11."""
    inherited_world(ctx, monkeypatch)
    parent = issue(7, labels=parent_labels)
    wip_issues = {number: issue(number, labels=["agent-wip"]) for number in wip}

    def listing(args):
        if "P0" in args:
            return [parent] if "P0" in parent_labels else []
        if "agent-wip" in args:
            return list(wip_issues.values())
        if "ready-for-agent" in args:
            return [parent]
        return [parent, *wip_issues.values()]

    def view(args):
        number = int(args[2])
        current = parent if number == 7 else wip_issues.get(number)
        return {**child_view(args), **current} if current is not None else child_view(args)

    ctx.gh.answers["issue list"] = listing
    child_view = ctx.gh.answers["issue view"]
    ctx.gh.answers["issue view"] = view


def test_a_forced_run_of_an_unlabelled_sub_issue_logs_the_ancestors_priority(ctx, monkeypatch):
    prioritized_world(ctx, monkeypatch, ("ready-for-agent", "P1"))
    ctx.gh.answers["pr list"] = ""
    monkeypatch.setattr(dev, "run", lambda t, n: 80)
    t = ctx.make("11")
    assert t.forced_issue() == "11"
    t.start("11")
    assert "#11: starting (P1)" in ctx.log()


def test_an_inherited_p0_sub_issue_is_a_p0_issue_for_the_preemption(ctx, monkeypatch):
    prioritized_world(ctx, monkeypatch, ("ready-for-agent", "P0"))
    assert ctx.make().p0_issues() == {"7", "11"}


def test_without_a_p0_label_anywhere_the_p0_probe_reads_nothing_more(ctx, monkeypatch):
    prioritized_world(ctx, monkeypatch, ("ready-for-agent", "P1"))
    assert ctx.make().p0_issues() == set()
    assert not ctx.gh.ran("api")


def test_p0_pass_hands_the_inherited_p0_sub_issue_to_its_steps(ctx, monkeypatch):
    prioritized_world(ctx, monkeypatch, ("ready-for-agent", "P0"))
    seen = []
    for step in ("pending_reviews", "pick_fix", "resume_specs", "start_p0"):
        monkeypatch.setattr(tick.Tick, step, lambda self, only, step=step: seen.append((step, set(only))))
    ctx.make().p0_pass()
    assert seen[0] == ("pending_reviews", {"7", "11"})


def test_p0_pass_resumes_an_in_flight_sub_issue_before_an_earlier_checkpoint(ctx, monkeypatch):
    prioritized_world(ctx, monkeypatch, ("ready-for-agent", "P0"), wip=(5, 11))
    ctx.gh.answers["pr list"] = [
        {"number": 20, "headRefName": "agent/issue-5", "labels": []},
        {"number": 30, "headRefName": "agent/issue-11", "labels": [{"name": "agent-review"}]},
    ]
    checkpoint(ctx, pr="20", ISSUE="5")
    checkpoint(ctx, pr="30", ISSUE="11")
    resumed = []
    monkeypatch.setattr(tick.Tick, "pending_review", lambda self, path, posts: resumed.append(path.name) or 1)
    t = ctx.make()
    assert t.candidates() == []
    assert t.p0_issues() == {"7", "11"}
    assert t.p0_pass() == 1
    assert resumed == ["review-pending-30"]


def test_p0_pass_starts_an_inherited_p0_sub_issue_at_the_cap(ctx, monkeypatch, queue):
    prioritized_world(ctx, monkeypatch, ("ready-for-agent", "P0"), wip=(5,))
    ctx.gh.answers["pr list"] = [
        {"number": 20, "headRefName": "agent/issue-5", "labels": [{"name": "agent-review"}]},
    ]
    t = ctx.make()
    assert t.next_issue() == ""
    assert "cap 1" in ctx.log()
    ctx.make().p0_pass()
    assert queue.ran == ["dev 11"]


def test_p0_pass_keeps_only_explicit_p0_issues_if_prs_cannot_be_read(ctx, monkeypatch):
    prioritized_world(ctx, monkeypatch, ("ready-for-agent", "P0"))
    ctx.gh.fails.add("pr list")
    assert ctx.make().p0_issues() == {"7"}
    assert "could not read the inherited P0 issues" in ctx.log()
