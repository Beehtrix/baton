"""baton.tick and baton.dev: the tick's order, the item boundary and the dev run, around
a real git clone, a fake `gh` and stubs for the agent runs. Ported from tests/cooldown.sh (the
production item boundary) and the control flow of python -m baton."""
from conftest import fake_agent_run, no_issue_parent, open_issue_response, runner_log
import fcntl
import hashlib
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from baton import agents, dev, fix, git_retry, merge, review, spec, tick
from baton import common
from baton.common import Deferred
from conftest import issue_snapshot_pages, sh

REAL_VERDICT_PLAN = spec.verdict_plan   # the devrun fixture stubs it

BIN = Path(__file__).resolve().parents[1] / "bin"
LOGIN = r"^grok$"
DONE = {"rc": 0, "status": "success", "outcome": "RESULT: ready", "reply": "done\nRESULT: ready", "model": "gpt-x", "defer": ""}
REAL_VERIFY = fix.Runner.verify


VERIFY_HEAD = "api repos/owner/app/issues?state=open&labels=needs-verify"


class FakeGH:
    """`gh` answers by its first two words; every call is kept."""

    def __init__(self):
        self.calls, self.answers, self.fails = [], {}, set()

    def __call__(self, *args, input=None, **kwargs):
        # Spec/review writes may call this as `gh(..., reconcile=...)`; ignore write helpers.
        self.calls.append(list(args))
        graphql = args[:2] == ("api", "graphql")
        head = "issue view" if graphql else " ".join(args[:2])
        if head in self.fails:
            return subprocess.CompletedProcess(args, 1, "", "boom")
        if args[0] == "api" and args[1].endswith("/parent") and head not in self.answers:
            return no_issue_parent(args)
        answer = self.answers.get(head, "[]" if list(args[1:2]) == ["list"] else "")
        if head == "issue view" and head not in self.answers and not graphql:
            answer = open_issue_response()
        if head.startswith(VERIFY_HEAD) and head not in self.answers:
            answer = "[[]]"   # an empty needs-verify queue, as `--paginate --slurp` returns it
        if args[0] == "api" and "/sub_issues?" in args[1] and head not in self.answers:
            answer = "[[]]"   # no sub-issues unless a test says otherwise
        if args[0] == "api" and "/dependencies/blocked_by?" in args[1] and head not in self.answers:
            answer = "[[]]"   # no blockers unless a test says otherwise
        if callable(answer):
            issue = next(arg.removeprefix("issue=") for arg in args if arg.startswith("issue=")) if graphql else None
            answer = answer(("issue", "view", issue, "--json", "title,body,comments") if graphql else args)
        if head == "issue view" and not graphql and args[-1] == "labels,state" and isinstance(answer, dict):
            answer = {**open_issue_response(), **answer}
        if graphql and (
                "issue view" not in self.answers or isinstance(answer, dict) and "comments" not in answer):
            answer = {"title": "Issue", "body": "Body", **(answer if isinstance(answer, dict) else {}), "comments": [
                {"author": {"login": "owner"}, "body": "<!-- baton-verdict: accept -->\nPlan"}
            ]}
        if graphql and isinstance(answer, dict) and "comments" in answer:
            answer = issue_snapshot_pages(answer)
        if isinstance(answer, subprocess.CompletedProcess):
            return answer
        if not isinstance(answer, str):
            answer = json.dumps(answer)
        return subprocess.CompletedProcess(args, 0, answer, "")

    def ran(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


@pytest.fixture
def env(worktree, tmp_path, monkeypatch):
    return make_env(worktree, tmp_path, monkeypatch)


def make_env(worktree, tmp_path, monkeypatch):
    for name in ("state", "ctx", "logs"):
        (tmp_path / name).mkdir(exist_ok=True)
    values = {"STATE": str(tmp_path / "state"), "CTX": str(tmp_path / "ctx"), "LOGS": str(tmp_path / "logs"),
              "GH_REPO": "owner/app", "OWNER": "owner", "SELF_DIR": str(BIN), "VENDOR_POOL": "claude codex",
              "CURSOR_BRANCH_RE": "^cursor/", "CURSOR_LOGIN_RE": LOGIN, "WT_ROOT": str(tmp_path / "worktrees"),
              "REPO_DIR": str(worktree.repo), "HOME": str(tmp_path / "home"), "CROSS_REVIEW": "1",
              "CHAIN_MAX": "2"}
    monkeypatch.setenv("HOME", values["HOME"])   # no telegram.env: no network
    monkeypatch.setenv("LOGS", values["LOGS"])
    monkeypatch.setenv("GH_REPO", values["GH_REPO"])
    return values


@pytest.fixture
def ctx(env, worktree, monkeypatch):
    return make_ctx(env, worktree, monkeypatch)


def make_ctx(env, worktree, monkeypatch):
    fake = FakeGH()
    monkeypatch.setattr(tick.pr_helpers, "gh", fake)   # the one module every baton module shares
    monkeypatch.setattr(tick.merge, "remove_worktree", lambda repo, wt: fake.calls.append(["remove-worktree", str(wt)]) or True)
    monkeypatch.setattr(tick.Tick, "sweep", lambda self, n: fake.calls.append(["sweep", str(n)]))
    state = SimpleNamespace(env=env, gh=fake, loops=[], execs=[], repo=worktree.repo)

    def make(*argv, **extra):
        t = tick.Tick({**env, **extra}, argv, run_sh="python -m baton")
        t.exec = lambda path, args: state.execs.append((path, args))
        return t
    state.make = make
    state.path = lambda name: Path(env["STATE"], name)
    state.log = lambda: runner_log(env["LOGS"])
    monkeypatch.setattr(tick.Tick, "review_loop", lambda self, *args, **kw: state.loops.append((args, kw)) or 0)
    return state


def checkpoint(state, pr="11", feedback="", **values):
    from baton import checkpoint as cp
    if feedback:
        values.update(reviewed_head=values["fix_head"], base_branch="main", reviewed_issue=values["ISSUE"],
                      verdict_round=1, verdict_digest=hashlib.sha256(feedback.encode()).hexdigest())
    cp.write(state.path(f"review-pending-{pr}"), {"pr": pr, "wt": "/wt", "note": "n", "fixer": "grok",
                                                "reviewer": "codex", "round": 1, "step": "review", "fix_head": "",
                                                "ISSUE": "", **values})


# --- arguments, pause, lock ---------------------------------------------------------------------------------
@pytest.mark.parametrize("argv", [("pr",), ("review",)])
def test_pr_and_review_need_a_number(ctx, argv, capsys):
    with pytest.raises(tick.Stop) as stop:
        ctx.make(*argv)
    assert stop.value.rc == 1 and f"python -m baton {argv[0]} <number>" in capsys.readouterr().err


def test_a_paused_runner_does_nothing_unless_a_target_is_given(ctx):
    assert ctx.make(PAUSED="1").run() == 0
    assert "paused" in ctx.log()
    assert not ctx.gh.calls


def test_a_second_tick_waits_for_the_lock(ctx):
    lock = ctx.path("repos/owner/app/lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert ctx.make().run() == 0
    assert "busy (another tick holds the lock)" in ctx.log()
    assert not ctx.gh.calls


def test_the_legacy_cooldown_upgrade_holds_the_shared_state_lock(ctx, monkeypatch):
    """A cooldown writer must not land between the check and the rename, which would overwrite it (#276)."""
    ctx.path("cooldown-until").write_text("123\n")
    locked, rename = [], Path.rename

    def probe(path, target):
        if path.name == "cooldown-until":
            lock = ctx.path("quota-locks") / "shared-state"
            lock.parent.mkdir(exist_ok=True)
            with lock.open("a") as file:
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked.append(False)
                except BlockingIOError:
                    locked.append(True)
        return rename(path, target)
    monkeypatch.setattr(Path, "rename", probe)
    assert ctx.make().run() == 0
    assert locked == [True]
    assert ctx.path("claude-cooldown-until").read_text() == "123\n"


# --- Grok's verdicts --------------------------------------------------------------------------------
@pytest.mark.parametrize("login, body", [("grok", "<!-- baton-verdict: reject -->"),
                                          ("owner", "<!-- baton-verdict: accept by=grok -->")])
def test_a_grok_verdict_leaves_the_labels_of_a_found_issue_alone(ctx, login, body):
    ctx.gh.answers["issue list"] = [{"number": 1, "author": {"login": "owner"},
                                     "labels": [{"name": "claude-found"}, {"name": "needs-triage"}],
                                     "comments": [{"author": {"login": login}, "body": body}]}]
    ctx.make().work()
    assert ctx.gh.ran("issue", "edit") == []


# --- the item boundary ---------------------------------------------------------------------------------
def test_a_deferred_item_yields_and_the_tick_goes_on(ctx, monkeypatch):
    """A paused Codex review must not hold up the rest of the tick (cooldown.sh)."""
    checkpoint(ctx)
    monkeypatch.setattr(tick.Tick, "review_loop", lambda self, *a, **k: (_ for _ in ()).throw(Deferred("codex", "cooldown until epoch 1999999999")))
    ctx.gh.answers["pr view"] = "OPEN\n"
    assert ctx.make().run() == 0
    assert ctx.path("review-pending-11").exists()     # the checkpoint survives a deferral
    assert "DEFERRED: codex cooldown until epoch 1999999999" in ctx.log()


def test_a_manual_review_returns_the_deferral(ctx, capsys, monkeypatch):
    checkpoint(ctx)
    monkeypatch.setattr(tick.Tick, "review_loop", lambda self, *a, **k: (_ for _ in ()).throw(Deferred("codex", "cooldown until epoch 1999999999")))
    ctx.gh.answers["pr view"] = "OPEN\n"
    assert ctx.make("review", "11").run() == 75
    assert "codex cooldown" in capsys.readouterr().err
    assert ctx.path("review-pending-11").exists()


def test_a_failed_item_ends_the_tick_and_drops_its_markers(ctx):
    ctx.path("spec-paused-5").write_text("x")
    t = ctx.make()

    def body():
        t.active["spec"] = "5"
        return 1
    assert t.after_item(t.item(body)) == 1
    assert not ctx.path("spec-paused-5").exists()


def test_a_deferral_keeps_the_markers_and_releases_the_issue(ctx):
    ctx.path("spec-paused-5").write_text("x")
    t = ctx.make()

    def body():
        t.active["spec"] = t.active["issue"] = "5"
        raise Deferred("claude", "cooldown")
    assert t.item(body) == 75
    assert ctx.path("spec-paused-5").exists()
    assert ctx.gh.ran("issue", "edit", "5", "-R", "owner/app", "--remove-label", "agent-wip")


def test_an_item_that_crashes_is_a_failure_not_a_traceback(ctx):
    t = ctx.make()
    assert t.item(lambda: 1 / 0) == 1
    assert "item failed: ZeroDivisionError" in ctx.log()


def test_the_telemetry_item_file_lives_for_one_item(ctx):
    t = ctx.make()
    seen = []
    t.item(lambda: seen.append(Path(t.env.runtime.telemetry_item)))
    assert seen and not seen[0].exists() and not t.env.runtime.telemetry_item


# --- chain_next -----------------------------------------------------------------------------------------
def test_a_merged_slice_starts_the_next_pass(ctx):
    ctx.path("chain-next").touch()
    t = ctx.make()
    assert t.after_item(80) == 0
    assert ctx.execs and ctx.execs[0][1][-2:] == ["--chain", "1"]
    assert not ctx.path("chain-next").exists() and "chain: a slice merged" in ctx.log()


def test_the_chain_is_bounded(ctx):
    ctx.path("chain-next").touch()
    assert ctx.make(BATON_CHAIN="2").after_item(80) == 0
    assert not ctx.execs and "chain: 2 passes in a row" in ctx.log()


def test_a_manual_run_never_chains(ctx):
    ctx.path("chain-next").touch()
    assert ctx.make("review", "11").after_item(80) == 0
    assert not ctx.execs


# --- cleanup --------------------------------------------------------------------------------------------
def test_finished_worktrees_are_cleaned_up(ctx):
    root = Path(ctx.env["WT_ROOT"])
    for name in ("agent-6", "agent-5", "cursor-7", "cursor-8", "spec-9", "pr-10"):
        (root / name).mkdir(parents=True)
    ctx.gh.answers["issue view"] = lambda a: "CLOSED\n" if a[2] in ("6", "7", "9") else "OPEN\n"
    ctx.gh.answers["pr view"] = "MERGED\n"
    ctx.make().cleanup()
    removed = [c[1] for c in ctx.gh.ran("remove-worktree")]
    assert removed == [str(root / "agent-6"), str(root / "cursor-7"), str(root / "spec-9"), str(root / "pr-10")]
    assert ["sweep", "7"] in ctx.gh.calls and ["sweep", "10"] in ctx.gh.calls
    assert ctx.gh.ran("issue", "edit", "7", "-R", "owner/app", "--remove-label", "agent-wip")
    log = ctx.log()
    assert "cleaned up agent worktree for closed #7" in log and "cleaned up agent worktree for closed #6" in log and "cleaned up spec worktree for closed #9" in log
    assert "cleaned up worktree for MERGED PR #10" in log


def test_cleanup_removes_a_leftover_closing_check_worktree_and_keeps_an_open_issue_worktree(ctx, monkeypatch):
    root = Path(ctx.env["WT_ROOT"])
    for name in ("closing-7", "agent-8"):
        (root / name).mkdir(parents=True)
    ctx.gh.answers["issue view"] = "OPEN\n"
    git = []
    monkeypatch.setattr(tick.closing_check.git_retry, "run",
                        lambda cmd, **kw: git.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    ctx.make().cleanup()
    assert [c[-1] for c in git if c[3:5] == ["worktree", "remove"]] == [str(root / "closing-7")]
    assert all("--force" in c for c in git)
    assert ctx.gh.ran("remove-worktree") == []   # the open issue's worktree is not removed by the issue path either


# --- pending reviews ------------------------------------------------------------------------------------
def test_a_pending_review_resumes_from_its_checkpoint(ctx):
    checkpoint(ctx, ISSUE="42")
    ctx.gh.answers["pr view"] = "OPEN\n"
    assert ctx.make().run() == 0
    (args, kw), = ctx.loops
    assert args == ("11", "/wt", "n", "grok", "codex") and kw == {"issue": "42"}


@pytest.fixture
def granted_round(ctx, monkeypatch):
    """A spent advisor extra round for PR #11 and for the spec of issue #9; the next ask is a new call."""
    from baton import advisor
    from baton.config import Advisor
    calls = []
    monkeypatch.setenv(advisor.KEY, "sk-" + "t" * 24)
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="live"))
    monkeypatch.setattr(advisor, "call_deepseek", lambda *a, **k: (
        calls.append(a) or {"action": "extra_round", "reason": "fixable", "evidence": []}, {}))
    tick_env = ctx.make().env

    def ask(point, item, snapshot):
        return advisor.advise(tick_env, point, item, snapshot, ("extra_round",), revalidate=lambda: True)
    assert ask("review_limit", 11, "first").extra_round and ask("spec_limit", 9, "first").extra_round
    assert not ask("review_limit", 11, "second").called
    return SimpleNamespace(calls=calls, ask=ask, env=tick_env, advisor=advisor)


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_a_pending_review_of_a_closed_pr_ends_its_advisor_episode(ctx, granted_round, state):
    checkpoint(ctx)
    ctx.gh.answers["pr view"] = f"{state}\n"
    ctx.make().pending_reviews()
    assert [r["result"] for r in granted_round.advisor.read_records(granted_round.env) if r["kind"] == "outcome"
            ] == [state.lower()]
    # Reopened: a new episode may ask once more.
    assert granted_round.ask("review_limit", 11, "after the reopen").extra_round and len(granted_round.calls) == 3


def test_cleanup_ends_a_closed_prs_episode_with_no_pr_worktree(ctx, granted_round):
    """#156 review: a PR reviewed in its issue's worktree (no pr-N dir, checkpoint dropped by the
    pass) still gets its spent grant released when it closes while the issue stays open."""
    ctx.gh.answers["pr view"] = "CLOSED\n"
    ctx.gh.answers["issue view"] = "OPEN\n"
    ctx.make().cleanup()
    assert not granted_round.advisor.granted(granted_round.env, "review_limit", 11)
    assert granted_round.ask("review_limit", 11, "after the reopen").extra_round and len(granted_round.calls) == 3


def test_closing_an_issue_ends_its_spec_episode(ctx, granted_round):
    (Path(ctx.env["WT_ROOT"]) / "spec-9").mkdir(parents=True)
    ctx.gh.answers["issue view"] = "CLOSED\n"
    ctx.make().cleanup()
    assert not granted_round.advisor.granted(granted_round.env, "spec_limit", 9)
    assert granted_round.ask("spec_limit", 9, "after the reopen").extra_round and len(granted_round.calls) == 3


def test_a_pending_review_of_a_merged_pr_is_dropped(ctx):
    checkpoint(ctx)
    ctx.gh.answers["pr view"] = "MERGED\n"
    ctx.make().pending_reviews()
    assert not ctx.path("review-pending-11").exists() and not ctx.loops


def test_a_manual_target_skips_other_pending_reviews(ctx):
    checkpoint(ctx, pr="11")
    ctx.gh.answers["pr view"] = "OPEN\n"
    ctx.make("review", "12").pending_reviews()
    assert not ctx.loops
    ctx.make("5").pending_reviews()
    assert not ctx.loops


# --- agent-review ---------------------------------------------------------------------------------------
def pr_json(branch="feature/x", login="owner", body="Fixes the thing.\n\nRefs #5"):
    return {"headRefName": branch, "author": {"login": login}, "isCrossRepository": False, "state": "OPEN", "isDraft": False,
            "body": body}


def test_the_lowest_labelled_pr_is_reviewed_in_a_worktree(ctx, worktree):
    ctx.gh.answers["pr list"] = [{"number": 9}, {"number": 4}]
    ctx.gh.answers["pr view"] = pr_json(branch=worktree.branch)
    sh(worktree.repo, "git", "worktree", "remove", "--force", str(worktree.wt))
    assert ctx.make().pick_review() == 0
    (args, kw), = ctx.loops
    assert args[0] == "4" and args[1] == str(Path(ctx.env["WT_ROOT"], "pr-4")) and args[3:] == ("agent", "pool")
    assert tick.AGENT_BRANCH_REVIEW_NOTE == args[2] and "Grok" not in args[2]
    assert ctx.gh.ran("pr", "edit", "4", "-R", "owner/app", "--remove-label", "agent-review")
    assert "PR #4: independent review resumes" in ctx.log()


def test_a_pr_authored_by_grok_is_not_taken(ctx):
    ctx.gh.answers["pr list"] = [{"number": 4}]
    ctx.gh.answers["pr view"] = pr_json(branch="cursor/issue-5", login="grok")
    assert ctx.make().pick_review() == 0
    assert not ctx.loops and "PR #4: not taken for review" in ctx.log()


def test_an_untrusted_pr_is_not_taken(ctx):
    ctx.gh.answers["pr list"] = [{"number": 4}]
    ctx.gh.answers["pr view"] = pr_json(login="stranger")
    assert ctx.make().pick_review() == 0
    assert not ctx.loops and "PR #4: not taken for review" in ctx.log()


def test_the_owners_pr_review_note_names_the_issue(ctx, worktree):
    branch = "feature/x"
    sh(worktree.repo, "git", "push", "-q", "origin", f"origin/main:refs/heads/{branch}")
    sh(worktree.repo, "git", "fetch", "-q", "origin")
    ctx.gh.answers["pr view"] = pr_json(branch=branch)
    ctx.make("review", "4").pick_review()
    (args, kw), = ctx.loops
    assert "and issue #5 give the problem" in args[2] and kw == {"issue": "5"}


def test_a_pr_on_a_non_agent_branch_takes_its_issue_from_the_closing_reference(ctx, worktree):
    branch = "feat/715-article-pick"
    sh(worktree.repo, "git", "push", "-q", "origin", f"origin/main:refs/heads/{branch}")
    sh(worktree.repo, "git", "fetch", "-q", "origin")
    ctx.gh.answers["pr view"] = {**pr_json(branch=branch, body="Picks the article. Closes #715 and #716."),
                                 "closingIssuesReferences": [
                                     {"number": 5, "repository": {"name": "other", "owner": {"login": "owner"}}},
                                     {"number": 715, "repository": {"name": "APP", "owner": {"login": "Owner"}}},
                                     {"number": 716, "repository": {"name": "app", "owner": {"login": "owner"}}}]}
    ctx.make("review", "746").pick_review()
    (args, kw), = ctx.loops
    assert "and issue #715 give the problem" in args[2] and kw == {"issue": "715"}


def test_foreign_or_unidentified_closing_references_are_not_used(ctx, worktree):
    branch = "feat/foreign-issue"
    sh(worktree.repo, "git", "push", "-q", "origin", f"origin/main:refs/heads/{branch}")
    sh(worktree.repo, "git", "fetch", "-q", "origin")
    ctx.gh.answers["pr view"] = {**pr_json(branch=branch, body="A tweak."),
                                 "closingIssuesReferences": [
                                     {"number": 5, "repository": {"name": "other", "owner": {"login": "owner"}}},
                                     {"number": 6}]}
    ctx.make("review", "746").pick_review()
    (args, kw), = ctx.loops
    assert "issue #" not in args[2] and kw == {"issue": ""}


def test_a_pr_with_no_linked_issue_is_reviewed_without_one(ctx, worktree):
    branch = "feat/no-issue"
    sh(worktree.repo, "git", "push", "-q", "origin", f"origin/main:refs/heads/{branch}")
    sh(worktree.repo, "git", "fetch", "-q", "origin")
    ctx.gh.answers["pr view"] = {**pr_json(branch=branch, body="Just a tweak."), "closingIssuesReferences": []}
    ctx.make("review", "746").pick_review()
    (args, kw), = ctx.loops
    assert "issue #" not in args[2] and kw == {"issue": ""}


def test_review_is_skipped_when_an_issue_or_pr_is_forced(ctx):
    assert ctx.make("5").pick_review() is None and ctx.make("pr", "5").pick_review() is None
    assert not ctx.gh.calls


def test_review_read_failure_then_hold_keeps_the_trigger(ctx, worktree):
    ctx.gh.answers["pr list"] = [{"number": 4}]
    ctx.gh.fails.add("pr view")
    assert ctx.make().pick_review() is None
    ctx.gh.fails.remove("pr view")
    ctx.gh.answers["pr view"] = pr_json(branch=worktree.branch)
    ctx.gh.answers["issue view"] = issue(297, labels=["owner-action"])
    assert ctx.make().pick_review() is None
    assert not ctx.loops and not ctx.gh.ran("pr", "edit")
    assert "carries owner-action" in ctx.log()
    ctx.gh.answers["issue view"] = issue(297)
    assert ctx.make().pick_review() == 0
    assert ctx.loops[0][0][0] == "4"


@pytest.mark.parametrize("markers", [(5, 6), (5,)])
def test_review_rejects_invalid_task_relation(ctx, worktree, markers):
    body = "\n".join(f"<!-- baton-task issue={n} completion=complete -->" for n in markers)
    ctx.gh.answers["pr view"] = pr_json(branch=worktree.branch, body=body)
    assert ctx.make("review", "4").pick_review() == 0
    assert not ctx.loops and "PR #4: not taken for review" in ctx.log()
    assert ctx.gh.ran("pr", "edit", "4", "-R", "owner/app", "--remove-label", "agent-review")


# --- agent-fix ------------------------------------------------------------------------------------------
def fix_ctx(ctx, worktree, monkeypatch, feedback="please rename", fixer="codex"):
    ctx.gh.answers["pr list"] = [{"number": 20, "headRefName": "cursor/issue-297"}, {"number": 3, "headRefName": "feature/x"}]
    ctx.gh.answers["pr view"] = lambda a: "cursor/issue-297" if "headRefName" in a[-1] else json.dumps(
        {"headRefName": "cursor/issue-297", "author": {"login": "grok"}}) if False else "cursor/issue-297"
    monkeypatch.setattr(tick.review, "human_feedback",
                        lambda repo, owner, pr: review.HumanFeedback(owner=feedback, findings=""))
    monkeypatch.setattr(tick.vendors, "seed_authors", lambda *args: 0)
    monkeypatch.setattr(tick.vendors, "seed_contrib", lambda *args: ["abc1234"])
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, *a, **k: fixer)
    monkeypatch.setattr(tick.Tick, "fix_pr", lambda self, *a, **k: ctx.loops.append(("fix", a, k)) or 0)


