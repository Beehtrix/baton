"""The handoff upkeep step (ADR 0048, #877): a conflicting owner_review_paths PR is fixed, reviewed once and
reported to the owner. A tick over stubbed PRs, with the conflict fix, the reviewer and CI stubbed."""
import json
from pathlib import Path

import pytest

from baton import conflict_fix, fix, handoff, merge, review, tick
from baton.common import Deferred
from conftest import sh
from test_conflict_fix import advance_main, remote_head, resolver
from test_tick import ctx, env  # noqa: F401  (fixtures)

PR = "5"
MERGE = "b" * 40
BASE = "c" * 40
OTHER = "d" * 40
COMMENTS = f"api repos/owner/app/issues/{PR}/comments"


def marker_comment(reason="owner_review_paths", head="", login="owner", comment_id=1):
    return {"id": comment_id, "user": {"login": login}, "body": f"{handoff.marker_line(reason, head)}\nHanded over."}


class World:
    """The stubbed PR: its state on GitHub and what the conflict fix, the reviewer and CI do."""

    def __init__(self, ctx, worktree, monkeypatch, *, stub_fix=True):
        self.ctx, self.worktree = ctx, worktree
        self.head = sh(worktree.wt, "git", "rev-parse", "HEAD").strip()
        self.handed = self.head
        self.merge_state, self.labels, self.state = "DIRTY", ["ready-for-human"], "OPEN"
        self.comments = [marker_comment(head=self.head)]
        self.fixes, self.reviews, self.ci_calls, self.posts = [], [], [], []
        self.after_ci = None
        self.fix_result, self.review_result, self.ci_ok, self.ci_rc = "merge", review.UpkeepReview("pass", "", "codex", "gpt-x"), True, 0
        gh = ctx.gh
        gh.answers["pr list"] = lambda args: [{"number": int(PR), "headRefName": worktree.branch, "headRefOid": self.head,
                                               "mergeStateStatus": self.merge_state,
                                               "labels": [{"name": name} for name in self.labels]}]
        gh.answers["pr view"] = lambda args: {"state": self.state, "headRefOid": self.head, "headRefName": worktree.branch,
                                              "baseRefName": "main", "labels": [{"name": name} for name in self.labels]}
        gh.answers[COMMENTS] = lambda args: [self.comments]
        gh.answers["pr comment"] = self.post
        if stub_fix:
            monkeypatch.setattr(conflict_fix, "run_handed_off", self.run_handed_off)
        monkeypatch.setattr(review, "upkeep_review", self.upkeep_review)
        monkeypatch.setattr(merge.Merger, "ci_green", lambda merger, minutes: self.ci_green(merger, minutes))

    def post(self, args):
        self.posts.append(args[args.index("--body") + 1])
        return ""

    def run_handed_off(self, merger, wt):
        self.fixes.append((merger.merge_head, merger.approved_head, str(wt), sh(wt, "git", "status", "--porcelain")))
        if self.fix_result == "declined":
            return conflict_fix.DECLINED
        if self.fix_result == "deferred":
            raise Deferred("pool", "quota")
        Path(merger.state, f"conflict-publish-{merger.pr}").write_text(json.dumps(dict(head=self.head, base_head=BASE)))
        self.head = MERGE
        return conflict_fix.ReviewAgain(self.fixes[-1][0], MERGE, "claude")

    def upkeep_review(self, env, hooks, pr, wt, pre_head, merge_head):
        self.reviews.append((pr, pre_head, merge_head))
        if isinstance(self.review_result, Exception):
            raise self.review_result
        return self.review_result

    def ci_green(self, merger, minutes):
        self.ci_calls.append((merger.pr, minutes))
        merger.last_ci = (MERGE, self.ci_rc, minutes)
        if self.after_ci:
            self.after_ci()
        return self.ci_ok

    def edits(self):
        return [call for call in self.ctx.gh.calls if call[:2] in (["pr", "merge"], ["pr", "edit"])]


@pytest.fixture
def world(ctx, worktree, monkeypatch):
    return World(ctx, worktree, monkeypatch)


def state_file(ctx):
    return ctx.path(f"owner-upkeep-{PR}")


