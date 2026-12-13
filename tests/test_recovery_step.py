"""#487 (ADR 0022, ADR 0023): the fail-stop discard of an interrupted dev run, with a Git backup.

Everything runs through dev.run on the `redo` fixture of test_tick: a real clone, real Git, scripted
adapter outcomes. A fault hook raises inside the discard, once per call index, to stand for a runner
stop at that point; a second tick then has to leave no edit destroyed, launch no agent on a dirty or
unverified tree and hand an unfinished discard off."""
import contextlib
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from baton import agents, dev, recovery_step, restart, session
from baton import tick as tick_module
from conftest import fake_agent_run, make_worktree, sh
from test_fresh_start import closed_pr, queue, wt_of
from test_tick import (DONE, _reasons, _watch_handoffs, ctx, devrun, env, implements,  # noqa: F401
                       interrupted_run, issue, label_event, label_history, make_ctx, make_devrun, make_env,
                       make_redo, redo, rest_pr, set_branch_history)

BACKUPS = "refs/baton/backup/issue-300"


class Stopped(RuntimeError):
    """The runner stopped."""


def record_path(redo):
    return Path(redo.env["STATE"], "dev-interrupted-300.json")


def refs(redo):
    out = sh(redo.repo, "git", "for-each-ref", "--format=%(refname)", BACKUPS)
    return out.split("\n") if out else []


def edits(log, rc=1, status="failure", original=None, staged_then_changed=False, tag="first"):
    """A vendor that edits the tree (tracked, untracked, optionally staged-then-changed) and dies.
    ORIGINAL collects the trees its edits leave, one entry per run."""
    def run(cwd, output):
        files = sh(cwd, "git", "ls-files").split("\n")
        Path(cwd, files[0]).write_text(f"half-done edit {tag}\n")
        Path(cwd, "half.txt").write_text(f"untracked {tag}\n")
        if staged_then_changed:
            Path(cwd, files[0]).write_text(f"staged version {tag}\n")
            sh(cwd, "git", "add", files[0])
            Path(cwd, files[0]).write_text(f"disk version {tag}\n")
        if original is not None:
            original.append({"staged": sh(cwd, "git", "write-tree"),
                             "full": restart.scratch_tree(cwd, lambda c, *a, **e: restart._git(c, *a, **e))})
        if Path(log).parent.is_dir():
            Path(log).write_text("{}\n")
        return {**DONE, "rc": rc, "status": status, "outcome": "RESULT: failed rc=1", "reply": "",
                "interrupted": rc == 1, "log": str(log), "defer": "quota" if rc == 75 else ""}
    return run


def quiet(log):
    """A vendor that dies without touching the tree."""
    def run(cwd, output):
        Path(log).write_text("{}\n")
        return {**DONE, "rc": 1, "status": "failure", "outcome": "RESULT: failed rc=1", "reply": "",
                "interrupted": True, "log": str(log), "defer": ""}
    return run


@pytest.fixture
def fault(monkeypatch):
    return record_faults(monkeypatch)


def record_faults(monkeypatch):
    """Install a hook on the recovery step's entry; returns a recorder with .calls and .at."""
    state = type("Fault", (), {})()
    state.calls, state.at, state.on_label = [], None, {}

    def hook(index, label):
        state.calls.append(label)
        count = len(state.calls)
        if label in state.on_label and state.on_label[label][0] == state.calls.count(label):
            state.on_label[label][1]()
        if state.at == count:
            raise Stopped(f"stopped at call {count} ({label})")

    monkeypatch.setattr(recovery_step, "FAULT", hook)
    return state


def use_production_dispatch(redo, monkeypatch):
    """Script the vendor CLI at agents.run to exercise the real dispatch and interruption verdict."""
    monkeypatch.setattr(dev.dispatch, "dispatch", redo.real_dispatch)
    monkeypatch.setattr(agents, "preflight", lambda *a, **k: None)

    def run(req, real):
        redo.runs.append({"vendor": req.vendor, "role": req.role, "cwd": str(req.cwd), "log": str(req.log),
                          "options": {}})
        done = redo.script.pop(0)(req.cwd, req.output) if redo.script else dict(DONE)
        Path(req.log).parent.mkdir(parents=True, exist_ok=True)
        Path(req.log).write_text("{}\n")
        return agents.RunResult(status=done["status"], outcome=done["outcome"], reply=done["reply"], usage="",
                                log=str(req.log), rc=done["rc"], killed=False, cooldown_until=None, summary="",
                                model=done.get("model", ""), no_result_line=bool(done.get("interrupted")))

    fake_agent_run(monkeypatch, run)