def test_an_agent_fix_label_runs_the_fix_then_the_review(ctx, worktree, monkeypatch):
    fix_ctx(ctx, worktree, monkeypatch)
    assert ctx.make().pick_fix() == 0
    kinds = [x[0] if x[0] == "fix" else "review" for x in ctx.loops]
    assert kinds == ["fix", "review"]
    fixed = ctx.loops[0]
    assert fixed[1][:5] == ("20", str(worktree.wt), "codex", "owner (the repository owner)", "please rename")
    args, kw = ctx.loops[1]
    assert args[0] == "20" and args[3:] == ("agent", "pool", "codex", "297") and "<feedback>\nplease rename\n</feedback>" in args[2]
    assert len(ctx.gh.ran("pr", "edit", "20", "-R", "owner/app", "--remove-label", "agent-fix")) == 1
    assert "PR #20: commit abc1234 has no known vendor; not counted" in ctx.log()


@pytest.mark.parametrize("resume", [False, True])
def test_fix_restore_failure_retires_the_launch_and_hands_off_once(ctx, worktree, failed_restore, monkeypatch, resume):
    from baton.common import Resume

    real_fix = tick.Tick.fix_pr
    fix_ctx(ctx, worktree, monkeypatch, fixer="claude")
    monkeypatch.setattr(tick.Tick, "fix_pr", real_fix)
    monkeypatch.setattr(tick.fix_interrupt.time, "sleep", lambda _: None)
    record = ctx.path("fix-interrupted-20.json")
    labels = {"agent-fix"}
    seen = _watch_handoffs(monkeypatch)
    requests = []
    ctx.gh.answers["pr list"] = lambda args: (
        [{"number": 20, "headRefName": worktree.branch}] if "agent-fix" in args and "agent-fix" in labels else [])
    ctx.gh.answers["api repos/owner/app/issues/20/comments"] = "[[]]"

    def run(req, real):
        requests.append(req)
        assert record.exists()
        if resume and len(requests) == 1:
            return agents.RunResult(status="failure", rc=1, outcome="RESULT: failed no result", reply="",
                                    usage="", log=str(req.log), model="m", cooldown_until=None,
                                    summary="", killed=False, no_result_line=True, resume=Resume("session", "m"))
        assert bool(req.resume) == resume
        (req.cwd / "fix.txt").write_text("fix\n")
        sh(req.cwd, "git", "add", "fix.txt")
        sh(req.cwd, "git", "commit", "-qm", "fix")
        failed_restore.armed = True
        return agents.RunResult(status="success", rc=0, outcome="RESULT: fixed", reply="",
                                usage="", log=str(req.log), model="m", cooldown_until=None, summary="", killed=False)

    def edit(args):
        if "ready-for-human" in args:
            assert not record.exists()
            labels.remove("agent-fix")
        return ""

    fake_agent_run(monkeypatch, run)
    ctx.gh.answers["pr edit"] = edit
    ctx.make("pr", "20").run()
    assert failed_restore.detected and not failed_restore.git
    assert _reasons(seen) == ["run_restore_failed"] and len(requests) == 1 + resume
    assert not ctx.path("pr-20-author-models").exists() and not ctx.loops
    comment, = ctx.gh.ran("pr", "comment", "20")
    assert failed_restore.check in body_of(comment)
    failed_restore.detected = False
    notices, edits = seen["notices"].copy(), ctx.gh.ran("pr", "edit")
    ctx.make().run()
    assert seen["notices"] == notices and ctx.gh.ran("pr", "edit") == edits
    assert ctx.gh.ran("pr", "comment") == [comment] and len(requests) == 1 + resume


