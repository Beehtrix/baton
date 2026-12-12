"""#503 (ADR 0025): an interrupted fix run resumes once and is not redone.

The dispatch cases run `fix.run` (so `Runner.dispatch_fixer`, `fix_pr`/`reply_fix`) on the real
`dispatch.dispatch` with the vendor CLI scripted at `agents.run`. The tick cases run `Tick.run` with a
seeded record."""
import json
import os
from pathlib import Path
import subprocess

from conftest import fake_agent_run
import pytest

from baton import agents, discard, dispatch, fix, fix_interrupt, handoff, restart, scratch, session, tick
from baton.common import Resume
from test_fix import PR, fix_worktree, sh  # noqa: F401
from test_tick import ctx, env  # noqa: F401

REAL_DISPATCH = dispatch.dispatch   # test_fix's `run` fixture replaces it on the module
RECORD = f"fix-interrupted-{PR}.json"


def ok(commit=True):
    return {"status": "success", "outcome": "RESULT: fixed", "reply": "RESULT: fixed", "rc": 0, "commit": commit}


def interrupted(session=True, dirty=True):
    return {"status": "failure", "outcome": "RESULT: failed no result line", "reply": "", "rc": 1,
            "no_result_line": True, "dirty": dirty, "session": session}


TIMEOUT = {"status": "failure", "outcome": "RESULT: failed timeout", "reply": "", "rc": 1, "killed": True,
           "no_result_line": True}
QUOTA = {"status": "quota", "outcome": "", "reply": "", "rc": 75}


@pytest.fixture
def prod(fix_worktree, monkeypatch):  # noqa: F811
    run = fix_worktree
    monkeypatch.setattr(fix.dispatch, "dispatch", REAL_DISPATCH)
    monkeypatch.setattr(agents, "preflight", lambda *a, **k: None)
    run.slept, run.requests, run.script = [], [], []
    monkeypatch.setattr(fix_interrupt.time, "sleep", run.slept.append)

    def cli(req, real):
        step = run.script.pop(0)
        run.requests.append(req)
        if step.get("dirty"):
            (Path(req.cwd) / "scratch.txt").write_text("half done\n")
        if step.get("commit"):
            (Path(req.cwd) / f"c{len(run.requests)}.txt").write_text("x\n")
            sh(req.cwd, "git", "add", "-A")
            sh(req.cwd, "git", "commit", "-q", "-m", "fix")
        if step.get("file"):   # the reply file the fix prompt names
            Path(scratch.path(session.resolve().dirs, "fix", PR)).write_text(step["file"])
        Path(req.log).parent.mkdir(parents=True, exist_ok=True)
        Path(req.log).write_text("{}\n")
        return agents.RunResult(
            status=step["status"], outcome=step["outcome"], reply=step["reply"], usage="", log=str(req.log),
            rc=step["rc"], killed=step.get("killed", False), cooldown_until=None, summary="", model=step.get("model", "m"),
            no_result_line=step.get("no_result_line", False),
            resume=Resume("s1", "m") if step.get("session") else None)

    fake_agent_run(monkeypatch, cli)
    run.record = Path(os.environ["STATE"], RECORD)
    run.stuck = lambda: sorted(Path(os.environ["STATE"]).glob(f"{RECORD}.stuck-*"))
    run.handoff_texts = lambda: [c[c.index("--body") + 1] for c in run.fake_gh.calls() if c[:2] == ["pr", "comment"]
                                 and c[c.index("--body") + 1].startswith("<!-- baton-handoff ")]
    run.handoff_labels = lambda: [c for c in run.fake_gh.calls() if c[:2] == ["pr", "edit"] and "ready-for-human" in c]
    return run


def worktree_git(monkeypatch, root):
    """Every git command that runs with a path under ROOT as -C."""
    seen, real = [], subprocess.run

    def spy(args, *a, **k):
        if isinstance(args, (list, tuple)) and args[:1] == ["git"] and "-C" in args \
                and str(args[args.index("-C") + 1]).startswith(str(root)):
            seen.append(list(args))
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    return seen


def test_an_interrupted_run_is_resumed_once_and_a_result_line_continues_the_fix(prod):
    resumed = {**ok(), "model": "m-resumed", "file": "## Must fix\n1. adopted — done\n\nRESULT: fixed\n"}
    prod.script = [interrupted(), resumed]
    assert prod.fix()["rc"] == 0
    posted = [c[c.index("--body") + 1] for c in prod.fake_gh.calls() if c[:2] == ["pr", "comment"]]
    assert posted, "no comments"
    assert any(p.startswith("<!-- baton-fix ") and " model=m-resumed -->" in p.split("\n")[0] for p in posted)
    first, second = prod.requests
    assert not first.resume and second.resume.session_id == "s1" and second.model == "m"
    assert prod.slept == [handoff.DELAYS[0]]
    assert not prod.record.exists() and prod.stuck() == [] and prod.handoff_labels() == []
    assert prod.pushed()