@contextlib.contextmanager
def fresh_recovery(root):
    root.mkdir()
    with pytest.MonkeyPatch.context() as patch:
        worktree = make_worktree(root)
        env = make_env(worktree, root, patch)
        ctx = make_ctx(env, worktree, patch)
        redo = make_redo(make_devrun(ctx, patch), patch, root)
        use_production_dispatch(redo, patch)
        yield redo, record_faults(patch), patch


def tick_stopped(redo):
    with contextlib.suppress(Stopped):
        return redo.go()
    return None


SCENARIOS = {
    "first": lambda redo, **kw: [edits(redo.logs / "first-dev.jsonl", **kw)],
    "interrupted-redo": lambda redo, **kw: [edits(redo.logs / "first-dev.jsonl", tag="first", **kw),
                                            edits(redo.logs / "second-dev.jsonl", tag="redo", **kw)],
    "deferred-redo": lambda redo, **kw: [edits(redo.logs / "first-dev.jsonl", tag="first", **kw),
                                         edits(redo.logs / "second-dev.jsonl", rc=75, status="quota", tag="redo", **kw)],
}
VARIANTS = ("plain", "staged-then-changed")


def measure_discard_calls(redo, fault, monkeypatch, scenario, variant):
    """Record each step call and catch any Git command that bypasses the step during a discard."""
    bypassed, window = [], {"open": False, "armed": False}
    real = subprocess.run

    def spy(args, *a, **k):
        if window["open"] and args[0] == "git":
            if not window["armed"]:
                bypassed.append(args)
            window["armed"] = False
        return real(args, *a, **k)

    def watch(index, label):
        window["open"] = label not in ("write finish", "write launch", "write close launch")   # a launch is no discard
        window["armed"] = label.startswith("git")

    monkeypatch.setattr(subprocess, "run", spy)
    previous = recovery_step.FAULT
    monkeypatch.setattr(recovery_step, "FAULT", lambda i, label: (previous(i, label), watch(i, label)))
    redo.script = SCENARIOS[scenario](redo, staged_then_changed=variant != "plain") + [implements()]
    _, rc = redo.go()
    assert not bypassed, bypassed
    assert rc == (75 if scenario == "deferred-redo" else 80), redo.log()
    assert fault.calls[0] == "write launch" and "git branch" in fault.calls and "write finish" in fault.calls
    return fault.calls


def holds(redo, wt, trees):
    """Nothing of the run's edits is lost: both its trees are still the worktree's, or one backup
    holds the two of them."""
    unchanged = (sh(wt, "git", "write-tree") == trees["staged"]
                 and restart.scratch_tree(wt, restart._git) == trees["full"] and (wt / "half.txt").is_file())
    return unchanged or any(
        sh(redo.repo, "git", "rev-parse", f"{ref}^{{tree}}") == trees["full"]
        and sh(redo.repo, "git", "rev-parse", f"{ref}~1^{{tree}}") == trees["staged"] for ref in refs(redo))


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_a_runner_stop_at_any_call_of_a_discard_loses_nothing_and_never_launches_on_a_dirty_tree(
        tmp_path, subtests, scenario, variant):
    with fresh_recovery(tmp_path / "dry-run") as (redo, fault, patch):
        calls = measure_discard_calls(redo, fault, patch, scenario, variant)
    for stop, label in enumerate(calls, start=1):
        stop_dir = tmp_path / f"stop-{stop}"
        with subtests.test(stop=stop, call=label):
            with fresh_recovery(stop_dir) as (redo, fault, patch):
                check_discard_stop(redo, fault, patch, scenario, variant, calls[:stop])
            shutil.rmtree(stop_dir)   # only a passed stop: a failure leaves the subtest before this line