def saved_fix_push(worktree):
    return {"commit": "d" * 40, "branch": "cursor/issue-297", "ref": "HEAD", "remote": "e" * 40,
            "upstream": False, "wt": str(worktree.wt), "issue": "297", "pr": "20", "next": "done",
            "outcome": "", "handoff_reason": "", "description_rc": 0, "description_reason": "",
            "who": "", "fixer": "claude", "clear_cursor": False, "feedback": "f" * 64,
            "caller": "standalone", "ci_head": ""}


def test_a_waiting_fix_push_resumes_with_its_saved_fixer_before_feedback_or_notice(ctx, worktree, monkeypatch):
    from baton import handoff
    fix_ctx(ctx, worktree, monkeypatch)
    t = ctx.make()
    assert handoff.prepare_retry(t.env, "297", handoff.FIX_PUSH, "20", saved_fix_push(worktree))
    Path(t.env.config.paths.state, "fix-push-waiting-20").write_text("1")
    Path(t.env.config.paths.state, "owner-fix-feedback-20").write_text("please rename")
    forbidden = lambda *a, **k: pytest.fail("read, notified or chose a vendor before the push was due")
    monkeypatch.setattr(tick.review, "human_feedback", forbidden)
    monkeypatch.setattr(tick.vendors, "seed_authors", forbidden)
    monkeypatch.setattr(tick.Tick, "pick_vendor", forbidden)
    monkeypatch.setattr(tick.Tick, "notify", forbidden)
    assert t.pick_fix() == 0
    assert ctx.loops[0][0] == "fix" and ctx.loops[0][1][2] == "claude"