def test_fix_verify_cli_hands_off_an_untrusted_repair_once(prod, failed_restore, monkeypatch):
    prod.verify_script("lint failed")
    notices = []
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text: notices.append((title, text)))
    def run(req, real):
        result = real()
        failed_restore.armed = True
        return result

    fake_agent_run(monkeypatch, run)
    prod.script = [ok()]
    assert prod.verify()["rc"] == 1
    assert failed_restore.detected and not failed_restore.git
    assert len(prod.requests) == 1 and len(prod.handoff_labels()) == 1
    comment, = prod.handoff_texts()
    assert "run_restore_failed" in comment and failed_restore.check in comment
    assert len(notices) == 1 and failed_restore.check in notices[0][1]


@pytest.mark.parametrize("plan", ["interrupted-twice", "no-session"])
def test_an_impossible_or_interrupted_resume_discards_and_hands_off_without_another_vendor(prod, plan):
    prod.script = [interrupted(), interrupted(dirty=False)] if plan == "interrupted-twice" else [interrupted(session=False)]
    assert prod.fix()["rc"] == 1
    assert {r.vendor for r in prod.requests} == {"claude"}
    assert len(prod.requests) == (2 if plan == "interrupted-twice" else 1)
    refs = sh(prod.worktree, "git", "for-each-ref", "refs/baton/backup").split("\n")
    patch = next(Path(os.environ["LOGS"]).rglob("*.uncommitted.patch"))
    text = prod.handoff_texts()[0]
    assert len(refs) == 1 and refs[0].split()[-1] in text and patch.name in text
    assert sh(prod.worktree, "git", "status", "--porcelain") == ""
    assert "-R" in prod.handoff_labels()[0] and "--remove-label" in prod.handoff_labels()[0]
    assert "agent-fix" in prod.handoff_labels()[0]
    assert not prod.record.exists() and len(prod.stuck()) == 1


def test_a_failed_patch_export_is_named_in_the_handoff(prod, monkeypatch):
    def broken(*args):
        raise restart.Failed("disk full")
    monkeypatch.setattr(discard, "export", broken)
    prod.script = [interrupted(session=False)]
    assert prod.fix()["rc"] == 1
    text = prod.handoff_texts()[0]
    assert "the patch was not exported: disk full" in text and "refs/baton/backup" in text
    assert ".uncommitted.patch" not in text


def test_a_clean_tree_names_neither_ref_nor_patch(prod):
    prod.script = [interrupted(session=False, dirty=False)]
    assert prod.fix()["rc"] == 1
    text = prod.handoff_texts()[0]
    assert "no uncommitted edits" in text and "refs/baton/backup" not in text and ".patch" not in text
    assert sh(prod.worktree, "git", "for-each-ref", "refs/baton/backup") == ""


def test_a_failed_discard_hands_off_with_its_error_and_starts_no_vendor(prod, monkeypatch):
    monkeypatch.setattr(discard, "discard", lambda wt, log, step: discard.Discarded(False, error="reset refused"))
    prod.script = [interrupted(), interrupted()]
    assert prod.fix()["rc"] == 1
    assert len(prod.requests) == 2 and "reset refused" in prod.handoff_texts()[0]
    assert len(prod.stuck()) == 1


def test_a_first_run_that_defers_closes_its_launch_and_leaves_no_record(prod):
    prod.script = [QUOTA]
    assert prod.fix()["rc"] == 75
    assert not prod.record.exists() and prod.stuck() == [] and prod.handoff_labels() == []


@pytest.mark.parametrize("script, calls", [([TIMEOUT], 1), ([interrupted(), TIMEOUT], 2)])
def test_a_timeout_takes_todays_failure_handling_and_leaves_no_record(prod, script, calls):
    prod.script = list(script)
    assert prod.fix()["rc"] == 1
    assert len(prod.requests) == calls and not prod.record.exists() and prod.stuck() == []
    assert "fix_run_failed" in prod.handoff_texts()[0] and "no result line" not in prod.handoff_texts()[0]


def test_a_failed_label_write_keeps_the_record_and_the_next_call_hands_off_again_once(prod):
    prod.fake_gh.fail("label")
    prod.script = [interrupted(session=False)]
    assert prod.fix()["rc"] == 1
    assert prod.record.exists() and prod.stuck() == []
    prod.fake_gh.fail("label", False)
    launched = len(prod.requests)
    assert prod.fix()["rc"] == 1
    assert len(prod.requests) == launched and len(prod.handoff_texts()) == 1
    assert not prod.record.exists() and len(prod.stuck()) == 1


def seed(prod, text=None):
    prod.record.write_text(text if text is not None else json.dumps([{
        "kind": "launch", "role": "first", "vendor": "claude", "tag": "t", "started": "now",
        "worktree": str(prod.worktree), "branch": "b", "head": "h"}]))


