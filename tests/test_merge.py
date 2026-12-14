"""baton.merge: the merge or the handoff after a passed review, the CI repair round and the
task recovery, against a real git worktree and the fake `gh` of conftest. Ported from
tests/shots.sh, tests/verify.sh and tests/test_pr_lifecycle.py."""
from conftest import runner_log
import dataclasses
import io
import json
import os
from pathlib import Path
import subprocess

import pytest

from baton import advisor, ci, digest, merge, notify, pick, pr as pr_helpers
from baton.config import Advisor
from conftest import push_other_commit, sh, watch_retirement
from test_notify import PNG, Telegram

BIN = Path(__file__).resolve().parents[1] / "bin"
PR = 335
CLEAN = "Closes #297\n\n## Checks to verify\nnone\n"
PARTIAL = "Refs #297\n\n## Acceptance advanced\n- item one\n\n## Checks to verify\nnone\n"


@pytest.fixture
def run(gh, worktree, tmp_path, monkeypatch):
    env = {"STATE": os.environ["STATE"], "CTX": os.environ["CTX"], "LOGS": os.environ["LOGS"], "GH_REPO": "owner/app",
           "OWNER": "owner", "SELF_DIR": str(BIN), "VENDOR_POOL": "claude codex", "AUTO_MERGE": "1",
           "WT_ROOT": str(tmp_path / "worktrees"), "REPO_DIR": str(worktree.repo), "CI_FIXABLE_CHECKS": "golangci-lint\ngo test",
           "ISSUE": "297"}
    gh.set(headRefName="cursor/issue-297", body=CLEAN, commits=[], closingIssuesReferences=[{"number": 297}],
           issues={"297": {"state": "OPEN"}}, state="OPEN", labels=[])

    class State:
        pass
    state = State()
    state.env, state.gh, state.wt, state.repo, state.events = env, gh, worktree.wt, worktree.repo, []
    state.greens = [True]
    state.repair = 0

    def event(name):
        return lambda *args, **kwargs: state.events.append(name) or state.returns.get(name, True)
    state.returns = {}
    real_gh, real_notify = pr_helpers.gh, notify.notify

    def traced_gh(*args, **kw):
        if args[:2] in (("pr", "merge"), ("issue", "edit")):
            state.events.append(" ".join(args[:2]) + (" agent-wip" if "agent-wip" in args else ""))
        return real_gh(*args, **kw)
    monkeypatch.setattr(pr_helpers, "gh", traced_gh)
    state.texts = {}
    monkeypatch.setattr(merge.notify, "notify", lambda title, text="": (state.events.append(f"notify {title}"),
                                                                       state.texts.__setitem__(title, text), real_notify(title, text)))
    shots = Path(env["CTX"], f"pr-{PR}-shots")
    shots.mkdir()
    (shots / "01-library-light.png").write_bytes(PNG)
    telegram = Telegram()
    monkeypatch.setattr(notify, "credentials", lambda: {"TELEGRAM_BOT_TOKEN": "fake-token", "TELEGRAM_CHAT_ID": "42"})
    monkeypatch.setattr(notify.urllib.request, "urlopen", telegram.urlopen)
    state.captions = lambda: [telegram.form(i)["caption"] for i in range(len(telegram.requests))
                              if telegram.method(i) == "sendPhoto"]
    monkeypatch.setattr(merge.Merger, "ci_green", lambda self, minutes: (state.events.append("ci"), state.greens.pop(0) if len(state.greens) > 1 else state.greens[0])[1])
    monkeypatch.setattr(merge.Merger, "ci_fix_round", lambda self, wt: (state.events.append("repair"), state.repair)[1])
    monkeypatch.setattr(merge.Merger, "after_merge", lambda self: state.events.append("after_merge"))
    state.log = lambda: [line.split(" ", 2)[2] for line in runner_log(env["LOGS"]).splitlines()]
    state.labelled = lambda label: any(c[:2] == ["pr", "edit"] and label in c for c in gh.calls())
    state.merged = lambda: any(c[:2] == ["pr", "merge"] for c in gh.calls())

    def merger(**overrides):
        return merge.Merger({**env, **overrides}, merge.telemetry.from_env(env, issue=297, pr=PR), PR, "297")
    state.merger = merger
    state.go = lambda wt=None, screenshot=None, **overrides: merger(**overrides).merge_or_handoff(
        wt or str(worktree.wt), screenshot)
    return state


# --- the merge ------------------------------------------------------------------------------

def test_a_green_pr_with_no_manual_checks_merges_in_the_contract_order(run):
    run.go()
    assert run.events == ["ci", "pr merge", "notify PR #335 merged", "issue edit agent-wip", "after_merge"]
    merge_call, = [c for c in run.gh.calls() if c[:2] == ["pr", "merge"]]
    assert "--squash" in merge_call and "--merge" not in merge_call
    assert "--subject" not in merge_call and "--body" not in merge_call
    assert not run.wt.exists() and not run.captions()
    assert any("cleaned up worktree" in line for line in run.log())
    assert not run.labelled("ready-for-human")


def test_the_merged_pr_loses_its_screenshots_and_its_task_is_recovered(run):
    shots = Path(run.env["CTX"], f"pr-{PR}-shots")
    assert shots.is_dir()
    run.go()
    assert not shots.exists()
    # Closes #297 and the issue still open: GitHub's transition is pending, so no marker yet.
    assert not Path(run.env["STATE"], f"task-merged-pr-{PR}").exists()


def test_the_merge_offers_the_shots_to_the_digest_before_deleting_them(run, monkeypatch):
    shots = Path(run.env["CTX"], f"pr-{PR}-shots")
    seen = []
    monkeypatch.setattr(digest, "spool", lambda env, pr, merged_at, now=None: seen.append((str(pr), shots.is_dir())))
    run.go()
    assert seen == [(str(PR), True)] and not shots.exists()


def test_a_ci_failure_gets_one_repair_round_then_merges_when_green(run):
    run.greens = [False, True]
    run.go()
    assert run.events[:3] == ["ci", "repair", "ci"] and run.merged()


def test_a_ci_failure_that_stays_red_goes_to_the_owner(run):
    run.greens = [False, False]
    run.go()
    assert run.events == ["ci", "repair", "ci", "notify PR #335: CI not green"] and run.labelled("ready-for-human")
    assert not run.merged()


def test_a_repair_that_fails_goes_to_the_owner_without_another_wait(run):
    run.greens, run.repair = [False], 1
    run.go()
    assert run.events == ["ci", "repair", "notify PR #335: CI not green"] and not run.merged()


REAL_CI_GREEN = merge.Merger.ci_green
REAL_DEEPSEEK = advisor.call_deepseek


@pytest.fixture
def observing(run, monkeypatch):
    monkeypatch.setattr(merge.Merger, "ci_green", REAL_CI_GREEN)
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="live", snapshot_chars=1000))
    monkeypatch.setenv(advisor.KEY, "fake-advisor-key")
    calls = []

    def provider(cfg, key, snapshot, actions, *, category):
        calls.append((snapshot, actions))
        action = "retry_step" if "retry_step" in actions else "handoff"
        return {"action": action, "reason": "One bounded status read", "evidence": []}, {"total_tokens": 11}

    monkeypatch.setattr(advisor, "call_deepseek", provider)
    return calls


@pytest.mark.parametrize("after_update", [False, True])
@pytest.mark.parametrize("outcome", ["pending", "timeout", "timeout_settled", "timeout_red", "red", "mixed", "changed",
                                     "settled", "malformed"])
def test_ci_advisor_offers_only_an_exact_head_pending_or_timed_out_poll(run, observing, monkeypatch,
                                                                      after_update, outcome):
    checked_head = NEW if after_update else OLD
    refreshed_head = "d" * 40 if outcome == "changed" else checked_head
    rollup = {
        "pending": [{"status": "IN_PROGRESS", "conclusion": ""}],
        "red": [{"status": "COMPLETED", "conclusion": "FAILURE"}],
        "mixed": [{"status": "IN_PROGRESS"}, {"state": "ERROR"}],
        "changed": [{"status": "IN_PROGRESS", "conclusion": ""}],   # as the positive case: only the head differs
        "settled": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        "timeout_settled": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        "timeout_red": [{"status": "COMPLETED", "conclusion": "FAILURE"}],
        "malformed": [{"status": "COMPLETED"}, {"state": "PENDING"}],
    }.get(outcome)
    run.gh.set(state="OPEN", headRefOid=OLD, mergeStateStatus="BEHIND" if after_update else "CLEAN",
               update_heads=[NEW], body="Token=private-key-material\n\n" + CLEAN,
               after_update_status="CLEAN")
    run.repair = 1
    boundary = pr_helpers.call

    def github(*args, **kwargs):
        if args[:2] == ("pr", "checks") and "--fail-fast" in args:
            if after_update and run.gh.pr["headRefOid"] == OLD:
                return boundary(*args, **kwargs)
            run.gh.set(headRefOid=refreshed_head, statusCheckRollup=rollup)
        return boundary(*args, **kwargs)

    monkeypatch.setattr(pr_helpers, "call", github)
    run.gh.watches(*([(0, "")] if after_update else []), (124 if outcome.startswith("timeout") else 1, ""))
    run.go()

    record, terminal = advisor.read_records(run.merger().env)
    [sent] = observing
    assert "private-key-material" not in sent[0]
    assert record["point"] == ("ci_after_update_not_green" if after_update else "ci_before_merge_not_green")
    assert record["mode"] == "observe" and record["executed"] == "handoff"
    assert terminal["decision_id"] == record["decision_id"] and terminal["result"] == "handoff"
    assert record["usage"] == {"total_tokens": 11}
    retry = outcome in ("pending", "timeout", "timeout_settled")
    assert ("retry_step" in sent[1]) == retry
    assert record["advised"] == ("retry_step" if retry else "handoff")
    if retry:
        assert checked_head in sent[0] and "45 minutes" in sent[0]
        digest = advisor.digest(run.merger().env, now=terminal["ts"] + 1)
        assert "retry_step: recommended 1, executed 0" in digest
        assert "outcome handoff" in digest and "11 total tokens" in digest
    calls = run.gh.calls()
    assert not run.merged() and run.labelled("ready-for-human")
    assert sum(c[:2] == ["pr", "checks"] for c in calls) == (2 if after_update else 1)
    assert sum(c[:2] == ["pr", "update-branch"] for c in calls) == int(after_update)
    assert not any(c[:2] == ["run", "rerun"] for c in calls)


def test_a_ci_repair_that_already_handed_off_makes_no_provider_call_and_no_second_handoff(run, repair, observing,
                                                                                       monkeypatch):
    def handing_off(runner, pr, wt, fixer, source, feedback, head=""):
        return runner.handoff(pr, "fix_needs_info", f"PR #{pr} has questions", "needs you")
    monkeypatch.setattr(merge.fix, "fix_pr", handing_off)
    run.gh.set(state="OPEN")
    run.gh.watches((1, ""))
    run.go()

    assert observing == []
    assert sum(c[:2] == ["pr", "edit"] and "ready-for-human" in c for c in run.gh.calls()) == 1
    assert not run.merged()