@pytest.mark.parametrize("scenario", ["push", "metadata", "fallback"])
def test_held_saved_fix_resumes_after_release(ctx, worktree, monkeypatch, scenario):
    from baton import handoff, recovery

    fix_ctx(ctx, worktree, monkeypatch)
    t = ctx.make()
    episode = "297" if scenario == "push" else "20"
    issue_number = "20" if scenario == "metadata" else "297"
    if scenario == "push":
        reason, binding = handoff.FIX_PUSH, saved_fix_push(worktree)
        ctx.path("fix-push-waiting-20").write_text(episode)
    else:
        reason = handoff.FIX_CHECKS
        binding = {"pr": "20", "issue": episode if scenario == "metadata" else "",
                   "starting": "original", "intended": "updated", "head": "a" * 40,
                   "feedback": "", "description_rc": 0, "description_reason": "", "clear_cursor": False,
                   "who": "", "fixer": "claude", "consume": False, "wt": str(worktree.wt)}
    assert handoff.prepare_retry(t.env, episode, reason, "20", binding)
    ctx.path("owner-fix-feedback-20").write_text("keep this feedback")
    ctx.path("claude-fix-base-20").write_text("saved work")
    ctx.path("slot-deferred-20").write_text("saved slot loan")
    ctx.gh.answers["pr view"] = pr_json(branch=worktree.branch)
    ctx.gh.answers["issue view"] = lambda args: issue(args[2], labels=["owner-action"] if args[2] == issue_number else [])
    monkeypatch.setattr(recovery, "request", lambda *a, **k: pytest.fail("unexpected recovery dispatch"))
    paths = {path: path.read_bytes() for path in t.state.iterdir() if path.is_file()}
    assert t.pick_fix() is None
    assert t.active.get("pr", "") == "" and not ctx.loops and not ctx.gh.ran("pr", "edit")
    assert {path: path.read_bytes() for path in paths} == paths
    ctx.gh.answers.pop("issue view")
    assert ctx.make().pick_fix() == 0
    assert ctx.loops[0][1][2:5] == ("claude", "owner (the repository owner)", "keep this feedback")
    assert ctx.loops[1][0][0] == "20"


@pytest.mark.parametrize("blocked", ["held", "issue-lookup-failed"])
@pytest.mark.parametrize("next_saved", [False, True], ids=["labelled", "saved"])
def test_fix_queue_skips_blocked_saved_continuation(ctx, worktree, monkeypatch, blocked, next_saved):
    from baton import handoff

    fix_ctx(ctx, worktree, monkeypatch)
    t = ctx.make()
    if blocked == "held":
        episode, saved_issue = "298", "298"
        ctx.gh.answers["issue view"] = lambda args: issue(args[2], labels=["owner-action"] if args[2] == "298" else [])
    else:
        episode, saved_issue = "19", ""
        view = ctx.gh.answers["pr view"]
        ctx.gh.answers["pr view"] = lambda args: None if args[2] == "19" else view(args)
    first = dict(saved_fix_push(worktree), pr="19", issue=saved_issue, branch="cursor/issue-298")
    assert handoff.prepare_retry(t.env, episode, handoff.FIX_PUSH, "19", first)
    if next_saved:
        assert handoff.prepare_retry(t.env, "297", handoff.FIX_PUSH, "20", saved_fix_push(worktree))

    assert t.pick_fix() == 0
    assert [args[0] for kind, args, *_ in ctx.loops if kind == "fix"] == ["20"]
    assert not ctx.gh.ran("pr", "edit", "19")
    assert handoff.load_retry(t.env, episode, handoff.FIX_PUSH, "19")["continuation"] == first


def test_an_agent_fix_review_excludes_every_attempt_author(ctx, worktree, monkeypatch):
    from types import SimpleNamespace

    fix_ctx(ctx, worktree, monkeypatch, fixer="claude")

    def fixed(self, *args, **kwargs):
        self.fix_runner = SimpleNamespace(last_fixer="codex", attempt_authors=["claude", "codex"])
        return 0

    monkeypatch.setattr(tick.Tick, "fix_pr", fixed)
    assert ctx.make().pick_fix() == 0
    args, _ = ctx.loops[0]
    assert args[2].startswith("codex just addressed")
    assert set(args[5].split()) == {"claude", "codex"}


def test_an_agent_fix_picks_and_fixes_on_one_read_of_the_tier(ctx, worktree, monkeypatch):
    from dataclasses import replace
    from baton import tiers
    real_fix_pr, seen = tick.Tick.fix_pr, []
    fix_ctx(ctx, worktree, monkeypatch)

    def pick(self, *args, env=None, **kwargs):
        seen.append(tiers.step(env or self.env, "fix", "297", "20"))
        tiers.write(self.env, "297", {"fix": "light"})   # a record that changes after the step read it
        return "codex"

    monkeypatch.setattr(tick.Tick, "pick_vendor", pick)
    monkeypatch.setattr(tick.Tick, "fix_pr", real_fix_pr)
    monkeypatch.setattr(tick.fix, "fix_pr",
                        lambda runner, *a, **k: seen.append(tiers.step(runner.env, "fix", "297", "20")) or 1)
    t = ctx.make()
    t.env = replace(t.env, config=replace(t.env.config, models=replace(t.env.config.models, tier_mode="live")))
    tiers.write(t.env, "297", {"fix": "heavy"})
    assert t.pick_fix() == 0
    assert seen == ["heavy", "heavy"]


def test_no_feedback_means_nothing_to_fix(ctx, worktree, monkeypatch):
    fix_ctx(ctx, worktree, monkeypatch, feedback=" \n")
    assert ctx.make().pick_fix() == 0
    assert not ctx.loops and "PR #20: nothing to fix" in ctx.log()
    assert ctx.gh.ran("pr", "edit", "20", "-R", "owner/app", "--remove-label", "agent-fix")


def test_a_failed_fix_hands_back_without_a_review(ctx, worktree, monkeypatch):
    fix_ctx(ctx, worktree, monkeypatch)
    monkeypatch.setattr(tick.Tick, "fix_pr", lambda self, *a, **k: 1)
    assert ctx.make().pick_fix() == 0
    assert not ctx.loops and ctx.gh.ran("pr", "edit", "20", "-R", "owner/app", "--remove-label", "agent-fix")