def saved(ctx):
    return json.loads(state_file(ctx).read_text())


def run_step(ctx, *argv):
    result = ctx.make(*argv).pick_upkeep()
    print("LOG", ctx.log())
    return result


# --- the trigger ---------------------------------------------------------------------------------------
def test_a_dirty_handed_off_pr_gets_one_upkeep_run(ctx, world):
    assert run_step(ctx) is None
    assert len(world.fixes) == 1 and world.fixes[0][0] == world.fixes[0][1] == world.handed


@pytest.mark.parametrize("what", ["reason", "no-head", "moved", "other-login", "unknown", "behind", "no-label"])
def test_no_upkeep_runs_for_a_pr_that_does_not_qualify(ctx, world, what):
    if what == "reason":
        world.comments = [marker_comment("review_exhausted", world.head)]
    elif what == "no-head":
        world.comments = [marker_comment()]
    elif what == "moved":
        world.comments = [marker_comment(head=OTHER)]
    elif what == "other-login":
        world.comments = [marker_comment(head=world.head, login="mallory")]
    elif what in ("unknown", "behind"):
        world.merge_state = what.upper()
    else:
        world.labels = []
    ctx.gh.answers["pr list"] = [] if what == "no-label" else ctx.gh.answers["pr list"]
    assert run_step(ctx) is None
    assert world.fixes == [] and world.posts == []


@pytest.mark.parametrize("argv", [("5",), ("review", "5")])
def test_a_forced_issue_or_review_starts_no_upkeep(ctx, world, argv):
    assert run_step(ctx, *argv) is None
    assert world.fixes == [] and not ctx.gh.calls


def test_a_forced_pr_considers_only_that_pr(ctx, world):
    assert run_step(ctx, "pr", "9") is None
    assert world.fixes == []
    assert run_step(ctx, "pr", PR) is None
    assert len(world.fixes) == 1


def test_a_draining_tick_starts_no_upkeep(ctx, world, monkeypatch):
    monkeypatch.setattr(tick.Tick, "draining", lambda self: "deploy")
    assert run_step(ctx) == 0
    assert world.fixes == []


# --- the worktree --------------------------------------------------------------------------------------
@pytest.mark.parametrize("breakage", ["dirty", "moved"])
def test_a_worktree_that_cannot_be_prepared_runs_no_fix_and_posts_nothing(ctx, world, breakage):
    if breakage == "dirty":
        (world.worktree.wt / "stray.txt").write_text("x\n")
    else:
        sh(world.worktree.wt, "git", "commit", "-q", "--allow-empty", "-m", "local only")
    assert run_step(ctx) is None
    assert world.fixes == [] and world.posts == [] and not state_file(ctx).exists()


def test_the_run_starts_on_the_pr_branch_at_the_head_with_a_clean_tree(ctx, world):
    run_step(ctx)
    assert world.fixes[0][2:] == (str(world.worktree.wt), "")


# --- the run -------------------------------------------------------------------------------------------
def test_a_clean_run_posts_one_comment_and_never_merges_or_relabels(ctx, world):
    assert run_step(ctx) is None
    assert world.reviews == [(PR, world.handed, MERGE)] and world.ci_calls == [(PR, 45)]
    (body,) = world.posts
    lines = body.split("\n")
    assert lines[0] == handoff.marker_line("owner_review_paths", MERGE)
    assert MERGE in body and "pass" in body and "CI: green" in body and "claude" in body
    assert world.edits() == [] and not state_file(ctx).exists()
    assert not ctx.path(f"conflict-publish-{PR}").exists()


def test_a_clean_git_merge_says_so(ctx, world, monkeypatch):
    original = world.run_handed_off

    def clean(merger, wt):
        done = original(merger, wt)
        return conflict_fix.ReviewAgain(done.pre_head, done.merge_head, "")
    monkeypatch.setattr(conflict_fix, "run_handed_off", clean)
    run_step(ctx)
    assert "git merged cleanly" in world.posts[0]


