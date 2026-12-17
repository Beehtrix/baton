"""#490 (ADR 0022): an open dev launch hands off, fail-stop.

Everything runs through dev.run on the `redo` fixture of test_tick (real Git, scripted outcomes at
agents.run below the production dispatch). A launch's record entry is written before the dispatch and
closed by the write that takes the step over; a record that still shows one hands off, and the next tick
launches nothing, runs no git in the worktree and picks no vendor."""
import contextlib
import json
from pathlib import Path
import shutil
import subprocess

from conftest import fake_agent_run
import pytest

from baton import agents, dev, handoff, recovery_step, spec, tick as tick_module
from baton.common import Deferred, Resume
from test_recovery_step import (Stopped, edits, fresh_recovery, quiet, record_faults, record_path,  # noqa: F401
                                tick_stopped, use_production_dispatch)
from test_tick import (DONE, _reasons, _watch_handoffs, ctx, devrun, env, implements, issue, issues,  # noqa: F401
                       no_vendor_blocked, quiet_tick, redo)


class Killed(BaseException):
    """The runner stopped inside the dispatch: nothing in dispatch catches it (it is no Exception)."""


def instrument(monkeypatch, *, kill=(), denial=(), resume=()):
    """Wrap agents.run: after the CLI of call N ran, mark a denial, hand back a session to resume, or stop."""
    calls = []

    def run(req, real):
        calls.append((req.vendor, Path(req.log).name))
        done = real()
        n = len(calls)
        if n in denial:
            done.denial = ["denied: rm -rf /"]
        if n in resume:
            done.resume = Resume("session-1", "m")
        if n in kill:
            raise Killed
        return done

    inner = fake_agent_run(monkeypatch, run)
    return inner, calls


def go_killed(redo):
    with contextlib.suppress(Killed):
        redo.go()


def git_in_worktree(monkeypatch, wt):
    """Every subprocess that runs git with the worktree as -C."""
    seen, real = [], subprocess.run

    def spy(args, *a, **k):
        if isinstance(args, (list, tuple)) and args[:1] == ["git"] and "-C" in args and str(wt) in args:
            seen.append(list(args))
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    return seen


def next_tick_hands_off(redo, monkeypatch, seen, *, role, tag, vendor="codex"):
    """The next tick: no vendor is picked or launched, no git runs in the worktree, one handoff names the launch."""
    wt = Path(redo.env["WT_ROOT"], "agent-300")
    launched, picked = len(redo.runs), len(redo.picks)
    monkeypatch.setattr(tick_module.Tick, "pick_vendor",
                        lambda self, *a, **k: (_ for _ in ()).throw(AssertionError("a vendor was picked")))
    git = git_in_worktree(monkeypatch, wt)
    seen["events"].clear()
    seen["notices"].clear()
    _, rc = redo.go()
    assert rc == 80 and len(redo.runs) == launched and len(redo.picks) == picked, redo.log()
    assert git == []
    assert _reasons(seen) == ["dev_run_failed"]
    text = seen["notices"][-1][1]
    assert vendor in text and role in text and tag in text, text
    assert "not read" in text and str(redo.env["LOGS"]) in text
    return text


@pytest.fixture
def prod(redo, monkeypatch):
    use_production_dispatch(redo, monkeypatch)
    monkeypatch.setattr(handoff, "DELAYS", (0, 300))
    return redo


@pytest.mark.parametrize("which, role, tag", [(1, "first", "issue-300-dev"), (2, "resume", "issue-300-dev-resume"),
                                              (3, "redo", "issue-300-dev-redo")])
def test_a_stop_inside_a_launch_hands_off_on_the_next_tick(prod, monkeypatch, which, role, tag):
    seen = _watch_handoffs(monkeypatch)
    # first: the CLI runs, then the runner stops. resume: the first run is interrupted with a session and
    # the resume stops. redo: the first run is interrupted without a session and the redo stops.
    kill = {"first": (1,), "resume": (2,), "redo": (2,)}[role]
    inner, calls = instrument(monkeypatch, kill=kill, resume=(1,) if role == "resume" else ())
    prod.script = [edits(prod.logs / "first-dev.jsonl"), edits(prod.logs / "second-dev.jsonl", tag="second")]
    go_killed(prod)
    assert len(calls) == kill[0]
    record = json.loads(record_path(prod).read_text())
    assert [run["kind"] for run in record][-1] == "launch"
    assert record[-1]["role"] == role and record[-1]["tag"] == tag and record[-1]["vendor"] in ("codex", "claude")
    monkeypatch.setattr(agents, "run", inner)
    vendor = record[-1]["vendor"]
    next_tick_hands_off(prod, monkeypatch, seen, role=role, tag=tag, vendor=vendor)
    assert not record_path(prod).exists()