def test_a_deferred_fix_keeps_the_label(ctx, worktree, monkeypatch):
    fix_ctx(ctx, worktree, monkeypatch)
    monkeypatch.setattr(tick.Tick, "fix_pr", lambda self, *a, **k: (_ for _ in ()).throw(Deferred("codex", "quota")))
    assert ctx.make().pick_fix() is None   # the tick goes on to other work
    assert not ctx.gh.ran("pr", "edit", "20", "-R", "owner/app", "--remove-label", "agent-fix")


def test_a_forced_pr_must_be_an_agent_branch(ctx, capsys):
    ctx.gh.answers["pr view"] = "feature/x\n"
    assert ctx.make("pr", "3").work() == 2
    assert "for the owner's own PR use python -m baton review N" in capsys.readouterr().err
    ctx.gh.answers["pr view"] = "cursor/issue-3\n"
    assert ctx.make("pr", "3").is_agent_branch("3")


@pytest.fixture(params=["review", "fix"])
def pr_queue(ctx, worktree, monkeypatch, request):
    kind = request.param
    if kind == "fix":
        fix_ctx(ctx, worktree, monkeypatch)
    branches = {"20": worktree.branch}
    ctx.gh.answers["pr list"] = lambda _: [dict(number=int(n), headRefName=b) for n, b in branches.items()]
    ctx.gh.answers["pr view"] = lambda args: (branches[args[2]] if "--jq" in args
                                             else pr_json(branches[args[2]]))

    def pick(*argv):
        return getattr(ctx.make(*argv), f"pick_{kind}")()

    def consumed():
        return [pr for _, _, pr, *rest in ctx.gh.ran("pr", "edit") if rest[-2:] == ["--remove-label", f"agent-{kind}"]]

    return SimpleNamespace(pick=pick, command="pr" if kind == "fix" else "review",
                           branches=branches, consumed=consumed)


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("scenario,held", [
    ("direct", True), ("nested", True), ("closed", False), ("closed-parent", False),
    ("closed-below-hold", True), ("issue-unreadable", True), ("ancestor-unreadable", True),
    ("parent-unreadable", True),
])
def test_pr_queue_checks_issue_ancestry(ctx, pr_queue, explicit, scenario, held):
    parent = "repos/owner/app/issues/{}/parent"
    for child, ancestor in [(297, 298), (298, 299)]:
        ctx.gh.answers[f"api {parent.format(child)}"] = {
            "number": ancestor, "repository_url": "https://api.github.com/repos/owner/app",
        }
    if scenario == "parent-unreadable":
        ctx.gh.fails.add(f"api {parent.format(297)}")
    labelled = {"direct": "297", "nested": "299", "closed": "297", "closed-parent": "298",
                "closed-below-hold": "299"}.get(scenario)
    closed = {"closed": "297", "closed-parent": "298", "closed-below-hold": "298"}.get(scenario)
    unreadable = {"issue-unreadable": "297", "ancestor-unreadable": "298"}.get(scenario)
    ctx.gh.answers["issue view"] = lambda args: None if args[2] == unreadable else {
        "state": "CLOSED" if args[2] == closed else "OPEN",
        "labels": [{"name": "owner-action"}] if args[2] == labelled or args[2] == closed else [],
    }
    assert pr_queue.pick(*((pr_queue.command, "20") if explicit else ())) == (None if held else 0)
    assert pr_queue.consumed() == ([] if held else ["20"])
    assert bool(ctx.loops) is not held


def test_pr_queue_skips_held_first_candidate_until_release(ctx, pr_queue, worktree):
    second = pr_queue.branches["21"] = "agent/issue-298"
    sh(worktree.repo, "git", "push", "-q", "origin", f"origin/main:refs/heads/{second}")
    sh(worktree.repo, "git", "branch", second, "origin/main")
    ctx.gh.answers["issue view"] = lambda args: issue(args[2], labels=["owner-action"] if args[2] == "297" else [])
    assert pr_queue.pick() == 0
    assert pr_queue.consumed() == ["21"] and ctx.loops[-1][0][0] == "21"
    ctx.gh.answers.pop("issue view")
    assert pr_queue.pick() == 0
    assert pr_queue.consumed() == ["21", "20"] and ctx.loops[-1][0][0] == "20"


@pytest.mark.parametrize("preflight", [True, False])
def test_explicit_fix_branch_read_failure_keeps_feedback(ctx, worktree, monkeypatch, capsys, preflight):
    fix_ctx(ctx, worktree, monkeypatch)
    saved = ctx.path("owner-fix-feedback-20")
    saved.write_text("keep this feedback")
    ctx.gh.fails.add("pr view")
    t = ctx.make("pr", "20")
    assert t.item(t.work if preflight else t.pick_fix) == 0
    assert not capsys.readouterr().err and t.active["pr"] == ""
    assert saved.read_text() == "keep this feedback" and not ctx.loops
    assert not ctx.gh.ran("pr", "edit", "20")
    ctx.gh.fails.remove("pr view")
    ctx.gh.answers["issue view"] = issue(297, labels=["owner-action"])
    assert ctx.make("pr", "20").work() is None
    assert saved.read_text() == "keep this feedback" and not ctx.loops
    assert not ctx.gh.ran("pr", "edit", "20") and "carries owner-action" in ctx.log()
    ctx.gh.answers.pop("issue view")
    assert ctx.make("pr", "20").work() == 0
    assert ctx.loops[0][1][4] == "keep this feedback"
    ctx.gh.answers["pr view"] = "agent/issue-3\n"
    assert ctx.make("pr", "3").is_agent_branch("3")


# --- the issue pick ----------------------------------------------------------------------------------------
def issue(n, login="owner", labels=(), milestone="Beta", blocked_by=()):
    return {"number": n, "author": {"login": login}, "labels": [{"name": x} for x in labels],
            "milestone": {"title": milestone} if milestone else None,
            "blockedBy": {"nodes": [{"number": b, "state": s} for b, s in blocked_by], "totalCount": len(blocked_by)}}


def issues(ctx, ready=(), found=(), open_prs=(), pending=0):
    def answer(args):
        if "agent-wip" in args:
            return [{"number": i} for i in range(pending)]
        return list(found) if "claude-found" in args else list(ready)
    ctx.gh.answers["issue list"] = answer
    ctx.gh.answers["pr list"] = [{"headRefName": b} for b in open_prs]
    for item in ready:
        label_history(ctx, item["number"], [label_event(1, "owner")])
        ctx.gh.answers[f"api repos/owner/app/issues/{item['number']}/sub_issues?per_page=100"] = [[]]


def label_event(event_id, actor, event="labeled", label="ready-for-agent"):
    return {"id": event_id, "event": event, "actor": {"login": actor}, "label": {"name": label}}


def label_history(ctx, number, events):
    ctx.gh.answers[f"api repos/owner/app/issues/{number}/events?per_page=100"] = [events]


def test_the_lowest_eligible_issue_is_picked(ctx, monkeypatch):
    issues(ctx, ready=[issue(30, labels=["ready-for-agent"]), issue(12, labels=["ready-for-agent"]),
                       issue(13, milestone="Later"), issue(14, login="stranger"), issue(15, labels=["agent-wip"]),
                       issue(16, labels=["needs-info"])])
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    assert ctx.make().next_issue() == "12"


def test_a_milestone_has_no_effect_on_the_tick_candidates(ctx):
    issues(ctx, ready=[issue(30), issue(13, milestone="Later"), issue(12, milestone=None)])
    assert ctx.make().candidates() == [12, 13, 30]


def test_a_maintainer_label_admits_an_external_issue(ctx, monkeypatch):
    issues(ctx, ready=[issue(7, login="contributor", labels=["ready-for-agent"])])
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    assert ctx.make().next_issue() == "7"


@pytest.mark.parametrize("author", ["contributor", "owner", "grok"])
def test_another_maintainers_label_cannot_authorize_work(ctx, author):
    issues(ctx, ready=[issue(7, login=author, labels=["ready-for-agent"])])
    label_history(ctx, 7, [label_event(1, "collaborator")])
    assert ctx.make().next_issue() == ""


@pytest.mark.parametrize("events, allowed", [
    ([], False),
    ([label_event(1, "owner"), label_event(2, "collaborator", "unlabeled"), label_event(3, "collaborator")], False),
    ([label_event(1, "collaborator"), label_event(2, "owner", "unlabeled"), label_event(3, "owner")], True),
    ([label_event(1, "owner"), label_event(2, "owner", "unlabeled")], False),
    ([label_event(1, "OWNER")], True),
    ([label_event(1, "owner"), label_event(2, "collaborator", label="bug")], True),
    ([label_event(1, "owner"), label_event(2, "")], False),
])
def test_only_the_current_owner_label_authorizes_work(ctx, events, allowed):
    label_history(ctx, 7, events)
    assert ctx.make().owner_ready(7) is allowed


def test_label_authorization_reads_every_page(ctx):
    key = "api repos/owner/app/issues/7/events?per_page=100"
    ctx.gh.answers[key] = [[label_event(1, "owner")], [label_event(2, "collaborator")]]
    assert not ctx.make().owner_ready(7)
    assert ctx.gh.calls[-1][-2:] == ["--paginate", "--slurp"]


