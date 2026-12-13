"""The display-only issue label pr-ready-for-human mirrors a PR's ready-for-human (#971),
reconciled by Tick.work() through its GitHub boundary."""
import subprocess

import pytest

from baton import tick
from test_tick import FakeGH, ctx, env   # noqa: F401  (fixtures)

MIRROR = "pr-ready-for-human"
PAGED_PULLS = "api repos/owner/app/pulls?state=open&per_page=100"
PAGED_ISSUES = "api repos/owner/app/issues?state=open&per_page=100"


def pr(number, branch, *, labels=("ready-for-human",), repo="owner/app"):
    owner, name = repo.split("/")
    return {"number": number, "headRefName": branch, "labels": [{"name": n} for n in labels],
            "headRepository": {"name": name}, "headRepositoryOwner": {"login": owner}}


def paged(pull):
    owner, name = pull["headRepositoryOwner"]["login"], pull["headRepository"]["name"]
    return {"number": pull["number"], "labels": pull["labels"],
            "head": {"ref": pull["headRefName"], "repo": {"full_name": f"{owner}/{name}"}}}


def issue(number, *labels):
    return {"number": number, "labels": [{"name": n} for n in labels]}


def edit(number, flag):
    return ["issue", "edit", str(number), "-R", "owner/app", flag, MIRROR]


def writes(gh):
    return [c for c in gh.calls if c[:2] == ["issue", "edit"] and MIRROR in c]


def run(ctx, prs, issues):
    ctx.gh.answers["pr list"] = prs
    ctx.gh.answers["issue list"] = issues
    ctx.make().work()
    return writes(ctx.gh)


@pytest.mark.parametrize("branch", ["agent/issue-5", "cursor/issue-5"])
def test_a_ready_pr_of_an_agent_branch_marks_its_issue(ctx, branch):
    assert run(ctx, [pr(9, branch)], [issue(5, "agent-wip")]) == [edit(5, "--add-label")]


@pytest.mark.parametrize("pull", [pr(9, "agent/issue-5", repo="fork/app"), pr(9, "feature/issue-5"),
                                  pr(9, "agent/issue-5", labels=("agent-review",))])
def test_a_fork_an_unrelated_branch_or_an_unready_pr_leaves_the_issue_alone(ctx, pull):
    assert run(ctx, [pull], [issue(5, "agent-wip")]) == []


def test_the_mirror_goes_when_its_pr_is_not_ready_and_a_closed_issue_is_untouched(ctx):
    open_issues = [issue(5, MIRROR), issue(6, "agent-wip")]   # a closed issue 7 is not listed
    assert run(ctx, [pr(9, "agent/issue-5", labels=("agent-fix",))], open_issues) == [edit(5, "--remove-label")]


def test_a_merged_or_closed_pr_clears_the_mirror(ctx):
    assert run(ctx, [], [issue(5, MIRROR)]) == [edit(5, "--remove-label")]


def test_the_mirror_is_written_before_a_picker_ends_the_pass(ctx, monkeypatch):
    seen = []
    monkeypatch.setattr(tick.Tick, "pick_review", lambda self: seen.append(len(writes(ctx.gh))) or 0)
    ctx.gh.answers["pr list"] = [pr(9, "agent/issue-5")]
    ctx.gh.answers["issue list"] = [issue(5)]
    assert ctx.make().work() == 0
    assert seen == [1]


@pytest.mark.parametrize("failing", ["pr list", "issue list"])
def test_a_failed_read_changes_no_label(ctx, failing):
    ctx.gh.answers["pr list"] = [pr(9, "agent/issue-5")]
    ctx.gh.answers["issue list"] = [issue(5), issue(6, MIRROR)]
    ctx.gh.fails.add(failing)
    ctx.make().work()
    assert writes(ctx.gh) == []
    assert "pr-ready-for-human mirror skipped" in ctx.log()


def test_an_unparsable_issue_read_changes_no_label(ctx):
    assert run(ctx, [pr(9, "agent/issue-5")], "not json") == []


def full_first_page(ctx):
    others = [pr(100 + n, f"feature/x{n}", labels=()) for n in range(100)]
    ctx.gh.answers["pr list"] = others
    ctx.gh.answers["issue list"] = [issue(5, MIRROR), issue(6)]
    return others