def check_discard_stop(redo, fault, monkeypatch, scenario, variant, expected_calls):
    seen = _watch_handoffs(monkeypatch)
    original = []
    redo.script = SCENARIOS[scenario](redo, original=original, staged_then_changed=variant != "plain")
    fault.at = len(expected_calls)
    tick_stopped(redo)
    assert fault.calls == expected_calls
    fault.at = None
    runs = json.loads(record_path(redo).read_text()) if record_path(redo).is_file() else []
    unfinished = [run for run in runs if run.get("state") == "in-progress"]
    owner = len(original) - 1   # the run whose discard was running (its edits are the last ones)
    wt = Path(redo.env["WT_ROOT"], "agent-300")   # a stop before the first launch has run nothing yet
    # (a) after the stop, and again after the next tick: the run's two trees, in the worktree or in a backup
    if owner >= 0:
        assert holds(redo, wt, original[owner]), refs(redo)
    launches, launched = len(redo.runs), []

    def launch(cwd, output):
        launched.append(sh(cwd, "git", "status", "--porcelain", "--untracked-files=all"))
        return implements()(cwd, output)

    redo.script = [launch, launch]
    seen["events"].clear()
    redo.go()
    if owner >= 0:
        assert holds(redo, wt, original[owner]), refs(redo)
    assert set(launched) <= {""}, launched                                         # (c)
    if unfinished:                                                                 # (b)
        entry, = unfinished
        assert len(redo.runs) == launches and len(_reasons(seen)) == 1
        text = seen["notices"][-1][1]
        assert entry["log"] in text and redo.runs[owner]["log"] == entry["log"]
        planned = entry.get("ref")
        if planned and subprocess.run(["git", "-C", str(redo.repo), "rev-parse", "--verify", "-q", planned],
                                      capture_output=True).returncode == 0:
            assert f"saved in {planned}" in text
        else:
            assert "saved in refs/baton/backup" not in text
            if entry.get("clean"):
                assert "no uncommitted edits were found" in text
            else:
                now = "has uncommitted edits" if sh(wt, "git", "status", "--porcelain", "--untracked-files=all") \
                    else "is clean"
                assert f"no backup confirmed; the worktree {now}" in text, text


def test_a_file_staged_in_one_version_and_changed_on_disk_is_backed_up_in_both(redo):
    redo.script = [edits(redo.logs / "first-dev.jsonl", staged_then_changed=True), implements()]
    redo.go()
    ref, = refs(redo)
    name = sh(redo.runs[0]["cwd"], "git", "ls-files").split("\n")[0]
    assert sh(redo.repo, "git", "show", f"{ref}~1:{name}") == "staged version first"
    assert sh(redo.repo, "git", "show", f"{ref}:{name}") == "disk version first"
    patch = (redo.logs / "first-dev.uncommitted.patch").read_text()
    assert "+staged version first" in patch and "+disk version first" in patch


