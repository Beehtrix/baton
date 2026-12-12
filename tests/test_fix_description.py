"""The fix step: a PR description request from a fixer without GitHub access.

Split from tests/test_fix.py (#897); the shared fixtures and helpers stay there.
"""

from pathlib import Path

import pytest

from conftest import assert_one_header_and_defanged_quote, quoted_request
from baton import fix
from test_fix import (  # noqa: F401  (fixtures)
    BODY, CHECKED, COMPLETE, PR, _flaky_edits, _replay_when_due, advance_main, assert_writer_base, body_edits, env_ctx,
    fix_worktree, grok_plan, run, scratch_file, section, sh,
)


# --- a description request from a fixer without GitHub access ---------------------------------

NEW_DESCRIPTION = "## What changed\nCorrected text.\n\n## Checks to verify\nnone\n"


def test_a_noop_push_keeps_the_writers_original_base(run):
    original_head = run.remote_head()
    run.agent({"outcome": "RESULT: failed ran out of time"})
    main = advance_main(run)
    assert run.fix(head=original_head)["rc"] == 1 and run.pushed()
    assert_writer_base(run, main)
    partial_head = run.remote_head()
    assert partial_head != original_head

    # Retry against the same review head, keeping the partial commit.
    run.agent({"commit": False})
    new_main = advance_main(run)
    assert run.fix(head=original_head)["rc"] == 0
    assert len(run.agent_calls) == 2 and run.remote_head() == partial_head
    assert f"Base facts: fetched just now, at `{new_main}`." in run.prompts[-1]
    assert_writer_base(run, main)


def test_a_claude_fixer_can_submit_a_description_only_replacement(run):
    # #75: Claude gets the same snapshot + replacement channel as Codex; no commit is progress.
    head = sh(run.worktree, "git", "rev-parse", "HEAD")
    remote = sh(run.root / "origin.git", "git", "rev-parse", "cursor/issue-419")
    run.agent({"commit": False, "file": "## Must fix\n1. adopted — listed the commit\n\n"
                                        "## Checks to verify\nnone\n\nRESULT: fixed\n",
               "description": NEW_DESCRIPTION})
    assert run.fix()["rc"] == 0 and not run.labelled()
    path = Path(env_ctx(), f"pr-{PR}-description.md")
    assert str(path) in run.prompts[0]
    assert path.read_text().rstrip("\n") == BODY.rstrip("\n")
    assert "Corrected text." in run.body() and "Disabled buttons." not in run.body()
    assert "<!-- baton-task issue=419 completion=partial -->" in run.body() and "Refs #419" in run.body()
    assert section(run.body(), "Checks to verify") == "none"
    assert sh(run.worktree, "git", "rev-parse", "HEAD") == head
    assert sh(run.root / "origin.git", "git", "rev-parse", "cursor/issue-419") == remote == head


def test_a_codex_fixer_can_read_the_current_description(run):
    run.agent(dict(CHECKED))
    run.fix("codex")
    path = Path(env_ctx(), f"pr-{PR}-description.md")
    assert str(path) in run.prompts[0]
    assert path.read_text().rstrip("\n") == BODY.rstrip("\n")


def test_a_description_request_is_applied_with_the_runners_relation_and_the_fixers_recheck(run):
    run.agent({**CHECKED, "description": NEW_DESCRIPTION})
    assert run.fix("codex")["rc"] == 0 and run.pushed()
    assert "Corrected text." in run.body() and "Disabled buttons." not in run.body()
    assert "<!-- baton-task issue=419 completion=partial -->" in run.body() and "Refs #419" in run.body()
    assert section(run.body(), "Checks to verify") == "- /billing: colour"


def test_a_description_request_with_a_copied_header_and_a_quoted_marker_lands(run):
    request, quote = quoted_request(419, "partial")
    run.agent({**CHECKED, "description": request})
    assert run.fix("codex")["rc"] == 0 and run.pushed()
    assert_one_header_and_defanged_quote(run.body(), quote)


def test_a_description_only_fix_needs_no_commit(run):
    run.agent({**CHECKED, "commit": False, "description": NEW_DESCRIPTION})
    assert run.fix("codex")["rc"] == 0 and not run.labelled()
    assert "Corrected text." in run.body()


def test_a_description_request_cannot_clear_manual_checks_without_a_recheck(run):
    run.agent({"commit": False, "file": "## Must fix\n1. adopted\n\nRESULT: fixed\n", "description": NEW_DESCRIPTION})
    run.fix("codex")
    assert section(run.body(), "Checks to verify") == "Not re-checked after the fix run."


def test_an_invalid_description_request_keeps_the_body_and_still_pushes_the_commits(run):
    run.agent({**CHECKED, "description": "Closes #999\n\n## What changed\nOther.\n"})
    assert run.fix("codex")["rc"] == 0 and run.pushed() and not run.labelled()
    assert "Disabled buttons." in run.body() and "#999" not in run.body()
    assert any("description request not applied" in line for line in run.runner_log())
    assert any("a task PR cannot close an unrelated issue" in c for c in run.comments())