def test_a_crashing_handoff_keeps_the_open_launch_and_the_next_tick_hands_off_again(prod, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    inner, _ = instrument(monkeypatch, kill=(1,))
    go_killed(prod)
    before = record_path(prod).read_text()
    monkeypatch.setattr(agents, "run", inner)
    real_stop = dev.stop
    monkeypatch.setattr(dev, "stop", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("runner stopped")))
    with contextlib.suppress(RuntimeError):
        prod.go()
    assert record_path(prod).read_text() == before
    monkeypatch.setattr(dev, "stop", real_stop)
    next_tick_hands_off(prod, monkeypatch, seen, role="first", tag="issue-300-dev")


def test_an_interrupted_redo_without_edits_followed_by_a_stop_before_the_discard_hands_off(prod, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    launches = []

    def hook(index, label):   # the runner stops at the first call of the discard that follows the redo's launch
        launches.append(label) if label == "write launch" else None
        if label == "git branch" and len(launches) == 2:
            raise Stopped("before the redo's begin")

    monkeypatch.setattr(recovery_step, "FAULT", hook)
    prod.script = [edits(prod.logs / "first-dev.jsonl"), quiet(prod.logs / "second-dev.jsonl")]
    with contextlib.suppress(Stopped):
        prod.go()
    assert [run["vendor"] for run in prod.runs] == ["codex", "claude"]
    assert json.loads(record_path(prod).read_text())[-1]["kind"] == "launch"
    monkeypatch.setattr(recovery_step, "FAULT", None)
    next_tick_hands_off(prod, monkeypatch, seen, role="redo", tag="issue-300-dev-redo", vendor="claude")


def test_a_stop_after_an_unavailable_resume_returns_and_before_the_discard_hands_off(prod, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    fault = record_faults(monkeypatch)
    fault.on_label["git branch"] = (1, lambda: (_ for _ in ()).throw(Stopped("before the discard's begin")))
    monkeypatch.setattr(tick_module.Tick, "has_alternate", lambda self, role, cands, ineligible, env=None: False)
    instrument(monkeypatch, resume=(1,))
    unavailable = lambda cwd, output: {**DONE, "rc": 75, "status": "quota", "outcome": "RESULT: failed quota",
                                       "reply": "", "defer": "quota"}
    prod.script = [edits(prod.logs / "first-dev.jsonl"), unavailable]
    with contextlib.suppress(Stopped):
        prod.go()
    assert len(prod.runs) == 2
    assert json.loads(record_path(prod).read_text())[-1]["role"] == "resume"
    fault.on_label.clear()
    next_tick_hands_off(prod, monkeypatch, seen, role="resume", tag="issue-300-dev-resume")


def test_a_dev_tool_denial_closes_the_launch_without_a_second_worker(prod, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    _, calls = instrument(monkeypatch, denial=(1,))

    def denied(cwd, output):
        Path(cwd, "unfinished.txt").write_text("work in progress")
        return {**DONE, "status": "failure", "rc": 1, "outcome": "RESULT: failed tool call denied"}

    prod.script = [denied]
    _, rc = prod.go()
    assert rc == 80 and _reasons(seen) == ["dev_blocked"]
    assert len(calls) == len(prod.runs) == 1
    assert not record_path(prod).exists()
    assert (Path(prod.runs[0]["cwd"]) / "unfinished.txt").read_text() == "work in progress"


def test_an_unavailable_resume_keeps_its_launch_open_until_the_discard_takes_over(prod, monkeypatch):
    monkeypatch.setattr(tick_module.Tick, "has_alternate", lambda self, role, cands, ineligible, env=None: False)
    instrument(monkeypatch, resume=(1,))
    seen_records = []
    real_begin = recovery_step.Step.begin

    def begin(self, *a, **k):
        seen_records.append([run["kind"] for run in json.loads(record_path(prod).read_text())])
        return real_begin(self, *a, **k)

    monkeypatch.setattr(recovery_step.Step, "begin", begin)
    unavailable = lambda cwd, output: {**DONE, "rc": 75, "status": "quota", "outcome": "RESULT: failed quota",
                                       "reply": "", "defer": "quota"}
    prod.script = [edits(prod.logs / "first-dev.jsonl"), unavailable]
    _, rc = prod.go()
    assert seen_records == [["launch"]]   # the resume's launch is still the open entry when the discard begins
    assert rc == 80 and not record_path(prod).exists()


def test_a_deferred_first_run_leaves_no_launch_entry(prod):
    prod.script = [lambda cwd, out: {**DONE, "rc": 75, "status": "quota", "outcome": "RESULT: failed quota",
                                     "reply": "", "defer": "quota"}]
    _, rc = prod.go()
    assert rc == 75 and not record_path(prod).exists()


def test_a_run_that_ends_with_a_result_line_clears_its_launch(prod):
    prod.script = [implements()]
    _, rc = prod.go()
    assert rc == 80 and not record_path(prod).exists()


def test_the_launch_entry_is_open_while_the_dispatch_runs(prod):
    seen = []

    def vendor(cwd, output):
        seen.append(json.loads(record_path(prod).read_text()))
        return implements()(cwd, output)

    prod.script = [vendor]
    prod.go()
    entry, = seen[0]
    assert entry["kind"] == "launch" and entry["role"] == "first" and entry["vendor"] == "codex"
    assert entry["tag"] == "issue-300-dev" and entry["worktree"].endswith("agent-300")
    assert entry["branch"] == "agent/issue-300" and len(entry["head"]) == 40 and entry["started"]


def test_the_handoff_names_no_older_log_with_the_same_tag(prod, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    old = Path(prod.env["LOGS"]) / "2026-01-01-000000-issue-300-dev-redo.jsonl"
    old.write_text("{}\n")
    deferred = {"kind": "deferred", "vendor": "codex", "model": "m", "log": str(old), "final": False,
                "patch": "", "backup": "", "edits": False}
    launch = {"kind": "launch", "role": "redo", "vendor": "claude", "tag": "issue-300-dev-redo", "started": "t",
              "worktree": str(Path(prod.env["WT_ROOT"], "agent-300")), "branch": "agent/issue-300", "head": "h"}
    record_path(prod).write_text(json.dumps([deferred, launch]))   # the redo stopped before it made a log
    text = next_tick_hands_off(prod, monkeypatch, seen, role="redo", tag="issue-300-dev-redo", vendor="claude")
    assert old.name not in text and str(prod.env["LOGS"]) in text


def test_a_stop_during_the_resume_delay_keeps_the_first_launch_open(prod, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    instrument(monkeypatch, resume=(1,))
    monkeypatch.setattr(handoff, "DELAYS", (7, 300))
    real_sleep = dev.time.sleep

    def sleep(seconds):
        if seconds == 7:
            raise Killed
        real_sleep(seconds)

    monkeypatch.setattr(dev.time, "sleep", sleep)
    prod.script = [edits(prod.logs / "first-dev.jsonl")]
    go_killed(prod)
    record = json.loads(record_path(prod).read_text())
    assert [(run["kind"], run["role"]) for run in record] == [("launch", "first")]
    monkeypatch.setattr(dev.time, "sleep", real_sleep)
    next_tick_hands_off(prod, monkeypatch, seen, role="first", tag="issue-300-dev", vendor="codex")


def label_fails(redo):
    real = redo.gh.answers.get("issue edit")

    def answer(args):
        if "ready-for-human" in args:
            return subprocess.CompletedProcess(args, 1, "", "boom")
        return real or ""

    redo.gh.answers["issue edit"] = answer


def test_a_failed_label_write_keeps_the_open_launch_and_the_next_tick_hands_off_again(prod, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    inner, _ = instrument(monkeypatch, kill=(1,))
    go_killed(prod)
    monkeypatch.setattr(agents, "run", inner)
    before = record_path(prod).read_text()
    label_fails(prod)
    monkeypatch.setattr(tick_module.Tick, "pick_vendor",
                        lambda self, *a, **k: (_ for _ in ()).throw(AssertionError("a vendor was picked")))
    launched = len(prod.runs)
    _, rc = prod.go()
    assert rc == 80 and record_path(prod).read_text() == before and len(prod.runs) == launched
    del prod.gh.answers["issue edit"]
    next_tick_hands_off(prod, monkeypatch, seen, role="first", tag="issue-300-dev")


def test_a_failed_label_write_keeps_an_unreadable_record_at_its_name(prod, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    record_path(prod).write_text("{not json")
    label_fails(prod)
    _, rc = prod.go()
    assert rc == 80 and record_path(prod).read_text() == "{not json"
    assert not record_path(prod).with_name(record_path(prod).name + ".unreadable").exists()
    del prod.gh.answers["issue edit"]
    _, rc = prod.go()
    assert rc == 80 and not record_path(prod).exists()
    assert record_path(prod).with_name(record_path(prod).name + ".unreadable").read_text() == "{not json"
    assert not prod.runs


def test_a_scheduled_tick_hands_off_an_open_launch_while_no_vendor_is_available(prod, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    issues(prod, ready=[issue(300)])
    launch = {"kind": "launch", "role": "first", "vendor": "codex", "tag": "issue-300-dev", "started": "t",
              "worktree": str(Path(prod.env["WT_ROOT"], "agent-300")), "branch": "agent/issue-300", "head": "h"}
    record_path(prod).write_text(json.dumps([launch]))
    monkeypatch.setattr(tick_module.Tick, "pick_vendor",
                        lambda self, *a, **k: (_ for _ in ()).throw(Deferred("pool", "quota")))
    launched = len(prod.runs)
    assert prod.make().pick_issue() is not None
    assert len(prod.runs) == launched
    assert _reasons(seen) == ["dev_run_failed"] and "issue-300-dev" in seen["notices"][-1][1]
    assert not record_path(prod).exists()


def test_a_scheduled_tick_selects_an_issue_with_an_unreadable_record(ctx, monkeypatch):
    issues(ctx, ready=[issue(12)])
    no_vendor_blocked(monkeypatch)
    monkeypatch.setattr(tick_module.Tick, "pick_vendor",
                        lambda self, *a, **k: (_ for _ in ()).throw(Deferred("pool", "quota")))
    ctx.path("dev-interrupted-12.json").write_text("{not json")
    assert ctx.make().next_issue() == "12"


def test_no_stop_gets_more_than_one_resume_and_one_redo(tmp_path, subtests):
    def scenario(redo, fault, patch, at):
        instrument(patch, resume=(1,))
        redo.script = [edits(redo.logs / "first-dev.jsonl", tag="first"), edits(redo.logs / "resume-dev.jsonl", tag="resume"),
                       edits(redo.logs / "redo-dev.jsonl", tag="redo")]
        fault.at = at
        tick_stopped(redo)
        fault.at = None
        redo.script = [edits(redo.logs / "again1-dev.jsonl", tag="a"), edits(redo.logs / "again2-dev.jsonl", tag="b"),
                       edits(redo.logs / "again3-dev.jsonl", tag="c")]   # whatever the next tick may launch
        if at is not None:
            redo.go()   # the next tick (an uninterrupted dry run has ended in its handoff already)
        return [run["vendor"] for run in redo.runs], len(fault.calls)

    with fresh_recovery(tmp_path / "dry") as (redo, fault, patch):
        patch.setattr(handoff, "DELAYS", (0, 300))
        _watch_handoffs(patch)
        vendors, total = scenario(redo, fault, patch, None)
        assert vendors == ["codex", "codex", "claude"]
    for stop in range(1, total + 1):
        stop_dir = tmp_path / f"stop-{stop}"
        with subtests.test(stop=stop):
            with fresh_recovery(stop_dir) as (redo, fault, patch):
                patch.setattr(handoff, "DELAYS", (0, 300))
                _watch_handoffs(patch)
                vendors, _ = scenario(redo, fault, patch, stop)
                assert vendors.count("codex") <= 2 and vendors.count("claude") <= 1, vendors
            shutil.rmtree(stop_dir)   # only a passed stop: a failure leaves the subtest before this line