@pytest.mark.parametrize("text", [None, "{not json"])
def test_a_direct_fix_with_a_record_hands_off_before_any_saved_push_or_worktree_git(prod, monkeypatch, text):
    seed(prod, text)
    Path(os.environ["STATE"], f"fix-push-waiting-{PR}").write_text("419")
    prod.watch_pushes()
    git = worktree_git(monkeypatch, prod.worktree)
    assert prod.fix()["rc"] == 1
    assert git == [] and prod.requests == [] and prod.push_attempts() == []
    assert len(prod.handoff_labels()) == 1 and not prod.record.exists() and len(prod.stuck()) == 1


def test_a_dev_record_and_a_fix_record_of_the_same_issue_do_not_affect_each_other(prod):
    dev_record = Path(os.environ["STATE"], "dev-interrupted-419.json")
    dev_record.write_text("[]")
    prod.script = [ok()]
    assert prod.fix()["rc"] == 0
    assert dev_record.read_text() == "[]"
    assert fix_interrupt.present(os.environ["STATE"]) == []
    seed(prod)
    assert fix_interrupt.present(os.environ["STATE"]) == [str(PR)]


# --- the tick's first step ----------------------------------------------------------------------------

PR_T, BRANCH = "11", "cursor/issue-297"


def tick_setup(ctx, worktree, monkeypatch, *, others=()):
    """A record for PR 11 with a saved push pending and agent-fix on it; fixes dispatch nothing."""
    state = Path(ctx.env["STATE"])
    (state / f"fix-interrupted-{PR_T}.json").write_text(json.dumps([{
        "kind": "launch", "role": "first", "vendor": "claude", "tag": "t", "started": "now",
        "worktree": str(worktree.wt), "branch": BRANCH, "head": "h"}]))
    (state / f"fix-push-waiting-{PR_T}").write_text("297")
    labelled = {PR_T, *others}
    edits, fixed, dispatched = [], [], []
    ctx.gh.answers["pr view"] = lambda args: (BRANCH if "--jq" in args else
                                              {"headRefName": BRANCH, "state": "OPEN", "labels": []})
    ctx.gh.answers["pr list"] = lambda args: ([{"number": int(n), "headRefName": f"cursor/issue-{n}"}
                                               for n in sorted(labelled)] if "agent-fix" in args else [])
    ctx.gh.answers["pr edit"] = lambda args: edits.append(args) or ""
    monkeypatch.setattr(tick.fix.dispatch, "dispatch", lambda *a, **k: dispatched.append(a) or (_ for _ in ()).throw(
        AssertionError("a vendor was dispatched")))
    monkeypatch.setattr(tick.Tick, "fix_item", lambda self, pr, ref: fixed.append(pr) or 80)
    monkeypatch.setattr(tick.Tick, "resume_standalone_push", lambda self, pr, eps: fixed.append(pr) or 80)
    return state, edits, fixed, dispatched


def handed_off(edits):
    return [e for e in edits if "ready-for-human" in e and "agent-fix" in e]


def test_a_record_at_tick_start_hands_off_before_any_worktree_git_saved_push_or_vendor(ctx, worktree, monkeypatch):
    state, edits, fixed, dispatched = tick_setup(ctx, worktree, monkeypatch)
    git = worktree_git(monkeypatch, worktree.wt.parent)
    ctx.make().run()
    assert git == [] and fixed == [] and dispatched == []
    assert len(handed_off(edits)) == 1 and not (state / f"fix-interrupted-{PR_T}.json").exists()
    assert len(list(state.glob(f"fix-interrupted-{PR_T}.json.stuck-*"))) == 1


def test_a_pr_the_step_found_is_not_touched_again_when_its_label_write_failed(ctx, worktree, monkeypatch):
    state, edits, fixed, dispatched = tick_setup(ctx, worktree, monkeypatch, others={"12"})
    ctx.gh.answers["pr edit"] = lambda args: edits.append(args) or subprocess.CompletedProcess(args, 1, "", "boom")
    git = worktree_git(monkeypatch, worktree.wt.parent)
    ctx.make().run()
    assert git == [] and PR_T not in fixed and fixed == ["12"]
    assert (state / f"fix-interrupted-{PR_T}.json").exists()


def test_a_forced_tick_for_a_handed_off_pr_runs_no_worktree_git_and_no_fixer(ctx, worktree, monkeypatch):
    state, edits, fixed, dispatched = tick_setup(ctx, worktree, monkeypatch)
    git = worktree_git(monkeypatch, worktree.wt.parent)
    ctx.make("pr", PR_T).run()
    assert git == [] and fixed == [] and dispatched == []
    assert len(handed_off(edits)) == 1 and not (state / f"fix-interrupted-{PR_T}.json").exists()


def test_a_stuck_copy_does_not_block_a_later_owner_fix(ctx, worktree, monkeypatch):
    state, edits, fixed, dispatched = tick_setup(ctx, worktree, monkeypatch)
    (state / f"fix-interrupted-{PR_T}.json").rename(state / f"fix-interrupted-{PR_T}.json.stuck-20260101T000000Z")
    (state / f"fix-push-waiting-{PR_T}").unlink()
    ctx.make().run()
    assert handed_off(edits) == [] and fixed == [PR_T]
