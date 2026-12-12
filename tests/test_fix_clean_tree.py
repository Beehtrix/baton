"""The fix step: a no-commit fix leaves a clean tree, and a resumed write never runs over a dirty one (#692).

Split from tests/test_fix.py (#897); the shared fixtures and helpers stay there.
"""

import json
import re
import subprocess

import pytest

from baton import base_note, fix
from conftest import push_outage
from test_fix import (  # noqa: F401  (fixtures)
    BODY, COMPLETE, EXEC, PR, _TASK_REPLY, _flaky_edits, advance_main, assert_writer_base, body_edits,
    commit_script, fix_worktree, forget_writer_record, grok_plan, move_main, refused, run, section, sh,
)


# --- a no-commit fix must leave a clean tree (#692) ---------------------------------------------

_RECHECK = "## Must fix\n1. adopted\n\n## Checks to verify\n- /reader: colours\n\nRESULT: fixed\n"
_RECHECK_REPLY = _RECHECK.rstrip("\n")


def recheck_plan(fixer, **more):
    """A no-commit run that would succeed by updating the checks section."""
    if fixer == "grok":
        return grok_plan(_RECHECK_REPLY, commit=False, **more)
    return {"commit": False, "file": _RECHECK, **more}


def assert_failed_dirty(run, rc, name):
    assert rc != 0
    assert any(f"fix left uncommitted changes: {name}" in line for line in run.runner_log()), run.runner_log()
    assert section(run.body(), "Checks to verify") == "none"


@pytest.mark.parametrize("fixer", ["claude", "grok"])
@pytest.mark.parametrize("dirt, name", [("stray", "stray.txt"), ("modify", "a.txt")])
def test_a_no_commit_fix_that_leaves_the_tree_dirty_fails(run, fixer, dirt, name):
    run.agent(recheck_plan(fixer, **{dirt: True}))
    assert_failed_dirty(run, run.fix(fixer)["rc"], name)


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_no_commit_fix_ignores_provisioned_files_and_executable_bits(run, fixer):
    from baton import restart
    (run.worktree / ".env").write_text("A=1\n")
    restart.remember_provisioned(run.worktree, [".env"])
    script = commit_script(run.worktree, "tool.sh", disk_mode=0o644)
    run.agent(recheck_plan(fixer))
    assert run.fix(fixer)["rc"] == 0
    assert section(run.body(), "Checks to verify") == "- /reader: colours" and script.stat().st_mode & EXEC


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_no_commit_fix_fails_closed_when_git_status_cannot_be_read(run, fixer, monkeypatch):
    real = fix.git_retry.run

    def failing(cmd, **kw):
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: index file corrupt\n")
        return real(cmd, **kw)

    monkeypatch.setattr(fix.git_retry, "run", failing)
    run.agent(recheck_plan(fixer))
    rc = run.fix(fixer)["rc"]
    assert rc != 0 and section(run.body(), "Checks to verify") == "none"
    assert any("fix left uncommitted changes: git status could not be read" in line and "fatal: index file corrupt" in line
               for line in run.runner_log()), run.runner_log()


@pytest.fixture
def make_head_unreadable(monkeypatch):
    def apply():
        real = fix.git

        def git(wt, *args):
            if args == ("rev-parse", "HEAD"):
                return None
            return real(wt, *args)

        monkeypatch.setattr(fix, "git", git)

    return apply