def _codes(monkeypatch):
    seen = []
    original = fix.Runner.handoff
    monkeypatch.setattr(fix.Runner, "handoff", lambda self, pr, code, title, text: (seen.append(code), original(self, pr, code, title, text))[1])
    return seen


@pytest.mark.parametrize("rc", [1, 2])
@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_description_failure_is_discarded_not_handed_off(run, monkeypatch, fixer, rc):
    """#141: a rejected or failed description request never hands off by itself. The Claude/Codex
    path continues (its checks refresh counts as a change); Grok's no-commit run stops as fix_no_commit."""
    if fixer == "grok" and rc == 1:
        pytest.skip("a GitHub failure defers the Grok path before any handoff")
    seen = _codes(monkeypatch)
    monkeypatch.setattr(fix.pr_helpers, "apply_body", lambda *a, **k: (rc, False, "something", False))
    run.agent(grok_plan("Adopted.\n\nRESULT: fixed", commit=False) if fixer == "grok" else {**CHECKED, "commit": False})
    run.fix(fixer)
    assert seen == ([] if fixer == "claude" else ["fix_no_commit"])


@pytest.mark.parametrize("rc, code", [(1, "fix_task_write_failed"), (2, "fix_task_invalid"), (3, "fix_task_invalid")])
def test_a_task_change_failure_is_classified_by_its_result(run, monkeypatch, rc, code):
    seen = _codes(monkeypatch)

    def fake_task(self, pr, url, **kwargs):
        if rc == 1:
            return self.handoff(pr, code, f"PR #{pr}: task completion change failed", url), False, ""
        return rc, False, ""

    monkeypatch.setattr(fix.Runner, "write_task", fake_task)
    run.agent({"reply": "TASK: partial\nRESULT: fixed", "file": "## Must fix\nnone\n\nRESULT: fixed\n", "commit": False})
    run.fix("claude")
    assert seen == [code]


def test_a_grok_task_change_that_is_unusable_is_invalid(run, monkeypatch):
    seen = _codes(monkeypatch)
    monkeypatch.setattr(fix.Runner, "write_task", lambda *a, **k: (2, False, ""))
    monkeypatch.setattr(fix.pr_helpers, "apply_body", lambda *a, **k: (0, False, "", False))
    run.agent(grok_plan("TASK: partial\nRESULT: fixed", commit=False))
    run.fix("grok")
    assert seen == ["fix_task_invalid"]


@pytest.mark.parametrize("fixer", ["grok", "codex"])
def test_a_copied_body_with_task_partial_on_a_complete_pr_is_refused(run, gh, fixer):
    initial = COMPLETE.replace("## Checks to verify\nnone", "## Checks to verify\n- /billing: badge")
    gh.set(body=initial)
    reply = "TASK: partial\nRESULT: fixed\n"
    if fixer == "grok":
        run.agent(grok_plan(reply, request=initial, commit=False))
    else:
        run.agent({"reply": reply, "file": reply, "description": initial, "commit": False})

    # Nothing else changed, so the refused write ends as fix_no_commit.
    assert run.fix(fixer)["rc"] == 1 and run.labelled() and not run.pushed_new
    assert run.body() == initial
    assert not [c for c in gh.calls() if c[:2] == ["pr", "edit"] and "--body-file" in c]


@pytest.mark.parametrize("fixer", ["grok", "codex"])
@pytest.mark.parametrize("body_says", ["partial", "complete"])
def test_task_partial_on_a_complete_pr_is_refused_but_the_commit_pushes(run, gh, fixer, body_says):
    # A fix never turns Closes #N into Refs #N, whichever completion the prose states.
    gh.set(body=COMPLETE, headRefName="cursor/issue-419")
    gh.fail("relation-after-body-edit")
    text = ("Task completion: partial\n\n## What changed\nFixed all items.\n\n## Checks to verify\nnone\n"
            if body_says == "partial" else
            "Task completion: complete\n\n## What changed\nFixed all items.\n\n## Checks to verify\nnone\n")
    if fixer == "grok":
        run.agent(grok_plan("Adopted.\n\n## Checks to verify\nnone\n\nTASK: partial\nRESULT: fixed",
                              request=text))
    else:
        run.agent({**CHECKED, "description": text, "reply": "Adopted.\nTASK: partial\nRESULT: fixed\n"})
    assert run.fix(fixer)["rc"] == 0 and run.pushed() and not run.labelled()
    assert "completion=complete" in run.body() and "Closes #419" in run.body()
    assert "Fixed all items." not in run.body() and "completion=partial" not in run.body()
    assert any("description request not applied" in line for line in run.runner_log())


