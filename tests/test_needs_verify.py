"""ADR 0031 decisions 2 and 3 (#525): an unverified check merges and waits in a needs-verify
issue. The seams are Merger.merge_or_handoff (the gate and the record) and Merger.after_merge
(the issue), against the fake `gh` of conftest."""
import json
from pathlib import Path

import pytest

from conftest import INTAKE, write_decision
from baton import merge, needs_verify
from test_merge import CLEAN, FINDING, NEW, ONE, OLD, PR, SIGNUP, TWO, run, verdicts  # noqa: F401

REAL_AFTER_MERGE = merge.Merger.after_merge   # the fixture replaces it on the class
HANDOFF = "PR #335 needs a manual check"


@pytest.fixture
def replay(run, monkeypatch):
    monkeypatch.setattr(merge.after_merge, "follow_ups", lambda *a: None)
    monkeypatch.setattr(merge.after_merge, "owner_actions", lambda *a: None)
    run.gh.set(title="Library polish")
    run.replay = lambda: REAL_AFTER_MERGE(run.merger())
    return run


def record(run):
    return json.loads(Path(run.env["STATE"], f"needs-verify-pr-{PR}.json").read_text())


def review(*lines, design=None):
    return {"checks": TWO, "comment": verdicts(*lines), "design": design or []}


def test_a_check_left_for_the_owner_merges_and_one_issue_lists_it(replay):
    replay.gh.set(body=CLEAN.replace("none", TWO))
    replay.go(screenshot=review("1. verified", "2. owner — a real sign-up"))
    assert replay.merged() and not replay.labelled("ready-for-human")
    assert [c.splitlines()[3:] for c in replay.captions()] == [[f"- {SIGNUP}"]]
    assert "needs verify" in replay.captions()[0]
    replay.replay()
    [issue] = replay.gh.created()
    assert issue["title"] == "Verify #335: Library polish" and issue["labels"] == ["needs-verify"]
    assert f"- {SIGNUP} — a real sign-up" in issue["body"] and ONE not in issue["body"]
    assert "pull/335" in issue["body"] or "335" in issue["body"]
    assert "01-library-light.png" in issue["body"] and "Telegram" in issue["body"]


def test_a_design_finding_still_open_at_the_round_limit_queues_its_check_with_the_finding(replay):
    replay.gh.set(body=CLEAN.replace("none", TWO))
    answered = {**FINDING, "answer": {"kind": "rejected", "why": "brand spacing", "earlier": False}}
    replay.go(screenshot=review("1. verified", "2. verified", design=[answered]))
    assert replay.merged() and not replay.labelled("ready-for-human")
    replay.replay()
    [issue] = replay.gh.created()
    assert ONE in issue["body"] and FINDING["text"] in issue["body"] and "brand spacing" in issue["body"]
    assert SIGNUP not in issue["body"]


def test_a_design_disagreement_merges_and_the_issue_quotes_both_positions(replay):
    replay.gh.set(body=CLEAN.replace("none", TWO))
    disputed = {**FINDING, "disagree": {"reviewer": "still 24 px at 390 px", "fixer": "24 px is the brand spacing"}}
    replay.go(screenshot=review("1. verified", "2. verified", design=[disputed]))
    assert replay.merged()
    replay.replay()
    [issue] = replay.gh.created()
    assert "reviewer: still 24 px at 390 px" in issue["body"] and "fixer: 24 px is the brand spacing" in issue["body"]


def test_changed_checks_with_an_orphaned_finding_still_go_to_the_owner(replay):
    replay.gh.set(body=CLEAN.replace("none", "- Another check."))
    replay.go(screenshot=review("1. verified", "2. verified", design=[FINDING]))
    assert replay.labelled("ready-for-human") and not replay.merged() and replay.gh.created() == []


def test_an_orphaned_finding_under_a_none_section_merges_and_the_issue_lists_it(replay):
    replay.go(screenshot=review("1. verified", "2. verified", design=[FINDING]))
    assert replay.merged() and not replay.labelled("ready-for-human")
    replay.replay()
    [issue] = replay.gh.created()
    assert FINDING["text"] in issue["body"] and "D1.1" in issue["body"]


@pytest.mark.parametrize("shot", [None, "verified", "none-review"])
def test_nothing_to_verify_merges_and_opens_no_issue(replay, shot):
    if shot == "verified":
        replay.gh.set(body=CLEAN.replace("none", TWO))
        replay.go(screenshot=review("1. verified", "2. verified"))
    elif shot == "none-review":
        replay.go(screenshot={"checks": "", "comment": verdicts()})
    else:
        replay.go()
    assert replay.merged()
    replay.replay()
    assert replay.gh.created() == []
    assert not Path(replay.env["STATE"], f"needs-verify-pr-{PR}.json").exists()