def test_a_no_commit_fix_fails_closed_when_head_cannot_be_read(run, make_head_unreadable):
    fixer = "claude"
    make_head_unreadable()
    run.agent(recheck_plan(fixer))
    assert run.fix(fixer)["rc"] != 0 and section(run.body(), "Checks to verify") == "none"
    assert any("git HEAD could not be read" in line for line in run.runner_log()), run.runner_log()


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_tree_dirtied_after_the_first_guard_still_fails_the_attempt(run, fixer, monkeypatch):
    real, calls = fix.Runner.reject_dirty_fix, []

    def dirtying(self, *args, **kw):
        result = real(self, *args, **kw)
        if not calls:
            (run.worktree / "late.txt").write_text("x\n")
        calls.append(result)
        return result

    monkeypatch.setattr(fix.Runner, "reject_dirty_fix", dirtying)
    run.agent(recheck_plan(fixer))
    assert_failed_dirty(run, run.fix(fixer)["rc"], "late.txt")
    assert len(calls) >= 2


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_committed_fix_that_leaves_an_untracked_file_is_not_pushed(run, fixer):
    run.agent(grok_plan("RESULT: fixed", stray=True) if fixer == "grok" else {"stray": True})
    remote = run.remote_head()
    assert run.fix(fixer)["rc"] != 0
    assert run.remote_head() == remote and run.pushed_new
    assert any("fix_verify_failed" in line for line in run.runner_log())


def test_a_fix_with_no_commit_and_the_same_checks_stops_the_loop(run):
    run.agent({"commit": False, "file": "## Must fix\nnone\n\n## Checks to verify\nnone\n\nRESULT: fixed\n"})
    assert run.fix()["rc"] == 1 and run.labelled()
    assert any("The fix run made no commit" in line for line in run.runner_log())
    assert section(run.body(), "Checks to verify") == "none"


def test_a_fix_with_no_commit_and_no_checks_stops_and_leaves_the_description(run):
    run.agent({"commit": False, "file": "## Must fix\n1. adopted — nothing to change\n\nRESULT: fixed\n"})
    assert run.fix()["rc"] == 1 and run.labelled()
    assert run.body() == BODY


def test_a_grok_fix_that_only_rechecks_the_pr_updates_its_description_and_continues(run):
    run.agent(grok_plan("## Must fix\n1. adopted\n\n## Checks to verify\n- /billing: badge\n\nRESULT: fixed", commit=False))
    assert run.fix("grok")["rc"] == 0 and not run.labelled()
    assert section(run.body(), "Checks to verify") == "- /billing: badge"


def test_a_grok_fix_with_no_commit_and_no_checks_stops_and_leaves_the_description(run):
    run.agent(grok_plan("## Must fix\n1. adopted\n\nRESULT: fixed", commit=False))
    assert run.fix("grok")["rc"] == 1 and run.labelled()
    assert run.body() == BODY


def test_a_verified_fix_is_recorded_pushed_and_its_checks_refreshed(run):
    run.agent({"model": "gpt-6.1-sol"})
    assert run.fix("codex")["rc"] == 0 and run.pushed()
    state = run.root / "state"
    assert (state / f"pr-{PR}-authors").read_text() == "codex\n"
    assert (state / f"pr-{PR}-author-models").read_text() == "codex gpt-6.1-sol\n"
    assert (state / f"pr-{PR}-contrib").read_text().startswith("codex ")


@pytest.mark.parametrize("model", ["grok-4.7-high", "unknown"])
def test_a_grok_fix_records_the_model_that_wrote_it(run, model):
    """#221: a Grok fix left out of the writer models could pass as a different-model review."""
    run.agent(grok_plan("RESULT: fixed", model=model))
    assert run.fix("grok")["rc"] == 0 and run.pushed()
    assert (run.root / "state" / f"pr-{PR}-author-models").read_text() == f"grok {model}\n"