@pytest.mark.parametrize("fixer", ["grok", "codex"])
@pytest.mark.parametrize("directory", [True, False], ids=["directory", "no-relation"])
def test_a_rejected_request_reports_the_exact_reason(run, gh, fixer, directory, macos_unlink):
    reply = "TASK: partial\nRESULT: fixed"
    if directory:
        reason = "description request must be a non-empty regular file and cannot be a symlink"
        gh.set(body=COMPLETE)
    else:
        reason = "cannot determine the PR's issue and task completion"
        sh(run.worktree, "git", "checkout", "-q", "-b", "feature/no-issue")
        sh(run.worktree, "git", "push", "-q", "origin", "HEAD:refs/heads/feature/no-issue")
        gh.set(body="Original description.", headRefName="feature/no-issue")
    plan = grok_plan(reply, request=BODY) if fixer == "grok" else {**CHECKED, "reply": reply, "description": BODY}
    run.agent({**plan, "request_directory": directory})
    assert run.fix(fixer)["rc"] == 0 and not run.labelled()
    branch = "cursor/issue-419" if directory else "feature/no-issue"
    assert sh(run.root / "origin.git", "git", "rev-parse", branch) == sh(run.worktree, "git", "rev-parse", "HEAD")
    assert any(f"description request not applied ({fixer})" in line and reason in line for line in run.runner_log())
    assert f"Discarded the PR description request from {fixer}.\n\n{reason}" in [
        comment.split("\n", 1)[-1] for comment in run.comments()
    ]
    if directory:
        assert "completion=complete" in run.body() and "Closes #419" in run.body()
        assert run.requests and not any(path.exists() for path in run.requests)


@pytest.mark.parametrize("fixer", ["grok", "codex"])
@pytest.mark.parametrize("reply,description", [
    ("RESULT: fixed\n", "Task completion: partial\n\n## What changed\nNope.\n"),
    ("TASK: complete\nRESULT: fixed\n", "Task completion: partial\n\n## What changed\nNope.\n"),
    ("RESULT: fixed\n", "Task completion: partial\nTask completion: complete\n\n## What changed\nNope.\n"),
])
def test_a_rejected_body_never_reaches_the_pr(run, gh, fixer, reply, description):
    # Acceptance 2: no TASK / TASK confirms live / conflicting fields — replacement stays off the PR.
    gh.set(body=COMPLETE, headRefName="cursor/issue-419")
    if fixer == "grok":
        run.agent(grok_plan(reply, request=description))
    else:
        run.agent({**CHECKED, "description": description, "reply": reply})
    out = run.fix(fixer)
    assert out["rc"] == 0 and not run.labelled() and run.pushed()
    assert "Disabled buttons." in run.body() and "Nope." not in run.body()
    assert "completion=complete" in run.body() and "Closes #419" in run.body()
    assert any("description request not applied" in line for line in run.runner_log())


@pytest.mark.parametrize("fixer", ["grok", "codex"])
def test_a_rejected_body_with_task_partial_still_pushes_without_retargeting(run, gh, monkeypatch, fixer):
    # Acceptance 3: rejected description, valid TASK: partial → push, Refs, shared handoff with reason.
    gh.set(body=COMPLETE, headRefName="cursor/issue-419")
    bad = "Task completion: partial\nTask completion: complete\n\n## What changed\nNope.\n"
    if fixer == "grok":
        run.agent(grok_plan("## Checks to verify\nnone\n\nTASK: partial\nRESULT: fixed", request=bad))
    else:
        run.agent({**CHECKED, "description": bad, "reply": "TASK: partial\nRESULT: fixed\n"})
    label_heads = []
    call_gh = fix.pr_helpers.gh

    def observe_label(*args, **kwargs):
        if args[:2] == ("pr", "edit") and "--add-label" in args and "ready-for-human" in args:
            label_heads.append(run.remote_head())
        return call_gh(*args, **kwargs)

    monkeypatch.setattr(fix.pr_helpers, "gh", observe_label)
    run.watch_pushes()
    assert run.fix(fixer)["rc"] == 0 and run.pushed() and not run.labelled()
    assert label_heads == []
    assert run.push_attempts() == ["push"]
    assert "Nope." not in run.body() and "Disabled buttons." in run.body()
    assert "completion=complete" in run.body() and "Closes #419" in run.body()
    assert any("description request not applied" in line and "conflicting" in line
               for line in run.runner_log())


@pytest.mark.parametrize("fixer", ["grok", "codex"])
def test_a_rejected_body_does_not_hide_a_failed_task_retarget(run, gh, fixer):
    # Live body has a closing keyword in prose, so retarget to partial fails; the rejected
    # body must not swallow that failure.
    gh.set(body=COMPLETE.replace("Disabled buttons.", "Disabled buttons. Fixes #419 too."),
           headRefName="cursor/issue-419")
    bad = "Task completion: partial\nTask completion: complete\n\n## What changed\nNope.\n"
    if fixer == "grok":
        run.agent(grok_plan("## Checks to verify\nnone\n\nTASK: partial\nRESULT: fixed", request=bad))
    else:
        run.agent({**CHECKED, "description": bad, "reply": "TASK: partial\nRESULT: fixed\n"})
    run.fix(fixer)
    assert any("task completion change failed" in line for line in run.runner_log())
    assert "completion=complete" in run.body()