@pytest.mark.parametrize("what", ["findings", "red", "timeout"])
def test_findings_red_or_timed_out_ci_are_reported_without_a_second_push(ctx, world, what):
    if what == "findings":
        world.review_result = review.UpkeepReview("changes", "- tests/x.py: the case is wrong", "codex", "gpt-x")
    else:
        world.ci_ok, world.ci_rc = False, 124 if what == "timeout" else 1
    run_step(ctx)
    (body,) = world.posts
    expected = {"findings": "- tests/x.py: the case is wrong", "red": "CI: red", "timeout": "CI: timed out"}[what]
    assert expected in body
    assert len(world.fixes) == 1 and len(world.reviews) == 1 and world.ci_calls == [(PR, 45)]
    assert world.edits() == []


def test_a_decline_leaves_nothing_and_the_pr_is_not_tried_again(ctx, world):
    world.fix_result = "declined"
    t = ctx.make()
    assert t.pick_upkeep() is None and t.pick_upkeep() is None
    assert len(world.fixes) == 1 and world.posts == [] and not state_file(ctx).exists()


def test_a_deferred_fix_leaves_no_state_and_the_next_tick_tries_again(ctx, world):
    world.fix_result = "deferred"
    assert run_step(ctx) is None
    world.fix_result = "merge"
    run_step(ctx)
    assert len(world.fixes) == 2 and len(world.posts) == 1


def test_after_an_upkeep_note_without_a_head_the_next_tick_starts_nothing(ctx, world):
    world.comments.append(marker_comment(comment_id=2))
    assert run_step(ctx) is None
    assert world.fixes == []


@pytest.fixture
def conflicted(ctx, worktree, monkeypatch):
    world = World(ctx, worktree, monkeypatch, stub_fix=False)
    base = advance_main(worktree.repo, "b.txt", "main\n")
    listed = ctx.gh.answers["pr list"]
    ctx.gh.answers["pr list"] = lambda args: listed(args) if "label:ready-for-human" in args else []
    monkeypatch.setattr(conflict_fix.pick, "choose", lambda *args, **kwargs: "claude")
    return world, base


def test_an_interrupted_runner_merge_is_recovered_by_a_fresh_tick(ctx, conflicted, monkeypatch):
    world, base = conflicted
    wt = world.worktree.wt
    calls = []

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(fix.Runner, "agent", interrupted)
        with pytest.raises(KeyboardInterrupt):
            ctx.make().pick_upkeep()
    assert sh(wt, "git", "rev-parse", "MERGE_HEAD") == base
    assert ctx.path(f"conflict-merge-{PR}").exists()
    # A failed result keeps the test on the local restore path, with no push after the retry.
    monkeypatch.setattr(review.dispatch, "dispatch", resolver(wt, calls, outcome="RESULT: failed to resolve"))

    assert ctx.make().pick_upkeep() is None

    assert len(calls) == 1 and len(world.posts) == 1
    assert not ctx.path(f"conflict-merge-{PR}").exists()
    assert sh(wt, "git", "status", "--porcelain") == ""
    assert sh(wt, "git", "rev-parse", "HEAD") == world.handed


def test_a_failed_fix_keeps_its_head_and_leaves_the_next_tick_free_for_new_work(ctx, conflicted, monkeypatch):
    world, base = conflicted
    wt = world.worktree.wt
    calls = []
    monkeypatch.setattr(review.dispatch, "dispatch", resolver(wt, calls, outcome="RESULT: failed to resolve"))
    assert ctx.make().pick_upkeep() is None
    assert ctx.path(f"conflict-fix-{PR}-{world.handed}-{base}").exists()
    (body,) = world.posts
    assert body.splitlines()[0] == handoff.marker_line("owner_review_paths", world.handed)
    world.comments.append({"id": 2, "user": {"login": "owner"}, "body": body})
    picked = []
    monkeypatch.setattr(tick.Tick, "pick_issue", lambda self: picked.append(True))

    assert ctx.make().work() is None

    assert picked == [True]
    assert len(calls) == 1 and world.posts == [body]
    assert remote_head(world.worktree.repo) == world.handed
    assert not world.reviews and not world.ci_calls and not world.edits()