@pytest.mark.parametrize("answer", ["", "not-json", {}, [[]], [[{"event": "labeled", "label": {"name": "ready-for-agent"}}]]])
def test_missing_or_malformed_label_history_never_authorizes(ctx, answer):
    ctx.gh.answers["api repos/owner/app/issues/7/events?per_page=100"] = answer
    assert not ctx.make().owner_ready(7)


def test_a_failed_label_read_never_authorizes(ctx):
    key = "api repos/owner/app/issues/7/events?per_page=100"
    label_history(ctx, 7, [label_event(1, "owner")])
    ctx.gh.fails.add(key)
    assert not ctx.make().owner_ready(7)


@pytest.mark.parametrize("author", ["contributor", "owner", "grok"])
def test_scanner_labels_alone_never_make_a_candidate(ctx, monkeypatch, author):
    issues(ctx, found=[issue(7, login=author, milestone=None,
                             labels=["claude-found", "needs-triage"])])
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    assert ctx.make().next_issue() == ""


@pytest.mark.parametrize("fix_marker, note_marker", [
    ("<!-- baton-fix by=claude -->", "<!-- baton-note by=claude -->"),
    ("<!-- baton-fix by=claude model=m-1 -->", "<!-- baton-note by=claude model=m-1 -->")], ids=["legacy", "extended"])
def test_recovery_bindings_ignore_runner_replies_in_either_marker_form(monkeypatch, fix_marker, note_marker):
    from baton import recovery

    monkeypatch.setattr(recovery, "issue_fingerprint", lambda wt, issue, base="": {
        "branch": "agent/issue-7", "clean": True, "local_head": "abc"})
    payload = {"title": "T", "body": "B", "comments": [{"body": "owner words"}]}
    with_note = {**payload, "comments": [*payload["comments"], {"body": f"{note_marker}\nstopped"}]}
    assert dev.issue_binding("/wt", "7", "agent/issue-7", with_note) == dev.issue_binding("/wt", "7", "agent/issue-7", payload)

    pr = {"labels": [], "headRefName": "b", "headRefOid": "h", "baseRefName": "main", "reviews": [],
          "comments": [{"body": "owner words"}]}
    monkeypatch.setattr(recovery, "pr_fingerprint", lambda *a, **k: {
        "clean": True, "branch": "b", "local_head": "l", "remote_head": "h", "base": "main"})
    monkeypatch.setattr(recovery, "pr_evidence", lambda data: "evidence")
    states = []
    for data in (pr, {**pr, "comments": [*pr["comments"], {"body": f"{fix_marker}\nfixed"}]}):
        monkeypatch.setattr(recovery, "open_pr_head", lambda number, seen, data=data: data)
        states.append(recovery.worker_state("/wt", 5))
    assert states[0].current["feedback"] == states[1].current["feedback"]


@pytest.mark.parametrize("force, bound", [("", False), ("8", False), ("7", True)])
def test_an_unlabelled_finding_is_bound_only_by_a_manual_run_on_it(ctx, monkeypatch, force, bound):
    """So a scheduled recovery retry of a finding without ready-for-agent does not run."""
    payload = {"labels": [{"name": "claude-found"}, {"name": "needs-triage"}]}
    monkeypatch.setattr(dev.spec, "read_issue", lambda env, issue, **kw: (payload, False))
    monkeypatch.setattr(dev, "issue_binding", lambda wt, issue, branch, fresh: "binding")
    t = ctx.make(*([force] if force else []))
    assert dev.live_issue_binding(t, t.env, "/wt", "7", "agent/issue-7") == ("binding" if bound else None)


@pytest.mark.parametrize("label", ["needs-info", "ready-for-human", "agent-wip"])
def test_an_external_issue_still_obeys_handoff_labels(ctx, label):
    issues(ctx, ready=[issue(7, login="contributor", labels=["ready-for-agent", label])])
    assert ctx.make().next_issue() == ""


@pytest.mark.parametrize("branch", ["agent/issue-12", "cursor/issue-12"])
def test_an_issue_with_a_pr_is_skipped(ctx, monkeypatch, branch):
    issues(ctx, ready=[issue(12), issue(13)], open_prs=[branch])
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    assert ctx.make().next_issue() == "13"


def test_new_work_waits_while_an_issue_awaits_review(ctx):
    issues(ctx, ready=[issue(12)], pending=1)
    ctx.gh.answers["pr list"] = [{"number": 30, "headRefName": "agent/issue-0", "labels": []}]
    ctx.path("review-pending-30").write_text("x")
    assert ctx.make().next_issue() == ""
    assert "1 issue(s) still waiting on review (agent-wip), cap 1, 0 deferred, 1 not deferred" in ctx.log()
    assert "#0: PR #30 in review" in ctx.log()
QUOTA = "quota claude=blocked(5h 94% >= 90%)"


def flight(ctx, wip, ready=(), prs=None, labels=None, cap=None, in_review=True):
    """WIP issues are in flight; PRS maps an issue to its open PR number, LABELS a PR to its labels."""
    prs, labels = prs or {}, labels or {}
    ctx.gh.answers["issue list"] = lambda args: [{"number": n} for n in wip] if "agent-wip" in args else \
        ([] if "claude-found" in args else list(ready))
    open_prs = [{"number": pr, "headRefName": f"agent/issue-{n}", "labels": [{"name": x} for x in labels.get(pr, ())]}
                for n, pr in prs.items()]
    ctx.gh.answers["pr list"] = lambda args: [] if "--label" in args else open_prs
    for item in ready:
        label_history(ctx, item["number"], [label_event(1, "owner")])
    ctx.cap = cap
    for n, pr in prs.items():   # a PR in review has saved state (#265); without it the tick calls it stalled
        if in_review:
            ctx.path(f"recovery-{n}-{pr}.json").write_text("{}")


def pr_state(ctx, state="OPEN", branch="agent/issue-5"):
    def answer(args):
        return f"{state}\n" if "--jq" in args else {"state": state, "headRefName": branch, "labels": []}
    ctx.gh.answers["pr view"] = answer
    ctx.gh.answers["issue view"] = {"state": "OPEN", "labels": [{"name": "agent-wip"}]}


def defer_loop(monkeypatch, reason=QUOTA, vendor="pool"):
    def loop(self, *a, **k):
        raise Deferred(vendor, reason)
    monkeypatch.setattr(tick.Tick, "review_loop", loop)


def deferred_review(ctx, prs, **extra):
    """Checkpoints for PRS, each yields on quota in the review loop: one pass of pending_reviews."""
    for pr in prs:
        checkpoint(ctx, pr=str(pr))
    ctx.make(**extra).pending_reviews()


def no_vendor_blocked(monkeypatch, seen=None):
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, *a, **k: "codex")