@pytest.mark.parametrize("fixer", ["grok", "codex"])
def test_a_rejected_body_with_no_commit_hands_off_without_pushing(run, gh, fixer):
    gh.set(body=COMPLETE, headRefName="cursor/issue-419")
    bad = "Task completion: partial\n\n## What changed\nNope.\n"   # no TASK line
    if fixer == "grok":
        run.agent(grok_plan("RESULT: fixed", request=bad, commit=False))
    else:
        run.agent({"commit": False, "description": bad, "reply": "RESULT: fixed\n", "file": "RESULT: fixed\n"})
    run.watch_pushes()
    assert run.fix(fixer)["rc"] == 1 and run.labelled()
    assert run.push_attempts() == []
    assert "Nope." not in run.body() and "Closes #419" in run.body()
    assert any("description request not applied" in line for line in run.runner_log())


@pytest.mark.parametrize("fixer", ["grok", "codex"])
@pytest.mark.parametrize("completion", ["partial", "complete"])
def test_an_identical_canonical_body_pushes_without_a_description_write(run, gh, fixer, completion):
    live = BODY if completion == "partial" else COMPLETE
    gh.set(body=live, headRefName="cursor/issue-419")
    reply = "## Checks to verify\nnone\n\nRESULT: fixed"
    if fixer == "grok":
        run.agent(grok_plan(reply, request=live))
    else:
        run.agent({**CHECKED, "file": reply + "\n", "description": live, "reply": reply + "\n"})
    before = run.body()
    edits = [c for c in gh.calls() if c[:2] == ["pr", "edit"] and "--body-file" in c]
    assert run.fix(fixer)["rc"] == 0 and run.pushed() and not run.labelled()
    assert run.body() == before
    assert [c for c in gh.calls() if c[:2] == ["pr", "edit"] and "--body-file" in c] == edits
    assert not any("description request not applied" in line for line in run.runner_log())
    assert section(run.body(), "Checks to verify") == "none"


@pytest.mark.parametrize("fixer", ["grok", "codex"])
def test_an_identical_body_with_no_commit_hands_off(run, gh, fixer):
    gh.set(body=COMPLETE, headRefName="cursor/issue-419")
    if fixer == "grok":
        run.agent(grok_plan("RESULT: fixed", request=COMPLETE, commit=False))
    else:
        run.agent({**CHECKED, "commit": False, "description": COMPLETE, "reply": "RESULT: fixed\n",
                   "file": "RESULT: fixed\n"})
    run.watch_pushes()
    assert run.fix(fixer)["rc"] == 1 and run.labelled()
    assert run.push_attempts() == []
    assert not any("description request not applied" in line for line in run.runner_log())


@pytest.mark.parametrize("fixer", ["grok", "codex"])
@pytest.mark.parametrize("progress", ["task", "checks"])
def test_a_rejected_body_with_other_progress_continues_without_push(run, gh, fixer, progress):
    gh.set(body=BODY if progress == "task" else COMPLETE, headRefName="cursor/issue-419")
    bad = "Task completion: partial\nTask completion: complete\n\n## What changed\nNope.\n"
    if progress == "task":
        reply = "TASK: complete\nRESULT: fixed"
        file = "## Must fix\n1. adopted\n\nRESULT: fixed\n"
    else:
        reply = "## Checks to verify\n- /billing: badge\n\nRESULT: fixed"
        file = "## Must fix\n1. adopted\n\n## Checks to verify\n- /billing: badge\n\nRESULT: fixed\n"
    if fixer == "grok":
        run.agent(grok_plan(reply, request=bad, commit=False))
    else:
        run.agent({**CHECKED, "commit": False, "description": bad, "reply": reply + "\n", "file": file})
    run.watch_pushes()
    assert run.fix(fixer)["rc"] == 0 and not run.labelled()
    assert run.push_attempts() == []
    assert "Nope." not in run.body()
    if progress == "task":
        assert "completion=complete" in run.body() and "Closes #419" in run.body()
    else:
        assert section(run.body(), "Checks to verify") == "- /billing: badge"
    assert any("description request not applied" in line for line in run.runner_log())


@pytest.mark.parametrize("fixer", ["claude", "codex"])
def test_a_github_description_failure_still_pushes_for_claude_and_codex(run, gh, fixer):
    # Only the description edit fails; matching `none` checks need no body write after push.
    request = BODY.replace("Disabled buttons.", "Corrected text.")
    gh.fail("edit-before-write")
    run.agent({"file": "## Must fix\n1. adopted\n\n## Checks to verify\nnone\n\nRESULT: fixed\n",
               "description": request})
    assert run.fix(fixer)["rc"] == 0 and run.pushed() and not run.labelled()
    assert "Disabled buttons." in run.body() and "Corrected text." not in run.body()
    assert any("GitHub could not update the PR description" in line for line in run.runner_log())
    assert any("GitHub could not update the PR description" in c for c in run.comments())


def test_a_rejected_description_comment_failure_still_returns_zero(run, gh):
    run.agent({**CHECKED, "description": "Closes #999\n\n## What changed\nOther.\n"})
    gh.fail("comment")
    assert run.fix("codex")["rc"] == 0 and run.pushed() and not run.labelled()
    assert "Disabled buttons." in run.body() and "#999" not in run.body()
    assert any("description request not applied" in line for line in run.runner_log())


