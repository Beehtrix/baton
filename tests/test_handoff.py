"""Shared task handoff entry (#125): reason table, sole ready-for-human writes, telemetry."""
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from baton import handoff, session
from baton.config import Advisor

ROOT = Path(__file__).resolve().parents[1]
BATON = ROOT / "baton"

# Grok triage and after-merge tracker creation may still write ready-for-human directly.
ALLOWED_READY_WRITES = {
    BATON / "handoff.py",
    BATON / "tick.py",         # Grok triage only (asserted below)
    BATON / "after_merge.py",  # tracker / checks-to-try issues
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("state", "ctx", "logs"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("STATE", str(tmp_path / "state"))
    monkeypatch.setenv("LOGS", str(tmp_path / "logs"))
    monkeypatch.setenv("CTX", str(tmp_path / "ctx"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GH_REPO", "owner/app")
    monkeypatch.setenv("OWNER", "owner")
    monkeypatch.setattr(handoff, "_post_reason", lambda *a, **k: None)   # no real gh; test_handoff_comment.py
    return session.resolve({"STATE": str(tmp_path / "state"), "LOGS": str(tmp_path / "logs"),
                            "CTX": str(tmp_path / "ctx"), "GH_REPO": "owner/app", "OWNER": "owner"})


def test_an_unlisted_reason_fails_before_any_label_change(env, monkeypatch):
    labelled, events, notes = [], [], []

    class Hooks:
        def task(self, kind, key, *args):
            events.append((kind, key, args))

    monkeypatch.setattr(handoff, "label_ready", lambda *a, **k: labelled.append(1))
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": notes.append((title, text)))
    with pytest.raises(handoff.UnknownReason, match="not-a-reason"):
        handoff.perform(env, "not-a-reason", kind="pr", number="12",
                        title="t", text="x", hooks=Hooks())
    assert labelled == [] and events == [] and notes == []


def test_a_category_4_reason_is_consulted_once_with_handoff_alone(env, monkeypatch):
    labelled, events, notes, calls = [], [], [], []

    class Hooks:
        def task(self, kind, key, *args):
            events.append((kind, key) + args)

    monkeypatch.setattr(handoff, "label_ready",
                        lambda env, kind, number, remove=(): labelled.append((kind, number, remove)) or MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": notes.append((title, text)))
    monkeypatch.setattr(handoff, "one_way_door", lambda *a: "")
    monkeypatch.setattr(handoff.advisor, "advise",
                        lambda env, point, item, snapshot, actions, **k: calls.append((snapshot, actions, k["mode"]))
                        or handoff.advisor.Decision("handoff"))
    monkeypatch.setattr(handoff.advisor, "settings", lambda e: Advisor(env_file=None, backend_order=("deepseek",), mode="live"))
    result = handoff.perform(env, "auto_merge_off", kind="pr", number="1",
                             title="PR #1 review passed", text="auto-merge is off", hooks=Hooks())
    assert result.action == handoff.HANDOFF and result.handed_off
    assert labelled == [("pr", "1", ())]
    # The caller passed no snapshot: the runner builds the minimal one, and the repository's mode applies.
    assert calls == [("Task: pr #1\nStop reason: auto_merge_off\nTitle: PR #1 review passed\n"
                      "Hand-off text: auto-merge is off", (), "live")]
    assert events == [("handoff", "auto_merge_off", "--reason", "auto_merge_off")]
    assert notes == [("PR #1 review passed", "auto-merge is off Reason auto_merge_off (category 4).")]
    assert handoff.REASONS["auto_merge_off"].category == 4


def test_ready_for_human_writes_outside_the_entry_are_only_the_allowed_exceptions():
    """Tracked runner source: only handoff.label_ready, Grok triage and after-merge trackers."""
    add_ready = re.compile(r"""--add-label["'],\s*["']ready-for-human["']|--label["'],\s*["']ready-for-human["']""")
    offenders = []
    for path in sorted(BATON.glob("*.py")):
        text = path.read_text()
        if path in ALLOWED_READY_WRITES:
            if path.name == "tick.py":
                for i, line in enumerate(text.splitlines(), 1):
                    if add_ready.search(line) and "needs-triage" not in line:
                        offenders.append(f"tick.py:{i}")
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if add_ready.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{i}")
    assert offenders == []
    handoff_src = (BATON / "handoff.py").read_text()
    assert 'READY = "ready-for-human"' in handoff_src
    assert '["--add-label", READY]' in handoff_src or "('--add-label', READY)" in handoff_src or 'READY)' in handoff_src


def test_python_and_alloy_reason_filters_include_every_handoff_reason():
    text = (ROOT / "bin" / "telemetry.py").read_text()
    match = re.search(r"^REASONS = (\([^)]+\))", text, re.M | re.S)
    assert match, "bin/telemetry.py must define REASONS"
    reasons = set(eval(match.group(1), {"__builtins__": {}}))
    assert "none" in reasons
    assert set(handoff.REASONS) <= reasons
    assert "owner_review_paths" in reasons
    alloy = (ROOT / "telemetry" / "runner.alloy").read_text()
    filters = re.findall(r'IsMatch\(attributes\["reason"\], "\^\(([^"]+)\)\$"\)', alloy)
    assert len(filters) == 2
    for pattern in filters:
        names = set(pattern.split("|"))
        assert set(handoff.REASONS) <= names
        assert "owner_review_paths" in names


def test_category_4_sites_have_direct_mode_and_no_recovery_actions():
    for reason in ("auto_merge_off", "owner_review_paths", "manual_checks", "spec_rejected",
                   "fix_needs_info", "dev_blocked", "reviewer_unavailable",
                   "review_independence_denied", "reviewer_role_denied", "spec_adr_head_moved",
                   "closing_check_handoff"):
        entry = handoff.REASONS[reason]
        assert entry.category == 4 and entry.mode == "direct" and entry.actions == ()


def test_a_live_worker_reason_without_offered_actions_is_consulted_with_handoff_alone(env, monkeypatch):
    """A caller that offers no recovery still gets one consultation, for the hand-off."""
    labelled, calls = [], []

    class Hooks:
        def task(self, kind, key, *args):
            pass

    monkeypatch.setattr(handoff, "label_ready",
                        lambda *a, **k: labelled.append(1) or MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    monkeypatch.setattr(handoff, "one_way_door", lambda *a: "")
    monkeypatch.setattr(handoff.advisor, "advise",
                        lambda env, point, item, snapshot, actions, **k: calls.append(actions) or handoff.advisor.Decision("handoff"))
    monkeypatch.setattr(handoff.advisor, "settings", lambda e: Advisor(env_file=None, backend_order=("deepseek",), mode="live"))
    result = handoff.perform(env, "review_run_failed", kind="pr", number="1",
                             title="t", text="failed", hooks=Hooks())
    assert result.handed_off and labelled == [1] and calls == [()]


def test_a_live_retry_step_is_returned_when_the_caller_offers_it(env, monkeypatch):
    labelled, offered = [], []

    class Hooks:
        def task(self, kind, key, *args):
            pass

    monkeypatch.setattr(handoff, "label_ready", lambda *a, **k: labelled.append(1))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    monkeypatch.setattr(handoff.advisor, "settings", lambda e: Advisor(env_file=None, backend_order=("deepseek",), mode="live"))
    monkeypatch.setattr(handoff.advisor, "enabled", lambda e: True)

    def advise(env, reason, number, snapshot, actions, **kw):
        offered.append(actions)
        assert kw.get("category") == 2
        assert kw.get("mode") == "live"
        assert snapshot == "snap"
        return handoff.advisor.Decision("retry_step", "try again", (), "retry_step", "", True)

    monkeypatch.setattr(handoff.advisor, "advise", advise)
    result = handoff.perform(
        env, "review_run_failed", kind="pr", number="9", title="t", text="failed",
        hooks=Hooks(), snapshot="snap", revalidate=lambda: True,
        observed_actions=("retry_step", "retry_step_other_vendor"))
    assert result.action == "retry_step" and not result.handed_off and labelled == []
    assert offered == [("retry_step", "retry_step_other_vendor")]


def _hooks():
    events = []

    class Hooks:
        def task(self, kind, key, *args):
            events.append((kind, key) + args)

    return Hooks(), events


def test_category_1_transient_failure_defers_without_advisor_or_labels(env, monkeypatch):
    """After gh backoff, a category-1 transient schedules the first later attempt (60s)."""
    labelled, notes, calls = [], [], []
    hooks, events = _hooks()
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(handoff, "label_ready", lambda *a, **k: labelled.append(1))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: notes.append(1))
    monkeypatch.setattr(handoff.advisor, "advise", lambda *a, **k: calls.append(1) or handoff.advisor.Decision("handoff"))
    result = handoff.perform(
        env, "spec_comments_read_failed", kind="issue", number="7", title="t", text="x",
        hooks=hooks, item="7", episode="7", transient=True,
        continuation={})
    assert result.action == handoff.DEFER and not result.handed_off
    assert labelled == [] and notes == [] and calls == [] and events == []
    state = handoff.load_retry(env, "7", "spec_comments_read_failed")
    assert state["attempts"] == 0 and state["due"] == 1_060
    assert state["continuation"] == {}


def test_category_1_permanent_failure_hands_off_immediately(env, monkeypatch):
    labelled, notes = [], []
    hooks, events = _hooks()
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(handoff, "label_ready",
                        lambda *a, **k: labelled.append(1) or MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: notes.append(1))
    result = handoff.perform(
        env, "spec_comments_read_failed", kind="issue", number="7", title="t", text="x",
        hooks=hooks, item="7", episode="7", transient=False)
    assert result.action == handoff.HANDOFF and result.handed_off
    assert labelled == [1] and notes == [1]
    assert events == [("handoff", "spec_comments_read_failed", "--reason", "spec_comments_read_failed")]
    assert handoff.load_retry(env, "7", "spec_comments_read_failed") is None


def review_binding(pr):
    return {"pr": pr, "round": 1, "head": "a" * 40, "base": "main", "digest": "b" * 64,
            "issue": "9", "screenshot_digest": ""}


def post_binding(pr, body="<!-- baton-review round=1 by=claude -->\npass"):
    return {"pr": pr, "round": 1, "head": "a" * 40, "base": "main", "issue": "9",
            "body": body, "digest": handoff.body_digest(body), "description": "c" * 64,
            "feedback": "d" * 64, "outcome": "REVIEW: changes", "run_id": "",
            "comment_ids": [], "author": "owner", "reviewer": "claude"}


@pytest.mark.parametrize("marker, valid", [
    ("<!-- baton-review round=1 by=claude -->", True),
    ("<!-- baton-review round=1 by=claude model=unknown -->", True),
    ("<!-- baton-review round=1 by=claude model=claude-opus-5-5 -->", True),
    ("<!-- baton-review round=1 by=claude model=bad model -->", False),
    ("<!-- baton-review round=1 by=claude model= -->", False),
    ("<!-- baton-review round=1 by=codex model=gpt-6.2-sol -->", False),
    ("<!-- baton-review round=1 model=x by=claude -->", False),
])
def test_a_saved_review_post_accepts_legacy_and_model_markers_only(marker, valid):
    body = f"{marker}\npass"
    assert handoff._comment_post_valid("5", post_binding("5", body), marker="baton-review") is valid
    shot = post_binding("5", body.replace("baton-review", "baton-screenshot-review"))
    assert handoff._comment_post_valid("5", shot, marker="baton-screenshot-review") is valid


def test_category_1_retry_waits_until_due_then_consumes_an_attempt(env, monkeypatch):
    hooks, _ = _hooks()
    monkeypatch.setattr(handoff, "label_ready", lambda *a, **k: MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    first = handoff.perform(
        env, "review_comment_missing", kind="pr", number="3", title="t", text="x",
        hooks=hooks, item="3", episode="9", transient=True,
        continuation=review_binding("3"))
    assert first.action == handoff.DEFER
    clock["now"] = 1_059
    early = handoff.perform(
        env, "review_comment_missing", kind="pr", number="3", title="t", text="x",
        hooks=hooks, item="3", episode="9", resume=True)
    assert early.action == handoff.DEFER
    assert handoff.load_retry(env, "9", "review_comment_missing", "3")["attempts"] == 0
    clock["now"] = 1_060
    due = handoff.perform(
        env, "review_comment_missing", kind="pr", number="3", title="t", text="x",
        hooks=hooks, item="3", episode="9", resume=True)
    assert due.action == handoff.RETRY and due.continuation == review_binding("3")
    assert handoff.load_retry(env, "9", "review_comment_missing", "3")["attempts"] == 1
    # A tick that stopped after consuming the attempt still observes the next delay.
    restarted = handoff.perform(
        env, "review_comment_missing", kind="pr", number="3", title="t", text="x",
        hooks=hooks, item="3", episode="9", resume=True)
    assert restarted.action == handoff.DEFER
    assert handoff.load_retry(env, "9", "review_comment_missing", "3")["attempts"] == 1


@pytest.mark.parametrize("restart", [False, True])
def test_category_1_exhausts_after_two_later_attempts(env, monkeypatch, restart):
    labelled = []
    hooks, events = _hooks()
    monkeypatch.setattr(handoff, "label_ready",
                        lambda *a, **k: labelled.append(1) or MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    handoff.perform(env, "spec_comments_read_failed", kind="pr", number="1", title="t", text="x",
                    hooks=hooks, item="1", episode="1", transient=True, continuation={})
    clock["now"] = 1_060
    handoff.perform(env, "spec_comments_read_failed", kind="pr", number="1", title="t", text="x",
                    hooks=hooks, item="1", episode="1", resume=True)
    # First later attempt failed again: schedule the 300s delay.
    again = handoff.perform(env, "spec_comments_read_failed", kind="pr", number="1", title="t", text="x",
                            hooks=hooks, item="1", episode="1", transient=True, continuation={})
    assert again.action == handoff.DEFER
    state = handoff.load_retry(env, "1", "spec_comments_read_failed")
    assert state["attempts"] == 1 and state["due"] == 1_360
    clock["now"] = 1_360
    handoff.perform(env, "spec_comments_read_failed", kind="pr", number="1", title="t", text="x",
                    hooks=hooks, item="1", episode="1", resume=True)
    # The second grant uses up the budget even if the process stops before reporting failure.
    done = handoff.perform(env, "spec_comments_read_failed", kind="pr", number="1", title="t", text="x",
                           hooks=hooks, item="1", episode="1", transient=True, continuation={},
                           resume=restart)
    assert done.action == handoff.HANDOFF and done.handed_off and labelled == [1]
    assert handoff.load_retry(env, "1", "spec_comments_read_failed") is None
    assert events[-1][0] == "handoff"


def test_a_saved_retry_that_its_caller_did_not_resume_hands_off_instead_of_looping(env, monkeypatch):
    hooks, _ = _hooks()
    labelled = []
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(handoff, "label_ready", lambda *a, **k: labelled.append(1) or MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    kwargs = {"kind": "issue", "number": "2", "title": "t", "text": "x", "hooks": hooks, "item": "2",
              "episode": "2", "transient": True, "continuation": {}}
    assert handoff.perform(env, "spec_comments_read_failed", **kwargs).action == handoff.DEFER
    assert handoff.perform(env, "spec_comments_read_failed", **kwargs).action == handoff.HANDOFF   # never resumed
    assert labelled == [1]


def test_a_terminal_handoff_clears_every_pending_retry_of_the_episode(env, monkeypatch):
    hooks, _ = _hooks()
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(handoff, "label_ready", lambda *a, **k: MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    common = {"kind": "pr", "number": "1", "title": "t", "text": "x", "hooks": hooks, "item": "1", "episode": "ep"}
    handoff.perform(env, "spec_comments_read_failed", transient=True, continuation={}, **common)
    handoff.perform(env, "spec_pending_adr_read_failed", transient=True, continuation={"step": "discovery"}, **common)
    assert handoff.perform(env, "fix_run_failed", **common).action == handoff.HANDOFF
    assert handoff.load_retry(env, "ep", "spec_comments_read_failed", "1") is None
    assert handoff.load_retry(env, "ep", "spec_pending_adr_read_failed", "1") is None


def test_review_retries_for_two_prs_on_one_issue_are_independent(env, monkeypatch):
    hooks, _ = _hooks()
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(handoff, "label_ready", lambda *a, **k: MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    reason = "review_comment_missing"

    def fail(pr, transient):
        return handoff.perform(env, reason, kind="pr", number=pr, title="t", text="x", hooks=hooks,
                               item=pr, episode="9", transient=transient, continuation=review_binding(pr))

    assert fail("3", True).action == fail("4", True).action == handoff.DEFER
    assert fail("3", False).action == handoff.HANDOFF
    assert handoff.load_retry(env, "9", reason, "3") is None
    assert handoff.load_retry(env, "9", reason, "4")["continuation"] == review_binding("4")


@pytest.mark.parametrize("damage", ["reason", "episode", "deadline", "binding"])
def test_damage_to_a_waiting_review_hands_off_once(env, monkeypatch, damage):
    import json

    hooks, events = _hooks()
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(handoff, "label_ready", lambda *a, **k: MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    reason = "review_comment_missing"
    common = {"kind": "pr", "number": "3", "title": "t", "text": "x", "hooks": hooks,
              "item": "3", "episode": "9"}
    assert handoff.perform(env, reason, transient=True, continuation=review_binding("3"), **common).action == handoff.DEFER
    path = handoff.retry_path(env, "9", reason, "3")
    saved = json.loads(path.read_text())
    if damage == "deadline":
        saved.update(due=100_060, scheduled=100_000)
    elif damage == "binding":
        del saved["continuation"]["digest"]
        checkpoint = handoff.waiting_path(env, "9", reason, "3")
        checkpoint.write_text(json.dumps({key: saved[key] for key in ("reason", "episode", "item", "continuation")}))
    else:
        saved[damage] = "different"
    path.write_text(json.dumps(saved))
    assert handoff.perform(env, reason, resume=True, **common).action == handoff.HANDOFF
    assert events == [("handoff", reason, "--reason", reason)]
    assert handoff.load_retry(env, "9", reason, "3") is None


def spec_post_binding(issue="7", *, reply=False, model=""):
    """MODEL is the ` model=M` field a newer header carries ('' for a legacy header)."""
    marker = "baton-spec-reply" if reply else "baton-spec-review"
    body = f"<!-- {marker} round=1 by=claude{model} -->\npoints"
    return {"issue": issue, "pr": "", "round": 1, "reviewer": "claude", "author": "owner",
            "body": body, "digest": handoff.body_digest(body), "issue_body": "c" * 64,
            "adr_head": "", "feedback": "d" * 64, "comment_ids": [],
            "next": "review" if reply else "revise", "reply": "points", "max_rounds": 3,
            "mode_note": "", "limit_why": "still has points", "run_id": ""}


def accept_post_binding(issue="7", *, pending=False, model=""):
    verdict = (f"<!-- baton-verdict: accept by=claude{model} -->\n"
               "## Spec review (claude), round 1: accept\n\nall good")
    if pending:
        body = f"<!-- baton-spec-accept-pending pr=77 head={'a' * 40} -->\n{verdict}"
        next_step, pr, head = "merge", "77", "a" * 40
    else:
        body, next_step, pr, head = verdict, "transition", "", ""
    return {"issue": issue, "pr": pr, "round": 1, "reviewer": "claude", "author": "owner",
            "body": body, "verdict": verdict, "digest": handoff.body_digest(body),
            "issue_body": "c" * 64, "adr_head": head, "feedback": "d" * 64, "comment_ids": [],
            "next": next_step}


def push_binding(item="1"):
    return {"commit": "a" * 40, "branch": "agent/issue-1", "ref": "HEAD", "remote": "b" * 40,
            "upstream": False, "wt": "/tmp/wt", "issue": "9", "pr": item, "next": "done",
            "outcome": "", "handoff_reason": "", "description_rc": 0, "description_reason": "",
            "who": "", "fixer": "claude", "clear_cursor": False, "feedback": "f" * 64,
               "caller": "standalone", "ci_head": ""}


def issue_push_binding(item, *, reason="dev_push_failed"):
    core = {"commit": "a" * 40, "branch": "agent/issue-1", "ref": "agent/issue-1", "remote": "b" * 40,
            "upstream": True, "wt": "/tmp/wt", "issue": item, "feedback": "f" * 64}
    if reason == "dev_push_failed":
        return {**core, "vendor": "codex", "title": "Add it", "body_text": "Summary\n\nRefs #1",
                "base": "c" * 40, "model": "gpt-x", "gate_result": "", "attempts": [["codex", "gpt-x", "c" * 40, "a" * 40]]}
    return {**core, "reviser": "claude", "round": 1, "issue_body": "d" * 64, "reply": "done",
            "mode_note": "", "model": "", "human": "", "next": "review", "max_rounds": 3,
            "limit_why": "n/a", "pr": "", "comment_ids": [1], "author": "owner"}


def body_edit_binding(item="1"):
    return {"issue": item, "reviser": "claude", "round": 1, "intended": "Goal\nNew step\n",
            "original": "a" * 64, "reply": "done", "mode_note": "", "model": "", "human": "",
            "next": "review", "max_rounds": 3, "limit_why": "n/a", "feedback": "f" * 64,
            "comment_ids": [1], "author": "owner", "has_commits": False, "wt": "/tmp/wt"}


def adr_open_binding(item="1"):
    return {"issue": item, "reviser": "claude", "round": 1, "reply": "done", "mode_note": "",
            "model": "", "human": "", "next": "review", "max_rounds": 3, "limit_why": "n/a",
            "feedback": "f" * 64, "comment_ids": [1], "author": "owner",
            "issue_body": "d" * 64, "commit": "a" * 40, "branch": "docs/spec-issue-1",
            "base": "main", "wt": "/tmp/wt", "applied": "Goal\nNew step\n"}


def checks_binding(item="1"):
    return {"pr": item, "issue": "7", "starting": "old body\n", "intended": "new body\n",
            "head": "a" * 40, "feedback": "f" * 64, "fixer": "claude", "who": "",
            "consume": False, "description_rc": 0, "description_reason": "", "clear_cursor": False}


def task_binding(item="1"):
    return {**checks_binding(item), "want": "partial",
            "resume": {"head": "b" * 40, "agent_head": "b" * 40, "model": "unknown",
                       "cursor_base": "", "description_changed": False}}


def test_a_saved_task_write_without_resume_is_unreadable(env, monkeypatch):
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    binding = {**task_binding("1"), "fixer": "grok"}
    pending = handoff.prepare_retry(env, "1", handoff.FIX_TASK, "1", binding)
    assert pending is not None
    handoff.restore_retry(env, "1", handoff.FIX_TASK, "1",
                          {**pending, "continuation": {**binding, "resume": None}})
    with pytest.raises(handoff.RetryUnreadable):
        handoff.load_retry(env, "1", handoff.FIX_TASK, "1")


def description_binding(item="1"):
    return {**checks_binding(item), "fixer": "grok", "want": "partial",
            "original_completion": "complete", "text_changed": True, "last_reason": "",
            "wt": "/tmp/wt",
            "resume": {"head": "b" * 40, "agent_head": "b" * 40, "model": "unknown",
                       "cursor_base": "", "description_changed": False}}


@pytest.mark.parametrize("fixer", ["claude", "codex", "grok"])
def test_fix_push_binding_accepts_existing_fixers(fixer):
    assert handoff._binding_valid("fix_push_failed", "1", {**push_binding("1"), "fixer": fixer}) is True


def test_fix_push_binding_rejects_unknown_fixer_and_stub_description_rc_1():
    assert handoff._binding_valid("fix_push_failed", "1", {**push_binding("1"), "fixer": "nobody"}) is False
    stub = {**push_binding("1"), "fixer": "stub"}
    assert handoff._binding_valid("fix_push_failed", "1", stub) is True
    assert handoff._binding_valid("fix_push_failed", "1", {**stub, "description_rc": 1}) is False


@pytest.mark.parametrize("fixer", ["grok", "stub"])
def test_task_binding_without_resume_is_invalid_for_every_fixer(fixer):
    base = {**task_binding("1"), "resume": None}
    assert handoff._binding_valid("fix_task_write_failed", "1", {**base, "fixer": fixer}) is False


def _as_stub(binding, key="reviewer"):
    stub = {**binding, key: "stub"}
    for field in ("body", "verdict"):
        if isinstance(stub.get(field), str):
            stub[field] = stub[field].replace("by=claude", "by=stub").replace("(claude)", "(stub)")
    if "digest" in stub:
        stub["digest"] = handoff.body_digest(stub["body"])
    return stub


@pytest.mark.parametrize("reason,binding,key", [
    ("spec_review_comment_post_failed", spec_post_binding("1"), "reviewer"),
    ("spec_reply_post_failed", spec_post_binding("1", reply=True), "reviewer"),
    ("spec_accept_post_failed", accept_post_binding("1"), "reviewer"),
    ("spec_pending_accept_post_failed", accept_post_binding("1", pending=True), "reviewer"),
    ("spec_adr_push_failed", issue_push_binding("1", reason="spec_adr_push_failed"), "reviser"),
    ("spec_body_edit_failed", body_edit_binding("1"), "reviser"),
    ("spec_adr_open_failed", adr_open_binding("1"), "reviser"),
])
def test_spec_bindings_validate_every_registered_vendor_and_no_other(reason, binding, key):
    assert handoff._binding_valid(reason, "1", _as_stub(binding, key)) is True
    assert handoff._binding_valid(reason, "1", {**binding, key: "nobody"}) is False


SAVED_POSTS = [
    ("spec_review_comment_post_failed", lambda model: spec_post_binding("1", model=model)),
    ("spec_reply_post_failed", lambda model: spec_post_binding("1", reply=True, model=model)),
    ("spec_accept_post_failed", lambda model: accept_post_binding("1", model=model)),
    ("spec_pending_accept_post_failed", lambda model: accept_post_binding("1", pending=True, model=model)),
]


@pytest.mark.parametrize("reason, build", SAVED_POSTS)
@pytest.mark.parametrize("model, valid", [("", True), (" model=model-r", True), (" model=bad model!", False)])
def test_a_saved_spec_post_loads_with_or_without_the_model_field(env, monkeypatch, reason, build, model, valid):
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    binding = build(model)
    saved = handoff.prepare_retry(env, "1", reason, "1", binding)
    if valid:
        assert saved is not None
        assert handoff.load_retry(env, "1", reason)["continuation"] == binding
    else:
        assert saved is None and handoff.load_retry(env, "1", reason) is None


def test_description_binding_is_grok_only():
    assert handoff._binding_valid("fix_description_write_failed", "1", description_binding("1")) is True
    assert handoff._binding_valid(
        "fix_description_write_failed", "1", {**description_binding("1"), "fixer": "claude"}) is False


def test_every_category_1_reason_is_rule_mode_with_retry_budget():
    assert handoff.RETRY_REASONS == {
        "review_comment_missing", "spec_comments_read_failed", "spec_decisions_read_failed", "spec_pending_adr_read_failed",
        "spec_adr_tracking_read_failed", "review_comment_post_failed", "screenshot_comment_post_failed",
        "spec_review_comment_post_failed", "spec_reply_post_failed",
        "spec_pending_accept_post_failed", "spec_accept_post_failed",
        "spec_body_edit_failed", "spec_adr_open_failed",
        "fix_push_failed", "dev_push_failed", "spec_adr_push_failed",
        "fix_description_write_failed", "fix_checks_refresh_failed", "fix_task_write_failed",
        "spec_adr_merge_failed",
    }
    # The ADR merge replays a transport failure, then keeps its category-3 observation (#151, section 6).
    assert handoff.REASONS["spec_adr_merge_failed"] == handoff.Reason(3, "observe", ("retry_step",))
    for reason in handoff.RETRY_REASONS - {"spec_adr_merge_failed"}:
        entry = handoff.REASONS[reason]
        assert (entry.category, entry.mode, entry.actions) == (1, "rule", ())


@pytest.mark.parametrize("reason,binding", [
    ("review_comment_missing", review_binding("1")),
    ("spec_comments_read_failed", {}),
    ("spec_decisions_read_failed", {}),
    ("spec_adr_tracking_read_failed", {}),
    ("spec_pending_adr_read_failed", {"step": "discovery"}),
    ("review_comment_post_failed", post_binding("1")),
    ("screenshot_comment_post_failed",
     post_binding("1", body="<!-- baton-screenshot-review round=1 by=claude -->\npass")),
    ("spec_review_comment_post_failed", spec_post_binding("1")),
    ("spec_reply_post_failed", spec_post_binding("1", reply=True)),
    ("spec_pending_accept_post_failed", accept_post_binding("1", pending=True)),
    ("spec_accept_post_failed", accept_post_binding("1")),
    ("spec_body_edit_failed", body_edit_binding("1")),
    ("spec_adr_open_failed", adr_open_binding("1")),
    ("fix_push_failed", push_binding("1")),
    ("dev_push_failed", issue_push_binding("1")),
    ("spec_adr_push_failed", issue_push_binding("1", reason="spec_adr_push_failed")),
    ("fix_description_write_failed", description_binding("1")),
    ("fix_checks_refresh_failed", checks_binding("1")),
    ("fix_task_write_failed", task_binding("1")),
])
def test_each_category_1_reason_defers_then_hands_off_through_perform(env, monkeypatch, reason, binding):
    """Every replayed read, comment post or push shares the same budget: no advisor, two later attempts, then handoff."""
    labelled, calls = [], []
    hooks, _ = _hooks()
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(handoff, "label_ready",
                        lambda *a, **k: labelled.append(1) or MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    monkeypatch.setattr(handoff.advisor, "advise", lambda *a, **k: calls.append(1) or handoff.advisor.Decision("handoff"))
    assert handoff.perform(env, reason, kind="pr", number="1", title="t", text="x",
                           hooks=hooks, item="1", episode="ep", transient=True,
                           continuation=binding).action == handoff.DEFER
    clock["now"] = 1_060
    assert handoff.perform(env, reason, kind="pr", number="1", title="t", text="x",
                           hooks=hooks, item="1", episode="ep", resume=True).action == handoff.RETRY
    assert handoff.perform(env, reason, kind="pr", number="1", title="t", text="x",
                           hooks=hooks, item="1", episode="ep", transient=True,
                           continuation=binding).action == handoff.DEFER
    clock["now"] = 1_360
    assert handoff.perform(env, reason, kind="pr", number="1", title="t", text="x",
                           hooks=hooks, item="1", episode="ep", resume=True).action == handoff.RETRY
    done = handoff.perform(env, reason, kind="pr", number="1", title="t", text="x",
                           hooks=hooks, item="1", episode="ep", transient=True,
                           continuation=binding)
    assert done.handed_off and labelled == [1] and calls == []


def test_a_comment_post_binding_without_its_body_hands_off(env, monkeypatch):
    hooks, _ = _hooks()
    labelled = []
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(handoff, "label_ready", lambda *a, **k: labelled.append(1) or MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    broken = post_binding("1")
    del broken["body"]
    result = handoff.perform(env, "review_comment_post_failed", kind="pr", number="1", title="t", text="x",
                             hooks=hooks, item="1", episode="ep", transient=True, continuation=broken)
    assert result.handed_off and labelled == [1]


@pytest.mark.parametrize("reason", ["dev_push_failed", "spec_adr_push_failed"])
def test_an_issue_push_record_accepts_landed_but_never_finished(env, monkeypatch, reason):
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    pending = handoff.prepare_retry(env, "1", reason, "1", issue_push_binding("1", reason=reason))
    assert pending is not None
    handoff.restore_retry(env, "1", reason, "1", {**pending, "phase": "landed"})
    assert handoff.load_retry(env, "1", reason)["phase"] == "landed"
    handoff.restore_retry(env, "1", reason, "1", {**pending, "phase": "finished"})
    with pytest.raises(handoff.RetryUnreadable):
        handoff.load_retry(env, "1", reason)


def test_preparing_a_retry_logs_an_intent_not_a_failure(env, monkeypatch):
    """The record is written before every guarded write; its log line must not read as a failure."""
    lines = []
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(handoff.notify, "log", lines.append)
    assert handoff.prepare_retry(env, "1", "dev_push_failed", "1", issue_push_binding("1")) is not None
    assert lines == ["write-intent dev_push recorded episode=1 (replayed after 60s only if the write fails)"]


def test_a_dev_push_record_for_a_non_built_in_vendor_is_resumed(env, monkeypatch):
    from types import SimpleNamespace
    from baton import dev
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    binding = {**issue_push_binding("1"), "vendor": "stub", "attempts": [["stub", "stub-1", "c" * 40, "a" * 40]]}
    assert handoff.prepare_retry(env, "1", "dev_push_failed", "1", binding) is not None
    found = dev.waiting_dev_push(SimpleNamespace(env=env), env, "1")
    assert found is not None and found["continuation"]["vendor"] == "stub"


def test_a_damaged_retry_record_hands_off_without_replaying(env, monkeypatch):
    """An unreadable retry must fail closed: no fresh budget, no lookup replay."""
    labelled = []
    hooks, events = _hooks()
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(handoff, "label_ready",
                        lambda *a, **k: labelled.append(1) or MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    path = handoff.retry_path(env, "7", "spec_comments_read_failed")
    path.write_text("{not-json")
    with pytest.raises(handoff.RetryUnreadable):
        handoff.load_retry(env, "7", "spec_comments_read_failed")
    # Resume after a restart that finds the damaged record: hand off, never RETRY.
    done = handoff.perform(env, "spec_comments_read_failed", kind="issue", number="7", title="t", text="x",
                           hooks=hooks, item="7", episode="7", resume=True)
    assert done.action == handoff.HANDOFF and done.handed_off and labelled == [1]
    assert events[-1][0] == "handoff"
    assert handoff.load_retry(env, "7", "spec_comments_read_failed") is None

    path.write_text('["not", "a", "dict"]')
    scheduled = handoff.perform(env, "spec_comments_read_failed", kind="issue", number="7", title="t", text="x",
                                hooks=hooks, item="7", episode="7", transient=True, continuation={})
    assert scheduled.action == handoff.HANDOFF
    assert handoff.load_retry(env, "7", "spec_comments_read_failed") is None


@pytest.mark.parametrize("payload", [
    {"due": 1_060, "continuation": {}, "reason": "spec_comments_read_failed", "episode": "7"},
    {"attempts": "1", "due": 1_060, "continuation": {}, "reason": "spec_comments_read_failed", "episode": "7"},
    {"attempts": -1, "due": 1_060, "continuation": {}, "reason": "spec_comments_read_failed", "episode": "7"},
    {"attempts": 3, "due": 1_060, "continuation": {}, "reason": "spec_comments_read_failed", "episode": "7"},
    {"attempts": 0, "continuation": {}, "reason": "spec_comments_read_failed", "episode": "7"},
    {"attempts": 0, "due": "soon", "continuation": {}, "reason": "spec_comments_read_failed", "episode": "7"},
    {"attempts": 0, "due": 1_060, "continuation": [], "reason": "spec_comments_read_failed", "episode": "7"},
])
def test_a_malformed_retry_record_hands_off_without_defaults(env, monkeypatch, payload):
    """Missing, mistyped or out-of-range fields fail closed; nothing defaults to zero (#151)."""
    import json
    labelled = []
    hooks, _ = _hooks()
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(handoff, "label_ready",
                        lambda *a, **k: labelled.append(1) or MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    path = handoff.retry_path(env, "7", "spec_comments_read_failed")
    path.write_text(json.dumps(payload))
    with pytest.raises(handoff.RetryUnreadable):
        handoff.load_retry(env, "7", "spec_comments_read_failed")
    done = handoff.perform(env, "spec_comments_read_failed", kind="issue", number="7", title="t", text="x",
                           hooks=hooks, item="7", episode="7", resume=True)
    assert done.action == handoff.HANDOFF and labelled == [1]
    assert handoff.load_retry(env, "7", "spec_comments_read_failed") is None


@pytest.mark.parametrize("damage", ["directory", "dangling link"])
def test_a_non_file_retry_path_hands_off(env, monkeypatch, tmp_path, macos_unlink, damage):
    """A retry path that exists but is not a regular file fails closed (#151)."""
    labelled = []
    hooks, _ = _hooks()
    monkeypatch.setattr(handoff, "clock", lambda: 1_000)
    monkeypatch.setattr(handoff, "label_ready",
                        lambda *a, **k: labelled.append(1) or MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    path = handoff.retry_path(env, "7", "spec_comments_read_failed")
    if damage == "directory":
        path.mkdir()
        (path / "child").write_text("damaged retry")
    else:
        path.symlink_to(tmp_path / "missing")
    with pytest.raises(handoff.RetryUnreadable):
        handoff.load_retry(env, "7", "spec_comments_read_failed")
    done = handoff.perform(env, "spec_comments_read_failed", kind="issue", number="7", title="t", text="x",
                           hooks=hooks, item="7", episode="7", resume=True)
    assert done.action == handoff.HANDOFF and labelled == [1]
    if damage == "directory":
        assert not path.exists()
        [moved] = path.parent.glob(f"damaged-*-{path.name}")
        assert (moved / "child").read_text() == "damaged retry"


def test_clearing_a_retry_unlinks_a_symlink_to_a_directory_as_a_link(env, tmp_path, macos_unlink):
    target = tmp_path / "target"
    target.mkdir()
    (target / "child").write_text("kept")
    path = handoff.retry_path(env, "7", "spec_comments_read_failed")
    path.symlink_to(target)
    handoff.clear_retry(env, "7", "spec_comments_read_failed")
    assert not path.is_symlink() and not list(path.parent.glob("damaged-*"))
    assert (target / "child").read_text() == "kept"


def test_check_push_local_allows_detached_only_when_opted_in(tmp_path):
    import subprocess
    wt = tmp_path / "wt"
    subprocess.run(["git", "init", "-q", "-b", "agent/issue-125", str(wt)], check=True)
    for k, v in (("user.name", "t"), ("user.email", "t@example.invalid")):
        subprocess.run(["git", "-C", str(wt), "config", k, v], check=True)
    (wt / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "base"], check=True)
    sha = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    binding = {"wt": str(wt), "commit": sha, "branch": "agent/issue-125"}

    assert handoff.check_push_local(binding) is True
    assert handoff.check_push_local(binding, allow_detached=True) is True

    subprocess.run(["git", "-C", str(wt), "checkout", "-q", "--detach"], check=True)
    assert handoff.check_push_local(binding) is False
    assert handoff.check_push_local(binding, allow_detached=True) is True

    subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-b", "other/branch"], check=True)
    assert handoff.check_push_local(binding, allow_detached=True) is False


def live_advisor(monkeypatch):
    """The advisor in live mode with the handoff's side effects silenced."""
    silent, live = (lambda *a, **k: None), Advisor(env_file=None, backend_order=("deepseek",), mode="live")
    monkeypatch.setattr(handoff, "label_ready", silent)
    monkeypatch.setattr(handoff.notify, "notify", silent)
    monkeypatch.setattr(handoff.advisor, "enabled", lambda e: True)
    monkeypatch.setattr(handoff.advisor, "settings", lambda e: live)


def test_the_spec_limit_offers_adoption_on_the_round_limit_path(env, monkeypatch):
    # #446: adopt_review_points is a round-limit grant, so it keeps category=None and the nonblank-reason check.
    seen = []
    live_advisor(monkeypatch)

    def advise(env, point, item, snapshot, actions, **kw):
        seen.append((actions, kw.get("category"), kw.get("fields"), kw.get("grant_round")))
        return handoff.advisor.Decision("adopt_review_points", "wording", (), "adopt_review_points", "", True)

    monkeypatch.setattr(handoff.advisor, "advise", advise)
    hooks, _ = _hooks()
    result = handoff.perform(
        env, "spec_limit", kind="issue", number="9", title="t", text="limit", hooks=hooks, snapshot="snap",
        revalidate=lambda: True, grant_round="3", observed_actions=("extra_round", "adopt_review_points"),
        fields={"adopted": ["p1"]})
    assert result.action == "adopt_review_points" and not result.handed_off
    assert seen == [(("extra_round", "adopt_review_points"), None, {"adopted": ["p1"]}, "3")]
    # Without the opt-in the limit still offers extra_round alone.
    seen.clear()
    handoff.perform(env, "spec_limit", kind="issue", number="9", title="t", text="limit", hooks=hooks,
                    snapshot="snap", revalidate=lambda: True, grant_round="3")
    assert seen[0][0] == ("extra_round",) and seen[0][1] is None



def _record_run(env, monkeypatch, *, post_ok):
    """A before_labels hand-off with an advisor record: what was posted, in order, and the notice."""
    order, notes = [], []

    class Hooks:
        def task(self, kind, key, *args):
            pass

    def post(env_, number, body, **k):
        order.append(("post", body.splitlines()[0]))
        return post_ok

    monkeypatch.setattr(handoff, "post_body", post)
    monkeypatch.setattr(handoff, "label_ready",
                        lambda *a, **k: order.append(("label",)) or MagicMock(returncode=0))
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": notes.append(text))
    monkeypatch.setattr(handoff, "one_way_door", lambda *a: "")
    monkeypatch.setattr(handoff.advisor, "advise", lambda *a, **k: handoff.advisor.Decision(
        "handoff", reason="nothing to retry", advised="handoff", called=True, backend="deepseek"))
    monkeypatch.setattr(handoff.advisor, "settings", lambda e: Advisor(env_file=None, backend_order=("deepseek",), mode="live"))
    result = handoff.perform(env, "spec_rejected", kind="issue", number="7", title="t", text="rejected",
                             hooks=Hooks(), before_labels=lambda: order.append(("caller comment",)))
    assert result.handed_off
    return order, notes


def test_a_before_labels_handoff_posts_the_record_as_its_own_comment_after_the_callers(env, monkeypatch):
    order, notes = _record_run(env, monkeypatch, post_ok=True)
    assert [step[0] for step in order] == ["caller comment", "post", "label"]
    assert order[1][1] == handoff.marker_line("spec_rejected", "")
    assert "Advisor (DeepSeek) chose handoff: nothing to retry." in notes[0]


def test_a_failed_record_post_still_labels_and_the_notice_carries_the_record(env, monkeypatch):
    order, notes = _record_run(env, monkeypatch, post_ok=False)
    assert [step[0] for step in order] == ["caller comment", "post", "label"]
    assert "Advisor (DeepSeek) chose handoff: nothing to retry." in notes[0]