def test_an_edit_added_after_the_backup_stays_in_the_worktree_and_the_run_hands_off(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [edits(redo.logs / "first-dev.jsonl")]
    wt = Path(redo.env["WT_ROOT"], "agent-300")
    fault.on_label = {"git branch": (2, lambda: (wt / "foreign.txt").write_text("not the agent's\n"))}
    redo.go()
    assert (wt / "foreign.txt").read_text() == "not the agent's\n" and (wt / "half.txt").is_file()
    assert len(redo.runs) == 1 and _reasons(seen) == ["dev_run_failed"]
    assert "worktree changed after the backup" in seen["notices"][-1][1]


def test_an_edit_added_while_a_redo_waits_is_not_launched_on_and_is_kept(redo, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = SCENARIOS["deferred-redo"](redo)
    redo.go()
    wt = Path(redo.runs[0]["cwd"])
    assert len(redo.runs) == 2 and record_path(redo).is_file()
    (wt / "between-ticks.txt").write_text("someone's edit\n")
    redo.script = [implements()]
    seen["events"].clear()
    redo.go()
    assert len(redo.runs) == 2 and (wt / "between-ticks.txt").is_file()
    assert _reasons(seen) == ["dev_run_failed"] and "clean check failed" in seen["notices"][-1][1]


def stop_at(redo, fault, label, nth=1):
    fault.on_label = {label: (nth, lambda: (_ for _ in ()).throw(Stopped(label)))}
    tick_stopped(redo)
    fault.on_label = {}


def test_a_stop_after_the_reset_hands_off_naming_the_backup_that_exists(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [edits(redo.logs / "first-dev.jsonl")]
    stop_at(redo, fault, "write finish")
    entry, = json.loads(record_path(redo).read_text())
    assert entry["state"] == "in-progress" and entry["ref"].startswith(BACKUPS)
    wt = Path(redo.runs[0]["cwd"])
    assert sh(wt, "git", "status", "--porcelain") == ""
    redo.script = [implements()]
    redo.go()
    assert len(redo.runs) == 1 and f"saved in {entry['ref']}" in seen["notices"][-1][1]
    assert sh(redo.repo, "git", "rev-parse", "--verify", entry["ref"])


def test_a_stop_after_begin_on_a_run_with_no_edits_does_not_claim_edits(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [quiet(redo.logs / "first-dev.jsonl")]
    stop_at(redo, fault, "write finish")
    redo.script = [implements()]
    redo.go()
    text = seen["notices"][-1][1]
    assert len(redo.runs) == 1 and "no uncommitted edits were found" in text and "has uncommitted edits" not in text
    assert refs(redo) == []


def test_a_stop_before_the_backup_is_named_reports_no_backup_confirmed(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [edits(redo.logs / "first-dev.jsonl")]
    stop_at(redo, fault, "write note")
    redo.script = [implements()]
    redo.go()
    text = seen["notices"][-1][1]
    assert len(redo.runs) == 1 and "no backup confirmed" in text and "the worktree has uncommitted edits" in text


@pytest.fixture
def no_fresh_start(monkeypatch):
    def forbidden(*args):
        raise AssertionError("fresh_start ran before the recovery record was judged")
    monkeypatch.setattr(restart, "fresh_start", forbidden)


def test_an_unfinished_discard_hands_off_before_fresh_start_and_leaves_the_worktree(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [edits(redo.logs / "first-dev.jsonl")]
    stop_at(redo, fault, "write finish")
    wt = Path(redo.runs[0]["cwd"])
    monkeypatch.setattr(restart, "fresh_start", lambda *a: (_ for _ in ()).throw(AssertionError("fresh_start")))
    redo.script = [implements()]
    redo.go()
    assert len(redo.runs) == 1 and _reasons(seen) == ["dev_run_failed"] and wt.is_dir()


def test_an_unreadable_record_hands_off_naming_it_before_fresh_start(redo, monkeypatch, no_fresh_start):
    seen = _watch_handoffs(monkeypatch)
    record_path(redo).write_text("{not json")
    t, rc = redo.go()
    assert rc == 80 and not redo.runs and _reasons(seen) == ["dev_run_failed"]
    assert str(record_path(redo)) in seen["notices"][-1][1]
    assert not record_path(redo).exists() and record_path(redo).with_name(record_path(redo).name + ".unreadable").is_file()
    assert not Path(redo.env["WT_ROOT"], "agent-300").exists()


def test_an_invalid_record_is_not_read_as_empty(redo, monkeypatch, no_fresh_start):
    seen = _watch_handoffs(monkeypatch)
    record_path(redo).write_text(json.dumps([{"kind": 3}]))
    redo.go()
    assert not redo.runs and _reasons(seen) == ["dev_run_failed"]


def test_a_ref_that_git_cannot_encode_hands_off_as_unreadable(redo, monkeypatch, no_fresh_start):
    seen = _watch_handoffs(monkeypatch)
    path = record_path(redo)
    path.write_text(json.dumps([{"kind": "interrupted", "vendor": "codex", "log": "a", "state": "in-progress",
                                 "worktree": str(redo.repo), "branch": "main", "head": "h", "ref": "refs/x\ud800"}]))
    _, rc = redo.go()
    assert rc == 80 and not redo.runs and _reasons(seen) == ["dev_run_failed"]
    assert f"The interruption record {path} is unreadable" in seen["notices"][-1][1]
    assert not path.exists() and path.with_name(path.name + ".unreadable").is_file()


CORRUPT = {
    "not-json": b"garbage",
    "invalid-utf8": b"\xff\xfe[{",
    "unknown-state": json.dumps([{"kind": "interrupted", "vendor": "codex", "log": "a", "state": "bogus"}]).encode(),
    "numeric-worktree": json.dumps([{"kind": "interrupted", "vendor": "codex", "log": "a", "state": "in-progress",
                                     "worktree": 5, "branch": "b", "head": "h"}]).encode(),
    "null-state": json.dumps([{"kind": "interrupted", "vendor": "codex", "log": "a", "state": None}]).encode(),
    "nul-ref": json.dumps([{"kind": "interrupted", "vendor": "codex", "log": "a", "state": "in-progress",
                            "worktree": "w", "branch": "b", "head": "h", "ref": "refs/x\0y"}]).encode(),
    "nul-worktree": json.dumps([{"kind": "interrupted", "vendor": "codex", "log": "a", "state": "in-progress",
                                 "worktree": "w\0x", "branch": "b", "head": "h"}]).encode(),
    "unknown-kind": json.dumps([{"kind": "other", "vendor": "codex", "log": "a"}]).encode(),
}


@pytest.mark.parametrize("name", sorted(CORRUPT))
def test_every_corrupt_record_hands_off_before_worktree_setup(redo, monkeypatch, no_fresh_start, name):
    seen = _watch_handoffs(monkeypatch)
    record_path(redo).write_bytes(CORRUPT[name])
    t, rc = redo.go()
    assert rc == 80 and not redo.runs and _reasons(seen) == ["dev_run_failed"]
    assert str(record_path(redo)) in seen["notices"][-1][1]
    assert not Path(redo.env["WT_ROOT"], "agent-300").exists()


@pytest.mark.parametrize("name", sorted(CORRUPT))
def test_a_failed_handoff_leaves_an_unreadable_record_and_the_next_tick_hands_off_again(redo, monkeypatch, name):
    seen = _watch_handoffs(monkeypatch)
    real_stop = dev.stop
    monkeypatch.setattr(dev, "stop", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("runner stopped")))
    record_path(redo).write_bytes(CORRUPT[name])
    with contextlib.suppress(RuntimeError):
        redo.go()
    assert record_path(redo).read_bytes() == CORRUPT[name]
    monkeypatch.setattr(dev, "stop", real_stop)
    t, rc = redo.go()
    assert rc == 80 and _reasons(seen) == ["dev_run_failed"] and not redo.runs


def test_one_reading_of_the_pr_history_decides_the_handoff_and_the_removal(redo, monkeypatch):
    """The history changing between two reads cannot remove the recovery worktree."""
    head = closed_pr(redo)
    wt = wt_of(redo)
    record_path(redo).write_text(json.dumps([
        {"kind": "interrupted", "vendor": "codex", "model": "m", "log": "a.jsonl", "patch": "", "final": False}]))
    real, calls = tick_module.Tick.pr_history, []

    def history(self, issue):
        calls.append(issue)
        return [] if len(calls) == 1 else real(self, issue)   # the PR closes between the reads

    monkeypatch.setattr(tick_module.Tick, "pr_history", history)
    redo.make(*queue(redo)).run()
    assert len(calls) == 1 and wt.is_dir() and sh(wt, "git", "rev-parse", "HEAD") == head and refs(redo) == []


def test_a_backup_that_could_not_be_published_is_never_named_as_one(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [edits(redo.logs / "first-dev.jsonl")]
    fault.on_label = {"git update-ref": (1, lambda: (_ for _ in ()).throw(restart.Failed("git update-ref: injected")))}
    redo.go()
    assert refs(redo) == []
    text = seen["notices"][-1][1]
    assert len(redo.runs) == 1 and "no backup was confirmed" in text and "refs/baton/backup" not in text
    assert "no uncommitted edits" not in text


def test_an_unfinished_recovery_on_a_closed_pr_worktree_hands_off_before_fresh_start(redo, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    head = closed_pr(redo)
    wt = wt_of(redo)
    (wt / "half.txt").write_text("edit of the interrupted run\n")
    record_path(redo).write_text(json.dumps([
        {"kind": "interrupted", "vendor": "codex", "model": "m", "log": "a.jsonl", "patch": "", "final": False}]))
    monkeypatch.setattr(restart, "fresh_start", lambda *a: (_ for _ in ()).throw(AssertionError("fresh_start")))
    assert redo.make(*queue(redo)).run() in (0, 80)
    assert not redo.runs and wt.is_dir() and (wt / "half.txt").is_file()
    assert sh(wt, "git", "rev-parse", "HEAD") == head and refs(redo) == []
    assert _reasons(seen) == ["dev_run_failed"] and "closed PR" in seen["notices"][-1][1]


def test_an_interrupted_run_with_edits_ends_clean_with_a_backup_and_a_patch_and_the_redo_runs(redo):
    started = []

    def second(cwd, output):
        started.append(sh(cwd, "git", "status", "--porcelain"))
        return implements()(cwd, output)

    redo.script = [edits(redo.logs / "first-dev.jsonl"), second]
    t, rc = redo.go()
    assert rc == 80 and started == [""] and [r["vendor"] for r in redo.runs] == ["codex", "claude"]
    ref, = refs(redo)
    diff = sh(redo.repo, "git", "diff", "HEAD", ref)
    assert "half-done edit" in diff and "half.txt" in diff
    assert "half-done edit" in (redo.logs / "first-dev.uncommitted.patch").read_text()


def test_an_interrupted_run_without_edits_creates_no_backup_ref(redo):
    redo.script = [quiet(redo.logs / "first-dev.jsonl"), implements()]
    t, rc = redo.go()
    assert rc == 80 and len(redo.runs) == 2 and refs(redo) == []
    assert not (redo.logs / "first-dev.uncommitted.patch").exists()


def test_a_failed_export_does_not_fail_the_discard(redo):
    redo.script = [edits(redo.logs / "missing" / "first-dev.jsonl"), implements()]
    t, rc = redo.go()
    assert rc == 80 and len(redo.runs) == 2 and len(refs(redo)) == 1
    assert "the patch was not exported" in redo.log()


def test_a_failed_snapshot_after_the_edits_were_found_reports_no_backup_confirmed(redo, fault, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [edits(redo.logs / "first-dev.jsonl")]
    fault.on_label = {"git commit-tree": (1, lambda: (_ for _ in ()).throw(restart.Failed("git commit-tree: injected")))}
    redo.go()
    text = seen["notices"][-1][1]
    assert len(redo.runs) == 1 and refs(redo) == []
    assert "no backup was confirmed" in text and "no uncommitted edits" not in text


@pytest.mark.parametrize("after_publication", [False, True], ids=["before-publication", "after-publication"])
def test_dirty_submodule_edits_are_reported_as_unsaved(redo, fault, monkeypatch, tmp_path, after_publication):
    seen = _watch_handoffs(monkeypatch)
    lib = tmp_path / "lib"
    lib.mkdir()
    sh(lib, "git", "init", "-q")
    (lib / "a.txt").write_text("a\n")
    sh(lib, "git", "add", "-A")
    sh(lib, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "lib")

    def edit_submodule(cwd):
        Path(cwd, "sub/a.txt").write_text("edited inside the submodule\n")

    log = redo.logs / "first-dev.jsonl"

    def vendor(cwd, output):
        sh(cwd, "git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "sub")
        sh(cwd, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "sub")
        if after_publication:
            def edit_after_export():
                assert len(refs(redo)) == 1 and log.with_suffix(".uncommitted.patch").is_file()
                edit_submodule(cwd)

            fault.on_label = {"git branch": (2, edit_after_export)}
            Path(cwd, "half.txt").write_text("superproject edits\n")
        else:
            edit_submodule(cwd)
        return quiet(log)(cwd, output)

    redo.script = [vendor]
    _, rc = redo.go()
    text = seen["notices"][-1][1]
    assert rc == 80 and len(redo.runs) == 1 and _reasons(seen) == ["dev_run_failed"]
    wt = Path(redo.runs[0]["cwd"])
    assert (wt / "sub/a.txt").read_text() == "edited inside the submodule\n"
    assert "submodule sub" in text
    if after_publication:
        ref, = refs(redo)
        assert ref in text and str(log.with_suffix(".uncommitted.patch")) in text
        assert "backup covers the superproject only" in text and "submodule edits were not saved" in text
        assert "its uncommitted edits are saved" not in text
        assert (wt / "half.txt").is_file()
    else:
        assert refs(redo) == [] and "a backup cannot hold" in text
        assert "saved in" not in text and "no uncommitted edits" not in text
