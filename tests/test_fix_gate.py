"""The #670 gate: a review-loop fix round answers every code-review Must fix by changing the PR or rejecting
the point with a reason. Driven through fix.fix_pr the way Review.loop calls it, with the agent double of
tests/test_fix.py, for the artifact (claude) and the reply (grok) protocol."""
import os
from pathlib import Path

import pytest

from baton import design_findings, fix, handoff, session
from baton.common import Deferred
from test_fix import PR, _flaky_edits, sh, advised_fix, fix_worktree, grok_plan, run, section   # noqa: F401  (fixtures)

SECTION = "## Must fix\n1. wrong colour\n2. missing test"
ANSWERED = "## Must fix\n1. adopted — f1.txt — recoloured\n2. rejected — ADR 0008 says so\n"
CHECKS = "## Checks to verify\n- /reader: colours\n"
PROTOCOLS = ["claude", "grok"]


def round_fix(run, fixer="claude", reply="", *, feedback="feedback", must_fix=SECTION, shots=False,
              design_ids=(), owner_triggered=False, round_="2", **plan):
    """Run one fix round as Review.loop does; the plan's reply goes to the protocol's own channel."""
    run.agent(plan_for(fixer, reply, **plan))
    return fix_round(run, fixer, feedback=feedback, must_fix=must_fix, shots=shots, design_ids=design_ids,
                     owner_triggered=owner_triggered, round_=round_)


def plan_for(fixer, reply, task="", commit=True, **more):
    tail = "RESULT: fixed\n"
    if fixer == "grok":
        return grok_plan(f"{reply}\n{task}{tail}", commit=commit, **more)
    return {"file": f"{reply}\n{tail}", "reply": f"{task}{tail}", "commit": commit, **more}


def fix_round(run, fixer="claude", *, feedback="feedback", must_fix=SECTION, shots=False, design_ids=(),
              owner_triggered=False, round_="2"):
    runner = fix.Runner(session.resolve(os.environ), pr=PR, round=round_)
    runner.review_round_fix, runner.must_fix, runner.screenshot_must_fix = True, must_fix, shots
    runner.design_ids = list(design_ids)
    try:
        return fix.fix_pr(runner, PR, str(run.worktree), fixer, "the reviewer agent (round 2)", feedback, "",
                          owner_triggered=owner_triggered)
    except Deferred:
        return 75


@pytest.fixture
def fed(monkeypatch):
    """The feedback each dispatch hands the fixer (after the gate added what it saves), per attempt."""
    seen = []
    for name in ("fix_pr", "reply_fix"):
        original = getattr(fix.Runner, name)

        def record(self, pr, wt, fixer, source, feedback, *args, _original=original, **kwargs):
            seen.append(feedback)
            return _original(self, pr, wt, fixer, source, feedback, *args, **kwargs)
        monkeypatch.setattr(fix.Runner, name, record)
    return seen


def handoff_text(run):
    return " ".join(c[c.index("--body") + 1] for c in run.fake_gh.calls() if c[:2] == ["pr", "comment"]
                    and c[c.index("--body") + 1].startswith("<!-- baton-handoff "))


def no_commit_handoff(run):
    return any("fix_no_commit" in line for line in run.runner_log())


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_every_must_fix_adopted_at_a_changed_path_or_rejected_with_a_reason_pushes(run, fixer):
    assert round_fix(run, fixer, ANSWERED) == 0
    assert run.pushed() and not run.labelled() and not no_commit_handoff(run)


UNANSWERED = {
    "path not changed": "## Must fix\n1. adopted — other.txt — recoloured\n2. rejected — ADR 0008\n",
    "no named place": "## Must fix\n1. adopted — fixed it\n2. rejected — ADR 0008\n",
    "missing line": "## Must fix\n2. rejected — ADR 0008\n",
    "duplicated line": "## Must fix\n1. rejected — a\n1. rejected — b\n2. rejected — ADR 0008\n",
    "rejected blank": "## Must fix\n1. rejected —\n2. rejected — ADR 0008\n",
    "description unchanged": "## Must fix\n1. adopted — PR description — reworded\n2. rejected — ADR 0008\n",
    "task unchanged": "## Must fix\n1. adopted — TASK: — relation\n2. rejected — ADR 0008\n",
    "checks not given": "## Must fix\n1. adopted — checks — listed\n2. rejected — ADR 0008\n",
}