def test_a_ci_repair_runs_without_the_base_comparison(run, repair, observing, monkeypatch):
    compared = []
    monkeypatch.setattr(merge.fix, "fix_pr", lambda runner, *a, **k: (compared.append(runner.compare_base), 1)[1])
    run.gh.set(state="OPEN")
    run.gh.watches((1, ""))
    run.go()
    assert compared == [False]


def test_a_ci_repair_that_fails_without_a_handoff_is_handed_off_by_the_merge_gate(run, repair, observing,
                                                                                  monkeypatch):
    monkeypatch.setattr(merge.fix, "fix_pr", lambda runner, pr, wt, fixer, source, feedback, head="": 1)
    run.gh.set(state="OPEN")
    run.gh.watches((1, ""))
    run.go()

    assert sum(c[:2] == ["pr", "edit"] and "ready-for-human" in c for c in run.gh.calls()) == 1
    assert not run.merged() and len(observing) == 1   # the gate's own CI handoff point, consulted once


def grant_extra_round(run, monkeypatch):
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="live"))
    monkeypatch.setenv(advisor.KEY, "fake-advisor-key")
    monkeypatch.setattr(advisor, "call_deepseek", lambda *a, **k: (
        {"action": "extra_round", "reason": "r", "evidence": []}, {}))
    merger = run.merger()
    granted = advisor.advise(merger.env, "review_limit", PR, "snap", ("extra_round",), revalidate=lambda: True)
    assert granted.extra_round and advisor.granted(merger.env, "review_limit", PR)
    return merger


def test_a_runner_merge_after_an_extra_round_records_merged_and_releases_the_grant(run, monkeypatch):
    merger = grant_extra_round(run, monkeypatch)
    run.go()
    assert run.merged() and not advisor.granted(merger.env, "review_limit", PR)
    assert [r["result"] for r in advisor.read_records(merger.env) if r["kind"] == "outcome"] == ["merged"]


def test_an_owner_merge_records_merged_and_releases_the_grant(run, monkeypatch):
    merger = grant_extra_round(run, monkeypatch)
    merger.finish_merged_task()
    assert not advisor.granted(merger.env, "review_limit", PR)
    assert [r["result"] for r in advisor.read_records(merger.env) if r["kind"] == "outcome"] == ["merged"]


@pytest.mark.parametrize("state", ["OPEN", "MERGED", "CLOSED", None])
def test_merge_failure_advice_observes_reconciliation_without_retrying(run, observing, state):
    run.gh.watches((0, ""))
    run.gh.set(state=state, mergeStateStatus="CLEAN", headRefOid=OLD, merge_results=[1])
    run.go()

    record, terminal = advisor.read_records(run.merger().env)
    assert terminal["decision_id"] == record["decision_id"] and terminal["result"] == "handoff"
    assert (record["point"], record["mode"], record["executed"]) == ("merge_failed", "observe", "handoff")
    assert record["advised"] == ("handoff" if state == "CLOSED" else "retry_step")
    calls = run.gh.calls()
    assert sum(c[:2] == ["pr", "merge"] for c in calls) == 1
    assert not any(c[:2] == ["pr", "update-branch"] for c in calls)
    assert run.labelled("ready-for-human")


def test_a_truncated_provider_response_still_ends_in_one_handoff_and_a_recorded_failure(run, observing, monkeypatch):
    import http.client

    class Truncated:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            raise http.client.IncompleteRead(b"{", 50)

    monkeypatch.setattr(advisor, "call_deepseek", REAL_DEEPSEEK)
    monkeypatch.setattr(advisor.urllib.request, "urlopen", lambda request, timeout=0: Truncated())
    run.gh.watches((0, ""))
    run.gh.set(state="OPEN", mergeStateStatus="CLEAN", headRefOid=OLD, merge_results=[1])
    run.go()

    decision, outcome = advisor.read_records(run.merger().env)
    assert decision["failure"] == "unavailable: IncompleteRead" and decision["executed"] == "handoff"
    assert outcome["decision_id"] == decision["decision_id"] and outcome["result"] == "handoff"
    assert sum(c[:2] == ["pr", "edit"] and "ready-for-human" in c for c in run.gh.calls()) == 1
    assert sum(c[:2] == ["pr", "merge"] for c in run.gh.calls()) == 1   # the failed attempt only; no retry


@pytest.mark.parametrize("field", ["action", "reason", "evidence"])
def test_a_provider_response_with_an_unpaired_surrogate_hands_off_once(run, observing, monkeypatch, field):
    reply = {"action": "retry_step", "reason": "Poll once", "evidence": []}
    reply[field] = ["\ud800"] if field == "evidence" else "\ud800"
    payload = json.dumps({"choices": [{"message": {"content": json.dumps(reply)}}],
                          "usage": {"total_tokens": 11}}).encode()
    urlopen = advisor.urllib.request.urlopen
    monkeypatch.setattr(advisor, "call_deepseek", REAL_DEEPSEEK)
    monkeypatch.setattr(advisor.urllib.request, "urlopen", lambda request, **kwargs: (
        io.BytesIO(payload) if request.full_url.endswith("/chat/completions") else urlopen(request, **kwargs)))
    run.gh.watches((0, ""))
    run.gh.set(state="OPEN", mergeStateStatus="CLEAN", headRefOid=OLD, merge_results=[1])

    run.go()

    decision, outcome = advisor.read_records(run.merger().env)
    assert decision["failure"] == "malformed reply: invalid Unicode text"
    assert decision["advised"] == decision["reason"] == "" and decision["usage"] == {"total_tokens": 11}
    assert decision["executed"] == outcome["result"] == "handoff"
    assert outcome["decision_id"] == decision["decision_id"]
    assert sum(c[:2] == ["pr", "edit"] and "ready-for-human" in c for c in run.gh.calls()) == 1
    assert sum(event.startswith("notify ") for event in run.events) == 1
    assert "malformed reply: invalid Unicode text" in next(iter(run.texts.values()))


def open_with_comments(run):
    """Watch a clean open PR and return the comment builder for its feedback."""
    run.gh.watches((0, ""))
    run.gh.set(state="OPEN", mergeStateStatus="CLEAN", headRefOid=OLD, merge_results=[1])
    return lambda login, body: {"author": {"login": login}, "body": body}


def test_the_provider_request_carries_only_the_latest_trusted_feedback_of_each_kind(run, observing):
    comment = open_with_comments(run)
    run.gh.set(comments=[
        comment("owner", "<!-- baton-review round=1 -->\nOLD-REVIEW"),
        comment("owner", "<!-- baton-screenshot-review round=1 -->\nOLD-SHOT"),
        comment("owner", "<!-- baton-fix round=1 -->\nOLD-FIX"),
        comment("owner", "<!-- baton-review round=2 -->\nNEW-REVIEW"),
        comment("owner", "<!-- baton-screenshot-review round=2 -->\nNEW-SHOT"),
        comment("owner", "<!-- baton-fix round=2 -->\nNEW-FIX"),
        comment("stranger", "<!-- baton-review round=3 -->\nFORGED-REVIEW"),
        comment("stranger", "<!-- baton-screenshot-review round=3 -->\nFORGED-SHOT"),
        comment("stranger", "<!-- baton-fix round=3 -->\nFORGED-FIX"),
    ])
    run.go()

    [sent] = observing
    for kept in ("NEW-REVIEW", "NEW-SHOT", "NEW-FIX"):
        assert sent[0].count(kept) == 1
    for dropped in ("OLD-REVIEW", "OLD-SHOT", "OLD-FIX", "FORGED"):
        assert dropped not in sent[0]


@pytest.mark.parametrize("marker", ["<!-- baton-fix by=claude round=2 -->", "<!-- baton-fix by=claude round=2 model=m-1 -->"],
                         ids=["legacy", "extended"])
def test_the_observation_picks_the_latest_owner_fix_in_either_marker_form(run, observing, marker):
    comment = open_with_comments(run)
    run.gh.set(comments=[
        comment("owner", "<!-- baton-fix by=claude round=1 -->\nOLD-FIX"),
        comment("owner", f"{marker}\nNEW-FIX"),
        comment("stranger", f"{marker}\nFORGED-FIX")])
    run.go()
    [sent] = observing
    assert sent[0].count("NEW-FIX") == 1 and "OLD-FIX" not in sent[0] and "FORGED" not in sent[0]