# --- review failures -----------------------------------------------------------------------------------
@pytest.mark.parametrize("failure", [Deferred("codex", "quota"), review.UpkeepReviewFailed("gh failed", True)])
def test_a_deferred_or_transient_review_stays_at_the_review_stage_and_posts_nothing(ctx, world, failure):
    world.review_result = failure
    assert run_step(ctx) is None
    assert saved(ctx)["stage"] == "review" and world.posts == [] and world.ci_calls == []
    world.review_result = review.UpkeepReview("pass", "", "codex", "gpt-x")
    run_step(ctx)
    assert len(world.fixes) == 1 and len(world.reviews) == 2 and len(world.posts) == 1


def test_a_review_that_cannot_run_is_reported_as_not_reviewed(ctx, world):
    world.review_result = review.UpkeepReviewFailed("no reviewer available", False)
    run_step(ctx)
    (body,) = world.posts
    assert "not reviewed: no reviewer available" in body and "CI: green" in body


def test_a_head_that_moved_at_the_review_removes_the_state_and_posts_nothing(ctx, world):
    world.review_result = Deferred("codex", "quota")
    run_step(ctx)
    world.head = OTHER
    run_step(ctx)
    assert world.posts == [] and not state_file(ctx).exists() and len(world.reviews) == 1


def test_a_head_that_moved_before_the_post_removes_the_state_and_posts_nothing(ctx, world):
    world.after_ci = lambda: setattr(world, "head", OTHER)
    run_step(ctx)
    assert world.posts == [] and not state_file(ctx).exists()


# --- restart -------------------------------------------------------------------------------------------
def write_state(ctx, world, stage, **extra):
    world.head = MERGE
    data = dict(pre_head=world.handed, merge_head=MERGE, base_head=BASE, fixer="claude", stage=stage, **extra)
    state_file(ctx).write_text(json.dumps(data))


RESULT = dict(verdict="pass", findings="", vendor="codex", model="gpt-x")


def test_a_saved_publish_record_continues_to_the_review_without_a_new_fixer_run(ctx, world, monkeypatch):
    world.head = MERGE
    ctx.path(f"conflict-publish-{PR}").write_text(json.dumps(dict(head=world.handed, base_head=BASE)))
    monkeypatch.setattr(conflict_fix, "run_handed_off",
                        lambda merger, wt: world.fixes.append("resume") or conflict_fix.ReviewAgain(world.handed, MERGE, "claude"))
    run_step(ctx)
    assert world.fixes == ["resume"] and len(world.reviews) == 1 and len(world.posts) == 1


def test_a_saved_review_stage_runs_the_review_not_the_fixer(ctx, world):
    write_state(ctx, world, "review")
    run_step(ctx)
    assert world.fixes == [] and len(world.reviews) == 1 and len(world.posts) == 1


def test_a_saved_ci_stage_reads_ci_without_a_new_review(ctx, world):
    write_state(ctx, world, "ci", review=RESULT)
    run_step(ctx)
    assert world.reviews == [] and world.ci_calls == [(PR, 45)] and len(world.posts) == 1


def test_a_failed_post_is_retried_with_the_same_body_and_no_review(ctx, world):
    write_state(ctx, world, "comment", body="saved body")
    ctx.gh.fails.add("pr comment")
    run_step(ctx)
    assert state_file(ctx).exists()
    ctx.gh.fails.clear()
    run_step(ctx)
    assert world.posts == ["saved body"] and world.reviews == [] and world.ci_calls == [] and not state_file(ctx).exists()


def test_a_comment_already_present_is_not_posted_again(ctx, world):
    write_state(ctx, world, "comment", body="saved body")
    world.comments.append({"id": 9, "user": {"login": "owner"}, "body": "saved body"})
    run_step(ctx)
    assert world.posts == [] and not state_file(ctx).exists()


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_a_closed_or_merged_pr_loses_its_state_file_and_nothing_else_happens(ctx, world, state):
    write_state(ctx, world, "comment", body="saved body")
    world.state = state
    run_step(ctx)
    assert not state_file(ctx).exists() and world.posts == [] and world.fixes == [] and world.reviews == []


def test_a_saved_state_is_resumed_whatever_the_labels_say(ctx, world):
    write_state(ctx, world, "comment", body="saved body")
    world.labels, world.merge_state = [], "CLEAN"
    ctx.gh.answers["pr list"] = []
    run_step(ctx)
    assert world.posts == ["saved body"]