@pytest.mark.parametrize("fixer", PROTOCOLS)
@pytest.mark.parametrize("reply", UNANSWERED.values(), ids=UNANSWERED.keys())
def test_an_unanswered_must_fix_pushes_nothing_and_goes_through_no_commit_recovery(run, fixer, reply):
    assert round_fix(run, fixer, reply) == 1
    assert not run.pushed() and run.labelled() and no_commit_handoff(run)
    assert "Must fix 1" in handoff_text(run) and "Must fix 2" not in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_relation_only_task_write_answers_adopted_task_and_no_edit_does_not(run, fixer):
    reply = "## Must fix\n1. adopted — TASK: — relation\n2. rejected — ADR 0008\n"
    assert round_fix(run, fixer, reply, task="TASK: complete\n", commit=False) == 0
    assert "completion=complete" in run.body() and not no_commit_handoff(run)
    assert round_fix(run, fixer, reply) == 1 and no_commit_handoff(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_checks_only_edit_answers_adopted_checks_and_no_edit_does_not(run, fixer):
    reply = "## Must fix\n1. adopted — checks — listed\n2. rejected — ADR 0008\n"
    assert round_fix(run, fixer, f"{reply}\n{CHECKS}", commit=False) == 0
    assert section(run.body(), "Checks to verify") == "- /reader: colours" and not no_commit_handoff(run)
    assert round_fix(run, fixer, reply) == 1 and no_commit_handoff(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_rejection_only_round_with_no_change_advances_without_a_handoff(run, fixer):
    reply = "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n"
    assert round_fix(run, fixer, reply, commit=False) == 0
    assert not run.labelled() and not no_commit_handoff(run) and len(run.agent_calls) == 1


EVIDENCE = "## Must fix\n1. adopted — already on head at 6ca8970\n2. adopted — ran stat: inode 1234\n"


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_no_change_round_answering_adopted_with_evidence_advances_without_a_handoff(run, fixer):
    run.watch_pushes()
    assert round_fix(run, fixer, EVIDENCE, commit=False) == 0
    assert not run.push_attempts() and not run.labelled() and not no_commit_handoff(run) and len(run.agent_calls) == 1


@pytest.mark.parametrize("fixer", PROTOCOLS)
@pytest.mark.parametrize("reply", ["## Must fix\n1. adopted — on head\n2. adopted\n", "## Must fix\n1. adopted — on head\n"],
                         ids=["bare adopted", "missing answer"])
def test_a_no_change_round_with_a_bare_or_missing_answer_still_goes_through_recovery(run, fixer, reply):
    run.watch_pushes()
    assert round_fix(run, fixer, reply, commit=False) == 1
    assert not run.push_attempts() and no_commit_handoff(run) and "Must fix 2" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_round_with_a_commit_keeps_the_strict_rule_for_an_adopted_line_at_an_unchanged_path(run, fixer):
    reply = "## Must fix\n1. adopted — f1.txt — recoloured\n2. adopted — other.txt — already there\n"
    run.watch_pushes()
    assert round_fix(run, fixer, reply) == 1
    assert not run.push_attempts() and no_commit_handoff(run) and "Must fix 2" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_round_that_edited_the_task_keeps_the_strict_rule(run, fixer):
    reply = "## Must fix\n1. adopted — TASK: — relation\n2. adopted — already on head\n"
    assert round_fix(run, fixer, reply, task="TASK: complete\n", commit=False) == 1
    assert no_commit_handoff(run) and "Must fix 2" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_round_with_a_screenshot_must_fix_still_hands_off_on_adopted_evidence(run, fixer):
    assert round_fix(run, fixer, EVIDENCE, commit=False, shots=True) == 1 and no_commit_handoff(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_rejection_only_round_with_commits_verifies_and_pushes_them(run, fixer):
    reply = "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n"
    assert round_fix(run, fixer, reply) == 0 and run.pushed()


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_screenshot_must_fix_keeps_the_no_commit_handling_of_a_rejection_only_round(run, fixer):
    reply = "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n"
    assert round_fix(run, fixer, reply, commit=False, shots=True) == 1 and no_commit_handoff(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_the_gate_skips_owner_and_screenshot_only_rounds(run, fixer):
    unanswered = UNANSWERED["path not changed"]
    assert round_fix(run, fixer, unanswered, owner_triggered=True) == 0
    assert round_fix(run, fixer, unanswered, must_fix="") == 0
    assert round_fix(run, fixer, unanswered, must_fix=None) == 0
    assert not no_commit_handoff(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_verification_repair_that_restores_the_cited_path_makes_the_number_unanswered(run, fixer, monkeypatch):
    def repair(self, wt, *args, **kwargs):   # a repair that undoes the fix in a new commit
        sh(wt, "git", "revert", "--no-edit", "HEAD")
        return 0, "", 1
    monkeypatch.setattr(fix.Runner, "verify", repair)
    assert round_fix(run, fixer, ANSWERED) == 1
    assert not run.pushed() and no_commit_handoff(run) and "Must fix 1" in handoff_text(run)


# --- a deferred checks write (FIX_CHECKS continuation) ---------------------------------------

@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_deferred_checks_write_resumes_into_re_review_only_when_every_number_is_answered(run, fixer, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    reply = f"## Must fix\n1. adopted — checks — listed\n2. rejected — ADR 0008\n\n{CHECKS}"
    assert round_fix(run, fixer, reply, commit=False) == 75
    clock["now"] = 1_060
    assert fix_round(run, fixer, must_fix=None) == 0
    assert section(run.body(), "Checks to verify") == "- /reader: colours" and len(run.agent_calls) == 1
    assert not no_commit_handoff(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_resume_with_a_missing_answer_lands_the_checks_then_recovers_naming_the_number(run, fixer, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    reply = f"## Must fix\n1. adopted — checks — listed\n\n{CHECKS}"
    assert round_fix(run, fixer, reply, commit=False) == 75
    clock["now"] = 1_060
    assert fix_round(run, fixer, must_fix=None) == 1
    assert section(run.body(), "Checks to verify") == "- /reader: colours"
    assert no_commit_handoff(run) and "Must fix 2" in handoff_text(run) and len(run.agent_calls) == 1


# --- a gate retry -----------------------------------------------------------------------------

def grant_retry(advised, reason="answer the missing item"):
    advised.advice = [{"action": "retry_step", "reason": reason, "evidence": ["Decision point: fix_no_commit"]}]


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_retry_prompt_lists_the_unanswered_numbers_and_the_full_section(advised_fix, fed, fixer):
    grant_retry(advised_fix)
    advised_fix.agent(plan_for(fixer, "## Must fix\n1. rejected — the ADR\n", commit=False),
                      plan_for(fixer, "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n", commit=False))
    assert fix_round(advised_fix, fixer) == 0
    first, retry = fed
    assert SECTION in first and "Must fix 2" not in first
    assert SECTION in retry and "Must fix 2" in retry and "Must fix 1" not in retry
    assert not handoff_text(advised_fix)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_retry_after_a_resume_with_empty_feedback_still_carries_the_full_section(advised_fix, fed, fixer):
    grant_retry(advised_fix)
    advised_fix.agent(plan_for(fixer, "## Must fix\n1. rejected — the ADR\n", commit=False),
                      plan_for(fixer, "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n", commit=False))
    assert fix_round(advised_fix, fixer, feedback="") == 0
    assert all(SECTION in feedback for feedback in fed)


def test_an_advisor_that_picks_another_vendor_still_gets_the_saved_section(advised_fix, fed):
    advised_fix.advice = [{"action": "retry_step_other_vendor", "reason": "other", "evidence": ["Decision point: fix_no_commit"]}]
    advised_fix.agent(plan_for("claude", "## Must fix\n1. rejected — the ADR\n", commit=False),
                      plan_for("codex", "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n", commit=False))
    assert fix_round(advised_fix, "claude", feedback="") == 0
    assert [call[0] for call in advised_fix.agent_calls] == ["claude", "codex"]
    assert SECTION in fed[1] and "Must fix 2" in fed[1]


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_retry_that_repeats_adopted_checks_without_new_checks_passes_without_a_rewrite(advised_fix, fixer):
    grant_retry(advised_fix)
    first = f"## Must fix\n1. adopted — checks — listed\n\n{CHECKS}"
    retry = "## Must fix\n1. adopted — checks — listed\n2. rejected — ADR 0008\n"
    advised_fix.agent(plan_for(fixer, first, commit=False), plan_for(fixer, retry, commit=False))
    assert fix_round(advised_fix, fixer) == 0
    edits = [c for c in advised_fix.fake_gh.calls() if c[:2] == ["pr", "edit"] and "--body-file" in c]
    assert len(edits) == 1 and not advised_fix.labelled()


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_handoff_decision_dispatches_nothing_more(advised_fix, fixer):
    advised_fix.advice = [{"action": "handoff", "reason": "owner", "evidence": ["Decision point: fix_no_commit"]}]
    advised_fix.agent(plan_for(fixer, "## Must fix\n1. rejected — the ADR\n", commit=False))
    assert fix_round(advised_fix, fixer) == 1
    assert len(advised_fix.agent_calls) == 1 and advised_fix.labelled()


DESIGN_FEEDBACK = "## Open design findings\nD1.1. checks 1 — gap\nD1.2. checks 2 — pad"


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_retry_does_not_ask_again_for_a_design_id_the_first_attempt_answered(advised_fix, fed, fixer):
    grant_retry(advised_fix)
    first = "## Must fix\n1. rejected — the ADR\n\n## Design findings\nD1.1. rejected — brand spacing\nD1.2. rejected — grid\n"
    advised_fix.agent(plan_for(fixer, first, commit=False),
                      plan_for(fixer, "## Must fix\n1. rejected — the ADR\n2. rejected — the test\n", commit=False))
    assert fix_round(advised_fix, fixer, feedback=DESIGN_FEEDBACK, design_ids=["D1.1", "D1.2"]) == 0
    assert "Open design findings" in fed[0] and "Open design findings" not in fed[1]
    posted = [c for c in advised_fix.comments() if "Design findings" in c]
    assert len(posted) == 1 and design_findings.current_answers(posted).keys() == {"D1.1", "D1.2"}


def test_a_code_and_a_screenshot_item_numbered_alike_are_told_apart(run):
    reply = "## Must fix\n1. rejected — the code ADR\n2. rejected — the test\n"
    assert round_fix(run, "claude", reply, commit=False, shots=False) == 0
    only_shot = "## Must fix\n2. rejected — the test\n"
    assert round_fix(run, "claude", only_shot, commit=False) == 1 and "Must fix 1" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_screenshot_answer_under_its_own_heading_neither_answers_nor_duplicates_a_code_number(run, fixer):
    shot = "## Screenshot Must fix\n1. adopted — checks — reshot\n2. rejected — fine\n"
    assert round_fix(run, fixer, f"## Must fix\n2. rejected — the test\n\n{shot}", shots=True) == 1
    assert "Must fix 1" in handoff_text(run)


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_screenshot_answer_under_its_own_heading_does_not_duplicate_a_code_number(run, fixer):
    shot = "## Screenshot Must fix\n1. rejected — fine\n"
    assert round_fix(run, fixer, f"{ANSWERED}\n{shot}", shots=True) == 0 and run.pushed()


def test_the_reply_prompt_keeps_screenshot_answers_out_of_the_must_fix_section():
    text = (Path(fix.__file__).parent.parent / "bin" / "partials" / "fix-reply.md").read_text()
    assert "`## Screenshot Must fix`" in text


@pytest.mark.parametrize("fixer", PROTOCOLS)
def test_a_resume_from_a_no_change_snapshot_accepts_adopted_evidence(run, fixer, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    run.watch_pushes()
    reply = f"{EVIDENCE}\n{CHECKS}"
    assert round_fix(run, fixer, reply, commit=False) == 75
    monkeypatch.setattr(fix.Runner, "run_meta_write", lambda *args, **kwargs: "refused")
    clock["now"] = 1_060
    assert fix_round(run, fixer, must_fix=None) == 0
    assert not no_commit_handoff(run) and not run.push_attempts()