def test_a_none_body_on_the_recheck_path_merges(replay, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    replay.gh.set(mergeStateStatus="BEHIND", headRefOid=OLD, update_heads=[NEW], after_update_status="CLEAN")
    replay.greens = [True, True]
    replay.go()
    assert replay.merged() and replay.gh.created() == []


def test_a_queueable_check_on_the_recheck_path_merges_and_is_queued(replay, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    replay.gh.set(body=CLEAN.replace("none", TWO), mergeStateStatus="BEHIND", headRefOid=OLD,
                  update_heads=[NEW], after_update_status="CLEAN")
    replay.greens = [True, True]
    replay.go(screenshot=review("1. verified", "2. owner — a real sign-up"))
    assert replay.merged() and record(replay)["checks"][0]["check"] == SIGNUP


def test_a_body_turned_none_after_the_plan_is_not_queued_and_goes_to_the_owner(replay, monkeypatch):
    reads = iter([CLEAN.replace("none", TWO)])
    monkeypatch.setattr(merge.pr_helpers, "body", lambda pr, **kw: next(reads, CLEAN))
    replay.go(screenshot=review("1. verified", "2. owner — a real sign-up"))
    assert replay.labelled("ready-for-human") and not replay.merged()
    assert replay.gh.created() == []
    assert not Path(replay.env["STATE"], f"needs-verify-pr-{PR}.json").exists()
    assert SIGNUP in replay.texts[HANDOFF]


@pytest.mark.parametrize("case", ["no review", "unreadable", "changed", "design_unusable", "broken", "empty"])
def test_missing_information_and_a_broken_check_hand_off_with_no_issue(replay, case):
    body = CLEAN.replace("none", TWO)
    shot = review("1. verified", "2. owner — a real sign-up")
    if case == "no review":
        shot = None
    elif case == "unreadable":
        shot = {"checks": TWO, "comment": "## Screenshots\n- a.png"}
    elif case == "changed":
        body = CLEAN.replace("none", TWO + "\n- A new check.")
    elif case == "design_unusable":
        shot = {**shot, "design_unusable": True}
    elif case == "broken":
        shot = review("1. verified", "2. broken — the button is gone")
    elif case == "empty":
        body = "Closes #297\n\n## Checks to verify\n"
    replay.gh.set(body=body)
    replay.go(screenshot=shot)
    assert replay.labelled("ready-for-human") and not replay.merged()
    replay.replay()
    assert replay.gh.created() == []


@pytest.mark.parametrize("case", ["auto_merge_off", "ci_red", "owner_paths"])
def test_the_other_hand_offs_open_no_issue(replay, case):
    replay.gh.set(body=CLEAN.replace("none", TWO))
    overrides = {}
    if case == "auto_merge_off":
        overrides["AUTO_MERGE"] = "0"
    elif case == "ci_red":
        replay.greens, replay.repair = [False], 1
    else:
        overrides["OWNER_REVIEW_PATHS"] = "docs/**"
        replay.gh.set(files_api=[{"filename": "docs/a.md"}])
    replay.go(screenshot=review("1. verified", "2. owner — a real sign-up"), **overrides)
    assert not replay.merged() and replay.gh.created() == []


def test_a_replay_with_a_recorded_issue_number_creates_nothing(replay):
    replay.gh.set(body=CLEAN.replace("none", TWO))
    replay.go(screenshot=review("1. verified", "2. owner — a real sign-up"))
    replay.replay()
    replay.replay()
    assert len(replay.gh.created()) == 1 and record(replay)["needs_verify_issue"]


def test_a_replay_finds_an_existing_issue_and_records_its_number(replay):
    replay.gh.set(body=CLEAN.replace("none", TWO),
                  open_issues=[{"number": 77, "title": "Verify #335: Library polish", "labels": ["needs-verify"]}])
    replay.go(screenshot=review("1. verified", "2. owner — a real sign-up"))
    replay.replay()
    assert replay.gh.created() == [] and record(replay)["needs_verify_issue"] == 77


def test_a_failed_create_is_retried_on_the_next_replay(replay):
    replay.gh.set(body=CLEAN.replace("none", TWO))
    replay.go(screenshot=review("1. verified", "2. owner — a real sign-up"))
    replay.gh.fail("issue-create")
    replay.replay()
    assert record(replay)["needs_verify_issue"] is None and not needs_verify.settled(replay.env["STATE"], PR)
    replay.gh.fail("issue-create", on=False)
    replay.replay()
    assert len(replay.gh.created()) == 1 and needs_verify.settled(replay.env["STATE"], PR)


def test_the_issue_is_still_created_after_the_ctx_shots_are_gone(replay):
    replay.gh.set(body=CLEAN.replace("none", TWO))
    replay.go(screenshot=review("1. verified", "2. owner — a real sign-up"))
    assert not Path(replay.env["CTX"], f"pr-{PR}-shots").exists()
    replay.replay()
    [issue] = replay.gh.created()
    assert SIGNUP in issue["body"] and "335" in issue["body"]


# --- advisor decision records (ADR 0032 decision 5, #925) -------------------------------------------

def decide(run, decision_id, executed="retry_step", task_kind="pr", item=str(PR), **fields):
    """One advisor decision in the runner-wide log, as advisor.advise writes it."""
    write_decision(run.merger().env, decision_id, executed, task_kind=task_kind, item=item, **fields)


def edits(run):
    return [c for c in run.gh.calls() if c[:2] == ["issue", "edit"] and "--add-label" in c]


def test_a_merged_pr_with_an_advisor_choice_files_the_decision_with_the_advisor_decision_label(replay):
    decide(replay, "d1")
    decide(replay, "d2", task_kind="issue", item="297", stage="red")
    decide(replay, "d3", executed="handoff")
    decide(replay, "d4", task_kind="pr", item="999")   # another PR's decision
    replay.go()
    assert replay.merged()
    replay.replay()
    [issue] = replay.gh.created()
    assert issue["labels"] == ["needs-verify", "advisor-decision"]
    body = issue["body"]
    assert "## Advisor decisions" in body and "why d1" in body and "why d2" in body
    assert "why d3" not in body and "why d4" not in body
    assert "https://github.com/owner/app/pull/335" in body and "https://github.com/owner/app/issues/297" in body
    assert "retry_step, handoff" in body and "d1" in body and "dev_verify_failed (red)" in body
    assert ["label", "create", "advisor-overturned", "-R", "owner/app"] in replay.gh.calls()
    assert [r["decision_id"] for r in record(replay)["advisor"]] == ["d1", "d2"]


def test_an_advisor_choice_is_listed_next_to_the_checks_left_for_the_owner(replay):
    replay.gh.set(body=CLEAN.replace("none", TWO))
    decide(replay, "d1", advised="skip_check")
    replay.go(screenshot=review("1. verified", "2. owner — a real sign-up"))
    replay.replay()
    [issue] = replay.gh.created()
    assert f"- {SIGNUP}" in issue["body"] and "## Advisor decisions" in issue["body"]
    assert "retry_step (advised: skip_check)" in issue["body"]


def test_an_observe_only_intake_profile_is_no_choice(replay):
    decide(replay, "d1", executed="standard_tier", **{**INTAKE, "item": "297"})
    replay.go()
    replay.replay()
    assert replay.merged() and replay.gh.created() == []
    assert not Path(replay.env["STATE"], f"needs-verify-pr-{PR}.json").exists()


def test_a_task_the_advisor_handed_off_writes_no_decision_record(replay):
    decide(replay, "d1", executed="handoff")
    replay.go()
    replay.replay()
    assert replay.merged() and replay.gh.created() == []
    assert not Path(replay.env["STATE"], f"needs-verify-pr-{PR}.json").exists()


def test_a_replay_finding_the_issue_adds_the_label_once_and_posts_nothing(replay):
    replay.gh.set(open_issues=[{"number": 77, "title": "Verify #335: Library polish", "labels": ["needs-verify"]}])
    decide(replay, "d1")
    replay.go()
    replay.replay()
    replay.replay()
    assert replay.gh.created() == [] and record(replay)["needs_verify_issue"] == 77
    assert edits(replay) == [["issue", "edit", "77", "-R", "owner/app", "--add-label", "advisor-decision"]]
    assert not [c for c in replay.gh.calls() if c[:2] == ["issue", "comment"]]


def test_a_found_issue_that_has_the_label_is_left_alone(replay):
    replay.gh.set(open_issues=[{"number": 77, "title": "Verify #335: Library polish",
                                "labels": ["needs-verify", "advisor-decision"]}])
    decide(replay, "d1")
    replay.go()
    replay.replay()
    assert edits(replay) == [] and record(replay)["needs_verify_issue"] == 77