def test_grok_verify_failure_beats_a_description_handoff(run, gh):
    gh.set(body=COMPLETE, headRefName="cursor/issue-419")
    bad = "Task completion: partial\n\n## What changed\nNope.\n"   # no TASK: → rejected body
    run.verify_script("lint broke")
    # Repair also fails so verification hands off before the description handoff.
    run.agent(grok_plan("RESULT: fixed", request=bad),
              {"commit": False, "outcome": "RESULT: failed stuck"})
    assert run.fix("grok")["rc"] == 1 and run.labelled() and not run.pushed()
    assert any("<!-- baton-verify-failed -->" in c for c in run.comments())
    assert "description request not applied" not in "\n".join(run.runner_log())


def test_grok_defers_body_and_task_then_resumes_without_an_agent(run, monkeypatch):
    # Acceptance 4: matching partial body + TASK on live complete; GitHub edit fails, then resumes.
    clock, _ = _flaky_edits(monkeypatch)
    run.fake_gh.set(body=BODY, headRefName="cursor/issue-419")
    text = "Task completion: complete\n\n## What changed\nFixed all items.\n\n## Checks to verify\nnone\n"
    run.agent(grok_plan("## Checks to verify\nnone\n\nTASK: complete\nRESULT: fixed", request=text))
    assert run.fix("grok")["rc"] == 75 and len(run.agent_calls) == 1 and not run.labelled()
    assert run.body() == BODY
    clock["now"] = 1_060
    assert run.fix("grok")["rc"] == 0 and len(run.agent_calls) == 1 and run.pushed()
    assert "completion=complete" in run.body() and "Closes #419" in run.body()
    assert "Fixed all items." in run.body()


def test_a_lost_task_write_response_is_recognized_without_a_second_write(run, gh):
    """A TASK: edit that landed before its answer was lost counts as success (#151)."""
    initial = BODY.replace("## Checks to verify\nnone", "## Checks to verify\n- /billing: badge")
    gh.set(body=initial, headRefName="cursor/issue-419")
    run.agent(grok_plan("Agreed.\nTASK: complete\nRESULT: fixed", commit=False))
    gh.fail("edit")
    assert run.fix("grok")["rc"] == 0 and len(run.agent_calls) == 1 and not run.labelled()
    assert "completion=complete" in run.body() and "Closes #419" in run.body()
    assert section(run.body(), "Checks to verify") == "- /billing: badge"
    assert len([c for c in gh.calls() if c[:2] == ["pr", "edit"] and "--body-file" in c]) == 1


def test_a_transient_task_write_defers_then_recovers_without_a_second_worker(run, monkeypatch):
    """fix_task_write_failed: no early replay, one worker, body updated after 60s (#151)."""
    from baton import handoff, session

    clock, edits = _flaky_edits(monkeypatch)
    initial = BODY.replace("## Checks to verify\nnone", "## Checks to verify\n- /billing: badge")
    run.fake_gh.set(body=initial, headRefName="cursor/issue-419")
    run.agent(grok_plan("Agreed.\nTASK: complete\nRESULT: fixed", commit=False))
    assert run.fix("grok")["rc"] == 75 and len(run.agent_calls) == 1 and not run.labelled()
    env = session.resolve()
    saved = handoff.load_retry(env, "419", "fix_task_write_failed", str(PR))
    assert saved["attempts"] == 0 and saved["continuation"]["want"] == "complete"
    _replay_when_due(run, clock, edits)
    assert "completion=complete" in run.body() and section(run.body(), "Checks to verify") == "- /billing: badge"
    assert 1_000 in edits and 1_060 in edits
    assert handoff.load_retry(env, "419", "fix_task_write_failed", str(PR)) is None


def test_a_permanent_task_write_failure_hands_off_without_a_deferral(run, gh):
    initial = BODY.replace("## Checks to verify\nnone", "## Checks to verify\n- /billing: badge")
    gh.set(body=initial, headRefName="cursor/issue-419")
    run.agent(grok_plan("Agreed.\nTASK: complete\nRESULT: fixed", commit=False))
    gh.fail("edit-before-write")
    assert run.fix("grok")["rc"] == 1 and run.labelled() and len(run.agent_calls) == 1
    assert run.body() == initial
    assert any("task completion change failed" in line for line in run.runner_log())


def test_grok_discards_a_request_it_cannot_read_the_body_for_then_hands_off_no_commit(run, gh, monkeypatch):
    # Section 5: nothing was captured to replay, so the request is discarded and the
    # no-commit fix hands off under its own reason, not a description reason.
    run.agent(grok_plan("RESULT: fixed", request=BODY, commit=False))
    real_view = fix.pr_helpers.view
    monkeypatch.setattr(fix.pr_helpers, "view", lambda pr, fields: None if "body" in fields else real_view(pr, fields))
    assert run.fix("grok")["rc"] == 1 and len(run.agent_calls) == 1 and run.labelled()
    assert run.body() == BODY
    assert any("made no commit" in line for line in run.runner_log())