def quiet_tick(monkeypatch):
    monkeypatch.setattr(tick.session, "run_process", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(tick.Tick, "cleanup", lambda self: None)
    monkeypatch.setattr(tick.Tick, "file_merged_follow_ups", lambda self: None)


# --- the order of one tick -----------------------------------------------------------------------------------
def test_the_items_come_in_order(ctx, monkeypatch):
    order = []
    t = ctx.make()
    for name in ("pending_openings", "pending_reviews", "pick_review", "pick_fix", "pick_issue"):
        monkeypatch.setattr(t, name, lambda name=name: order.append(name))
    assert t.run() == 0
    assert order == ["pending_openings", "pending_reviews", "pick_review", "pick_fix", "pick_issue"]
    listings = [c for c in ctx.gh.ran("issue", "list") if "--label" in c]   # the P0 probes; the label mirror's read has no --label
    assert [("P0" in c) for c in listings] == [True]   # no P0 issue: one probe, nothing more


def test_the_first_item_that_ends_the_tick_stops_it(ctx, monkeypatch):
    t = ctx.make()
    order = []
    monkeypatch.setattr(t, "pending_reviews", lambda: order.append("pending"))
    monkeypatch.setattr(t, "pick_review", lambda: order.append("review") or 0)
    monkeypatch.setattr(t, "pick_fix", lambda: order.append("fix"))
    assert t.run() == 0 and order == ["pending", "review"]


def test_the_old_global_cooldown_becomes_claudes(ctx):
    ctx.path("cooldown-until").write_text("1999999999\n")
    assert ctx.make().run() == 0
    assert ctx.path("claude-cooldown-until").read_text() == "1999999999\n" and not ctx.path("cooldown-until").exists()


def test_a_failed_fetch_ends_the_tick(ctx, monkeypatch):
    t = ctx.make(REPO_DIR="/nonexistent")
    assert t.run() == 1 and "git fetch failed" in ctx.log()


def advance_origin(worktree, tmp_path):
    """Push a new commit to origin/main from another clone; the runner's clone stays behind."""
    other = tmp_path / "other"
    sh(tmp_path, "git", "clone", "-q", str(worktree.origin), str(other))
    sh(other, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "new")
    sh(other, "git", "push", "-q", "origin", "main")
    return sh(other, "git", "rev-parse", "HEAD")


def hold_lock(worktree, name):
    lock = worktree.repo / ".git" / f"{name}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("")
    return lock


def test_a_fetch_that_meets_a_held_lock_is_retried(ctx, worktree, tmp_path, monkeypatch):
    new = advance_origin(worktree, tmp_path)
    lock = hold_lock(worktree, "refs/remotes/origin/main")
    sleeps = []
    monkeypatch.setattr(git_retry, "sleep", lambda s: sleeps.append(s) or lock.unlink())
    assert ctx.make().run() == 0
    assert sh(worktree.repo, "git", "rev-parse", "origin/main") == new
    assert sleeps == [1] and "git fetch: lock held, retry 2/3" in ctx.log() and "git fetch failed" not in ctx.log()


def test_a_fetch_that_keeps_meeting_the_lock_ends_the_tick(ctx, worktree, tmp_path, monkeypatch):
    advance_origin(worktree, tmp_path)
    hold_lock(worktree, "refs/remotes/origin/main")
    sleeps = []
    monkeypatch.setattr(git_retry, "sleep", sleeps.append)
    assert ctx.make().run() == 1
    log = ctx.log()
    assert sleeps == [1, 2] and "git fetch failed" in log
    assert "git fetch: lock held, retry 2/3" in log and "git fetch: lock held, retry 3/3" in log


def test_a_fetch_from_an_unknown_remote_is_not_retried(ctx, worktree, monkeypatch):
    sh(worktree.repo, "git", "remote", "set-url", "origin", str(worktree.repo / "missing"))
    monkeypatch.setattr(git_retry, "sleep", lambda s: pytest.fail("slept"))
    assert ctx.make().run() == 1 and "lock held" not in ctx.log() and "git fetch failed" in ctx.log()


def test_a_review_worktree_fallback_whose_branch_now_exists_is_not_replayed(ctx, worktree, monkeypatch):
    branch = "feature/x"
    sh(worktree.repo, "git", "push", "-q", "origin", f"origin/main:refs/heads/{branch}")
    sh(worktree.repo, "git", "fetch", "-q", "origin")
    ctx.gh.answers["pr view"] = pr_json(branch=branch)
    attempts = []
    real = tick.session.run_process

    def run(argv, **kw):
        if argv[3:5] == ["worktree", "add"] and "-b" not in argv:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: invalid reference\n")
        if "-b" in argv:
            attempts.append(argv)
            sh(worktree.repo, "git", "branch", branch, f"origin/{branch}")
            return subprocess.CompletedProcess(argv, 128, "", "fatal: Unable to create '/r/.git/x.lock': File exists.\n")
        return real(argv, **kw)
    monkeypatch.setattr(tick.session, "run_process", run)
    monkeypatch.setattr(git_retry, "sleep", lambda s: pytest.fail("slept"))
    assert ctx.make("review", "4").pick_review() == 1
    assert len(attempts) == 1 and "lock held" not in ctx.log()
    assert f"worktree for PR #4 ({branch}) failed" in ctx.log() and not ctx.loops


# --- follow-ups of owner-merged PRs -----------------------------------------------------------------------------------
def test_follow_ups_are_filed_for_pr_the_owner_merged(ctx, monkeypatch):
    reviewed = {"number": 5, "headRefName": "cursor/issue-9", "body": "Refs #9",
                "comments": [{"author": {"login": "owner"}, "body": "<!-- baton-review round=1 by=codex -->\nok"}]}
    plain = {"number": 6, "headRefName": "cursor/issue-10", "body": "", "comments": []}
    ctx.gh.answers["pr list"] = [reviewed, plain]
    seen = []
    monkeypatch.setattr(merge.Merger, "finish_merged_task", lambda self: seen.append(("finish", self.pr, self.issue)) or False)
    monkeypatch.setattr(merge.Merger, "after_merge", lambda self: seen.append(("after", self.pr, self.issue)))
    ctx.make().file_merged_follow_ups()
    assert seen == [("finish", "5", "9"), ("after", "5", "9")] and "PR #5: task recovery will retry" in ctx.log()


def test_an_owner_merge_is_recorded_once_per_pr(ctx, monkeypatch):
    reviewed = {"number": 5, "headRefName": "cursor/issue-9", "body": "Refs #9",
                "comments": [{"author": {"login": "owner"}, "body": "<!-- baton-review round=1 by=codex -->\nok"}]}
    ctx.gh.answers["pr list"] = [reviewed]
    monkeypatch.setattr(merge.Merger, "finish_merged_task", lambda self: True)
    monkeypatch.setattr(merge.Merger, "after_merge", lambda self: None)
    recorded, answers = [], [False, True]
    monkeypatch.setattr(tick.telemetry.Telemetry, "owner_merged",
                        lambda self: recorded.append((self.issue, self.pr)) or answers.pop(0))
    for _ in range(3):
        ctx.make().file_merged_follow_ups()
    assert recorded == [(9, 5), (9, 5)]


# --- the dev run --------------------------------------------------------------------------------------------------------------
def advance_main(devrun):
    """Another clone moves origin's main; returns its new head."""
    other = Path(devrun.env["CTX"], "other-clone")
    if not other.exists():
        sh(devrun.repo, "git", "clone", "-q", sh(devrun.repo, "git", "remote", "get-url", "origin").strip(), str(other))
    sh(other, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "m")
    sh(other, "git", "push", "-q", "origin", "HEAD:main")
    return sh(other, "git", "rev-parse", "HEAD").strip()


def move_main(devrun):
    """main moves and the next tick's fetch brings it into the clone."""
    advance_main(devrun)
    sh(devrun.repo, "git", "fetch", "-q", "origin")


def assert_dev_base(devrun, base, fetch):
    path, = Path(devrun.env["STATE"]).glob("writer-base-*.json")
    head = sh(devrun.repo, "git", "ls-remote", "origin", "refs/heads/agent/issue-300").split()[0]
    assert json.loads(path.read_text()) == {"head": head, "base": base, "fetch": fetch, "role": "dev"}


@pytest.fixture
def devrun(ctx, worktree, monkeypatch):
    return make_devrun(ctx, monkeypatch)


def make_devrun(ctx, monkeypatch):
    """dev.run(): a real clone and bare origin, stubbed spec, agent and verify."""
    issue = "300"
    wt_root = Path(ctx.env["WT_ROOT"])
    wt_root.mkdir(exist_ok=True)
    state = ctx
    state.issue, state.runs, state.verify, state.script = issue, [], (0, "", 0), []
    state.gh.answers["issue view"] = {"title": "A title", "body": "A body", "comments": []}
    state.gh.answers["pr create"] = "https://github.com/owner/app/pull/301\n"
    label_history(state, issue, [label_event(1, "owner")])   # the owner's label authorizes the run after a spec loop
    for branch in ("agent/issue-300", "cursor/issue-300"):   # no closed PR: the push and resume read it (#303)
        state.gh.answers[f"api repos/owner/app/pulls?state=all&head=owner:{branch}&per_page=100"] = [[]]
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "the plan")
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, role, mode, cands, **k: "codex")
    verify = fix.Runner.verify
    monkeypatch.setattr(fix.Runner, "verify", lambda self, *a: state.verify if state.verify else verify(self, *a))

    def agent(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None, **options):
        state.runs.append({"vendor": vendor, "role": role, "tag": tag, "prompt": prompt, "cwd": cwd, "output": output, "env": env,
                           "options": options})
        return state.script.pop(0)(cwd, output) if state.script else dict(DONE)
    state.real_dispatch = dev.dispatch.dispatch
    monkeypatch.setattr(dev.dispatch, "dispatch", agent)
    state.filed = []
    monkeypatch.setattr(dev.after_merge, "file_pr_bugs", lambda pr, issue: state.filed.append((pr, issue)))
    state.body = Path(ctx.env["STATE"], "scratch", "dev-300.pr.md")
    state.go = lambda **extra: (lambda t: (t, t.item(lambda: dev.run(t, issue))))(ctx.make(**extra))
    return state


def body_of(call):
    return call[call.index("--body") + 1]


def implements(title="Add the thing", body="Summary\n\nCloses #300", commit=True, fence=False, text=None):
    def run(cwd, output):
        if commit:
            Path(cwd, "new.txt").write_text("new\n")
            sh(cwd, "git", "add", "-A")
            sh(cwd, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "work")
        written = text if text is not None else f"{title}\n\n{body}\n"
        Path(output).write_text(f"```markdown\n{written}```\n" if fence else written)
        return dict(DONE)
    return run


STOP_QUOTE = f"It quotes `{common.MARKER_PREFIX}task issue=1 -->` inline."


def assert_quote_defanged(body, quote):
    assert common.defang_markers(quote) in body and quote not in body