def test_a_full_first_page_of_prs_is_completed_by_the_paged_read(ctx):
    others = full_first_page(ctx)
    ctx.gh.answers[PAGED_PULLS] = [[paged(p) for p in others] + [paged(pr(9, "agent/issue-5"))]]
    ctx.make().work()
    assert writes(ctx.gh) == []   # issue 5 keeps its mirror: its PR is only on a later page
    assert ctx.gh.ran("api", "repos/owner/app/pulls?state=open&per_page=100", "--paginate", "--slurp")


def test_a_failed_paged_read_of_prs_changes_no_label(ctx):
    full_first_page(ctx)
    ctx.gh.answers[PAGED_PULLS] = subprocess.CompletedProcess([], 1, "", "boom")
    ctx.make().work()
    assert writes(ctx.gh) == []


def test_a_pull_without_a_head_repository_is_no_mirror_source_and_raises_nothing(ctx):
    others = full_first_page(ctx)
    gone = paged(pr(9, "agent/issue-5"))
    gone["head"]["repo"] = None   # the fork was deleted
    ctx.gh.answers[PAGED_PULLS] = [[paged(p) for p in others] + [gone]]
    ctx.make().work()
    assert writes(ctx.gh) == [edit(5, "--remove-label")]


def test_a_full_first_page_of_issues_is_completed_by_the_paged_read(ctx):
    ctx.gh.answers["pr list"] = [pr(9, "agent/issue-5")]
    ctx.gh.answers["issue list"] = [issue(100 + n) for n in range(100)]
    ctx.gh.answers[PAGED_ISSUES] = [[issue(100 + n) for n in range(100)]
                                    + [{**issue(8), "pull_request": {}}, issue(5)]]
    ctx.make().work()
    assert writes(ctx.gh) == [edit(5, "--add-label")]


def test_a_failed_paged_read_of_issues_changes_no_label(ctx):
    ctx.gh.answers["pr list"] = [pr(9, "agent/issue-5")]
    ctx.gh.answers["issue list"] = [issue(100 + n) for n in range(100)]
    ctx.gh.answers[PAGED_ISSUES] = subprocess.CompletedProcess([], 1, "", "boom")
    ctx.make().work()
    assert writes(ctx.gh) == []


@pytest.mark.parametrize("failure", ["status", "raise"])
def test_a_failing_add_is_logged_does_not_stop_the_pass_and_is_redone(ctx, monkeypatch, failure):
    reached = []
    monkeypatch.setattr(tick.Tick, "pick_review", lambda self: reached.append(1))
    ctx.gh.answers["pr list"] = [pr(9, "agent/issue-5")]
    ctx.gh.answers["issue list"] = [issue(5)]
    if failure == "status":
        ctx.gh.fails.add("issue edit")
    else:
        ctx.gh.answers["issue edit"] = lambda args: (_ for _ in ()).throw(OSError("boom"))
    ctx.make().work()
    assert reached == [1] and "pr-ready-for-human mirror: add on #5 failed" in ctx.log()
    ctx.gh.fails.clear()
    ctx.gh.answers.pop("issue edit", None)
    ctx.make().work()
    assert len(writes(ctx.gh)) == 2


def test_a_failing_remove_is_logged_and_redone(ctx):
    ctx.gh.answers["pr list"] = []
    ctx.gh.answers["issue list"] = [issue(5, MIRROR)]
    ctx.gh.fails.add("issue edit")
    ctx.make().work()
    assert "pr-ready-for-human mirror: remove on #5 failed" in ctx.log()
    ctx.gh.fails.clear()
    ctx.make().work()
    assert len(writes(ctx.gh)) == 2


def test_a_missing_label_is_created_and_the_add_retried(ctx):
    answers = iter([subprocess.CompletedProcess([], 1, "", "could not add label: 'pr-ready-for-human' not found"),
                    subprocess.CompletedProcess([], 0, "", "")])
    ctx.gh.answers["issue edit"] = lambda args: next(answers)
    run(ctx, [pr(9, "agent/issue-5")], [issue(5)])
    assert ctx.gh.ran("label", "create", MIRROR, "-R", "owner/app")
    assert len(writes(ctx.gh)) == 2