@pytest.mark.parametrize("request_kind", ["task-only", "rejected"])
def test_a_deferred_task_change_preserves_the_owners_issue_correction(run, monkeypatch, request_kind):
    """An issue change during a category-1 task wait hands off (#151)."""
    import subprocess
    from baton import handoff

    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(fix.pr_helpers, "sleep", lambda *_: None)
    call = fix.pr_helpers.call
    run.fake_gh.set(body=BODY, headRefName="owner-branch")
    request = None if request_kind == "task-only" else BODY.replace("issue=419", "issue=999")
    reply = "## Checks to verify\nnone\n\nTASK: complete\nRESULT: fixed"
    run.agent(grok_plan(reply, request=request, commit=False))

    def flaky(*args, input=None, limit=None):
        if args[:2] == ("pr", "edit") and "--body-file" in args and clock["now"] < 1_060:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(fix.pr_helpers, "call", flaky)
    assert run.fix("grok")["rc"] == 75

    corrected = BODY.replace("419", "420").replace("## Checks to verify\nnone", "## Checks to verify\n- Owner check")
    run.fake_gh.set(body=corrected)
    clock["now"] = 1_060
    assert run.fix("grok")["rc"] == 1 and run.labelled()
    assert run.body() == corrected
    assert len(run.agent_calls) == 1


@pytest.mark.parametrize("outcome", ["RESULT: failed boom", "RESULT: needs-info", "RESULT: fixed"])
def test_grok_does_not_resume_a_run_interrupted_before_checks_are_saved(run, gh, monkeypatch, outcome):
    from baton import pr as pr_helpers
    request = BODY.replace("Disabled buttons.", "Stale description.")
    first = grok_plan(f"## Checks to verify\n- /old: badge\n\n{outcome}", request=request, commit=False)
    run.agent({**first, "outcome": outcome},
              grok_plan("## Checks to verify\n- /new: badge\n\nRESULT: fixed", commit=False))
    with monkeypatch.context() as patch:
        def interrupt(*args):
            raise KeyboardInterrupt
        patch.setattr(pr_helpers, "split_checks", interrupt)
        with pytest.raises(KeyboardInterrupt):
            run.fix("grok")
    assert run.body() == BODY
    assert run.fix("grok")["rc"] == 0 and len(run.agent_calls) == 2
    assert section(run.body(), "Checks to verify") == "- /new: badge"
    assert "Stale description." not in run.body()


def test_grok_applies_task_after_a_rejected_body_when_the_write_lands(run, gh):
    """Invalid description is discarded; a lost TASK: response still counts as success (#151)."""
    gh.set(body=BODY, headRefName="cursor/issue-419")
    bad = "Task completion: partial\nTask completion: complete\n\n## What changed\nNope.\n"
    run.agent(grok_plan("TASK: complete\nRESULT: fixed", request=bad, commit=False))
    gh.fail("edit")
    assert run.fix("grok")["rc"] == 0 and len(run.agent_calls) == 1 and not run.labelled()
    assert "Nope." not in run.body() and "completion=complete" in run.body() and "Closes #419" in run.body()
    assert any("description request not applied" in line for line in run.runner_log())


def test_grok_lost_body_response_still_counts_on_resume(run, gh):
    # Lost success response: fake gh writes then fails; look-before-decide finishes without a wait.
    gh.set(body=BODY, headRefName="cursor/issue-419")
    text = BODY.replace("Disabled buttons.", "Fixed all items.")
    run.agent(grok_plan("## Checks to verify\nnone\n\nTASK: complete\nRESULT: fixed",
                          request=text, commit=False))
    gh.fail("edit")
    assert run.fix("grok")["rc"] == 0 and len(run.agent_calls) == 1 and not run.labelled()
    assert "Fixed all items." in run.body() and "completion=complete" in run.body()
    assert len([c for c in gh.calls() if c[:2] == ["pr", "edit"] and "--body-file" in c]) == 1


def test_a_transient_description_edit_defers_then_recovers_without_a_second_worker(run, monkeypatch):
    """Grok description edits wait for the shared 60s budget, then recover without a second worker (#151)."""
    from baton import handoff, session

    clock, edits = _flaky_edits(monkeypatch)
    request = BODY.replace("Disabled buttons.", "Corrected description")
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", request=request, commit=False))
    assert run.fix("grok")["rc"] == 75 and len(run.agent_calls) == 1 and not run.labelled()
    saved = handoff.load_retry(session.resolve(), "419", "fix_description_write_failed", str(PR))
    assert saved["attempts"] == 0 and saved["due"] == 1_060
    _replay_when_due(run, clock, edits)
    assert "Corrected description" in run.body() and "Disabled buttons." not in run.body()
    assert not run.labelled()
    assert not list((run.root / "state").glob("handoff-*-*fix_description_write_failed.json"))


