"""Every fresh stop gets one advisor consultation before the hand-off, dev_blocked included (#923, ADR 0032)."""

from pathlib import Path

from baton import advisor, agents, dev, discard, tick
from baton.config import Advisor
from conftest import fake_agent_run
from test_tick import (  # noqa: F401  (fixtures)
    DONE, _reasons, _watch_handoffs, advised_dev, body_of, ctx, devrun, env, interrupted_run, redo,
)


def blocked(cwd, output):
    return {**DONE, "outcome": "RESULT: blocked no plan", "reply": "stuck"}


def go(run):
    run.gh.answers["api repos/owner/app/issues/300/comments"] = "[[]]"   # the history post_body reads
    return run.go()


def labelled(run):
    return run.gh.ran("issue", "edit", "300", "-R", "owner/app", "--remove-label", "agent-wip",
                      "--add-label", "ready-for-human")


def record_line(devrun):
    return [body_of(c) for c in devrun.gh.ran("issue", "comment", "300") if "Advisor" in body_of(c)]


def test_dev_blocked_is_consulted_once_and_the_record_rides_the_handoff(advised_dev, monkeypatch):
    advised_dev.action = "handoff"
    seen = _watch_handoffs(monkeypatch)
    advised_dev.script = [blocked]
    assert go(advised_dev)[1] == 80
    assert _reasons(seen) == ["dev_blocked"] and len(advised_dev.advice_calls) == 1
    snapshot, actions = advised_dev.advice_calls[0]
    assert tuple(actions) == ("handoff",) and "dev_blocked" in snapshot
    assert len(record_line(advised_dev)) == 1
    assert labelled(advised_dev)


def test_dev_blocked_with_the_advisor_off_is_not_consulted(advised_dev, monkeypatch):
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="off"))
    seen = _watch_handoffs(monkeypatch)
    advised_dev.script = [blocked]
    assert go(advised_dev)[1] == 80
    assert _reasons(seen) == ["dev_blocked"] and not advised_dev.advice_calls and not record_line(advised_dev)


def test_an_advisor_failure_is_stated_and_the_handoff_completes(advised_dev, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("provider down")

    monkeypatch.setattr(advisor, "call_deepseek", broken)
    seen = _watch_handoffs(monkeypatch)
    advised_dev.script = [blocked]
    assert go(advised_dev)[1] == 80 and _reasons(seen) == ["dev_blocked"]
    assert len(record_line(advised_dev)) == 1
    assert labelled(advised_dev)


def test_the_handoff_after_a_second_interruption_is_not_consulted(redo, advised_dev, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [interrupted_run(redo.logs / "first-dev.jsonl"), interrupted_run(redo.logs / "second-dev.jsonl")]
    assert go(redo)[1] == 80
    assert _reasons(seen) == ["dev_run_failed"] and not redo.advice_calls and not record_line(redo)


def interrupted_first(redo, monkeypatch, discards=True):
    """The first dev run is interrupted and the advisor advises handoff; the discard fails when DISCARDS is False."""
    redo.action = "handoff"
    seen = _watch_handoffs(monkeypatch)
    if not discards:
        monkeypatch.setattr(discard, "discard", lambda *a, **k: discard.Discarded(False, error="disk full", edits=True))
    redo.script = [interrupted_run(redo.logs / "first-dev.jsonl")]
    return seen


def test_a_failed_discard_of_the_first_interruption_is_consulted_once(redo, advised_dev, monkeypatch):
    seen = interrupted_first(redo, monkeypatch, discards=False)
    assert go(redo)[1] == 80
    assert _reasons(seen) == ["dev_run_failed"] and len(redo.advice_calls) == 1 and len(redo.runs) == 1


def test_no_alternate_vendor_is_an_ordinary_stop_consulted_once(redo, advised_dev, monkeypatch):
    redo.action = "handoff"
    monkeypatch.setattr(tick.Tick, "has_alternate", lambda self, role, cands, ineligible, env=None: False)
    seen = _watch_handoffs(monkeypatch)
    redo.script = [interrupted_run(redo.logs / "first-dev.jsonl")]
    assert go(redo)[1] == 80
    assert _reasons(seen) == ["dev_run_failed"] and len(redo.advice_calls) == 1 and len(redo.runs) == 1


def test_a_label_write_retry_reuses_the_published_record(redo, advised_dev, monkeypatch):
    interrupted_first(redo, monkeypatch, discards=False)
    redo.gh.fails.add("issue edit")
    go(redo)
    assert len(redo.advice_calls) == 1
    redo.gh.fails.discard("issue edit")
    redo.script = [interrupted_run(redo.logs / "first-dev.jsonl")]
    go(redo)
    assert len(redo.advice_calls) == 1
    assert labelled(redo)


def test_dev_tool_denial_hands_off_with_edits_and_without_a_second_run(advised_dev, monkeypatch):
    advised_dev.action = "handoff"
    seen = _watch_handoffs(monkeypatch)
    monkeypatch.setattr(dev.dispatch, "dispatch", advised_dev.real_dispatch)
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, role, mode, cands, **k: "claude")
    work = []

    def denied(req, real):
        assert req.role == "dev" and not work
        edit = Path(req.cwd) / "unfinished.txt"
        edit.write_text("work in progress")
        work.append(edit)
        return agents.RunResult(status="failure", rc=0, outcome="RESULT: failed Bash denied", reply="",
                                usage="", log=str(req.log), cooldown_until=None, model="m", summary="",
                                killed=False, denial=["command denied"], discard=True)

    fake_agent_run(monkeypatch, denied)
    assert go(advised_dev)[1] == 80
    assert _reasons(seen) == ["dev_blocked"] and labelled(advised_dev)
    assert len(work) == 1 and work[0].read_text() == "work in progress"
    assert any("tool permission denied" in body_of(c) for c in advised_dev.gh.ran("issue", "comment", "300"))