def interrupted_run(log, rc=1, status="failure", commit=False):
    """A vendor that edited the tree (one tracked, one untracked file) and then died without a result line."""
    def run(cwd, output):
        if commit:
            Path(cwd, "kept.txt").write_text("kept\n")
            sh(cwd, "git", "add", "-A")
            sh(cwd, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "kept")
        tracked = sh(cwd, "git", "ls-files").split("\n")[0]
        Path(cwd, tracked).write_text("half-done edit\n")
        Path(cwd, "half.txt").write_text("untracked\n")
        if Path(log).parent.is_dir():
            Path(log).write_text("{}\n")
        return {**DONE, "rc": rc, "status": status, "outcome": "RESULT: failed rc=1", "reply": "",
                "interrupted": rc == 1, "log": str(log), "defer": "quota" if rc == 75 else ""}
    return run


@pytest.fixture
def redo(devrun, monkeypatch, tmp_path):
    return make_redo(devrun, monkeypatch, tmp_path)


def make_redo(devrun, monkeypatch, tmp_path):
    """Two dev vendors: codex is picked first, and claude once codex is ineligible."""
    picks = []

    def pick_vendor(self, role, mode, cands, **kwargs):
        picks.append(kwargs.get("ineligible", ()))
        if "claude" in kwargs.get("ineligible", ()) and "codex" in kwargs.get("ineligible", ()):
            raise AssertionError("no vendor is left")
        return "claude" if "codex" in kwargs.get("ineligible", ()) else "codex"

    monkeypatch.setattr(tick.Tick, "pick_vendor", pick_vendor)
    monkeypatch.setattr(tick.Tick, "has_alternate", lambda self, role, cands, ineligible, env=None: True)
    devrun.picks, devrun.logs = picks, tmp_path
    return devrun


def re_context(prompt):
    import re
    return re.search(r"[^\s`]*issue-300-dev-[^\s`]+\.md", prompt).group(0)


def _watch_handoffs(monkeypatch):
    seen = {"events": [], "notices": []}
    monkeypatch.setattr(tick.telemetry.Telemetry, "task", lambda self, *a: seen["events"].append(a))
    monkeypatch.setattr(tick.notify if hasattr(tick, "notify") else __import__("baton.notify").notify, "notify",
                        lambda title, text: seen["notices"].append((title, text)))
    return seen


def _reasons(seen):
    return [a[a.index("--reason") + 1] for a in seen["events"] if a[0] == "handoff"]


@pytest.fixture
def advised_dev(devrun, monkeypatch):
    from baton import advisor
    from baton.config import Advisor

    monkeypatch.setenv(advisor.KEY, "sk-" + "d" * 24)
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="live"))
    devrun.gh.answers["issue view"].update(state="OPEN", labels=[{"name": "ready-for-agent"}])
    monkeypatch.setattr(tick.Tick, "owner_ready", lambda self, issue: True)
    devrun.advice_calls, devrun.action = [], "retry_step_other_vendor"

    def advise(cfg, key, snapshot, actions, **kwargs):
        if "record_profile" in actions:   # the intake profile (#238) is not a recovery decision
            return {"action": "handoff", "reason": "no profile", "evidence": []}, {}
        devrun.advice_calls.append((snapshot, actions))
        reason = snapshot.splitlines()[0].split(".")[0]
        return {"action": devrun.action, "reason": "try again", "evidence": [reason]}, {}

    monkeypatch.setattr(advisor, "call_deepseek", advise)
    return devrun


# --- an agent-wip issue without an open PR releases its slot (#155) ----------------------------------------------
def history(ctx, n, closed=(), merged=(), fail=False):
    """PR history of issue N on its agent branch; the legacy branch has none."""
    def pr(number, merged_at):
        return {"number": number, "state": "closed", "merged_at": merged_at, "base": {"ref": "main"},
                "head": {"ref": f"agent/issue-{n}", "repo": {"full_name": "owner/app"}}}
    key = f"api repos/owner/app/pulls?state=all&head=owner:agent/issue-{n}&per_page=100"
    if not fail:
        ctx.gh.answers[key] = [[pr(x, None) for x in closed] + [pr(x, "2026-01-01T00:00:00Z") for x in merged]]
    ctx.gh.answers[f"api repos/owner/app/pulls?state=all&head=owner:cursor/issue-{n}&per_page=100"] = [[]]


def wip(ctx, n=5, ready=()):
    ctx.gh.answers["issue list"] = lambda args: [{"number": n}] if "agent-wip" in args else (
        [] if "claude-found" in args else list(ready))
    for item in ready:
        label_history(ctx, item["number"], [label_event(1, "owner")])


def rest_pr(number, branch, *, state="closed", merged_at=None, sha="a" * 40, login="owner", body="",
            repo="owner/app", base="main"):
    return {
        "number": number,
        "state": state,
        "merged_at": merged_at,
        "base": {"ref": base},
        "head": {"ref": branch, "sha": sha, "repo": {"full_name": repo}},
        "user": {"login": login},
        "body": body,
    }


def set_branch_history(ctx, branch, pages, fail=False):
    key = f"api repos/owner/app/pulls?state=all&head=owner:{branch}&per_page=100"
    if fail:
        ctx.gh.answers[key] = subprocess.CompletedProcess(["gh", "api", key], 1, "", "boom")
    else:
        ctx.gh.answers[key] = pages


# --- priority labels (#194) ----------------------------------------------------------------------------------
def numbered(*specs):
    """ready-for-agent issues from (number, *priority labels)."""
    return [issue(n, labels=["ready-for-agent", *labels]) for n, *labels in specs]


@pytest.fixture
def queue(ctx, monkeypatch):
    """Tick.run() over a described queue; `ran` is what ran, in order."""
    state = SimpleNamespace(ran=[], defer=set())
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "plan")
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, *a, **k: "codex")

    def ran(name, rc=80):
        state.ran.append(name)
        if name in state.defer:
            raise Deferred("pool", QUOTA)
        return rc
    monkeypatch.setattr(tick.Tick, "review_loop", lambda self, pr, *a, **k: ran(f"review {pr}", 0))
    monkeypatch.setattr(tick.Tick, "fix_item", lambda self, pr, head: ran(f"fix {pr}"))
    monkeypatch.setattr(tick.Tick, "resume_standalone_push", lambda self, pr, episodes: ran(f"push {pr}"))
    monkeypatch.setattr(tick.dev, "run", lambda t, n: ran(f"dev {n}"))
    monkeypatch.setattr(tick.dev, "resume_opening", lambda t, path: ran("opening"))

    def p0_issues(numbers):
        listed = ctx.gh.answers["issue list"]
        labelled = [{"number": n, "labels": [{"name": "P0"}]} for n in numbers]
        ctx.gh.answers["issue list"] = lambda args: labelled if "P0" in args else listed(args)

    def setup(ready=(), p0=(), wip=(), prs=(), fix=(), review=()):
        """P0 lists the open P0 issues; PRS, FIX (labelled agent-fix) and REVIEW (agent-review) are (pr, issue)."""
        ctx.gh.answers["issue list"] = lambda args: (
            [{"number": n} for n in wip] if "agent-wip" in args else [] if "claude-found" in args else list(ready))
        p0_issues(p0)
        for item in ready:
            label_history(ctx, item["number"], [label_event(1, "owner")])

        def rows(pairs):
            return [{"number": pr, "headRefName": f"agent/issue-{n}", "labels": []} for pr, n in pairs]

        def listed(args):
            if "merged" in args:
                return []
            if "agent-fix" in args:
                return rows(fix)
            if "agent-review" in args:
                return rows(review)
            return rows([*prs, *fix, *review])
        ctx.gh.answers["pr list"] = listed
        ctx.gh.answers["pr view"] = lambda args: "OPEN\n" if "--jq" in args else {"state": "OPEN", "labels": []}
        ctx.gh.answers["issue view"] = {"state": "OPEN", "labels": []}
        for pr, n in prs:
            ctx.path(f"recovery-{n}-{pr}.json").write_text("{}")
    state.setup = setup
    state.checkpoint = lambda pr, n: checkpoint(ctx, pr=str(pr), ISSUE=str(n))
    state.spec = lambda n: ctx.path(f"handoff-waiting-{n}-spec_comments_read_failed.json").write_text("{}")
    state.push = lambda pr, n: ctx.path(f"fix-push-waiting-{pr}").write_text(f"{n}\n")
    state.run = lambda *argv: ctx.make(*argv).run()
    return state


def stuck_records(ctx, issue="5"):
    return sorted(Path(ctx.env["STATE"]).glob(f"pr-opening-{issue}.json.stuck-*"))


def ready_for_human(ctx, n):
    return [c for c in ctx.gh.ran("issue", "edit", str(n)) if "ready-for-human" in c]

@pytest.mark.parametrize("recorded", [True, False])
def test_item_finalization_clears_every_vendors_reply_files(ctx, recorded):
    tick_run = ctx.make()
    tick_run.begin_item()
    tick_run.active["reply_fix"] = "21"
    names = ("stub-fix-base-21", "stub-fix-task-21", "grok-fix-base-21", "pr-body-base-21")
    if recorded:
        names += ("pr-21-fix-owner",)
    for name in names:
        ctx.path(name).write_text('{"fixer": "stub", "base": "abc"}' if name.endswith("owner") else "x\n")
    tick_run.finish_item(1)
    for name in names:
        assert not ctx.path(name).exists(), name