def test_a_description_request_from_an_earlier_run_is_not_applied(run):
    stale = scratch_file(f"fix-{PR}.md.body")
    stale.parent.mkdir(exist_ok=True)
    stale.write_text(NEW_DESCRIPTION)
    run.agent(dict(CHECKED))
    assert run.fix("codex")["rc"] == 0
    assert "Disabled buttons." in run.body()


def test_a_failed_fix_does_not_apply_its_description_request(run):
    run.agent({"outcome": "RESULT: needs-info", "commit": False, "file": "1. which?\n", "description": NEW_DESCRIPTION})
    assert run.fix("codex")["rc"] == 1
    assert "Disabled buttons." in run.body()


def test_a_quota_pause_defers_with_the_vendor_and_reason(run):
    run.agent({"rc": 75})
    out = run.fix()
    assert (out["rc"], out["defer_vendor"], out["defer"]) == (75, "claude", "quota exhausted")
    assert not run.labelled()


# --- a fix never publishes a body that would create a partial task PR (ADR 0043, #871) ---------------

OWNER_BODY = "Refs #419\n\n## What changed\nOld text.\n\n## Checks to verify\nnone\n"
OWNER_TEXT = "## What changed\nNew text.\n\n## Checks to verify\nnone\n"
OWNER_QUOTED = OWNER_TEXT.replace("New text.", "New text, quoting " + "<!-- " + "baton-x -->" + " inline.")
REVISED = "## What changed\nRevised.\n\n## Checks to verify\nnone\n"


def saved_writes(run):
    return sorted(path.name for path in (run.root / "state").glob("handoff-*-fix_*_write_failed.json"))


def tamper(reason, **changes):
    """Replace the saved write's binding, as an earlier release or a hand edit could have left it."""
    from baton import handoff, session
    env = session.resolve()
    saved = handoff.load_retry(env, "419", reason, str(PR))
    assert handoff.prepare_retry(env, "419", reason, str(PR), {**saved["continuation"], **changes})


def partial_of(body):
    from baton import pr_contract
    return pr_contract.retarget(body, "419", "partial").rstrip("\n")


@pytest.mark.parametrize("want", ["TASK: partial\n", ""])
def test_a_refused_description_saves_no_retry_and_never_defers(run, gh, monkeypatch, want):
    _flaky_edits(monkeypatch)
    gh.set(body=COMPLETE, headRefName="cursor/issue-419")
    text = "Task completion: partial\n\n## What changed\nFixed all items.\n\n## Checks to verify\nnone\n"
    run.agent(grok_plan(f"## Checks to verify\nnone\n\n{want}RESULT: fixed", request=text))
    assert run.fix("grok")["rc"] in (0, 1) and saved_writes(run) == []
    assert run.body() == COMPLETE and body_edits(run) == 0


def test_a_task_partial_on_a_complete_pr_posts_the_discard_comment_and_sends_nothing(run, gh):
    gh.set(body=COMPLETE, headRefName="cursor/issue-419")
    run.agent(grok_plan("TASK: partial\nRESULT: fixed", request="## What changed\nX.\n", commit=False))
    assert run.fix("grok")["rc"] == 1 and run.labelled()   # nothing else changed: fix_no_commit
    assert run.body() == COMPLETE and body_edits(run) == 0
    assert any("baton-description-discarded by=grok" in c for c in run.comments())


@pytest.mark.parametrize("reason", ["fix_description_write_failed", "fix_task_write_failed"])
def test_a_resumed_unlanded_write_that_would_create_a_partial_task_pr_is_refused(run, gh, monkeypatch, reason):
    clock, _ = _flaky_edits(monkeypatch)
    gh.set(body=BODY, headRefName="cursor/issue-419")
    if reason.startswith("fix_description"):
        run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", request=REVISED, commit=False))
    else:
        run.agent(grok_plan("TASK: complete\nRESULT: fixed", commit=False))
    assert run.fix("grok")["rc"] == 75 and saved_writes(run)
    # The live PR is a complete task PR now; the saved write would turn it into a partial one.
    gh.set(body=COMPLETE)
    tamper(reason, starting=COMPLETE.rstrip("\n"), intended=partial_of(COMPLETE), want="partial",
           original_completion="complete")
    clock["now"] = 1_060
    run.fix("grok")
    assert body_edits(run) == 0 and run.body() == COMPLETE and saved_writes(run) == []