def test_merge_observation_discards_evidence_outside_the_sent_snapshot(run, observing, monkeypatch):
    run.gh.watches((0, ""))
    run.gh.set(state="OPEN", mergeStateStatus="CLEAN", headRefOid=OLD, merge_results=[1],
               body="Long description\n" + "Source context. " * 1000 + "\nTruncated claim\n\n" + CLEAN)
    monkeypatch.setattr(advisor, "call_deepseek", lambda *args, **kwargs: (
        {"action": "retry_step", "reason": "One more read", "evidence": ["Truncated claim"]},
        {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}))
    run.go()

    decision, outcome = advisor.read_records(run.merger().env)
    assert "outside the sent snapshot" in decision["failure"]
    assert decision["usage"] == {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
    assert decision["evidence"] == [] and decision["executed"] == outcome["result"] == "handoff"
    assert run.labelled("ready-for-human")


def test_manual_checks_go_to_the_owner_with_screenshots(run):
    run.gh.set(body=CLEAN.replace("none", "- check the theme"))
    run.go()
    assert run.labelled("ready-for-human") and not run.merged() and len(run.captions()) == 1
    assert "notify PR #335 needs a manual check" in run.events


# --- the screenshot review's verdicts (#92) --------------------------------------------------

ONE = "The library at 390 px."
SIGNUP = "Sign up and land back on Welcome."
TWO = f"- {ONE}\n- {SIGNUP}"


def verdicts(*lines):
    return "<!-- baton-screenshot-review round=1 by=codex -->\n## Must fix\nnone\n\n## Checks\n" + "\n".join(lines)


def test_checks_all_verified_by_the_screenshot_review_merge_and_the_shots_still_reach_the_owner(run):
    run.gh.set(body=CLEAN.replace("none", TWO))
    run.go(screenshot={"checks": TWO, "comment": verdicts("1. verified", "2. verified")})
    assert run.merged() and not run.labelled("ready-for-human")
    assert len(run.captions()) == 1 and "screenshot review" in run.captions()[0]
    assert run.captions()[0].splitlines()[3:] == [f"- {ONE}", f"- {SIGNUP}"]
    assert "notify PR #335 merged" in run.events


def test_only_the_checks_left_for_the_owner_are_sent_and_the_pr_merges(run):
    run.gh.set(body=CLEAN.replace("none", TWO))
    run.go(screenshot={"checks": TWO, "comment": verdicts("1. verified", "2. owner — a real sign-up")})
    assert run.merged() and not run.labelled("ready-for-human") and len(run.captions()) == 1
    assert run.captions()[0].splitlines()[3:] == [f"- {SIGNUP}"]


@pytest.mark.parametrize("case", ["missing review", "no verdicts", "checks changed"])
def test_anything_short_of_verified_checks_goes_to_the_owner(run, case):
    run.gh.set(body=CLEAN.replace("none", TWO))
    comment = verdicts("1. verified", "2. verified")
    if case == "missing review":
        comment = None
    elif case == "no verdicts":
        comment = "<!-- baton-screenshot-review round=1 by=codex -->\n## Screenshots\n- a.png — ok"
    expected = [ONE, SIGNUP]
    if case == "checks changed":
        expected.append("A new check.")
        run.gh.set(body=CLEAN.replace("none", TWO + "\n- A new check."))
    run.go(screenshot={"checks": TWO, "comment": comment} if comment is not None else None)
    assert run.labelled("ready-for-human") and not run.merged()
    lines = [f"- {item}" for item in expected]
    handoff = run.texts["PR #335 needs a manual check"]
    assert "Checks for you" in handoff and handoff.splitlines()[1:-1] == lines
    [caption] = run.captions()
    assert caption.startswith("PR #335: Checks for you\n") and caption.splitlines()[3:] == lines


FINDING = {"id": "D1.1", "checks": [ONE], "text": "a.css: bottom 24 px vs top 18 px; add 6 px"}


def test_a_check_an_open_design_finding_blocks_is_never_cleared_by_its_verified_line(run):
    run.gh.set(body=CLEAN.replace("none", TWO))
    run.go(screenshot={"checks": TWO, "comment": verdicts("1. verified", "2. verified"), "design": [FINDING]})
    assert run.merged() and not run.labelled("ready-for-human")   # queued, not cleared
    assert run.captions()[0].splitlines()[3:] == [f"- {ONE}"]


def test_design_findings_with_unusable_verdicts_send_every_check_to_the_owner(run):
    run.gh.set(body=CLEAN.replace("none", TWO))
    run.go(screenshot={"checks": TWO, "comment": verdicts("1. verified", "2. verified"), "design_unusable": True})
    assert run.labelled("ready-for-human") and not run.merged()
    assert ONE in run.texts["PR #335 needs a manual check"] and SIGNUP in run.texts["PR #335 needs a manual check"]


@pytest.mark.parametrize("body", ["none", "- Another check."])
def test_a_carried_finding_whose_check_is_gone_is_never_dropped(run, body):
    run.gh.set(body=CLEAN.replace("none", body))
    run.go(screenshot={"checks": TWO, "comment": verdicts("1. verified", "2. verified"), "design": [FINDING]})
    if body == "none":   # queued as the finding itself (ADR 0031)
        assert run.merged() and run.captions()[0].splitlines()[3:] == [f"- D1.1: {FINDING['text']}"]
    else:
        assert run.labelled("ready-for-human") and not run.merged()
        assert "D1.1: a.css: bottom 24 px" in run.texts["PR #335 needs a manual check"]


def test_gate_own_read_drops_the_check_of_a_carried_finding_after_the_first_read(run, monkeypatch):
    # merge_or_handoff's read still lists the check; only pr.gate's later read has turned the section none.
    reads = iter([CLEAN.replace("none", TWO)])
    monkeypatch.setattr(pr_helpers, "body", lambda pr, **kw: next(reads, CLEAN))
    run.go(screenshot={"checks": TWO, "comment": verdicts("1. verified", "2. verified"), "design": [FINDING]})
    assert run.labelled("ready-for-human") and not run.merged()
    assert "D1.1: a.css: bottom 24 px" in run.texts["PR #335 needs a manual check"]


def test_gate_takes_carried_findings_and_never_merges_when_their_check_is_gone(gh, monkeypatch):
    gh.set(headRefName="owner/fix")
    monkeypatch.setattr(pr_helpers, "body", lambda pr, **kw: CLEAN)
    assert pr_helpers.gate("335", carried=[FINDING])["action"] == "manual_checks"
    monkeypatch.setattr(pr_helpers, "preflight", lambda pr: None)
    assert pr_helpers.gate("335", carried=[])["action"] == "merge"


def test_checks_the_owner_wrote_into_the_issue_merge_once_verified(run):
    run.gh.set(body=CLEAN.replace("none", TWO),
               issues={"297": {"state": "OPEN", "body": "## Checks to verify\n- Sign up and land back on Welcome."}})
    run.go(screenshot={"checks": TWO, "comment": verdicts("1. verified", "2. verified")})
    assert run.merged() and not run.labelled("ready-for-human")


def test_a_repository_can_turn_auto_merge_off_for_itself(run):
    run.go(REPO_AUTO_MERGE="0")
    assert run.events == ["notify PR #335 review passed"] and not run.merged() and run.labelled("ready-for-human")
    run.go(REPO_AUTO_MERGE="1")
    assert run.merged()


def test_a_failed_merge_goes_to_the_owner(run):
    run.gh.fail("merge")
    run.go()
    assert run.labelled("ready-for-human") and run.events[-1] == "notify PR #335 merge failed"
    assert run.wt.exists()   # nothing is cleaned up for a PR that is still open


def test_auto_merge_off_hands_over_and_sends_screenshots_only_for_manual_checks(run):
    run.go(AUTO_MERGE="0")
    assert run.events == ["notify PR #335 review passed"] and not run.captions() and not run.merged()
    run.gh.set(body=CLEAN.replace("none", "- check"))
    run.go(AUTO_MERGE="0")
    assert len(run.captions()) == 1


# --- one section under either name, and what the owner is shown (#94) ------------------------

BOTH_HEADINGS = pytest.mark.parametrize("heading", ["Manual checks", "Checks to verify"])


def two_checks(heading):
    return f"Closes #297\n\n## {heading}\n{TWO}\n"


@BOTH_HEADINGS
def test_verdicts_clear_or_partly_queue_under_either_name(run, heading):
    run.gh.set(body=two_checks(heading))
    run.go(screenshot={"checks": TWO, "comment": verdicts("1. verified", "2. owner")})
    assert run.merged() and not run.labelled("ready-for-human")   # ADR 0031: merged, the check queued
    assert run.captions()[0].splitlines()[3:] == [f"- {SIGNUP}"]


@pytest.mark.parametrize("body", [
    "Closes #297\n\n## Checks to verify\n\n",
    "Closes #297\n\n## Manual checks\nnone\n\n## Checks to verify\n- a\n",
    "Closes #297\n\n## Checks to verify\n- a\n\n## Checks to verify\n- a\n",
    "Closes #297\n",
], ids=["empty", "mixed", "duplicate", "missing"])
def test_a_section_that_lists_nothing_or_is_not_well_formed_is_never_cleared_by_screenshots(run, body):
    run.gh.set(body=body)
    run.go(screenshot={"checks": "", "comment": verdicts("1. verified")})
    assert not run.merged() and run.labelled("ready-for-human")


@pytest.mark.parametrize("first, second, expected", [
    ("- Open a book.", "- Open a map.", ["Open a book.", "Open a map."]),
    ("Open a book.", "Open a map.", ["Open a book.", "Open a map."]),
    ("none", "none.", []),
    ("none\n\n🤖 Generated with Test Tool", "Open a map.", ["Open a map."]),
], ids=["lists", "plain text", "both none", "none with attribution"])
def test_a_not_well_formed_body_hands_the_owner_the_checks_of_every_section(run, first, second, expected):
    run.gh.set(body=f"Closes #297\n\n## Manual checks\n{first}\n\n## Checks to verify\n{second}\n")
    run.go()
    assert not run.merged() and run.labelled("ready-for-human")
    handoff = run.texts["PR #335 needs a manual check"]
    assert ("Checks for you" in handoff) == bool(expected)
    lines = [f"- {item}" for item in expected]
    assert handoff.splitlines()[1:-1] == lines
    assert run.captions()[0].splitlines()[3:] == lines


def test_unreadable_verdicts_are_no_verdicts(run):
    run.gh.set(body=two_checks("Checks to verify"))
    incomplete = verdicts("1. verified")   # the second check has no verdict
    run.go(screenshot={"checks": TWO, "comment": incomplete})
    text = run.texts["PR #335 needs a manual check"]
    assert not run.merged() and "Checks for you" in text and ONE in text and SIGNUP in text
    assert run.captions()[0].splitlines()[3:] == [f"- {ONE}", f"- {SIGNUP}"]


def test_a_failed_merge_of_verified_checks_goes_to_the_owner(run):
    run.gh.set(body=two_checks("Checks to verify"))
    run.gh.fail("merge")
    run.go(screenshot={"checks": TWO, "comment": verdicts("1. verified", "2. verified")})
    assert run.labelled("ready-for-human") and "notify PR #335 merge failed" in run.events


def test_a_check_added_between_reads_is_in_both_gate_handoff_messages(run, monkeypatch):
    initial = two_checks("Checks to verify")
    edited = initial + "- Added later.\n"
    reads = iter([initial, edited])
    monkeypatch.setattr(pr_helpers, "body", lambda pr, **kw: next(reads))
    run.go(screenshot={"checks": TWO, "comment": verdicts("1. verified", "2. verified")})
    assert not run.merged() and run.labelled("ready-for-human")
    expected = [f"- {ONE}", f"- {SIGNUP}", "- Added later."]
    handoff = run.texts["PR #335 needs a manual check"]
    assert "Checks for you" in handoff and handoff.splitlines()[1:-1] == expected
    [caption] = run.captions()
    assert caption.startswith("PR #335: Checks for you\n")
    assert caption.splitlines()[3:] == expected


@pytest.mark.parametrize("verdict, left, listed", [
    (("1. verified", "2. owner"), [SIGNUP], "left these checks for you"),
    (None, [ONE, SIGNUP], "Checks for you"),
], ids=["partial verdicts", "no verdicts"])
def test_auto_merge_off_lists_what_is_left_in_the_handoff_and_the_caption(run, verdict, left, listed):
    run.gh.set(body=two_checks("Checks to verify"))
    run.go(AUTO_MERGE="0", screenshot={"checks": TWO, "comment": verdicts(*verdict)} if verdict else None)
    text = run.texts["PR #335 review passed"]
    assert listed in text and all(item in text for item in left)
    [caption] = run.captions()
    caption_label = "checks left for you" if verdict else "Checks for you"
    assert caption.startswith(f"PR #335: {caption_label}\n")
    assert caption.splitlines()[3:] == [f"- {item}" for item in left]
    assert (ONE in text) == (ONE in left)


def test_a_description_closing_the_wrong_issue_queues_a_metadata_review(run):
    run.gh.set(headRefName="owner/fix", body="Refs #297\nThis PR does not close #297.\n\n## Checks to verify\nnone")
    run.go()
    assert not run.merged() and run.labelled("agent-review") and not run.labelled("ready-for-human")
    assert any("merge preflight blocked" in line for line in run.log())


def test_a_preflight_invalid_live_body_queues_review_instead_of_merge(run):
    # Same live defect a rejected description request can leave: partial with no Acceptance advanced.
    run.gh.set(headRefName="owner/fix", body="Refs #297\n\n## Checks to verify\nnone\n", commits=[], closingIssuesReferences=[])
    run.go()
    assert not run.merged() and run.labelled("agent-review") and not run.labelled("ready-for-human")
    assert any("Acceptance advanced" in line for line in run.log())


def test_the_gate_reads_the_live_description_after_ci(run, monkeypatch):
    run.gh.set(headRefName="owner/fix", body=PARTIAL, closingIssuesReferences=[])
    def unsafe_after_ci(self, minutes):
        run.gh.set(closingIssuesReferences=[{"number": 297}])
        return True
    monkeypatch.setattr(merge.Merger, "ci_green", unsafe_after_ci)
    run.go()
    assert not run.merged() and run.labelled("agent-review")


MARKED = "<!-- baton-task issue=297 completion=partial -->\n\nRefs #297\n\n"
GONE = {"id": "D2.1", "checks": ["A check the body no longer lists."], "text": "b.css: gap"}
PARTIAL_TASK_PRS = {
    "marker": dict(headRefName="owner/fix", body=MARKED + "## Acceptance advanced\n- item one\n\n## Checks to verify\nnone\n"),
    "markerless task branch, no checks section": dict(headRefName="agent/issue-297", body="Refs #297"),
    "pending manual check": dict(headRefName="cursor/issue-297", body=MARKED + "## Checks to verify\n" + TWO + "\n"),
}


def assert_partial_task_handed_off(run):
    assert run.labelled("ready-for-human") and not run.merged() and not run.labelled("agent-review")
    assert "dev_too_large" in run.texts[f"PR #{PR} is a partial task PR"]
    assert "ADR 0043" in run.texts[f"PR #{PR} is a partial task PR"]


@pytest.mark.parametrize("fields", PARTIAL_TASK_PRS.values(), ids=PARTIAL_TASK_PRS)
def test_a_partial_task_pr_goes_to_the_owner_as_dev_too_large(run, fields):
    run.gh.set(commits=[], closingIssuesReferences=[], **fields)
    run.go()
    assert_partial_task_handed_off(run)


def test_a_partial_task_pr_with_an_orphaned_design_finding_is_not_handed_off_under_another_reason(run):
    screenshot = {"checks": TWO, "comment": verdicts("1. broken", "2. verified"), "design": [GONE]}
    run.gh.set(headRefName="owner/fix", body=CLEAN.replace("none", TWO))
    run.go(screenshot=screenshot)   # control: a task-less PR takes the orphaned-finding handoff
    assert "D2.1: b.css: gap" in run.texts["PR #335 needs a manual check"] and not run.merged()
    run.texts.clear()
    run.gh.set(**PARTIAL_TASK_PRS["pending manual check"], commits=[], closingIssuesReferences=[])
    run.go(screenshot=screenshot)
    assert_partial_task_handed_off(run)
    assert list(run.texts) == [f"PR #{PR} is a partial task PR"]


def test_a_task_pr_that_turns_partial_at_the_post_update_recheck_goes_to_the_owner(run, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    run.gh.set(mergeStateStatus="BEHIND", headRefOid=OLD, update_heads=[NEW], after_update_status="CLEAN")
    run.greens = [True, True]
    real_gh = pr_helpers.gh

    def after_update(*args, **kwargs):
        if args[:2] == ("pr", "update-branch"):
            run.gh.set(**PARTIAL_TASK_PRS["markerless task branch, no checks section"], headRefOid=NEW,
                       mergeStateStatus="CLEAN")
        return real_gh(*args, **kwargs)
    monkeypatch.setattr(pr_helpers, "gh", after_update)
    run.go()
    assert any(c[:2] == ["pr", "update-branch"] for c in run.gh.calls())
    assert_partial_task_handed_off(run)


def test_an_owner_pr_saying_refs_that_is_not_a_task_pr_still_merges(run):
    run.gh.set(headRefName="owner/fix", body=PARTIAL, commits=[], closingIssuesReferences=[])
    run.go()
    assert run.merged() and not run.labelled("ready-for-human")


def test_a_complete_task_pr_still_merges(run):
    run.gh.set(headRefName="agent/issue-297", body=CLEAN)
    run.go()
    assert run.merged() and not run.labelled("ready-for-human")


# --- the task behind the PR -----------------------------------------------------------------

def test_a_merged_partial_pr_releases_its_task_once(run):
    run.gh.set(open_prs=[], body=PARTIAL)
    sh(run.wt, "git", "push", "-q", "origin", "HEAD:main")   # the merge
    sh(run.repo, "git", "fetch", "-q", "origin")
    merger = run.merger()
    assert merger.finish_merged_task()
    assert merger.finish_merged_task()   # idempotent: the marker
    edits = [c for c in run.gh.calls() if c[:2] == ["issue", "edit"]]
    assert len(edits) == 1 and "agent-wip" in edits[0] and "ready-for-agent" in edits[0] and "297" in edits[0]
    assert not run.wt.exists() and Path(run.env["STATE"], "chain-next").exists()
    assert Path(run.env["STATE"], "last-slice-297").read_text() == f"{PR}\n"


def test_a_merged_partial_slice_of_an_inherited_sub_issue_adds_no_ready_for_agent(run, monkeypatch):
    run.gh.set(open_prs=[], body=PARTIAL)
    sh(run.wt, "git", "push", "-q", "origin", "HEAD:main")
    sh(run.repo, "git", "fetch", "-q", "origin")
    run.gh.set(parents={"297": {"number": 7}})
    assert run.merger().finish_merged_task()
    edits = [c for c in run.gh.calls() if c[:2] == ["issue", "edit"]]
    assert len(edits) == 1 and "agent-wip" in edits[0] and "--remove-label" in edits[0]
    assert "ready-for-agent" not in edits[0] and "--add-label" not in edits[0]


@pytest.mark.parametrize("parent_state", [
    {"parent_unreadable": True},
    {"parents": {"297": {"number": 7, "repository_url": "https://api.github.com/repos/owner/other"}}},
    {"parents": {"297": {"number": "7"}}},
])
def test_an_unreadable_parent_link_never_grants_ready_for_agent_and_is_retried(run, parent_state):
    run.gh.set(open_prs=[], body=PARTIAL, **parent_state)
    sh(run.wt, "git", "push", "-q", "origin", "HEAD:main")
    sh(run.repo, "git", "fetch", "-q", "origin")
    assert not run.merger().finish_merged_task()
    assert not [c for c in run.gh.calls() if c[:2] == ["issue", "edit"]]


def finish_with_one_removal_only_edit(run):
    assert run.merger().finish_merged_task()
    edits = [c for c in run.gh.calls() if c[:2] == ["issue", "edit"]]
    assert len(edits) == 1 and "--add-label" not in edits[0]
    return edits


def test_a_detached_runner_created_sub_issue_still_gets_no_ready_for_agent(run):
    run.gh.set(open_prs=[], body=PARTIAL)
    sh(run.wt, "git", "push", "-q", "origin", "HEAD:main")
    sh(run.repo, "git", "fetch", "-q", "origin")
    Path(run.env["STATE"], "split-child-297").write_text("{}")
    finish_with_one_removal_only_edit(run)


def test_the_chain_flag_belongs_to_the_merged_tasks_repository(run, tmp_path):
    run.gh.set(open_prs=[], body=PARTIAL)
    sh(run.wt, "git", "push", "-q", "origin", "HEAD:main")
    sh(run.repo, "git", "fetch", "-q", "origin")
    merger = run.merger()
    runner_state = tmp_path / "runner-state"
    runner_state.mkdir()
    config = merger.env.config
    merger.env = dataclasses.replace(merger.env, config=dataclasses.replace(
        config, paths=dataclasses.replace(config.paths, state=runner_state)))
    assert merger.finish_merged_task()
    assert Path(run.env["STATE"], "chain-next").exists() and not (runner_state / "chain-next").exists()


def test_a_failed_pr_read_returns_false_and_changes_nothing(run):
    run.gh.set(open_prs=[], body=PARTIAL)
    sh(run.wt, "git", "push", "-q", "origin", "HEAD:main")
    sh(run.repo, "git", "fetch", "-q", "origin")
    run.gh.fail("view")
    assert not run.merger().finish_merged_task()
    assert not Path(run.env["STATE"], f"task-merged-pr-{PR}").exists()
    assert not [c for c in run.gh.calls() if c[:2] == ["issue", "edit"]]


def test_a_merged_slice_closes_its_dev_grants_but_not_the_next_slices_on_reentry(run):
    from baton import session
    env = session.resolve(run.env)
    stale = advisor.grant_path(env, "dev_verify_failed", "297")
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("slice-one")

    def decide(decision_id):
        advisor.append(env, {"kind": "decision", "ts": 100, "point": "dev_verify_failed", "repo": "owner/app",
                             "task_kind": "issue", "item": "297", "episode": "297", "decision_id": decision_id,
                             "advised": "retry_step", "executed": "retry_step", "rule": "handoff"})
    decide("one")
    run.gh.set(open_prs=[], body=PARTIAL)
    sh(run.wt, "git", "push", "-q", "origin", "HEAD:main")
    sh(run.repo, "git", "fetch", "-q", "origin")
    assert run.merger().finish_merged_task()
    assert not stale.exists()                      # slice one's grant is closed with the merge
    stale.write_text("slice-two")                  # the next slice's grant
    decide("two")
    assert run.merger().finish_merged_task()       # re-entry for slice one: the marker returns early
    assert stale.read_text() == "slice-two"


def test_a_later_slice_owning_the_task_leaves_it_alone(run):
    run.gh.set(open_prs=[{"number": 400}], body=PARTIAL)
    assert run.merger().finish_merged_task()
    assert not [c for c in run.gh.calls() if c[:2] == ["issue", "edit"]] and run.wt.exists()


def test_an_unmerged_or_dirty_worktree_is_retained_and_the_recovery_retried(run):
    run.gh.set(open_prs=[], body=PARTIAL)
    assert not run.merger().finish_merged_task()   # its commit is not on origin/main
    sh(run.wt, "git", "push", "-q", "origin", "HEAD:main")
    sh(run.repo, "git", "fetch", "-q", "origin")
    (run.wt / "dirty.txt").write_text("x")
    assert not run.merger().finish_merged_task()
    assert any("retained unmerged or dirty worktree" in line for line in run.log())
    assert not Path(run.env["STATE"], f"task-merged-pr-{PR}").exists()


# A squash-merged PR's head is not an ancestor of main (ADR 0037): "merged" is read from the PR.

def squashed(run, **fields):
    """The PR as GitHub reports it after a squash merge: MERGED at the worktree's HEAD
    (or at HEAD_OID), with that head in the issue's PR history."""
    head = fields.pop("headRefOid", None) or sh(run.wt, "git", "rev-parse", "HEAD")
    branch = fields.get("headRefName", "cursor/issue-297")
    run.gh.set(open_prs=[], body=PARTIAL, state="MERGED", headRefOid=head, **fields,
               pulls_api=[{"number": PR, "state": "closed", "merged_at": "2026-12-01T00:00:00Z", "base": {"ref": "main"},
                           "head": {"ref": branch, "sha": head, "repo": {"full_name": "owner/app"}}}])
    return head


def origin_ref(run, ref):
    done = subprocess.run(["git", "-C", str(run.wt.parent.parent / "origin.git"), "rev-parse", "--verify", "-q", ref],
                          capture_output=True, text=True)
    return done.stdout.strip() or None


def other_commit(run, ref, parent=None, name="other"):
    """A commit that exists only on origin, pushed to REF by another clone; returns its SHA."""
    root = run.wt.parent.parent
    return push_other_commit(str(root / "origin.git"), root / name, ref, parent)


def queued(run):
    return any(c[:2] == ["issue", "edit"] and "ready-for-agent" in c for c in run.gh.calls())


def test_a_squash_merged_slice_removes_its_worktree_and_its_surviving_branch_then_requeues(run):
    head = squashed(run)
    sh(run.repo, "git", "merge", "-q", "--squash", "cursor/issue-297")
    sh(run.repo, "git", "commit", "-q", "-m", "PR (#335)")
    sh(run.repo, "git", "push", "-q", "origin", "main")
    sh(run.repo, "git", "fetch", "-q", "origin")
    assert origin_ref(run, "refs/heads/cursor/issue-297") == head
    assert run.merger().finish_merged_task()
    assert not run.wt.exists() and origin_ref(run, "refs/heads/cursor/issue-297") is None
    assert queued(run) and Path(run.env["STATE"], "chain-next").exists()


def test_a_head_github_moved_before_the_merge_is_fetched_from_the_pull_ref(run):
    old = sh(run.wt, "git", "rev-parse", "HEAD")
    moved = other_commit(run, "refs/pull/335/head", parent=old)
    sh(run.wt, "git", "push", "-q", "origin", ":cursor/issue-297")   # deleted on merge
    squashed(run, headRefOid=moved)
    assert subprocess.run(["git", "-C", str(run.repo), "cat-file", "-e", f"{moved}^{{commit}}"]).returncode != 0
    assert run.merger().finish_merged_task()
    assert not run.wt.exists() and queued(run)


@pytest.mark.parametrize("pull_ref", ["absent", "other"])
def test_a_merged_head_that_cannot_be_fetched_as_named_keeps_the_worktree_and_retries(run, pull_ref):
    old = sh(run.wt, "git", "rev-parse", "HEAD")
    moved = other_commit(run, "refs/pull/999/head", parent=old)   # exists on origin, not under this PR
    if pull_ref == "other":
        other_commit(run, "refs/pull/335/head", parent=old, name="third")
    squashed(run, headRefOid=moved)
    assert not run.merger().finish_merged_task()
    assert run.wt.exists() and not queued(run)
    assert not Path(run.env["STATE"], f"task-merged-pr-{PR}").exists()


def test_a_merged_pr_on_a_non_agent_branch_frees_the_worktree_and_leaves_its_branch(run):
    squashed(run, headRefName="owner/fix")
    theirs = other_commit(run, "refs/heads/owner/fix")
    assert run.merger().finish_merged_task()
    assert not run.wt.exists() and queued(run) and origin_ref(run, "refs/heads/owner/fix") == theirs


def test_a_squash_merged_worktree_with_unmerged_commits_or_changes_is_kept(run):
    squashed(run)
    (run.wt / "c.txt").write_text("c")
    sh(run.wt, "git", "add", "-A")
    sh(run.wt, "git", "commit", "-q", "-m", "after the merge")
    assert not run.merger().finish_merged_task()
    assert run.wt.exists() and not queued(run)
    sh(run.wt, "git", "reset", "-q", "--hard", "HEAD~1")
    (run.wt / "dirty.txt").write_text("x")
    assert not run.merger().finish_merged_task()
    assert run.wt.exists() and not queued(run)


def test_an_agent_branch_surviving_at_another_sha_blocks_the_requeue(run):
    squashed(run)
    theirs = other_commit(run, "refs/heads/cursor/issue-297", parent=sh(run.wt, "git", "rev-parse", "HEAD"))
    assert not run.merger().finish_merged_task()
    assert origin_ref(run, "refs/heads/cursor/issue-297") == theirs
    assert not queued(run) and not Path(run.env["STATE"], "chain-next").exists()
    assert not Path(run.env["STATE"], f"task-merged-pr-{PR}").exists()


def test_a_fork_pr_never_touches_a_same_named_branch_of_origin(run):
    head = squashed(run, isCrossRepository=True)
    assert origin_ref(run, "refs/heads/cursor/issue-297") == head
    assert run.merger().finish_merged_task()
    assert origin_ref(run, "refs/heads/cursor/issue-297") == head
    assert queued(run) and Path(run.env["STATE"], "chain-next").exists()


def test_a_closed_issue_loses_its_agent_labels(run):
    run.gh.set(issues={"297": {"state": "CLOSED"}})
    edits = finish_with_one_removal_only_edit(run)
    removed =[edits[0][i + 1] for i, arg in enumerate(edits[0]) if arg == "--remove-label"]
    assert removed == ["agent-wip", "ready-for-agent"]


def test_a_pr_without_a_task_or_a_pending_close_is_left_alone(run):
    run.gh.set(body="No relation here", headRefName="owner/x")
    assert run.merger().finish_merged_task()
    run.gh.set(body="Closes #297", headRefName="cursor/issue-297")
    assert run.merger().finish_merged_task()   # complete and still open: GitHub's transition is pending
    assert not Path(run.env["STATE"], f"task-merged-pr-{PR}").exists()


def test_the_worktree_goes_with_its_branch_and_a_detached_one_reports_failure(run):
    assert merge.remove_worktree(run.env["REPO_DIR"], run.wt)
    assert not run.wt.exists() and sh(run.repo, "git", "branch", "--list", "cursor/issue-297") == ""
    detached = run.repo.parent / "detached"
    sh(run.repo, "git", "worktree", "add", "-q", "--detach", str(detached), "origin/main")
    assert not merge.remove_worktree(run.env["REPO_DIR"], detached) and not detached.exists()


# --- the CI repair round --------------------------------------------------------------------

HEAD = "a" * 40


REAL_CI_FIX_ROUND = merge.Merger.ci_fix_round
REAL_FIX_PR = merge.fix.fix_pr


@pytest.fixture
def repair(run, monkeypatch):
    """The real round, with baton.ci's classification on the fake gh and a stub fix run."""
    monkeypatch.setattr(merge.Merger, "ci_fix_round", REAL_CI_FIX_ROUND)
    run.fixes, run.fix_rc = [], 0

    run.fix_hands_off = True

    def fix_pr(runner, pr, wt, fixer, source, feedback, head=""):
        run.fixes.append({"fixer": fixer, "source": source, "feedback": feedback, "round": runner.round})
        runner.last_fixer = getattr(run, "effective_fixer", "")
        if run.fix_rc and run.fix_hands_off:
            runner.handed_off = True
        return run.fix_rc
    monkeypatch.setattr(merge.fix, "fix_pr", fix_pr)
    monkeypatch.setattr(ci.time, "sleep", lambda s: None)
    run.gh.set(headRefOid=HEAD, checks=[{"name": "golangci-lint", "bucket": "fail", "link": "https://github.com/owner/app/actions/runs/123"}],
               logs={"123": "golangci-lint: unused helper"})
    return run


def test_a_code_check_failure_gets_one_repair_round_per_head(repair):
    assert repair.merger().ci_fix_round(str(repair.wt)) == 0
    assert "unused helper" in repair.fixes[0]["feedback"] and repair.fixes[0]["source"] == "CI code checks"
    assert repair.fixes[0]["round"] == "ci" and Path(repair.env["STATE"], f"ci-fix-{PR}-{HEAD}").exists()
    assert repair.merger().ci_fix_round(str(repair.wt)) == 1   # the same head is not repaired twice
    assert len(repair.fixes) == 1


def test_ci_repair_event_uses_the_effective_fixer(repair, monkeypatch):
    seen = []
    repair.effective_fixer = "codex"
    merger = repair.merger()
    monkeypatch.setattr(merger.hooks, "task", lambda *args: seen.append(args))
    monkeypatch.setattr(merge.pick, "choose", lambda *args, **kwargs: "claude")
    assert merger.ci_fix_round(str(repair.wt)) == 0
    assert seen == [("ci_fix", f"pr:{PR}:{HEAD}", "--agent", "codex", "--head-sha", HEAD)]


def test_an_image_build_failure_is_not_sent_to_a_code_fixer(repair):
    repair.gh.set(checks=[{"name": "ko image build", "bucket": "fail", "link": "https://github.com/owner/app/actions/runs/124"}])
    assert repair.merger().ci_fix_round(str(repair.wt)) == 1
    assert repair.fixes == [] and not Path(repair.env["STATE"], f"ci-fix-{PR}-{HEAD}").exists()


def test_a_repair_that_cannot_run_hands_the_head_off_without_marking_it(repair):
    for vendor in ("claude", "codex", "grok"):
        Path(repair.env["STATE"], f"{vendor}-cooldown-until").write_text("1999999999\n")
    assert repair.merger().ci_fix_round(str(repair.wt)) == 1
    assert any("CI repair deferred; handing off this head" in line for line in repair.log())
    assert not Path(repair.env["STATE"], f"ci-fix-{PR}-{HEAD}").exists()


def test_a_repair_that_hands_the_pr_over_still_marks_the_head(repair):
    repair.fix_rc = 1
    assert repair.merger().ci_fix_round(str(repair.wt)) == merge.HANDED_OFF
    assert Path(repair.env["STATE"], f"ci-fix-{PR}-{HEAD}").exists()


def test_a_repair_failure_without_a_handoff_is_not_taken_for_one(repair):
    """rc 1 with no handoff (e.g. recording authorship failed) must not end the merge gate silently."""
    repair.fix_rc, repair.fix_hands_off = 1, False
    assert repair.merger().ci_fix_round(str(repair.wt)) == 1
    assert Path(repair.env["STATE"], f"ci-fix-{PR}-{HEAD}").exists()


def test_a_reply_fixer_blocked_by_its_vendor_hands_the_head_off_without_marking_it(repair, monkeypatch):
    """The real fix run: Grok's agent is short-blocked, so fix_pr returns 75 through the reply path."""
    from baton import agents, fix as fix_module
    from baton.common import Deferred

    monkeypatch.setattr(merge.fix, "fix_pr", REAL_FIX_PR)
    monkeypatch.setattr(merge.pick, "choose", lambda *a, **k: "grok")
    ran = []

    def blocked(self, vendor, role, prompt, tag, wt, output="", env=None, **_):
        ran.append(vendor)
        raise Deferred(vendor, "quota exhausted")

    monkeypatch.setattr(fix_module.Runner, "agent", blocked)
    assert agents.ADAPTERS["grok"].FIX_RESUMABLE_VIA_REPLY
    assert repair.merger().ci_fix_round(str(repair.wt)) == 1
    assert ran == ["grok"]
    assert any("CI repair deferred; handing off this head" in line for line in repair.log())
    assert not Path(repair.env["STATE"], f"ci-fix-{PR}-{HEAD}").exists()


def test_a_ci_repair_deferred_for_maintenance_keeps_the_merge_step(repair, monkeypatch):
    """#337: the real fix run and dispatch; maintenance re-raises and finish_review keeps the checkpoint."""
    import json, time
    from baton.common import MAINTENANCE_PREFIX
    from baton import checkpoint as cp, review as review_mod

    Path(repair.env["STATE"], "maintenance").write_text(
        json.dumps({"expires": time.time() + 600, "reason": "reboot", "id": "t"}))
    monkeypatch.setattr(merge.fix, "fix_pr", REAL_FIX_PR)
    told, advised = [], []
    monkeypatch.setattr(merge.notify, "notify", lambda *a, **k: told.append(a))
    monkeypatch.setattr(merge.advisor, "advise", lambda *a, **k: advised.append(a))
    with pytest.raises(merge.Deferred) as waiting:
        repair.merger().ci_fix_round(str(repair.wt))
    assert waiting.value.reason == f"{MAINTENANCE_PREFIX}reboot"
    assert not Path(repair.env["STATE"], f"ci-fix-{PR}-{HEAD}").exists()

    pending = Path(repair.env["STATE"], f"review-pending-{PR}")
    head = sh(repair.wt, "git", "rev-parse", "HEAD")
    repair.gh.set(headRefOid=head, state="OPEN")
    cp.write(pending, {"pr": str(PR), "wt": str(repair.wt), "note": "n", "fixer": "codex",
                       "reviewer": "claude", "round": 1, "step": "merge", "fix_head": "",
                       "ISSUE": "297", "merge_head": head})
    repair.greens[:] = [False]
    deferrals, real_round = [], merge.Merger.ci_fix_round

    def ci_fix_round(self, wt):
        try:
            return real_round(self, wt)
        except merge.Deferred as deferred:
            deferrals.append(deferred.reason)
            raise

    monkeypatch.setattr(merge.Merger, "ci_fix_round", ci_fix_round)
    # The classification must name the approved head.
    monkeypatch.setattr(merge.ci, "classify", lambda *a, **k: {"head": head, "feedback": "unused helper"})
    hooks = merge.telemetry.from_env(repair.env, issue=297, pr=PR)
    loop = review_mod.Review(repair.env, hooks, str(PR), str(repair.wt), "297", "")
    assert loop.finish_review(cp.read(pending)) == 75
    assert deferrals == [f"{MAINTENANCE_PREFIX}reboot"]
    assert pending.exists()
    assert not repair.labelled("ready-for-human")
    assert told == [] and advised == []


def test_a_reply_fixers_refused_description_edit_keeps_the_repair_and_writes_no_marker(repair, monkeypatch):
    """A validated description GitHub refuses waits for its retry: the Deferred passes through, unmarked."""
    import subprocess
    from baton import agents, fix as fix_module, handoff

    monkeypatch.setattr(merge.fix, "fix_pr", REAL_FIX_PR)
    monkeypatch.setattr(merge.pick, "choose", lambda *a, **k: "grok")
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(fix_module.pr_helpers, "sleep", lambda *_: None)
    task = ("<!-- baton-task issue=297 completion=complete -->\n\nCloses #297\n\n"
            "## What changed\n%s\n\n## Checks to verify\nnone\n")
    repair.gh.set(body=task % "Old.")
    edits, call = [], fix_module.pr_helpers.call

    def flaky(*args, input=None, limit=None):
        if args[:2] == ("pr", "edit") and "--body-file" in args:
            edits.append(args)
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    def grok_agent(self, vendor, role, prompt, tag, wt, output="", env=None, **_):
        assert vendor == "grok"
        Path(wt, "repair.txt").write_text("x\n")
        sh(wt, "git", "add", "-A")
        sh(wt, "git", "commit", "-q", "-m", "repair")
        Path(repair.env["CTX"], f"pr-{PR}-body.md").write_text(task % "Repaired.")
        return {"rc": 0, "status": "ok", "outcome": "RESULT: fixed", "reply": "RESULT: fixed", "model": "m"}

    monkeypatch.setattr(fix_module.pr_helpers, "call", flaky)
    monkeypatch.setattr(fix_module.Runner, "agent", grok_agent)
    assert agents.ADAPTERS["grok"].FIX_RESUMABLE_VIA_REPLY
    with pytest.raises(merge.Deferred) as waiting:
        repair.merger().ci_fix_round(str(repair.wt))
    assert waiting.value.vendor == "handoff-retry"
    assert edits, "the description edit was never attempted"
    assert not repair.labelled("ready-for-human")
    assert not Path(repair.env["STATE"], f"ci-fix-{PR}-{HEAD}").exists()


def save_waiting_push(repair, fixer="codex"):
    """A deferred CI-repair push as the fix run saves it, with the repaired head noted."""
    from baton import handoff, session
    binding = {"commit": "d" * 40, "branch": "cursor/issue-297", "ref": "HEAD", "remote": "e" * 40,
               "upstream": False, "wt": str(repair.wt), "issue": "297", "pr": str(PR), "next": "done",
               "outcome": "", "handoff_reason": "", "description_rc": 0, "description_reason": "",
               "who": "", "fixer": fixer, "clear_cursor": False, "feedback": "f" * 64,
               "caller": "ci", "ci_head": HEAD}
    assert handoff.prepare_retry(session.resolve(repair.env), "297", "fix_push_failed", str(PR), binding)
    Path(repair.env["STATE"], f"fix-push-waiting-{PR}").write_text("1")


def test_a_deferred_repair_push_keeps_the_repair_and_hands_nothing_off(repair, monkeypatch):
    """The push wait leaves the merge step in place with no outer CI handoff."""
    def waiting(runner, *args, **kwargs):
        raise merge.Deferred("handoff-retry", "fix_push_failed", lends_slot=False)
    monkeypatch.setattr(merge.fix, "fix_pr", waiting)
    repair.greens[:] = [False]
    with pytest.raises(merge.Deferred):
        repair.go()
    assert not repair.labelled("ready-for-human")


def test_a_waiting_repair_push_resumes_before_any_ci_read_or_vendor_choice(repair, monkeypatch):
    save_waiting_push(repair)
    monkeypatch.setattr(merge.ci, "classify", lambda *a, **k: pytest.fail("classified CI before the push was due"))
    monkeypatch.setattr(merge.pick, "choose", lambda *a, **k: pytest.fail("chose a vendor for a waiting push"))
    repair.go()
    assert repair.events.count("ci") == 1   # only the gate after the push, never before it
    assert [f["fixer"] for f in repair.fixes] == ["codex"]
    assert Path(repair.env["STATE"], f"ci-fix-{PR}-{HEAD}").exists()
    assert repair.merged()


def test_a_waiting_repair_push_whose_record_is_gone_hands_off_without_a_second_repair(repair):
    Path(repair.env["STATE"], f"fix-push-waiting-{PR}").write_text("1")
    repair.go()
    assert repair.fixes == [] and repair.labelled("ready-for-human") and not repair.merged()


def test_a_ci_repair_push_that_exhausts_retries_hands_off_once_at_the_merge_gate(run, monkeypatch):
    from baton import common, handoff

    monkeypatch.setattr(merge.Merger, "ci_fix_round", REAL_CI_FIX_ROUND)
    monkeypatch.setattr(merge.pick, "choose", lambda *a, **k: "codex")
    run.env["VERIFY_HOOK"] = ""
    run.env["CI_COMMAND"] = "git diff --check {base}"
    run.greens[:] = [False]
    run.gh.set(headRefOid=sh(run.wt, "git", "rev-parse", "HEAD"),
               checks=[{"name": "golangci-lint", "bucket": "fail", "link": "https://github.com/owner/app/actions/runs/123"}],
               logs={"123": "golangci-lint: unused helper"})
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    workers, pushes, reasons = [], [], []

    def repair(vendor, role, prompt, tag, cwd, *args, **_):
        workers.append((vendor, role))
        (Path(cwd) / "repair.txt").write_text("CI repair\n")
        sh(cwd, "git", "add", "repair.txt")
        sh(cwd, "git", "commit", "-qm", "Repair CI")
        return {"rc": 0, "outcome": "RESULT: fixed", "reply": "RESULT: fixed", "model": "test"}

    def refuse(*args, **kwargs):
        pushes.append(clock["now"])
        return common.PushResult(False, transient=True, detail="connection refused")

    monkeypatch.setattr(merge.fix.dispatch, "dispatch", repair)
    monkeypatch.setattr(merge.fix, "push", refuse)
    monkeypatch.setattr(merge.telemetry.Telemetry, "task",
                        lambda self, kind, *args: reasons.append(args[0]) if kind == "handoff" else None)
    for now in (1_000, 1_059, 1_060, 1_359):
        clock["now"] = now
        with pytest.raises(merge.Deferred, match="fix_push_failed"):
            run.go()
        assert not reasons and not run.labelled("ready-for-human")

    clock["now"] = 1_360
    run.go()
    assert workers == [("codex", "fix")] and pushes == [1_000, 1_060, 1_360]
    assert reasons == ["fix_push_failed"]
    assert sum(c[:2] == ["pr", "edit"] and "ready-for-human" in c for c in run.gh.calls()) == 1
    assert not run.merged()


# --- behind branches (#122) -----------------------------------------------------------------

OLD = "a" * 40
NEW = "b" * 40
NEW2 = "c" * 40


def test_a_behind_pr_updates_waits_for_ci_and_merges_with_the_new_head(run, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    run.gh.set(mergeStateStatus="BEHIND", headRefOid=OLD, update_heads=[NEW], after_update_status="CLEAN")
    run.greens = [True, True]  # initial gate CI, then new-head CI
    run.go()
    assert run.merged() and not run.labelled("ready-for-human")
    merge_calls = [c for c in run.gh.calls() if c[:2] == ["pr", "merge"]]
    assert merge_calls and "--match-head-commit" in merge_calls[0] and NEW in merge_calls[0]
    assert any(c[:2] == ["pr", "update-branch"] for c in run.gh.calls())
    assert run.events.count("ci") == 2


def test_a_current_or_unknown_pr_merges_without_an_update(run):
    run.gh.set(mergeStateStatus="UNKNOWN", headRefOid=OLD)
    run.go()
    assert run.merged() and not any(c[:2] == ["pr", "update-branch"] for c in run.gh.calls())
    merge_calls = [c for c in run.gh.calls() if c[:2] == ["pr", "merge"]]
    assert merge_calls and "--match-head-commit" not in merge_calls[0]


def test_a_failed_merge_that_is_now_behind_updates_and_retries(run, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    run.gh.set(mergeStateStatus="CLEAN", headRefOid=OLD, merge_results=[1, 0],
               merge_fail_status=["BEHIND"], update_heads=[NEW], after_update_status="CLEAN")
    run.greens = [True, True]
    run.go()
    assert run.merged()
    updates = [c for c in run.gh.calls() if c[:2] == ["pr", "update-branch"]]
    merges = [c for c in run.gh.calls() if c[:2] == ["pr", "merge"]]
    assert len(updates) == 1 and len(merges) == 2 and NEW in merges[1]


def test_three_behind_updates_exhaust_without_a_fourth(run, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    run.gh.set(mergeStateStatus="BEHIND", headRefOid=OLD,
               update_heads=[NEW, NEW2, "d" * 40], after_update_status="BEHIND",
               merge_results=[1, 1, 1], merge_fail_status=["BEHIND", "BEHIND", "BEHIND"])
    run.greens = [True, True, True, True]
    run.go()
    assert run.labelled("ready-for-human") and run.gh.pr.get("state") != "MERGED"
    assert len([c for c in run.gh.calls() if c[:2] == ["pr", "update-branch"]]) == 3
    assert len([c for c in run.gh.calls() if c[:2] == ["pr", "merge"]]) == 3
    assert "notify PR #335 merge failed" in run.events


def test_a_failed_merge_that_is_not_behind_hands_off_without_updating(run):
    run.gh.set(mergeStateStatus="DIRTY", headRefOid=OLD, merge_results=[1], merge_fail_status=["DIRTY"])
    run.go()
    assert run.labelled("ready-for-human") and run.gh.pr.get("state") != "MERGED"
    assert not any(c[:2] == ["pr", "update-branch"] for c in run.gh.calls())
    assert "notify PR #335 merge failed" in run.events


def test_behind_without_a_head_sha_hands_off_without_updating(run):
    run.gh.set(mergeStateStatus="BEHIND")  # no headRefOid
    run.go()
    assert run.labelled("ready-for-human") and run.gh.pr.get("state") != "MERGED"
    assert not any(c[:2] == ["pr", "update-branch"] for c in run.gh.calls())
    assert "headRefOid is unavailable" in run.texts["PR #335 merge failed"]


def test_an_update_branch_conflict_hands_off_with_gh_diagnostic(run, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    (run.gh.root / "update-branch-stderr").write_text("refusing to merge unrelated histories\n")
    run.gh.fail("update-branch")
    run.gh.set(mergeStateStatus="BEHIND", headRefOid=OLD)
    run.go()
    assert not run.merged() and run.labelled("ready-for-human")
    assert "refusing to merge unrelated histories" in run.texts["PR #335 merge failed"]
    assert not any(c[:2] == ["pr", "merge"] for c in run.gh.calls())


def test_an_unchanged_head_after_update_hands_off_without_ci_or_merge(run, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    ticks = {"n": 0}

    def mono():
        ticks["n"] += 1
        return 0 if ticks["n"] < 3 else 100

    monkeypatch.setattr(merge.time, "monotonic", mono)
    run.gh.set(mergeStateStatus="BEHIND", headRefOid=OLD)  # update succeeds but head stays OLD
    run.go()
    assert not run.merged() and run.labelled("ready-for-human")
    assert any(c[:2] == ["pr", "update-branch"] for c in run.gh.calls())
    assert not any(c[:2] == ["pr", "merge"] for c in run.gh.calls())
    assert run.events.count("ci") == 1  # only the initial gate CI


def test_red_ci_after_a_confirmed_update_hands_off_without_repair_or_merge(run, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    run.gh.set(mergeStateStatus="BEHIND", headRefOid=OLD, update_heads=[NEW], after_update_status="CLEAN")
    run.greens = [True, False]
    run.go()
    assert not run.merged() and run.labelled("ready-for-human")
    assert "notify PR #335: CI not green" in run.events
    assert "repair" not in run.events
    assert not any(c[:2] == ["pr", "merge"] for c in run.gh.calls())


def test_checks_change_during_new_head_ci_invalidates_screenshot_clearance(run, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    run.gh.set(body=CLEAN.replace("none", TWO), mergeStateStatus="BEHIND", headRefOid=OLD,
               update_heads=[NEW], after_update_status="CLEAN")
    run.greens = [True, True]

    def after_update_edit(*args, **kwargs):
        if args[:2] == ("pr", "update-branch"):
            run.gh.set(body=CLEAN.replace("none", TWO + "\n- A new check."), headRefOid=NEW,
                       mergeStateStatus="CLEAN")
        return real_gh(*args, **kwargs)

    real_gh = pr_helpers.gh
    monkeypatch.setattr(pr_helpers, "gh", after_update_edit)
    run.go(screenshot={"checks": TWO, "comment": verdicts("1. verified", "2. verified")})
    assert not run.merged() and run.labelled("ready-for-human")
    assert "A new check." in run.texts["PR #335 needs a manual check"]


def test_metadata_preflight_failure_after_update_queues_review(run, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    run.gh.set(mergeStateStatus="BEHIND", headRefOid=OLD, update_heads=[NEW], after_update_status="CLEAN")
    run.greens = [True, True]
    calls = {"n": 0}

    def preflight(pr, **kw):
        calls["n"] += 1
        if any(c[:2] == ["pr", "update-branch"] for c in run.gh.calls()):
            raise ValueError("closes the wrong issue")   # only the post-update recheck fails
    monkeypatch.setattr(pr_helpers, "preflight", preflight)
    run.go()
    assert calls["n"] == 2
    assert any(c[:2] == ["pr", "update-branch"] for c in run.gh.calls())
    assert not run.merged() and not any(c[:2] == ["pr", "merge"] for c in run.gh.calls())
    assert any(c[:2] == ["pr", "edit"] and "agent-review" in c for c in run.gh.calls())
    assert "notify PR #335: metadata review queued" in run.events


def test_a_failed_merge_reread_behind_is_not_read_again_before_the_update(run, monkeypatch):
    monkeypatch.setattr(merge.time, "sleep", lambda s: None)
    reads = iter([{"mergeStateStatus": "CLEAN", "headRefOid": OLD},
                  {"mergeStateStatus": "BEHIND", "headRefOid": OLD}])
    monkeypatch.setattr(merge.Merger, "pr_merge_state",
                        lambda self: next(reads, {"mergeStateStatus": "UNKNOWN", "headRefOid": NEW}))
    run.gh.set(headRefOid=OLD, merge_results=[1, 1, 1], update_heads=[NEW])
    run.greens = [True, True]
    run.go()
    assert run.gh.pr.get("state") != "MERGED" and run.labelled("ready-for-human")
    assert len([c for c in run.gh.calls() if c[:2] == ["pr", "update-branch"]]) == 1
    assert len([c for c in run.gh.calls() if c[:2] == ["pr", "merge"]]) == 2


def test_a_failed_merge_with_unavailable_status_hands_off_without_updating(run, monkeypatch):
    reads = iter([{"mergeStateStatus": "CLEAN", "headRefOid": OLD}])
    monkeypatch.setattr(merge.Merger, "pr_merge_state", lambda self: next(reads, None))
    run.gh.set(headRefOid=OLD, merge_results=[1])
    run.go()
    assert run.gh.pr.get("state") != "MERGED" and run.labelled("ready-for-human")
    assert not any(c[:2] == ["pr", "update-branch"] for c in run.gh.calls())
    assert len([c for c in run.gh.calls() if c[:2] == ["pr", "merge"]]) == 1
    assert "notify PR #335 merge failed" in run.events


# --- owner-review paths (#131) -----------------------------------------------------------------

def test_a_pr_touching_an_owner_review_path_goes_to_the_owner_after_ci(run):
    run.gh.set(files_api=[{"filename": "bin/guard.sh"}, {"filename": "README.md"}])
    run.go(OWNER_REVIEW_PATHS="bin/guard.sh baton/advisor*.py")
    assert not run.merged() and run.labelled("ready-for-human")
    assert run.events[-1] == "notify PR #335 review and CI passed" and "ci" in run.events
    assert "bin/guard.sh" in run.texts["PR #335 review and CI passed"]
    assert "README.md" not in run.texts["PR #335 review and CI passed"]


def test_a_live_owner_path_handoff_consults_the_provider_once_and_still_hands_off(run, monkeypatch):
    observing = []
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="live", snapshot_chars=1000))
    monkeypatch.setenv(advisor.KEY, "fake-advisor-key")
    monkeypatch.setattr(advisor, "call_deepseek", lambda *a, **k: observing.append(1) or ({}, {}))
    run.gh.set(files_api=[{"filename": "bin/guard.sh"}])
    run.go(OWNER_REVIEW_PATHS="bin/guard.sh")
    assert observing == [1]                                   # one provider request, live mode (ADR 0032)
    assert not run.merged() and "bin/guard.sh" in run.texts["PR #335 review and CI passed"]
    assert run.events.count("notify PR #335 review and CI passed") == 1   # one handoff
    assert "owner_review_path" in run.texts["PR #335 review and CI passed"] or run.labelled("ready-for-human")


def test_a_pr_touching_no_owner_review_path_merges(run):
    run.gh.set(files_api=[{"filename": "baton/spec.py"}])
    run.go(OWNER_REVIEW_PATHS="bin/guard.sh baton/advisor*.py")
    assert run.merged()


def test_a_rename_out_of_an_owner_review_path_counts(run):
    run.gh.set(files_api=[{"filename": "baton/limits.py", "previous_filename": "baton/quota.py"}])
    run.go(OWNER_REVIEW_PATHS="baton/quota.py")
    assert not run.merged() and "baton/quota.py" in run.texts["PR #335 review and CI passed"]


def test_an_unreadable_file_list_is_not_merged(run):
    run.gh.fail("files")
    run.go(OWNER_REVIEW_PATHS="bin/guard.sh")
    assert not run.merged() and "could not be read" in run.texts["PR #335 review and CI passed"]


def first_comment_line(run):
    [comment] = run.gh.pr["comments"]
    return comment["body"].split("\n")[0]


def test_the_owner_review_paths_handoff_records_the_approved_head(run):
    run.gh.set(files_api=[{"filename": "bin/guard.sh"}])
    merger = run.merger(OWNER_REVIEW_PATHS="bin/guard.sh")
    merger.approved_head = OLD
    merger.merge_or_handoff(str(run.wt), None)
    assert first_comment_line(run) == f"<!-- baton-handoff reason=owner_review_paths head={OLD} -->"


def test_another_handoff_in_the_merge_flow_has_no_head(run):
    run.greens = [False, False]
    merger = run.merger()
    merger.approved_head = OLD
    merger.merge_or_handoff(str(run.wt), None)
    assert first_comment_line(run) == "<!-- baton-handoff reason=ci_before_merge_not_green -->"


def test_without_owner_review_paths_the_file_list_is_not_read(run):
    run.go()
    assert run.merged()
    assert not any(c[:1] == ["api"] and c[-3].endswith("/files") for c in run.gh.calls() if len(c) > 3)


@pytest.mark.parametrize("bad_head", ["", "not-a-sha"])
def test_a_damaged_durable_ci_head_hands_off_before_replaying(repair, monkeypatch, bad_head):
    from baton import handoff, session

    save_waiting_push(repair)
    env = session.resolve(repair.env)
    for path in (handoff.retry_path(env, "297", handoff.FIX_PUSH, str(PR)),
                 handoff.waiting_path(env, "297", handoff.FIX_PUSH, str(PR))):
        data = json.loads(path.read_text())
        if bad_head:
            data["continuation"]["ci_head"] = bad_head
        else:
            del data["continuation"]["ci_head"]
        path.write_text(json.dumps(data))
    monkeypatch.setattr(merge.fix, "fix_pr", lambda *a, **kw: pytest.fail("replayed an invalid CI continuation"))
    repair.go()
    assert not repair.merged()
    assert sum(c[:2] == ["pr", "edit"] and "ready-for-human" in c for c in repair.gh.calls()) == 1


def test_ci_log_excerpt_is_sent_only_with_its_flag_and_for_the_failed_check(run, observing, monkeypatch):
    import subprocess
    from dataclasses import replace
    rollup = [{"status": "COMPLETED", "conclusion": "SUCCESS", "name": "lint",
               "detailsUrl": "https://github.com/o/r/actions/runs/111/job/1"},
              {"status": "COMPLETED", "conclusion": "FAILURE", "name": "tests",
               "detailsUrl": "https://github.com/o/r/actions/runs/222/job/2"}]
    monkeypatch.setattr(pr_helpers, "view", lambda pr, fields, **kw: {
        "state": "OPEN", "headRefOid": OLD, "baseRefName": "main", "statusCheckRollup": rollup})
    runs = []

    def gh(*args, **kw):
        runs.append(args)
        return subprocess.CompletedProcess(args, 0, "FAILED test_x\n" + "x" * 5000 + "\nassert boom", "")

    monkeypatch.setattr(pr_helpers, "gh", gh)
    merger = run.merger()
    merger.last_ci = (OLD, 1, 30)
    merger.env = replace(merger.env, repo=replace(merger.env.repo, advisor_ci_log_excerpts=False))
    assert "CI log excerpt:" not in merger.observation("ci", ci_failed=True)["snapshot"] and not runs
    merger.env = replace(merger.env, repo=replace(merger.env.repo, advisor_ci_log_excerpts=True))
    snapshot = merger.observation("ci", ci_failed=True)["snapshot"]
    assert "CI log excerpt:\ntests (run 222):" in snapshot and "assert boom" in snapshot
    assert [a[:3] for a in runs] == [("run", "view", "222")] and "--log-failed" in runs[0]
    assert len(snapshot.split("CI log excerpt:")[1]) < 3200


# --- GitHub's transient errors on the merge and the ready label (#265) ----------------------------
GRAPHQL = ("gh: GraphQL: Something went wrong while executing your query on 2026-11-25T15:49:08Z. "
           "Please include `ED6C:19235B:CCC3FE:DABFAB:6B070372` when reporting this issue.")


def github_errors(run, monkeypatch, errors, landed=False):
    """The first len(ERRORS) `gh pr merge` tries fail with these stderr texts; LANDED: the failed try merged."""
    import subprocess
    queue, real_call = list(errors), pr_helpers.call
    run.tries = 0
    monkeypatch.setattr(pr_helpers, "sleep", lambda s: None)

    def call(*args, **kw):
        run.tries += args[:2] == ("pr", "merge")
        if args[:2] == ("pr", "merge") and queue:
            if landed:
                run.gh.set(state="MERGED")
            return subprocess.CompletedProcess(["gh", *args], 1, "", queue.pop(0))
        return real_call(*args, **kw)
    monkeypatch.setattr(pr_helpers, "call", call)


@pytest.mark.parametrize("error", [GRAPHQL, "HTTP 500: Internal Server Error"])
def test_a_merge_that_fails_once_with_a_github_side_error_still_merges(run, monkeypatch, error):
    github_errors(run, monkeypatch, [error])
    run.go()
    assert run.merged() and not run.labelled("ready-for-human")
    assert "after_merge" in run.events and "notify PR #335 merge failed" not in run.events
    assert run.tries == 2


def test_a_merge_that_keeps_failing_with_the_github_error_hands_off_after_the_bound(run, monkeypatch):
    github_errors(run, monkeypatch, [GRAPHQL] * 10)
    run.go()
    assert run.labelled("ready-for-human") and run.gh.pr.get("state") != "MERGED"
    assert run.tries == len(pr_helpers.MERGE_BACKOFF) + 1
    assert "notify PR #335 merge failed" in run.events


def test_a_merge_the_github_error_hid_is_recorded_as_merged(run, monkeypatch):
    github_errors(run, monkeypatch, [GRAPHQL], landed=True)
    run.go()
    assert not run.labelled("ready-for-human") and "after_merge" in run.events
    assert run.tries == 1


def label_outage(run):
    run.gh.set(mergeStateStatus="DIRTY", headRefOid=OLD, merge_results=[1], merge_fail_status=["DIRTY"])
    Path(run.env["STATE"], f"review-pending-{PR}").write_text("x")
    run.gh.fail("label")
    run.go()


def test_a_label_outage_leaves_a_pending_record(run, monkeypatch):
    retired = watch_retirement(monkeypatch, run.env["STATE"], PR)
    label_outage(run)
    assert retired and all(retired)   # the record was there before the continuation went
    assert not Path(run.env["STATE"], f"review-pending-{PR}").exists()
    assert Path(run.env["STATE"], f"ready-label-pending-{PR}").exists()


def test_a_label_that_lands_leaves_no_pending_record(run):
    run.gh.set(mergeStateStatus="DIRTY", headRefOid=OLD, merge_results=[1], merge_fail_status=["DIRTY"])
    run.go()
    assert run.labelled("ready-for-human")
    assert not Path(run.env["STATE"], f"ready-label-pending-{PR}").exists()


def test_a_pr_handoff_does_not_label_the_issue(run):
    run.gh.set(mergeStateStatus="DIRTY", headRefOid=OLD, merge_results=[1], merge_fail_status=["DIRTY"])
    run.go()
    assert not any(c[:2] == ["issue", "edit"] and "ready-for-human" in c for c in run.gh.calls())


# --- review round 1 of #650 ---

def test_a_merged_partial_slice_with_a_dirty_worktree_keeps_it_through_the_runners_own_merge(run):
    squashed(run, closingIssuesReferences=[])   # settled from the already-merged PR until #731 removes partial settlement
    (run.wt / "dirty.txt").write_text("x")
    assert not run.merger().finish_merged_task()
    assert run.wt.exists() and (run.wt / "dirty.txt").exists()
    assert not queued(run)


def test_an_unreadable_worktree_status_keeps_the_worktree_for_retry(run, monkeypatch):
    squashed(run)
    real = merge.git
    monkeypatch.setattr(merge, "git", lambda cwd, *a: None if a[:1] == ("status",) else real(cwd, *a))
    assert not run.merger().finish_merged_task()
    assert run.wt.exists() and not queued(run)


def test_a_merged_pr_whose_branch_is_already_on_main_does_not_wait_for_the_delete(run, monkeypatch):
    head = squashed(run)
    sh(run.wt, "git", "push", "-q", "origin", "HEAD:main")
    sh(run.repo, "git", "fetch", "-q", "origin")
    monkeypatch.setattr(merge, "push", lambda *a, **k: False)   # a rejected delete must not matter
    assert run.merger().finish_merged_task()
    assert origin_ref(run, "refs/heads/cursor/issue-297") == head and queued(run)


def test_the_branch_delete_is_leased_to_the_sha_that_was_read(run, monkeypatch):
    head = squashed(run)
    real = merge.push
    theirs = []

    def racing(clone, ref, **kw):   # the branch moves between the read and the delete
        theirs.append(other_commit(run, "refs/heads/cursor/issue-297", parent=head))
        return real(clone, ref, **kw)
    monkeypatch.setattr(merge, "push", racing)
    assert not run.merger().finish_merged_task()
    assert origin_ref(run, "refs/heads/cursor/issue-297") == theirs[0] and not queued(run)


def test_an_earlier_merged_pr_in_the_history_can_cover_the_worktree(run):
    head = sh(run.wt, "git", "rev-parse", "HEAD")
    sh(run.wt, "git", "push", "-q", "origin", ":cursor/issue-297")
    run.gh.set(open_prs=[], body=PARTIAL, state="OPEN", headRefOid="f" * 40,
               pulls_api=[{"number": 300, "state": "closed", "merged_at": "2026-12-01T00:00:00Z", "base": {"ref": "main"},
                           "head": {"ref": "cursor/issue-297", "sha": head, "repo": {"full_name": "owner/app"}}}])
    assert run.merger().finish_merged_task()
    assert not run.wt.exists() and queued(run)


# --- review round 2 of #650 ---

def pr_review_checkout(run):
    review = Path(run.env["WT_ROOT"], f"pr-{PR}")
    sh(run.repo, "git", "worktree", "add", "-q", "-b", "feature/no-agent", str(review))
    return review


def test_a_partial_slice_keeps_agent_wip_until_its_settlement_succeeds(run):
    squashed(run, closingIssuesReferences=[])
    (run.wt / "dirty.txt").write_text("x")
    assert not run.merger().finish_merged_task()
    assert not [c for c in run.gh.calls() if c[:2] == ["issue", "edit"] and "agent-wip" in c]


def test_an_inherited_child_keeps_agent_wip_when_its_branch_moves_after_merge(run):
    head = sh(run.wt, "git", "rev-parse", "HEAD")
    branch_ref = "refs/heads/cursor/issue-297"
    squashed(run, closingIssuesReferences=[], headRefOid=head,   # settled from the already-merged PR (#731 removes it)
             parents={"297": {"number": 7}}, issue_labels={"297": ["agent-wip"]})
    moved_head = other_commit(run, branch_ref, parent=head)

    assert not run.merger().finish_merged_task()

    assert origin_ref(run, branch_ref) == moved_head
    assert "issue edit agent-wip" not in run.events
    assert not any(c[:2] == ["issue", "edit"] and "agent-wip" in c for c in run.gh.calls())


def test_a_dirty_pr_review_checkout_of_a_non_agent_branch_survives_a_partial_merge(run):
    review = pr_review_checkout(run)
    (review / "dirty.txt").write_text("x")
    squashed(run, headRefName="feature/no-agent")
    assert not run.merger().finish_merged_task()
    assert (review / "dirty.txt").exists() and not queued(run)


def test_a_clean_merged_pr_review_checkout_is_released_with_a_partial_merge(run):
    review = pr_review_checkout(run)
    sh(run.wt, "git", "push", "-q", "origin", "HEAD:main")
    sh(run.repo, "git", "fetch", "-q", "origin")
    squashed(run, headRefName="feature/no-agent")
    assert run.merger().finish_merged_task()
    assert not review.exists() and queued(run)
