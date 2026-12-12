"""The fix step: deferred writes keep the rest of the fix (#151).

Split from tests/test_fix.py (#897); the shared fixtures and helpers stay there.
"""

import json
from pathlib import Path

import pytest

from baton import fix
from test_fix import (  # noqa: F401  (fixtures)
    BODY, COMPLETE, PR, _TASK_REPLY, _flaky_edits, advance_main, assert_writer_base, fix_worktree, grok_plan,
    move_main, run, section,
)


def test_a_deferred_task_write_resumes_verify_and_push_without_a_second_worker(run, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    run.verify_gate_script("")
    run.fake_gh.set(body=BODY)
    run.agent(_TASK_REPLY)
    main = advance_main(run)
    assert run.fix("claude")["rc"] == 75
    assert run.pushed_new and not run.gate_ran() and len(run.agent_calls) == 1
    move_main(run)
    clock["now"] = 1_060
    assert run.fix("claude")["rc"] == 0
    assert run.gate_ran()
    assert len(run.agent_calls) == 1 and run.pushed() and not run.labelled()
    assert "completion=complete" in run.body()
    assert_writer_base(run, main)


def test_a_restart_after_the_task_edit_continues_without_another_edit_or_worker(run, monkeypatch):
    clock, edits = _flaky_edits(monkeypatch)
    run.fake_gh.set(body=BODY)
    run.agent({**_TASK_REPLY, "file": "## Checks to verify\nnone\n\nRESULT: fixed\n"})
    run.verify_gate_script("")
    assert run.fix()["rc"] == 75
    clock["now"] = 1_060

    def interrupted(*args, **kwargs):
        raise InterruptedError("runner stopped before verification")

    with monkeypatch.context() as stopped:
        stopped.setattr(fix.Runner, "verify", interrupted)
        with pytest.raises(InterruptedError):
            run.fix()
    assert "completion=complete" in run.body()
    assert run.pushed_new and not run.gate_ran()
    edit_count = len(edits)

    assert run.fix()["rc"] == 0
    assert run.gate_ran() and run.pushed()
    assert len(edits) == edit_count and len(run.agent_calls) == 1


@pytest.mark.parametrize("damage", ["missing", "empty", "wrong_type"])
def test_a_damaged_task_continuation_hands_off_before_reconciling(run, monkeypatch, damage):
    clock, edits = _flaky_edits(monkeypatch)
    run.fake_gh.set(body=BODY)
    run.agent(_TASK_REPLY)
    assert run.fix()["rc"] == 75
    paths = list((run.root / "state").glob("handoff-*-fix_task_write_failed.json"))
    assert len(paths) == 2
    for path in paths:
        record = json.loads(path.read_text())
        resume = record["continuation"]["resume"]
        if damage == "missing":
            del record["continuation"]["resume"]
        elif damage == "empty":
            record["continuation"]["resume"] = {}
        else:
            resume["description_changed"] = "false"
        path.write_text(json.dumps(record))
    clock["now"] = 1_060
    calls_before = len(run.fake_gh.calls())
    edit_count = len(edits)
    assert run.fix()["rc"] == 1 and run.labelled()
    assert len(edits) == edit_count and len(run.agent_calls) == 1
    assert run.body() == BODY
    assert not any("state,labels,headRefOid,body,headRefName" in call for call in run.fake_gh.calls()[calls_before:])


def test_a_grok_continuation_without_resume_hands_off_before_reconciling(run, monkeypatch):
    clock, edits = _flaky_edits(monkeypatch, fail_until=1_060)
    run.fake_gh.set(body=BODY, headRefName="cursor/issue-419")
    run.agent(grok_plan("TASK: complete\nRESULT: fixed", commit=False))
    assert run.fix("grok")["rc"] == 75
    paths = list((run.root / "state").glob("handoff-*-fix_task_write_failed.json"))
    assert paths
    for path in paths:
        record = json.loads(path.read_text())
        del record["continuation"]["resume"]
        path.write_text(json.dumps(record))
    clock["now"] = 1_060
    edit_count = len(edits)
    assert run.fix("grok")["rc"] == 1 and run.labelled()
    assert len(edits) == edit_count and len(run.agent_calls) == 1
    assert run.body() == BODY


def test_a_deferred_task_write_still_refreshes_the_fixers_checks(run, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    run.fake_gh.set(body=BODY)
    run.agent({"commit": False, "reply": "TASK: complete\nRESULT: fixed",
               "file": "## Checks to verify\n- /billing: brand colour\n\nRESULT: fixed\n"})
    assert run.fix("claude")["rc"] == 75
    assert section(run.body(), "Checks to verify") == "none"
    clock["now"] = 1_060
    assert run.fix("claude")["rc"] == 0 and len(run.agent_calls) == 1
    assert "completion=complete" in run.body()
    assert section(run.body(), "Checks to verify") == "- /billing: brand colour"
    assert not run.labelled()


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_deferred_task_write_posts_the_discard_comment_once(run, monkeypatch, fixer):
    clock, _ = _flaky_edits(monkeypatch)
    run.fake_gh.set(body=BODY, headRefName="cursor/issue-419")
    bad = "Task completion: partial\nTask completion: complete\n\n## What changed\nNope.\n"
    if fixer == "grok":
        run.agent(grok_plan("TASK: complete\nRESULT: fixed", request=bad, commit=False))
    else:
        run.agent({**_TASK_REPLY, "description": bad, "commit": False})
    assert run.fix(fixer)["rc"] == 75
    assert not [c for c in run.comments() if "Discarded the PR description request" in c]
    clock["now"] = 1_060
    assert run.fix(fixer)["rc"] == 0 and len(run.agent_calls) == 1
    assert len([c for c in run.comments() if "Discarded the PR description request" in c]) == 1
    assert "Nope." not in run.body() and "completion=complete" in run.body()


def test_a_deferred_grok_task_write_still_pushes_its_commit(run, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    run.fake_gh.set(body=BODY, headRefName="cursor/issue-419")
    run.verify_gate_script("")
    run.agent(grok_plan("TASK: complete\nRESULT: fixed"))
    main = advance_main(run)
    assert run.fix("grok")["rc"] == 75 and run.pushed_new and not run.gate_ran()
    (run.root / "state" / f"grok-fix-task-{PR}").unlink()
    (run.root / "state" / f"grok-fix-base-{PR}").unlink()
    assert move_main(run) != main
    clock["now"] = 1_060
    assert run.fix("grok")["rc"] == 0 and len(run.agent_calls) == 1
    assert run.gate_ran() and run.pushed() and "completion=complete" in run.body()
    assert_writer_base(run, main)


def _strip_attribution(run):
    """Drop the attribution keys from every saved fix record, as records saved before it existed."""
    for path in (run.root / "state").glob("handoff-*-fix_*_failed.json"):
        record = json.loads(path.read_text())
        continuation = record["continuation"]
        continuation.pop("description_by", None), continuation.pop("description_model", None)
        resume = continuation.get("resume")
        if resume is not None:
            resume.pop("run_by", None), resume.pop("run_model", None)
            resume["model"] = ""
        path.write_text(json.dumps(record))


@pytest.mark.parametrize("legacy", [False, True], ids=["attributed", "legacy-record"])
@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_discard_survives_deferred_task_and_checks_writes(run, monkeypatch, fixer, legacy):
    import subprocess

    clock, _ = _flaky_edits(monkeypatch)
    call = fix.pr_helpers.call

    def defer_checks(*args, input=None, limit=None):
        if args[:2] == ("pr", "edit") and "--body-file" in args and "/billing" in input:
            if clock["now"] < 1_120:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(fix.pr_helpers, "call", defer_checks)
    run.fake_gh.set(body=BODY, headRefName="cursor/issue-419")
    bad = "Task completion: partial\nTask completion: complete\n\n## What changed\nNope.\n"
    checks = "## Checks to verify\n- /billing: brand colour\n"
    if fixer == "grok":
        run.agent(grok_plan(f"TASK: complete\n{checks}\nRESULT: fixed", request=bad, commit=False, model="m-orig"))
    else:
        run.agent({**_TASK_REPLY, "file": checks, "description": bad, "commit": False, "model": "m-orig"})
    assert run.fix(fixer)["rc"] == 75
    assert run.body() == BODY
    if legacy:
        _strip_attribution(run)
    clock["now"] = 1_060
    assert run.fix(fixer)["rc"] == 75
    assert "completion=complete" in run.body()
    assert section(run.body(), "Checks to verify") == "none"
    assert not any("baton-description-discarded" in c for c in run.comments())
    if legacy:   # the checks continuation saved by the second tick is a legacy record too
        _strip_attribution(run)

    clock["now"] = 1_120
    assert run.fix(fixer)["rc"] == 0
    assert section(run.body(), "Checks to verify") == "- /billing: brand colour"
    [discard] = [c for c in run.comments() if "baton-description-discarded" in c]
    assert discard.startswith(f"<!-- baton-description-discarded by={fixer} model={'unknown' if legacy else 'm-orig'} -->\n")
    assert len(run.agent_calls) == 1
    assert not list((run.root / "state").glob("handoff-*-fix_*_failed.json"))
    assert not (run.root / "state" / f"grok-fix-task-{PR}").exists()


@pytest.mark.parametrize("model, saved, expected", [
    ("m-orig", None, "m-orig"),
    ("grok-4.7\nextra", None, "unknown"),   # a malformed model must not change on re-entry
    ("m-orig", 3, "unknown"),                # a legacy request saved before attribution existed
])
def test_a_saved_task_request_keeps_the_original_runs_model_for_a_discard_on_re_entry(run, monkeypatch, model, saved, expected):
    run.fake_gh.set(body=BODY, headRefName="cursor/issue-419")
    bad = "Task completion: partial\nTask completion: complete\n\n## What changed\nNope.\n"
    run.agent(grok_plan("TASK: complete\nRESULT: fixed", request=bad, commit=False, model=model))
    real = fix.Runner.write_description

    def crash(*args, **kwargs):
        raise RuntimeError("crashed before the description was applied")

    monkeypatch.setattr(fix.Runner, "write_description", crash)
    with pytest.raises(RuntimeError):
        run.fix("grok")
    monkeypatch.setattr(fix.Runner, "write_description", real)
    if saved:
        task = run.root / "state" / f"grok-fix-task-{PR}"
        task.write_text("\n".join(task.read_text().split("\n")[:saved]) + "\n")
    run.agent()   # a second agent call would fail the run
    assert run.fix("grok")["rc"] == 0 and len(run.agent_calls) == 1
    [discard] = [c for c in run.comments() if "baton-description-discarded" in c]
    assert discard.startswith(f"<!-- baton-description-discarded by=grok model={expected} -->\n")


@pytest.mark.parametrize("operation", ["task", "checks"])
def test_a_malformed_pr_head_response_hands_off_without_saving_or_editing(run, monkeypatch, operation):
    import subprocess

    _, edits = _flaky_edits(monkeypatch)
    call = fix.pr_helpers.call

    def malformed_head(*args, input=None, limit=None):
        if args[:2] == ("pr", "view") and args[-2:] == ("--json", "headRefOid"):
            return subprocess.CompletedProcess(args, 0, "invalid JSON", "")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(fix.pr_helpers, "call", malformed_head)
    run.fake_gh.set(body=BODY)
    if operation == "task":
        run.agent(_TASK_REPLY)
    else:
        run.agent({"commit": False, "file": "## Checks to verify\n- /billing: brand colour\n"})
    assert run.fix()["rc"] == 1 and run.labelled()
    assert edits == [] and run.body() == BODY
    assert not any(f"handoff-retry fix_{operation}_" in line for line in run.runner_log())


def test_an_exhausted_task_write_hands_off_exactly_once(run, monkeypatch):
    from baton import handoff

    clock, edits = _flaky_edits(monkeypatch, fail_until=10 ** 9)
    notes = []
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": notes.append((title, text)))
    run.fake_gh.set(body=BODY)
    run.agent(_TASK_REPLY)
    assert run.fix("claude")["rc"] == 75
    clock["now"] = 1_060
    assert run.fix("claude")["rc"] == 75
    clock["now"] = 1_360
    assert run.fix("claude")["rc"] == 1 and run.labelled()
    assert sum("task completion change failed" in title for title, _ in notes) == 1
    assert sorted(set(edits)) == [1_000, 1_060, 1_360] and len(run.agent_calls) == 1   # one write per attempt, with gh's own repeats
    assert not list(Path(run.root / "state").glob("handoff-*-*fix_task_write_failed.json"))


def test_a_pr_closed_during_the_last_attempt_clears_without_a_handoff(run, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch, fail_until=10 ** 9)
    run.fake_gh.set(body=BODY)
    run.agent({"commit": False, "reply": "RESULT: fixed",
               "file": "## Checks to verify\n- /billing: brand colour\n\nRESULT: fixed\n"})
    assert run.fix("claude")["rc"] == 75
    clock["now"] = 1_060
    assert run.fix("claude")["rc"] == 75
    clock["now"] = 1_360
    call = fix.pr_helpers.call

    def closing(*args, input=None, limit=None):
        done = call(*args, input=input, limit=limit)
        if args[:2] == ("pr", "edit") and "--body-file" in args:
            run.fake_gh.set(state="MERGED")
        return done

    monkeypatch.setattr(fix.pr_helpers, "call", closing)
    run.fix("claude")
    assert not run.labelled() and len(run.agent_calls) == 1
    assert not list(Path(run.root / "state").glob("handoff-*-*fix_checks_refresh_failed.json"))


def test_a_landed_checks_refresh_counts_as_progress_when_the_body_cannot_be_read_after(run, monkeypatch):
    run.fake_gh.set(body=BODY)
    run.agent({"commit": False, "reply": "RESULT: fixed",
               "file": "## Checks to verify\n- /billing: brand colour\n\nRESULT: fixed\n"})
    body = fix.pr_helpers.body

    def body_after_edit(pr):
        return None if section(run.body(), "Checks to verify") != "none" else body(pr)

    monkeypatch.setattr(fix.pr_helpers, "body", body_after_edit)
    assert run.fix("claude")["rc"] == 0 and not run.labelled()
    assert not any("made no commit" in line for line in run.runner_log())


def test_an_unreadable_pr_head_hands_off_before_a_task_write_is_saved(run, gh):
    gh.set(body=BODY, headRefOid="")
    run.agent(_TASK_REPLY)
    assert run.fix("claude")["rc"] == 1 and run.labelled()
    assert "completion=complete" not in run.body()


def test_a_deferred_replacement_description_preserves_the_owners_issue_correction(run, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    run.fake_gh.set(body=BODY, headRefName="owner-branch")
    request = BODY.replace("Disabled buttons.", "Revised description.")
    run.agent(grok_plan("## Checks to verify\nnone\n\nTASK: complete\nRESULT: fixed", request=request, commit=False))
    assert run.fix("grok")["rc"] == 75
    corrected = BODY.replace("419", "420").replace("## Checks to verify\nnone", "## Checks to verify\n- Owner check")
    run.fake_gh.set(body=corrected)
    clock["now"] = 1_060
    # Section 5: a changed body during the wait discards the description; the TASK: write then
    # sees the owner's issue correction and hands off.
    assert run.fix("grok")["rc"] == 1 and run.labelled()
    assert run.body() == corrected and len(run.agent_calls) == 1


def test_an_exhausted_grok_description_edit_discards_once_without_a_description_handoff(run, monkeypatch):
    clock, edits = _flaky_edits(monkeypatch, fail_until=10_000)
    request = BODY.replace("Disabled buttons.", "Corrected description")
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", request=request))
    assert run.fix("grok")["rc"] == 75
    clock["now"] = 1_060
    assert run.fix("grok")["rc"] == 75
    clock["now"] = 1_360
    assert run.fix("grok")["rc"] == 0 and len(run.agent_calls) == 1
    assert {1_000, 1_060, 1_360} == set(edits) and edits.count(1_360) == edits.count(1_000)
    assert "Corrected description" not in run.body() and not run.labelled()
    assert sum("baton-description-discarded" in c for c in run.comments()) == 1


def test_claude_discards_a_description_at_once_when_the_edit_is_confirmed_absent(run, monkeypatch):
    clock, edits = _flaky_edits(monkeypatch, fail_until=10_000)
    run.agent({"commit": False, "file": "## Must fix\n1. adopted\n\n## Checks to verify\nnone\n\nRESULT: fixed\n",
               "description": BODY.replace("Disabled buttons.", "Corrected description")})
    # The discarded description made no progress, so the no-commit fix takes fix_no_commit.
    assert run.fix("claude")["rc"] == 1 and len(run.agent_calls) == 1
    assert any("made no commit" in line for line in run.runner_log())
    # Each repeat follows a lookup that confirmed the body unchanged (section 3).
    assert len(edits) == len(fix.pr_helpers.BACKOFF) + 1 and "Corrected description" not in run.body()
    assert sum("baton-description-discarded" in c for c in run.comments()) == 1


def _body_view_fails(monkeypatch, *, landed=False, views_failing=10_000):
    """Edits answer 503 (after landing, if LANDED); the first VIEWS_FAILING body views error."""
    import subprocess
    from baton import handoff

    clock, edits, views = {"now": 1_000}, [], {"n": 0}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(fix.pr_helpers, "sleep", lambda *_: None)
    call = fix.pr_helpers.call

    def wrapped(*args, input=None, limit=None):
        if args[:2] == ("pr", "edit") and "--body-file" in args:
            edits.append(clock["now"])
            if landed:
                call(*args, input=input, limit=limit)
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        if args[:2] == ("pr", "view") and edits and "body" in " ".join(args):
            views["n"] += 1
            if views["n"] <= views_failing:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 404 unreadable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(fix.pr_helpers, "call", wrapped)
    return clock, edits


_CLAUDE_DESCRIPTION = {"commit": False, "description": BODY.replace("Disabled buttons.", "Corrected description"),
                       "file": "## Must fix\n1. adopted\n\n## Checks to verify\nnone\n\nRESULT: fixed\n"}


@pytest.mark.parametrize("views_failing", [0, 2], ids=["readable", "unreadable-lookup"])
def test_claude_does_not_resend_a_lost_description_edit_that_landed(run, monkeypatch, views_failing):
    _, edits = _body_view_fails(monkeypatch, landed=True, views_failing=views_failing)
    run.agent(_CLAUDE_DESCRIPTION)
    assert run.fix("claude")["rc"] == 0
    assert edits == [1_000] and "Corrected description" in run.body()
    assert not any("baton-description-discarded" in c for c in run.comments())
    assert not any("made no commit" in line for line in run.runner_log())


def test_an_unreadable_description_lookup_discards_with_could_not_confirm(run, monkeypatch):
    _, edits = _body_view_fails(monkeypatch, views_failing=2)
    run.agent(_CLAUDE_DESCRIPTION)
    run.fix("claude")
    assert edits == [1_000]
    discards = [c for c in run.comments() if "baton-description-discarded" in c]
    assert len(discards) == 1 and "could not confirm" in discards[0]


def test_a_consumed_grok_description_attempt_is_not_repeated_after_an_interrupted_tick(run, monkeypatch):
    clock, edits = _flaky_edits(monkeypatch, fail_until=10_000)
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed",
                          request=BODY.replace("Disabled buttons.", "Corrected description")))
    assert run.fix("grok")["rc"] == 75
    first = len(edits)
    clock["now"] = 1_060
    call = fix.pr_helpers.call

    def boom(*args, input=None, limit=None):
        if args[:2] == ("pr", "view"):
            raise RuntimeError("tick killed")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(fix.pr_helpers, "call", boom)
    with pytest.raises(RuntimeError):
        run.fix("grok")
    monkeypatch.setattr(fix.pr_helpers, "call", call)
    assert run.fix("grok")["rc"] == 75
    assert len(edits) == first   # the consumed attempt made no edit and was not repeated
    clock["now"] = 1_360
    assert run.fix("grok")["rc"] == 0   # attempt two was the last: it discards
    assert edits.count(1_360) == first and len(edits) == 2 * first