def test_a_saved_partial_write_that_already_landed_is_not_resent_or_undone(run, gh, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    gh.set(body=BODY, headRefName="cursor/issue-419")
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", request=REVISED, commit=False))
    assert run.fix("grok")["rc"] == 75
    landed = BODY.replace("Disabled buttons.", "Revised.")
    gh.set(body=landed)
    tamper("fix_description_write_failed", intended=landed.rstrip("\n"), want="partial", original_completion="partial")
    clock["now"] = 1_060
    assert run.fix("grok")["rc"] == 0
    assert run.body() == landed and body_edits(run) == 0 and saved_writes(run) == []


def test_a_saved_write_from_partial_to_a_complete_body_still_lands(run, gh, monkeypatch):
    from baton import pr_contract
    clock, _ = _flaky_edits(monkeypatch)
    gh.set(body=BODY, headRefName="cursor/issue-419")
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", request=REVISED, commit=False))
    assert run.fix("grok")["rc"] == 75
    revised = BODY.replace("Disabled buttons.", "Revised.")
    tamper("fix_description_write_failed", intended=pr_contract.retarget(revised, "419", "complete").rstrip("\n"),
           want="complete", original_completion="partial")
    clock["now"] = 1_060
    out = run.fix("grok")
    assert out["rc"] == 0, "\n".join(run.runner_log())
    assert "completion=complete" in run.body() and "Closes #419" in run.body() and "Revised." in run.body()


@pytest.mark.parametrize("fixer", ["grok", "codex"])
def test_a_description_edit_on_an_owner_refs_branch_carries_no_task_marker(run, gh, fixer):
    from baton import pr_contract
    gh.set(body=OWNER_BODY, headRefName="owner-branch")
    run.agent(grok_plan("RESULT: fixed", request=OWNER_QUOTED, commit=False) if fixer == "grok"
              else {**CHECKED, "description": OWNER_QUOTED, "reply": "RESULT: fixed\n", "commit": False})
    assert run.fix(fixer)["rc"] == 0 and "New text, quoting" in run.body()
    assert "baton-task" not in run.body() and run.body().startswith("Refs #419")
    assert "quoting <!-- baton\u200b-x --> inline" in run.body()
    live = {"body": run.body(), "headRefName": "owner-branch"}
    assert pr_contract.relation(live) == ("419", "partial") and not pr_contract.partial_task(run.body(), "owner-branch")


def test_task_partial_on_an_owner_refs_branch_is_refused(run, gh):
    gh.set(body=OWNER_BODY, headRefName="owner-branch")
    run.agent(grok_plan("TASK: partial\nRESULT: fixed", request=OWNER_TEXT, commit=False))
    run.fix("grok")
    assert run.body() == OWNER_BODY and body_edits(run) == 0 and saved_writes(run) == []


def test_a_complete_owner_description_edit_keeps_the_complete_marker(run, gh):
    gh.set(body="Closes #419\n\n## What changed\nOld text.\n", headRefName="owner-branch")
    run.agent(grok_plan("RESULT: fixed", request=OWNER_TEXT, commit=False))
    assert run.fix("grok")["rc"] == 0
    assert "completion=complete" in run.body() and "Closes #419" in run.body() and "New text." in run.body()


def test_task_partial_without_a_description_request_on_a_complete_pr_changes_nothing(run, gh):
    gh.set(body=COMPLETE, headRefName="cursor/issue-419")
    run.agent(grok_plan("TASK: partial\nRESULT: fixed", commit=False))
    assert run.fix("grok")["rc"] == 1 and run.labelled()   # fix_no_commit
    assert run.body() == COMPLETE and body_edits(run) == 0 and saved_writes(run) == []


def test_a_saved_task_partial_on_a_complete_pr_with_no_request_resumes_to_fix_no_commit(run, gh):
    gh.set(body=COMPLETE, headRefName="cursor/issue-419")
    state = run.root / "state"
    (state / f"grok-fix-task-{PR}").write_text("partial\n\n\n")   # saved want=partial, no description request
    (state / f"grok-fix-base-{PR}").write_text(run.remote_head() + "\n")
    assert run.fix("grok")["rc"] == 1 and run.labelled() and not run.agent_calls   # fix_no_commit, no fresh reply
    assert run.body() == COMPLETE and body_edits(run) == 0 and saved_writes(run) == []


def test_a_checks_refresh_that_would_make_a_markerless_complete_pr_partial_is_refused(run, gh):
    gh.set(body="Closes #419\n\n## What changed\nOld.\n\n## Checks to verify\nnone\n", headRefName="cursor/issue-419")
    run.agent({"file": "## Must fix\n1. adopted\n\n## Checks to verify\nRefs #419\n\nRESULT: fixed\n"})
    assert run.fix()["rc"] == 0
    assert "Refs #419" not in run.body() and body_edits(run) == 0 and saved_writes(run) == []


def test_task_complete_on_an_owner_refs_branch_closes_the_issue(run, gh):
    gh.set(body=OWNER_BODY, headRefName="owner-branch")
    run.agent(grok_plan("TASK: complete\nRESULT: fixed", request=OWNER_TEXT, commit=False))
    assert run.fix("grok")["rc"] == 0
    assert "completion=complete" in run.body() and "Closes #419" in run.body() and "New text." in run.body()


@pytest.mark.parametrize("task", ["", "TASK: partial\n"])
def test_a_text_edit_on_a_live_partial_task_pr_keeps_it_partial(run, gh, task):
    gh.set(body=BODY, headRefName="cursor/issue-419")
    run.agent(grok_plan(f"{task}RESULT: fixed", request=REVISED))
    assert run.fix("grok")["rc"] == 0
    assert "Revised." in run.body() and "completion=partial" in run.body() and "Refs #419" in run.body()