def test_a_resumed_grok_fix_records_the_saved_model(run, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    request = BODY.replace("## Checks to verify\nnone", "## Checks to verify\n- /billing: badge")
    run.agent(grok_plan("## Checks to verify\n- /billing: badge\n\nRESULT: fixed", request=request,
                          model="grok-4.7-high"))
    assert run.fix("grok")["rc"] == 75
    clock["now"] = 1_060
    assert run.fix("grok")["rc"] == 0
    assert (run.root / "state" / f"pr-{PR}-author-models").read_text() == "grok grok-4.7-high\n"


BASE_RULE = "do not run `git fetch`"


@pytest.mark.parametrize("fixer", ["codex", "grok"])
def test_the_fixer_sees_the_current_origin_main(run, fixer):
    main = advance_main(run)
    run.agent({})
    run.fix(fixer)
    assert sh(run.worktree, "git", "rev-parse", "origin/main") == main
    assert BASE_RULE in run.prompts[0] and f"Base facts: fetched just now, at `{main}`." in run.prompts[0]
    assert_writer_base(run, main)


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_failed_fetch_is_told_to_the_fixer_with_the_commit_it_has(run, fixer):
    main = move_main(run)
    sh(run.root / "origin.git", "git", "update-ref", "-d", "refs/heads/main")   # this run's fetch fails
    run.agent({})
    assert run.fix(fixer)["rc"] == 0
    assert (f"Base facts: the runner's fetch just before this run failed; `origin/main` is `{main}` "
            "from this tick's earlier fetch.") in run.prompts[0]
    assert_writer_base(run, main, "failed")


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_fixer_with_no_origin_main_is_told_so_and_still_runs(run, fixer):
    run.agent({})
    assert run.fix(fixer)["rc"] == 0 and len(run.agent_calls) == 1
    assert "Base facts: no `origin/main` is available." in run.prompts[0]
    assert_writer_base(run, "", "failed")


def test_a_long_branch_name_still_records_the_writers_base(tmp_path):
    branch = "あ" * 30
    sh(tmp_path, "git", "check-ref-format", "--branch", branch)
    head, base = "a" * 40, "b" * 40
    assert not base_note.write_record(tmp_path, branch, head, {"sha": base, "fetch": "fetched"}, "fix")
    assert base_note.read_record(tmp_path, branch) == {
        "head": head, "base": base, "fetch": "fetched", "role": "fix"}


@pytest.mark.parametrize("fixer, template", [("claude", "fix-prompt.md"), ("codex", "codex-fix-prompt.md"),
                                             ("grok", "grok-fix-prompt.md")])
def test_an_overridden_fix_template_still_gets_the_base_note(run, monkeypatch, fixer, template):
    from dataclasses import replace

    custom = run.root / "custom"
    custom.mkdir()
    (custom / template).write_text("Our own fix prompt.\n")
    init = fix.Runner.__init__

    def with_prompt_dir(self, *args, **kwargs):
        init(self, *args, **kwargs)
        self.env = replace(self.env, repo=replace(self.env.repo, prompt_dir=custom))

    monkeypatch.setattr(fix.Runner, "__init__", with_prompt_dir)
    main = advance_main(run)
    run.agent({})
    run.fix(fixer)
    assert run.prompts[0].startswith("Our own fix prompt.")
    assert BASE_RULE in run.prompts[0] and f"Base facts: fetched just now, at `{main}`." in run.prompts[0]


def test_a_replayed_reply_fix_keeps_the_base_of_its_run(run, monkeypatch):
    main = advance_main(run)
    run.agent(grok_plan("RESULT: fixed", request=BODY.replace("Disabled buttons.", "Corrected description")))
    record_author = fix.vendors.record_author
    monkeypatch.setattr(fix.vendors, "record_author", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        run.fix("grok")
    monkeypatch.setattr(fix.vendors, "record_author", record_author)
    move_main(run)
    forget_writer_record(run)
    assert run.fix("grok")["rc"] == 0 and len(run.agent_calls) == 1, run.runner_log()
    assert_writer_base(run, main)


def reject_pushes(run):
    hook = run.root / "origin.git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho rejected by policy >&2\nexit 1\n")
    hook.chmod(0o755)


def test_a_failed_push_hands_off(run):
    """A real `git push` the remote refuses is permanent: one worker, one handoff, no retry."""
    reject_pushes(run)
    run.agent({})
    assert run.fix()["rc"] == 1 and run.labelled() and len(run.agent_calls) == 1
    assert any(f"PR #{PR}: pushing fix failed" in line for line in run.runner_log())


def test_a_partial_fix_whose_push_fails_permanently_hands_off_with_the_workers_outcome(run, monkeypatch):
    from baton import handoff

    sent = []
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": sent.append((title, text)))
    reject_pushes(run)
    run.agent({"outcome": "RESULT: failed ran out of time"})
    assert run.fix()["rc"] == 1 and len(sent) == 1
    assert "ran out of time" in sent[0][1] and "pushing fix failed" in sent[0][1]


def test_an_unreadable_remote_ref_that_looks_transient_is_retried_not_handed_off(run, monkeypatch):
    from baton import handoff

    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    real = handoff.observe_remote

    def flaky(wt, branch):
        return (None, True) if clock["now"] < 1_060 else real(wt, branch)

    monkeypatch.setattr(handoff, "observe_remote", flaky)
    run.agent({})
    assert run.fix()["rc"] == 75 and not run.labelled() and len(run.agent_calls) == 1
    clock["now"] = 1_060
    assert run.fix()["rc"] == 0 and run.pushed() and not run.labelled()
    assert len(run.agent_calls) == 1


@pytest.mark.parametrize("interrupted", [False, True])
def test_a_recovered_remote_read_allows_the_second_due_push_to_succeed(run, monkeypatch, interrupted):
    from baton import common, handoff, session

    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    observe_remote = handoff.observe_remote
    monkeypatch.setattr(handoff, "observe_remote", lambda wt, branch: (
        (None, True) if clock["now"] == 1_000 else observe_remote(wt, branch)))
    pushes = []

    def flaky(*args, **kwargs):
        pushes.append(clock["now"])
        saved = handoff.load_retry(session.resolve(), "419", "fix_push_failed", str(PR))
        assert saved["continuation"]["remote"] == run.remote_head()
        if clock["now"] == 1_060:
            return common.PushResult(False, transient=True, detail="connection refused")
        return common.push(*args, **kwargs)

    monkeypatch.setattr(fix, "push", flaky)
    run.agent({})
    assert run.fix()["rc"] == 75 and not pushes
    clock["now"] = 1_060
    if interrupted:
        retry_path = handoff.retry_path(session.resolve(), "419", "fix_push_failed", str(PR))
        atomic_json = handoff.atomic_json

        def interrupt(path, data):
            if path == retry_path and data["continuation"]["remote"] is not None:
                raise InterruptedError("stopped while recording the remote baseline")
            atomic_json(path, data)

        with monkeypatch.context() as patch:
            patch.setattr(handoff, "atomic_json", interrupt)
            with pytest.raises(InterruptedError):
                run.fix()
    else:
        assert run.fix()["rc"] == 75
    assert not run.labelled()
    clock["now"] = 1_359
    first_push = [] if interrupted else [1_060]
    assert run.fix()["rc"] == 75 and pushes == first_push
    clock["now"] = 1_360
    assert run.fix()["rc"] == 0 and run.pushed() and not run.labelled()
    assert pushes == [*first_push, 1_360] and len(run.agent_calls) == 1


def test_an_unreadable_remote_ref_that_is_permanent_hands_off(run, monkeypatch):
    from baton import handoff

    monkeypatch.setattr(handoff, "observe_remote", lambda wt, branch: (None, False))
    run.agent({})
    assert run.fix()["rc"] == 1 and run.labelled() and not run.pushed()


@pytest.mark.parametrize("initially_transient", [False, True])
def test_a_permanently_unreadable_partial_push_ref_hands_off_with_the_worker_outcome(
        run, monkeypatch, initially_transient):
    from baton import handoff

    sent = []
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": sent.append((title, text)))
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(handoff, "observe_remote", lambda wt, branch: (
        None, initially_transient and clock["now"] == 1_000))
    monkeypatch.setattr(fix, "push", lambda *a, **k: pytest.fail("pushed without a remote baseline"))
    run.agent({"outcome": "RESULT: failed ran out of time"})
    if initially_transient:
        assert run.fix()["rc"] == 75 and not sent
        clock["now"] = 1_060
    assert run.fix()["rc"] == 1 and run.labelled()
    [(title, message)] = sent
    assert "pushing fix failed" in title
    assert "could not observe the remote ref" in message and "RESULT: failed ran out of time" in message
    assert len(run.agent_calls) == 1 and not run.pushed()


def test_a_missing_fix_push_record_hands_off_instead_of_running_the_worker_again(run, monkeypatch):
    from baton import common, handoff, session

    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    pushes = []

    def refused(*a, **k):
        pushes.append(1)
        return common.PushResult(False, transient=True, detail="refused")

    monkeypatch.setattr(fix, "push", refused)
    run.agent({}, {})
    assert run.fix()["rc"] == 75
    context = session.resolve()
    for path in (handoff.retry_path(context, "419", "fix_push_failed", str(PR)),
                 handoff.waiting_path(context, "419", "fix_push_failed", str(PR))):
        path.unlink(missing_ok=True)
    clock["now"] = 1_060
    assert run.fix()["rc"] == 1 and run.labelled()
    assert len(run.agent_calls) == 1 and len(pushes) == 1


def test_a_grok_run_with_no_commit_posts_one_discard_comment(run, monkeypatch):
    run.fake_gh.set(body="Original description.", headRefName="feature/no-issue")
    run.agent(grok_plan("Adopted.\n\nRESULT: fixed", request=BODY, commit=False))
    run.fix("grok")
    assert sum("baton-description-discarded" in c for c in run.comments()) == 1


@pytest.fixture
def deferred_push(monkeypatch):
    """A clock and a fix push that is transiently refused until the clock reaches 1_060."""
    return push_outage(monkeypatch, fix)


def test_a_transient_fix_push_defers_then_recovers_without_a_second_worker(run, deferred_push):
    """fix_push_failed: no early replay, one worker, landed after 60s (#151)."""
    from baton import handoff, session

    clock, pushes = deferred_push
    run.agent({})
    assert run.fix()["rc"] == 75
    assert len(run.agent_calls) == 1 and not run.labelled() and not run.pushed()
    env = session.resolve()
    saved = handoff.load_retry(env, "419", "fix_push_failed", str(PR))
    assert saved["attempts"] == 0 and re.fullmatch(r"[0-9a-f]{40}", saved["continuation"]["commit"])
    clock["now"] = 1_059
    before = len(pushes)
    assert run.fix()["rc"] == 75
    assert len(pushes) == before and len(run.agent_calls) == 1
    clock["now"] = 1_060
    assert run.fix()["rc"] == 0
    assert len(run.agent_calls) == 1 and run.pushed()
    assert 1_000 in pushes and 1_060 in pushes
    assert handoff.load_retry(env, "419", "fix_push_failed", str(PR)) is None


@pytest.mark.parametrize("switched", [False, True], ids=["same-vendor", "verification-switched-vendor"])
@pytest.mark.parametrize("legacy", [False, True], ids=["attributed", "legacy-record"])
def test_a_discard_posted_after_a_deferred_push_names_the_original_run(run, monkeypatch, deferred_push, switched, legacy):
    from baton import handoff, session

    clock, _ = deferred_push
    if switched:   # verification recovery hands the fix to another vendor before the push is saved
        monkeypatch.setattr(fix.Runner, "verify", lambda self, *a, **k: setattr(self, "verified_base", "origin/main") or (1, "lint broke", 0))
        monkeypatch.setattr(fix.Runner, "recover", lambda self, *a, **k: ("retry", "grok", 1))
        monkeypatch.setattr(fix.Runner, "verify_retry", lambda self, *a, **k: (0, "", 1))
    run.fake_gh.set(body=BODY, headRefName="cursor/issue-419")
    bad = "Task completion: partial\nTask completion: complete\n\n## What changed\nNope.\n"
    run.agent({"description": bad, "model": "m-orig"})
    assert run.fix()["rc"] == 75
    assert not [c for c in run.comments() if "baton-description-discarded" in c]
    if legacy:   # a record saved before the attribution existed
        env = session.resolve()
        saved = handoff.load_retry(env, "419", "fix_push_failed", str(PR))
        for key in ("description_by", "description_model"):
            saved["continuation"].pop(key)
        handoff.restore_retry(env, "419", "fix_push_failed", str(PR), saved)
        handoff.atomic_json(handoff.waiting_path(env, "419", "fix_push_failed", str(PR)),
                            {"episode": "419", "item": str(PR), "reason": "fix_push_failed",
                             "continuation": saved["continuation"]})
    clock["now"] = 1_060
    assert run.fix()["rc"] == 0 and len(run.agent_calls) == 1
    [discard] = [c for c in run.comments() if "baton-description-discarded" in c]
    # A legacy record has no run attribution: the notice names the saved fixer (the switched vendor).
    by, model = ("grok" if switched else "claude", "unknown") if legacy else ("claude", "m-orig")
    assert discard.startswith(f"<!-- baton-description-discarded by={by} model={model} -->\n")


def test_a_lost_fix_push_response_is_recognized_without_a_second_write(run, monkeypatch):
    """A push that landed before its answer was lost counts as success (#151)."""
    from baton import common

    pushes, real = [], common.push

    def write_then_fail(wt, ref, *, upstream=False, signoff=False):
        pushes.append(ref)
        result = real(wt, ref, upstream=upstream, signoff=signoff)
        assert result.ok
        return common.PushResult(False, transient=True, detail="connection reset")

    monkeypatch.setattr(fix, "push", write_then_fail)
    run.agent({})
    assert run.fix()["rc"] == 0 and run.pushed() and len(pushes) == 1


def test_an_exhausted_fix_push_hands_off_exactly_once(run, monkeypatch):
    from baton import common, handoff, session

    sent = []
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": sent.append((title, text)))

    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(fix, "push",
                        lambda *a, **k: common.PushResult(False, transient=True, detail="connection refused"))
    run.agent({})
    assert run.fix()["rc"] == 75
    for now in (1_060, 1_360):
        clock["now"] = now
        assert run.fix()["rc"] == (1 if now == 1_360 else 75)
    assert run.labelled() and len(run.agent_calls) == 1
    edits = [c for c in run.fake_gh.calls() if c[:2] == ["pr", "edit"] and "ready-for-human" in c]
    assert len(edits) == 1 and len(sent) == 1
    assert handoff.load_retry(session.resolve(), "419", "fix_push_failed", str(PR)) is None


def test_a_recovered_partial_push_keeps_the_original_handoff(run, monkeypatch):
    """After a partial push recovers, finish with fix_run_failed — not a second worker (#151)."""
    clock, pushes = push_outage(monkeypatch, fix)
    run.agent({"outcome": "RESULT: failed ran out of time"})
    assert run.fix()["rc"] == 75 and not run.labelled()
    clock["now"] = 1_060
    assert run.fix()["rc"] == 1 and run.pushed() and run.labelled()
    assert len(run.agent_calls) == 1
    assert any("fix failed" in line for line in run.runner_log())


def test_an_exhausted_partial_push_hands_off_once_with_the_workers_outcome(run, monkeypatch):
    from baton import common, handoff

    sent = []
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": sent.append((title, text)))
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(fix, "push", lambda *a, **k: common.PushResult(False, transient=True, detail="refused"))
    run.agent({"outcome": "RESULT: failed ran out of time"})
    assert run.fix()["rc"] == 75
    for now in (1_060, 1_360):
        clock["now"] = now
        run.fix()
    assert len(sent) == 1 and "ran out of time" in sent[0][1]


@pytest.mark.parametrize("damage", ["invalid JSON", "missing remote", "invalid description status"])
def test_a_damaged_fix_push_record_hands_off_without_replay(run, monkeypatch, damage):
    from baton import common, handoff, session

    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    pushes = []

    def refused(*args, **kwargs):
        pushes.append(clock["now"])
        return common.PushResult(False, transient=True, detail="connection refused")

    monkeypatch.setattr(fix, "push", refused)
    run.agent({})
    assert run.fix()["rc"] == 75
    env = session.resolve()
    path = handoff.retry_path(env, "419", "fix_push_failed", str(PR))
    if damage == "invalid JSON":
        path.write_text("{not-json")
    else:
        for record in (path, handoff.waiting_path(env, "419", "fix_push_failed", str(PR))):
            data = json.loads(record.read_text())
            if damage == "missing remote":
                del data["continuation"]["remote"]
            else:
                data["continuation"]["description_rc"] = -1
            record.write_text(json.dumps(data))
    clock["now"] = 1_060
    assert run.fix()["rc"] == 1 and run.labelled() and len(run.agent_calls) == 1
    assert pushes == [1_000] and not run.comments()


def test_a_remote_change_during_fix_push_wait_hands_off(run, monkeypatch):
    from baton import common, handoff

    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(fix, "push",
                        lambda *a, **k: common.PushResult(False, transient=True, detail="connection refused"))
    run.agent({})
    assert run.fix()["rc"] == 75
    # A different commit lands on the remote while we wait.
    other = run.root / "other"
    sh(run.root, "git", "clone", "-q", str(run.root / "origin.git"), str(other))
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid")):
        sh(other, "git", "config", key, value)
    sh(other, "git", "checkout", "-q", "cursor/issue-419")
    (other / "remote-change.txt").write_text("x\n")
    sh(other, "git", "add", "-A")
    sh(other, "git", "commit", "-q", "-m", "remote")
    sh(other, "git", "push", "-q", "origin", "HEAD:cursor/issue-419")
    clock["now"] = 1_060
    assert run.fix()["rc"] == 1 and run.labelled() and not run.pushed()
    assert len(run.agent_calls) == 1


def test_a_partial_fix_is_pushed_unverified_for_the_owner(run):
    run.agent({"outcome": "RESULT: failed ran out of time"})
    assert run.fix()["rc"] == 1 and run.pushed() and run.labelled()


def test_a_codex_failure_is_handed_off_before_its_reply_is_posted(run):
    run.agent({"outcome": "RESULT: failed no plan", "commit": False, "file": "something\n"})
    assert run.fix("codex")["rc"] == 1 and run.comments() == []


def test_a_codex_failure_still_pushes_the_commits_it_made(run):
    run.agent({"outcome": "RESULT: failed could not finish"})
    assert run.fix("codex")["rc"] == 1 and run.pushed() and run.labelled()
    assert run.comments() == []
    assert (run.root / "state" / f"pr-{PR}-contrib").read_text().startswith("codex ")


# --- a resumed no-commit write must not run over a dirty tree (#692) ------------------------------

def refuse_dirty_resume(run, clock, fixer, retry, *, after_refusal=None):
    """Dirty the tree, resume after the retry delay, and check the attempt fails with its pending writes dropped."""
    from baton import handoff, session
    edits = body_edits(run)
    (run.worktree / "stray.txt").write_text("x\n")
    clock["now"] = 1_060
    assert run.fix(fixer)["rc"] not in (0, 75)
    assert any("fix left uncommitted changes: stray.txt" in line for line in run.runner_log()), run.runner_log()
    assert len(run.agent_calls) == 1 and body_edits(run) == edits
    assert handoff.load_retry(session.resolve(), "419", retry, str(PR)) is None
    if after_refusal:
        after_refusal()
    # A later run replays none of the dropped writes.
    run.agent({"commit": False, "outcome": "RESULT: failed nothing to do"})
    run.fix(fixer)
    assert body_edits(run) == edits


def defer_task_write(run, monkeypatch, fixer):
    """A no-commit fix whose TASK write GitHub refuses (rc 75); returns the clock."""
    clock, _ = _flaky_edits(monkeypatch)
    run.fake_gh.set(body=BODY)
    run.agent(grok_plan("TASK: complete\nRESULT: fixed", commit=False) if fixer == "grok"
              else {**_TASK_REPLY, "commit": False})
    assert run.fix(fixer)["rc"] == 75
    return clock


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_deferred_task_write_is_dropped_when_the_tree_turns_dirty(run, monkeypatch, fixer):
    clock = defer_task_write(run, monkeypatch, fixer)
    refuse_dirty_resume(run, clock, fixer, "fix_task_write_failed")
    assert run.body() == BODY


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_deferred_checks_refresh_is_dropped_when_the_tree_turns_dirty(run, monkeypatch, fixer):
    clock, _ = _flaky_edits(monkeypatch)
    run.agent(recheck_plan(fixer))
    assert run.fix(fixer)["rc"] == 75
    refuse_dirty_resume(run, clock, fixer, "fix_checks_refresh_failed")
    assert section(run.body(), "Checks to verify") == "none"


def test_a_landed_checks_continuation_is_not_accepted_over_a_dirty_tree(run, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch, fail_until=0)
    run.agent(recheck_plan("claude"))
    with monkeypatch.context() as stopped:
        stopped.setattr(fix.Runner, "finish_checks", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            run.fix()
    assert section(run.body(), "Checks to verify") == "- /reader: colours"
    refuse_dirty_resume(run, clock, "claude", "fix_checks_refresh_failed")
    assert section(run.body(), "Checks to verify") == "- /reader: colours"


def test_a_deferred_description_write_is_dropped_when_the_tree_turns_dirty(run, monkeypatch):
    from baton import handoff
    clock, _ = _flaky_edits(monkeypatch)
    request = BODY.replace("Disabled buttons.", "Corrected description")
    run.agent(grok_plan("RESULT: fixed", request=request, commit=False))
    assert run.fix("grok")["rc"] == 75
    refuse_dirty_resume(run, clock, "grok", handoff.FIX_DESCRIPTION)
    assert run.body() == BODY and not (run.root / "ctx" / f"pr-{PR}-body.md").exists()
    assert not (run.root / "state" / f"grok-fix-task-{PR}").exists()


def test_a_saved_reply_request_is_dropped_when_the_tree_turns_dirty(run, monkeypatch):
    from baton import handoff
    request = BODY.replace("Disabled buttons.", "Corrected description")
    run.agent(grok_plan("RESULT: fixed", request=request, commit=False))
    with monkeypatch.context() as stopped:
        stopped.setattr(fix.Runner, "write_description", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            run.fix("grok")
    from baton import session
    task_file = run.root / "state" / f"grok-fix-task-{PR}"
    assert task_file.is_file()
    for reason in (handoff.FIX_DESCRIPTION, handoff.FIX_TASK, handoff.FIX_CHECKS):   # no retry of any kind saved
        assert handoff.load_retry(session.resolve(), "419", reason, str(PR)) is None
    refuse_dirty_resume(run, {"now": 1_000}, "grok", handoff.FIX_DESCRIPTION,
                        after_refusal=lambda: (not task_file.exists()) or pytest.fail("the task file survived"))
    assert run.body() == BODY and not (run.root / "ctx" / f"pr-{PR}-body.md").exists()


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_git_status_that_cannot_start_fails_the_no_commit_fix(run, fixer):
    real = fix.subprocess.run

    def run_git(cmd, *args, **kwargs):
        if "status" in cmd and "--porcelain" in cmd:
            raise FileNotFoundError("git vanished")
        return real(cmd, *args, **kwargs)
    run.agent(recheck_plan(fixer))
    from unittest import mock
    with mock.patch("baton.common.subprocess.run", run_git):
        rc = run.fix(fixer)["rc"]
    assert section(run.body(), "Checks to verify") == "none"
    assert rc not in (0, 75)
    assert any("git vanished" in line for line in run.runner_log()), run.runner_log()


def test_a_grok_fix_with_an_unreadable_head_fails_through_the_handler(run, make_head_unreadable):
    make_head_unreadable()
    run.agent({"commit": False, "outcome": "RESULT: failed nothing"})
    assert run.fix("grok")["rc"] not in (0, 75)
    assert any("git HEAD could not be read" in line for line in run.runner_log()), run.runner_log()
    assert not run.agent_calls


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_deferred_task_write_is_dropped_when_head_cannot_be_read_on_resume(run, monkeypatch, fixer, make_head_unreadable):
    clock = defer_task_write(run, monkeypatch, fixer)
    edits = body_edits(run)
    make_head_unreadable()
    clock["now"] = 1_060
    assert run.fix(fixer)["rc"] not in (0, 75)
    assert body_edits(run) == edits and run.body() == BODY
    assert any("git HEAD could not be read" in line for line in run.runner_log()), run.runner_log()
