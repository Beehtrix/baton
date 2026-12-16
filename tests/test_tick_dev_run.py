"""The tick's dev run: opening the PR, redoing an interrupted run, and resuming.

Split from tests/test_tick.py (#897); the shared fixtures and helpers stay there.
"""

import contextlib
import fcntl
import json
import re
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from baton import agents, codex_cli, dev, fix, handoff, spec, tick
from baton import common
from baton.common import Deferred
import test_tick
from conftest import fake_agent_run, sh
from test_tick import (  # noqa: F401  (fixtures)
    DONE, REAL_VERIFY, STOP_QUOTE, _reasons, _watch_handoffs, advance_main, advised_dev, assert_dev_base,
    assert_quote_defanged, body_of, ctx, devrun, env, implements, interrupted_run, issue, re_context,
    ready_for_human, redo, stuck_records,
)


def test_dev_restore_failure_closes_the_launch_and_hands_off_once(devrun, failed_restore, monkeypatch):
    monkeypatch.setattr(dev.dispatch, "dispatch", devrun.real_dispatch)
    record = devrun.path("dev-interrupted-300.json")
    labels = [{"name": "ready-for-agent"}]
    candidate = {"number": 300, "author": {"login": "owner"}, "labels": labels, "blockedBy": []}
    devrun.gh.answers["issue list"] = lambda args: [candidate] if "ready-for-agent" in args else []
    devrun.gh.answers["pr list"] = lambda args: "" if "--jq" in args else []
    devrun.gh.answers["issue view"].update(state="OPEN", labels=labels, blockedBy={"nodes": [], "totalCount": 0})
    devrun.gh.answers["api repos/owner/app/issues/300/comments"] = "[[]]"
    monkeypatch.setattr(tick.Tick, "owner_ready", lambda self, issue: True)
    seen = _watch_handoffs(monkeypatch)
    calls = []

    def run(req, real):
        calls.append(req.role)
        assert record.exists()
        implements()(req.cwd, devrun.body)
        failed_restore.armed = True
        return agents.RunResult(status="success", rc=0, outcome="RESULT: ready", reply="",
                                usage="", log=str(req.log), cooldown_until=None, model="m", summary="", killed=False)

    def edit(args):
        if "ready-for-human" in args:
            assert not record.exists()
            labels[:] = [{"name": "ready-for-human"}]
        return ""

    fake_agent_run(monkeypatch, run)
    devrun.gh.answers["issue edit"] = edit
    devrun.make("300").run()
    assert failed_restore.detected and not failed_restore.git
    assert _reasons(seen) == ["run_restore_failed"]
    comment, = devrun.gh.ran("issue", "comment", "300")
    assert failed_restore.check in body_of(comment)
    assert not devrun.path("dev-attempts-300.json").exists()
    assert not devrun.gh.ran("pr", "create") and calls == ["dev"]
    writes = [c for c in devrun.gh.calls if c[:2] in (["issue", "edit"], ["issue", "comment"])]
    notices = seen["notices"].copy()
    failed_restore.detected = False
    devrun.make().run()
    assert [c for c in devrun.gh.calls if c[:2] in (["issue", "edit"], ["issue", "comment"])] == writes
    assert seen["notices"] == notices and calls == ["dev"]


def test_the_dev_run_opens_a_pr_and_starts_the_review(devrun, monkeypatch):
    original_replace = Path.replace

    def separate_tmp(self, target):
        # A file from /tmp moving into CTX; on Linux pytest's own tmp_path (and CTX) is under /tmp too.
        ctx = devrun.env["CTX"]
        if str(self).startswith("/tmp/") and not str(self).startswith(ctx) and str(target).startswith(ctx):
            raise OSError(18, "Invalid cross-device link")
        return original_replace(self, target)
    monkeypatch.setattr(Path, "replace", separate_tmp)
    devrun.script = [implements(fence=True)]
    t, rc = devrun.go()
    assert rc == 80
    run, = devrun.runs
    assert run["vendor"] == "codex" and run["role"] == "dev" and run["tag"] == "issue-300-dev"
    assert run["env"].runtime.shots_dir == str(Path(devrun.env["CTX"]) / "issue-300-shots")
    assert run["output"] == str(devrun.body) and f"`{devrun.body}`" in run["prompt"]   # the same string: Codex rewrites it
    assert "the plan" in Path(re_context(run["prompt"])).read_text()
    create, = devrun.gh.ran("pr", "create")
    assert create[create.index("--title") + 1] == "Add the thing" and create[create.index("--head") + 1] == "agent/issue-300"
    assert "Closes #300" in create[create.index("--body") + 1]
    (args, kw), = devrun.loops
    assert args[:2] == ("301", str(Path(devrun.env["WT_ROOT"], "agent-300"))) and kw == {"issue": "300"}
    assert "plan agreed on issue #300" in args[2] and "the codex agent" in args[2]
    assert devrun.gh.ran("issue", "edit", "300", "-R", "owner/app", "--add-label", "agent-wip")
    assert Path(devrun.env["STATE"], "pr-301-authors").read_text() == "codex\n"
    assert Path(devrun.env["STATE"], "pr-301-author-models").read_text() == "codex gpt-x\n"
    assert Path(devrun.env["STATE"], "pr-301-contrib").read_text().startswith("codex ")
    assert not devrun.body.exists() and (Path(devrun.env["CTX"]) / "pr-301-shots").is_dir()
    assert "#300 started (codex)" in devrun.log() and "#300: codex opened PR #301, reviewing" in devrun.log()
    # the branch is on origin
    assert "agent/issue-300" in sh(devrun.repo, "git", "ls-remote", "--heads", "origin")


def test_dev_resumes_the_interrupted_codex_session_and_opens_the_pr(devrun, monkeypatch, tmp_path):
    monkeypatch.setattr(dev.dispatch, "dispatch", devrun.real_dispatch)
    monkeypatch.setattr(codex_cli, "preflight", lambda *_: None)
    monkeypatch.setattr(handoff, "DELAYS", (0, 300))
    session_id = "88d4584c-1dfa-48c0-abfe-b38f73f927da"
    codex_home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    rollout = codex_home / "sessions" / f"rollout-test-{session_id}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(json.dumps({"type": "turn_context", "payload": {"model": "gpt-pinned"}}) + "\n")
    commands = []
    artifact = None

    def codex(cmd, log, minutes, env, cwd=None):
        nonlocal artifact
        commands.append(cmd)
        wt = Path(cwd or cmd[cmd.index("-C") + 1])
        log.write_text(json.dumps({"type": "thread.started", "thread_id": session_id}) + "\n")
        if len(commands) == 1:
            path = re.search(r"`([^\s`]+/\.baton-codex-[^/`]+/dev-300.pr.md)`", cmd[-1])
            artifact = Path(path.group(1))
            (wt / "partial.txt").write_text("work left by the first invocation\n")
            return 1
        assert "resume" in cmd and session_id in cmd
        assert cmd[cmd.index("-m") + 1] == "gpt-pinned"
        assert (wt / "partial.txt").read_text() == "work left by the first invocation\n"
        implements()(wt, artifact)
        Path(cmd[cmd.index("--output-last-message") + 1]).write_text("RESULT: ready\n")
        return 0

    monkeypatch.setattr(codex_cli, "run_cli", codex)
    _, rc = devrun.go()
    assert rc == 80
    assert len(commands) == 2
    assert devrun.gh.ran("pr", "create")
    assert not artifact.parent.exists()


def codex_dev(devrun, monkeypatch, last, artifact_text=None):
    """A Codex dev run through the real dispatch: it commits, writes ARTIFACT_TEXT as the PR description and ends with LAST."""
    monkeypatch.setattr(dev.dispatch, "dispatch", devrun.real_dispatch)
    monkeypatch.setattr(codex_cli, "preflight", lambda *_: None)

    def codex(cmd, log, minutes, env, cwd=None):
        wt = Path(cmd[cmd.index("-C") + 1])
        log.write_text(json.dumps({"type": "thread.started", "thread_id": "t-1"}) + "\n")
        if artifact_text is not None:
            path = re.search(r"`([^\s`]+/\.baton-codex-[^/`]+/dev-300.pr.md)`", cmd[-1])
            implements(text=artifact_text)(wt, path.group(1))
        Path(cmd[cmd.index("--output-last-message") + 1]).write_text(last)
        return 0

    monkeypatch.setattr(codex_cli, "run_cli", codex)
    return devrun.go()


def test_codex_dev_output_keeps_a_quoted_marker_defanged_in_the_pr(devrun, monkeypatch):
    prefix = common.MARKER_PREFIX
    quote = f"- [ ] open it; the page quotes `{prefix}task issue=1 completion=partial -->` inline"
    artifact = (f"Add the thing\n\nSummary\n\n## Checks to verify\n{quote}\n"
                f"{prefix}task issue=9 completion=partial -->\n\nCloses #300\n")
    codex_dev(devrun, monkeypatch, "RESULT: ready\n", artifact)
    create, = devrun.gh.ran("pr", "create")
    body = body_of(create)
    assert_quote_defanged(body, quote)
    assert body.count(prefix) == 1 and body.startswith(f"{prefix}task issue=300 completion=complete -->")


def test_codex_dev_stop_reply_keeps_a_quoted_marker_defanged(devrun, monkeypatch):
    codex_dev(devrun, monkeypatch, f"{STOP_QUOTE}\nRESULT: blocked no plan\n")
    comment, = devrun.gh.ran("issue", "comment", "300")
    body = body_of(comment)
    assert body.startswith(f"{common.MARKER_PREFIX}note by=codex model=unknown -->\ncodex stopped: ")
    assert_quote_defanged(body, STOP_QUOTE)


def test_an_interrupted_dev_run_is_discarded_and_redone_by_another_vendor(redo, monkeypatch):
    rows, started = [], []
    real_save = dev.save_opening
    monkeypatch.setattr(dev, "save_opening", lambda path, data: (
        rows.append([list(r) for r in data]) if "dev-attempts" in str(path) else None, real_save(path, data))[1])
    committing = implements()

    def second(cwd, output):
        started.append(sh(cwd, "git", "status", "--porcelain"))   # the redo starts on a clean tree
        return committing(cwd, output)

    redo.script = [interrupted_run(redo.logs / "first-dev.jsonl", commit=True), second]
    t, rc = redo.go()
    assert started == [""] and [row[0] for row in rows[-1]] == ["codex", "claude"]
    assert rc == 80
    assert [r["vendor"] for r in redo.runs] == ["codex", "claude"]
    assert redo.runs[1]["options"]["recovery"] == "redo" and redo.runs[1]["options"]["recover_interrupt"]
    assert redo.picks[-1] == ("codex",)
    patch = (redo.logs / "first-dev.uncommitted.patch").read_text()
    assert "half-done edit" in patch and "half.txt" in patch
    assert redo.gh.ran("pr", "create")
    assert not Path(redo.env["STATE"], "dev-interrupted-300.json").exists()
    assert "codex run interrupted" in redo.log() and "worktree reset" in redo.log()


def test_a_second_interruption_hands_off_naming_both_runs(redo, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    redo.script = [interrupted_run(redo.logs / "first-dev.jsonl"), interrupted_run(redo.logs / "second-dev.jsonl")]
    t, rc = redo.go()
    assert rc == 80 and _reasons(seen) == ["dev_run_failed"] and len(redo.runs) == 2
    text = seen["notices"][-1][1]
    assert "first-dev.jsonl" in text and "second-dev.jsonl" in text
    assert "first-dev.uncommitted.patch" in text and "second-dev.uncommitted.patch" in text
    assert (redo.logs / "second-dev.uncommitted.patch").is_file()
    assert sh(redo.runs[0]["cwd"], "git", "status", "--porcelain") == ""


def test_an_interrupted_run_with_no_other_vendor_hands_off_without_a_redo(redo, monkeypatch):
    monkeypatch.setattr(tick.Tick, "has_alternate", lambda self, role, cands, ineligible, env=None: False)
    seen = _watch_handoffs(monkeypatch)
    redo.script = [interrupted_run(redo.logs / "first-dev.jsonl")]
    t, rc = redo.go()
    assert rc == 80 and _reasons(seen) == ["dev_run_failed"] and len(redo.runs) == 1 and len(redo.picks) == 1
    assert "first-dev.uncommitted.patch" in seen["notices"][-1][1] and "no other vendor" in seen["notices"][-1][1]
    assert not redo.gh.ran("issue", "comment")


def test_a_deferred_redo_resumes_on_a_clean_tree_with_the_first_vendor_still_ineligible(redo, monkeypatch):
    deferred = []

    def pick_vendor(self, role, mode, cands, **kwargs):
        redo.picks.append(kwargs.get("ineligible", ()))
        if kwargs.get("ineligible") and not deferred:
            deferred.append(1)
            raise Deferred("pool", "claude is busy")
        return "claude" if kwargs.get("ineligible") else "codex"

    monkeypatch.setattr(tick.Tick, "pick_vendor", pick_vendor)
    redo.script = [interrupted_run(redo.logs / "first-dev.jsonl")]
    redo.go()
    assert len(redo.runs) == 1 and (redo.logs / "first-dev.uncommitted.patch").is_file()
    assert Path(redo.env["STATE"], "dev-interrupted-300.json").is_file()
    redo.script = [implements()]
    t, rc = redo.go()
    assert rc == 80 and [r["vendor"] for r in redo.runs] == ["codex", "claude"]
    assert redo.runs[1]["options"]["recovery"] == "redo" and redo.picks[-1] == ("codex",)


def test_an_interrupted_granted_retry_is_redone_by_the_alternate_while_its_vendor_is_unavailable(
        redo, advised_dev, monkeypatch):
    """A real saved grant: codex fails, the advisor grants codex a retry, the retry is interrupted
    without a commit and the alternate is busy. On the next tick codex is unavailable, and claude
    still redoes it: the saved interruption, not the grant's vendor, decides the redo (#476 review)."""
    from baton import recovery
    advised_dev.action = "retry_step"
    tick_no, picks = [1], []

    def pick_vendor(self, role, mode, cands, **kwargs):
        picks.append(kwargs.get("ineligible", ()))
        if kwargs.get("ineligible") and tick_no[0] == 1:
            raise Deferred("pool", "claude is busy")
        return "claude" if kwargs.get("ineligible") else "codex"

    def choose(env, role, current, mode, candidates, **kwargs):   # the grant's own vendor selection
        if tick_no[0] >= 2:
            raise Deferred("codex", "codex quota is spent")
        return "codex"

    monkeypatch.setattr(tick.Tick, "pick_vendor", pick_vendor)
    monkeypatch.setattr(recovery.pick, "choose", choose)
    redo.script = [lambda cwd, out: {**DONE, "outcome": "RESULT: failed boom", "reply": "x"},
                   interrupted_run(redo.logs / "retry-dev.jsonl")]
    assert redo.go()[1] == 75
    assert [r["vendor"] for r in redo.runs] == ["codex", "codex"] and len(advised_dev.advice_calls) == 1
    assert recovery.load(advised_dev.make().env, "300", "300")["state"] == "dispatched"
    assert Path(redo.env["STATE"], "dev-interrupted-300.json").is_file()
    tick_no[0] = 2
    def edits_and_defers(cwd, output):
        Path(cwd, "redo-edit.txt").write_text("alternate edit\n")
        return {**DONE, "rc": 75, "defer": "quota", "no_cli_started": False}

    redo.script = [edits_and_defers]
    assert redo.go()[1] == 75
    wt = Path(redo.runs[-1]["cwd"])
    assert not (wt / "redo-edit.txt").exists() and not sh(wt, "git", "status", "--porcelain")
    journal = dev.Interruptions(Path(redo.env["STATE"], "dev-interrupted-300.json"))
    assert "alternate edit" in Path(journal.runs[-1]["patch"]).read_text()
    assert recovery.load(advised_dev.make().env, "300", "300")["state"] == "dispatched"
    tick_no[0] = 3
    redo.script = [implements()]
    t, rc = redo.go()
    assert rc == 80 and [r["vendor"] for r in redo.runs] == ["codex", "codex", "claude", "claude"]
    assert all(r["options"]["recovery"] == "redo" for r in redo.runs[2:])
    assert picks[-2:] == [("codex",), ("codex",)]
    assert redo.gh.ran("pr", "create") and len(advised_dev.advice_calls) == 1


def test_a_failed_handoff_keeps_the_terminal_record_and_the_next_tick_hands_off_again(redo, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    real_stop = dev.stop

    def crashing_stop(*a, **k):   # the runner stops in the middle of the handoff
        raise RuntimeError("runner stopped")

    monkeypatch.setattr(dev, "stop", crashing_stop)
    redo.script = [interrupted_run(redo.logs / "first-dev.jsonl"), interrupted_run(redo.logs / "second-dev.jsonl")]
    with contextlib.suppress(RuntimeError):
        redo.go()
    record = Path(redo.env["STATE"], "dev-interrupted-300.json")
    assert len(redo.runs) == 2 and record.is_file()
    assert json.loads(record.read_text())[-1]["final"]
    monkeypatch.setattr(dev, "stop", real_stop)
    picks = len(redo.picks)
    t, rc = redo.go()
    assert rc == 80 and len(redo.runs) == 2 and len(redo.picks) == picks   # no third vendor
    assert "dev_run_failed" in _reasons(seen) and not record.exists()


def test_a_saved_terminal_recovery_hands_off_before_any_vendor_is_picked(redo, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    Path(redo.env["STATE"], "dev-interrupted-300.json").write_text(json.dumps([
        {"kind": "interrupted", "vendor": "codex", "model": "m", "log": "a.jsonl", "patch": "", "final": False},
        {"kind": "interrupted", "vendor": "claude", "model": "m", "log": "b.jsonl", "patch": "", "final": True}]))
    t, rc = redo.go()
    assert rc == 80 and _reasons(seen) == ["dev_run_failed"] and not redo.runs and not redo.picks
    assert not Path(redo.env["STATE"], "dev-interrupted-300.json").exists()


def test_a_saved_redo_with_no_alternate_left_hands_off(redo, monkeypatch):
    seen = _watch_handoffs(monkeypatch)
    monkeypatch.setattr(tick.Tick, "has_alternate", lambda self, role, cands, ineligible, env=None: False)
    Path(redo.env["STATE"], "dev-interrupted-300.json").write_text(json.dumps([
        {"kind": "interrupted", "vendor": "codex", "model": "m", "log": "a.jsonl", "patch": "", "final": False}]))
    t, rc = redo.go()
    assert rc == 80 and _reasons(seen) == ["dev_run_failed"] and not redo.runs and not redo.picks


def test_a_redo_that_defers_after_editing_is_archived_and_reset_first(redo):
    redo.script = [interrupted_run(redo.logs / "first-dev.jsonl"), interrupted_run(redo.logs / "redo-dev.jsonl", rc=75, status="quota")]
    redo.go()
    assert len(redo.runs) == 2 and (redo.logs / "redo-dev.uncommitted.patch").is_file()
    assert sh(redo.runs[0]["cwd"], "git", "status", "--porcelain") == ""
    assert Path(redo.env["STATE"], "dev-interrupted-300.json").is_file()


def test_a_redo_that_ends_with_its_own_result_clears_the_record(redo):
    redo.script = [interrupted_run(redo.logs / "first-dev.jsonl"),
                   lambda cwd, out: {**DONE, "outcome": "RESULT: failed boom", "reply": "x"}]
    redo.go()
    assert len(redo.runs) == 2 and not Path(redo.env["STATE"], "dev-interrupted-300.json").exists()


def test_the_dev_run_after_a_spec_loop_is_told_of_the_fetch_just_made(devrun, monkeypatch):
    plans, mains = [""], []
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: plans[0])

    def spec_loop(self, issue, session=None):
        plans[0] = "the agreed plan"
        mains.append(advance_main(devrun))   # only the fetch after the spec loop sees it
        return True

    monkeypatch.setattr(tick.Tick, "spec_loop", spec_loop)
    devrun.script = [implements()]
    devrun.go()
    run, = devrun.runs
    assert "do not run `git fetch`" in run["prompt"]
    assert f"Base facts: fetched just now, at `{mains[0]}`." in run["prompt"]
    assert_dev_base(devrun, mains[0], "fetched")


def test_the_dev_run_on_an_accepted_plan_names_the_ticks_fetch(devrun):
    main = sh(devrun.repo, "git", "rev-parse", "origin/main").strip()
    devrun.script = [implements()]
    devrun.go()
    run, = devrun.runs
    assert "do not run `git fetch`" in run["prompt"]
    assert f"Base facts: `origin/main` is `{main}`, fetched by the runner at the start of this tick." in run["prompt"]
    assert_dev_base(devrun, main, "tick")


def test_the_dev_body_is_published_under_the_new_checks_heading(devrun):
    check_lines = ["- Open the page  ", "- Open the map  "]
    devrun.script = [implements(body="Summary\n\nCloses #300\n\n## Manual checks\n" + "\n".join(check_lines) + "\n")]
    devrun.go()
    create, = devrun.gh.ran("pr", "create")
    body = create[create.index("--body") + 1]
    assert body.splitlines()[-3:] == ["## Checks to verify", *check_lines]
    assert "## Manual checks" not in body


def opened_body(devrun, monkeypatch, **outcome):
    """The body of the PR a dev run opens when its verify passes, setting OUTCOME on the runner."""
    def verify(self, *args):
        for name, value in outcome.items():
            setattr(self, name, value)
        return 0, "", 0
    monkeypatch.setattr(dev.fix.Runner, "verify", verify)
    devrun.script = [implements()]
    devrun.go()
    create, = devrun.gh.ran("pr", "create")
    return create[create.index("--body") + 1]


def test_the_gate_result_goes_in_the_pr_description(devrun, monkeypatch):
    body = opened_body(devrun, monkeypatch, gate_result="E2E gate passed: e2e/a.spec.ts --repeat-each=15 (15 passed)")
    assert "## E2E gate\nE2E gate passed: e2e/a.spec.ts --repeat-each=15 (15 passed), on " in body and "Closes #300" in body


def test_a_dev_verify_continued_past_base_failures_opens_the_pr_with_their_bug_entries(devrun, monkeypatch):
    from baton import baseline
    identity = ("e2e", "chromium", "e2e/a.spec.ts", "adds a card")
    error = {"type": "Error", "message": "expected 1 got 2", "site": "e2e/a.spec.ts:10"}
    comparison = baseline.Comparison(sha="f" * 40, outcomes={identity: (baseline.PREEXISTING, error)})
    body = opened_body(devrun, monkeypatch, confirmed=comparison)
    assert "- [bug] [" in body and "e2e/a.spec.ts › adds a card" in body and "f" * 40 in body
    assert [issue for _, issue in devrun.filed] == ["300"]   # the runner files it through the PR follow-up route


def test_a_confirmed_base_failure_is_redacted_before_it_reaches_the_pr(devrun, monkeypatch):
    from baton import advisor, baseline
    secret = "sk-live-0123456789abcdef"
    identity = ("e2e", "chromium", "e2e/a.spec.ts", "adds a card")
    error = {"type": "Error", "message": f"bad token {secret}", "site": "e2e/a.spec.ts:10"}
    monkeypatch.setattr(advisor, "redaction_values", lambda env: {secret})
    body = opened_body(devrun, monkeypatch, confirmed=baseline.Comparison(
        sha="f" * 40, outcomes={identity: (baseline.PREEXISTING, error)}))
    assert "bad token [redacted]" in body and secret not in body


def main_broken_dev(advised_dev, monkeypatch, *, over_cap=False):
    """A dev verify that stops main_broken. OVER_CAP appends more than REPLY_CAP of failure text."""
    from baton import advisor, baseline

    advised_dev.action = "retry_step"
    advised_dev.gh.answers["api repos/owner/app/issues/300/comments"] = "[[]]"
    identity = ("e2e", "chromium", "e2e/a.spec.ts", "adds a card")
    comparison = baseline.Comparison(sha="f" * 40, outcomes={identity: (baseline.FLAKY, None)})
    evidence = baseline.evidence(comparison)
    failure = evidence if not over_cap else f"{evidence}\n{'x' * (dev.REPLY_CAP + 1)}"
    calls, seen = [], _watch_handoffs(monkeypatch)
    advise = advisor.call_deepseek

    def advise_before_handoff(*args, **kwargs):
        assert not _reasons(seen)
        return advise(*args, **kwargs)

    def verify(self, *args, **kwargs):
        calls.append(kwargs)
        self.verify_outcome = {"disposition": "main_broken", "comparison": comparison}
        return 1, failure, 0

    monkeypatch.setattr(advisor, "call_deepseek", advise_before_handoff)
    monkeypatch.setattr(fix.Runner, "verify", verify)
    advised_dev.script = [implements()]
    tick, rc = advised_dev.go()
    return SimpleNamespace(tick=tick, rc=rc, seen=seen, comparison=comparison, calls=calls, evidence=evidence)


def test_main_broken_observes_the_comparison_before_handoff_without_a_retry_grant(advised_dev, monkeypatch):
    from baton import advisor

    run = main_broken_dev(advised_dev, monkeypatch)
    (snapshot, actions), = advised_dev.advice_calls
    assert tuple(actions) == ("handoff",)
    assert run.comparison.sha in snapshot and "passed once and failed once on the base" in snapshot
    assert run.rc == 80 and _reasons(run.seen) == ["main_broken"]
    assert len(run.calls) == 1 and not advised_dev.gh.ran("pr", "create") and not advised_dev.gh.ran("issue", "create")
    note = "No base-failure issue was filed: no confirmed issue number."
    posted = advised_dev.gh.ran("issue", "comment", "300")
    failure, record = posted   # the verification failure, then the advisor record
    assert run.comparison.sha in " ".join(failure) and note in " ".join(failure) and "Advisor" in body_of(record)
    notice = run.seen["notices"][-1][1]
    assert run.evidence in notice and note in notice
    decision, = [record for record in advisor.read_records(run.tick.env)
                 if record["kind"] == "decision" and record["point"] == "main_broken"]
    assert (decision["mode"], decision["executed"]) == ("observe", "handoff")
    assert not advisor.granted(run.tick.env, "main_broken", 300)


def test_a_long_verification_failure_keeps_the_base_issue_sentence_in_the_issue_comment(advised_dev, monkeypatch):
    run = main_broken_dev(advised_dev, monkeypatch, over_cap=True)
    note = "No base-failure issue was filed: no confirmed issue number."
    comment, record = advised_dev.gh.ran("issue", "comment", "300")
    assert "Advisor" in body_of(record)
    detail = body_of(comment).split("Nothing was pushed.\n\n", 1)[1]
    assert detail.endswith(note) and len(detail) <= dev.REPLY_CAP
    assert run.evidence in detail and "x" * dev.REPLY_CAP not in detail
    notice = run.seen["notices"][-1][1]
    assert run.evidence in notice and note in notice and "x" * dev.REPLY_CAP in notice


def remote_heads(devrun):
    return sh(devrun.repo, "git", "ls-remote", "--heads", "origin")


@pytest.mark.parametrize("body", ["Summary\n\nRefs #300", "Summary\n\nTask completion: partial"])
def test_a_partial_dev_description_gets_one_recovery_then_hands_off_without_a_push(advised_dev, monkeypatch, body):
    seen = _watch_handoffs(monkeypatch)
    advised_dev.script = [implements(body=body), implements(body=body, commit=False)]
    t, rc = advised_dev.go()
    assert rc == 80 and _reasons(seen) == ["dev_task_invalid"]
    assert len(advised_dev.runs) == 2 and len(advised_dev.advice_calls) == 2
    assert "a dev PR must be complete; answer RESULT: too-large" in advised_dev.runs[1]["prompt"]
    assert not advised_dev.gh.ran("pr", "create") and not advised_dev.gh.ran("pr", "edit")
    assert "agent/issue-300" not in remote_heads(advised_dev)


@pytest.mark.parametrize("commit", [False, True])
def test_too_large_hands_off_with_the_cut_and_no_recovery_run(devrun, monkeypatch, commit):
    seen = _watch_handoffs(monkeypatch)
    calls = []
    verify = lambda self, *args: (calls.append(args), (0, "", 0))[1]  # noqa: E731
    monkeypatch.setattr(dev.fix.Runner, "verify", verify)

    def too_large(cwd, out):
        if commit:
            implements()(cwd, out)
        return {**DONE, "outcome": "RESULT: too-large needs a deploy",
                "reply": "Cut after the migration.\nRESULT: too-large needs a deploy"}

    devrun.script = [too_large]
    t, rc = devrun.go()
    assert rc == 80 and _reasons(seen) == ["dev_too_large"] and not calls
    assert len(devrun.runs) == 1 and "agent/issue-300" not in remote_heads(devrun)
    note, = [c for c in devrun.gh.ran("issue", "comment") if "baton-note" in " ".join(c)]
    assert "too-large needs a deploy" in " ".join(note) and "Cut after the migration." in " ".join(note)
    assert not devrun.gh.ran("pr", "create")


def test_the_final_slice_of_a_merged_partial_runs_the_gate_and_closes_the_issue(devrun, monkeypatch):
    merged = {"number": 299, "title": "First slice", "body": "Did the schema", "state": "closed",
              "merged_at": "2026-01-01T00:00:00Z", "base": {"ref": "main"},
              "head": {"ref": "cursor/issue-300", "repo": {"full_name": "owner/app"}}}
    devrun.gh.answers["api repos/owner/app/pulls?state=all&head=owner:cursor/issue-300&per_page=100"] = [[merged]]
    gates = []
    monkeypatch.setattr(fix.Runner, "verify", REAL_VERIFY)
    monkeypatch.setattr(fix.Runner, "e2e_gate", lambda self, kind, number: gates.append((kind, number)) or "")
    real_run = fix.session.run_process
    monkeypatch.setattr(fix.session, "run_process", lambda cmd, *a, **k: subprocess.CompletedProcess(
        cmd, 0, "Verification passed\n", "") if Path(str(cmd[0])).name == "verify.sh" else real_run(cmd, *a, **k))
    devrun.script = [implements()]
    devrun.go()
    context = Path(re_context(devrun.runs[0]["prompt"])).read_text()
    assert "<completed-slices>" in context and "First slice" in context and "Did the schema" in context
    assert gates == [("issue", "300")]
    create, = devrun.gh.ran("pr", "create")
    assert "Closes #300" in body_of(create) and "completion=complete" in body_of(create)


def test_a_verified_repair_makes_the_model_unknown(devrun):
    devrun.script, devrun.verify = [implements()], (0, "", 1)
    devrun.go()
    assert Path(devrun.env["STATE"], "pr-301-author-models").read_text() == "codex unknown\n"


def test_pr_creation_interruption_resumes_without_rerunning_dev(devrun, monkeypatch):
    """The PR exists, but the process died before screenshots/authors/review were recorded."""
    devrun.script = [implements()]
    original = dev.finish_opening
    monkeypatch.setattr(dev, "finish_opening", lambda *a: (_ for _ in ()).throw(OSError("interrupted")))
    t, rc = devrun.go()
    assert rc == 1 and not devrun.loops
    path = dev.opening_path(t, "300")
    assert path.is_file() and json.loads(path.read_text())["pr"] == "301"
    wt = Path(devrun.env["WT_ROOT"], "agent-300")
    created, = devrun.gh.ran("pr", "create")
    devrun.gh.answers["pr view"] = {
        "state": "OPEN", "headRefName": "agent/issue-300", "headRefOid": sh(wt, "git", "rev-parse", "HEAD"),
        "baseRefName": "main", "isCrossRepository": False, "isDraft": False,
        "author": {"login": "owner"}, "body": created[created.index("--body") + 1], "labels": []}
    monkeypatch.setattr(dev, "finish_opening", original)
    assert devrun.make().pending_openings() == 0
    assert len(devrun.runs) == 1 and len(devrun.loops) == 1 and not path.exists()
    assert Path(devrun.env["STATE"], "pr-301-authors").read_text() == "codex\n"
    assert Path(devrun.env["STATE"], "pr-301-contrib").read_text().count("codex ") == 1


def test_lost_pr_create_response_finds_the_one_matching_pr(devrun, monkeypatch):
    devrun.script = [implements()]
    devrun.gh.fails.add("pr create")
    t, rc = devrun.go()
    assert rc == 1
    path = dev.opening_path(t, "300")
    assert json.loads(path.read_text())["pr"] == ""
    wt = Path(devrun.env["WT_ROOT"], "agent-300")
    devrun.gh.fails.remove("pr create")
    devrun.gh.answers["pr list"] = [{"number": 301}]
    devrun.gh.answers["pr view"] = {
        "state": "OPEN", "headRefName": "agent/issue-300", "headRefOid": sh(wt, "git", "rev-parse", "HEAD"),
        "baseRefName": "main", "isCrossRepository": False, "isDraft": False,
        "author": {"login": "owner"}, "body": "<!-- baton-task issue=300 completion=partial -->\nRefs #300",
        "labels": []}
    assert devrun.make().pending_openings() == 0
    assert not path.exists() and len(devrun.runs) == 1 and len(devrun.loops) == 1


def test_opening_recovery_rejects_mismatched_head(devrun, monkeypatch):
    devrun.script = [implements()]
    monkeypatch.setattr(dev, "finish_opening", lambda *a: (_ for _ in ()).throw(OSError("interrupted")))
    t, rc = devrun.go()
    assert rc == 1
    path = dev.opening_path(t, "300")
    devrun.gh.answers["pr view"] = {
        "state": "OPEN", "headRefName": "agent/issue-300", "headRefOid": "0" * 40,
        "baseRefName": "main", "isCrossRepository": False, "isDraft": False,
        "author": {"login": "owner"}, "body": "Refs #300", "labels": []}
    assert devrun.make().pending_openings() is None   # the tick goes on
    assert not path.exists() and len(stuck_records(devrun, "300")) == 1 and not devrun.loops
    assert ready_for_human(devrun, 300)


def test_opening_recovery_waits_for_the_repository_lock(devrun, monkeypatch):
    devrun.script = [implements()]
    monkeypatch.setattr(dev, "finish_opening", lambda *a: (_ for _ in ()).throw(OSError("interrupted")))
    t, rc = devrun.go()
    assert rc == 1
    lock = devrun.path("repos/owner/app/lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert devrun.make().run() == 0
    assert dev.opening_path(t, "300").exists() and not devrun.loops


def test_opening_finalization_does_not_repeat_contribution_record(devrun):
    devrun.script = [implements()]
    t, rc = devrun.go()
    assert rc == 80
    state = Path(devrun.env["STATE"])
    contrib = (state / "pr-301-contrib").read_text()
    intent = {"issue": "300", "pr": "301", "vendor": "codex", "model": "gpt-x",
              "wt": str(Path(devrun.env["WT_ROOT"], "agent-300")),
              "base": sh(devrun.repo, "git", "rev-parse", "origin/main")}
    (state / "review-pending-301").touch()
    path = dev.opening_path(t, "300")
    dev.save_opening(path, intent)
    assert dev.finish_opening(t, intent, path) == 0
    assert (state / "pr-301-contrib").read_text() == contrib
    assert not path.exists()


def test_a_resumed_worktree_says_so(devrun):
    devrun.script = [implements()]
    sh(devrun.repo, "git", "worktree", "add", "-q", "-B", "agent/issue-300", str(Path(devrun.env["WT_ROOT"], "agent-300")), "origin/main")
    devrun.go()
    assert "earlier work on this issue" in devrun.runs[0]["prompt"]


def test_a_legacy_grok_worktree_keeps_its_branch(devrun):
    devrun.script = [implements()]
    sh(devrun.repo, "git", "worktree", "add", "-q", "-B", "cursor/issue-300", str(Path(devrun.env["WT_ROOT"], "cursor-300")), "origin/main")
    devrun.go()
    assert "earlier work on this issue" in devrun.runs[0]["prompt"]
    create, = devrun.gh.ran("pr", "create")
    assert create[create.index("--head") + 1] == "cursor/issue-300"
    assert not Path(devrun.env["WT_ROOT"], "agent-300").exists()


def test_the_spec_runs_first_when_there_is_no_plan(devrun, monkeypatch):
    plans = iter(["", "the plan"])
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: next(plans))
    called = []
    monkeypatch.setattr(tick.Tick, "spec_loop", lambda self, n, session=None: called.append(n) or False)
    t, rc = devrun.go()
    assert rc == 80 and called == ["300"] and not devrun.runs   # the owner took over


def test_a_spec_loop_that_leaves_the_label_with_a_non_owner_actor_does_not_start_dev(devrun, monkeypatch):
    plans = [""]
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: plans[0])

    def spec_loop(self, issue, session=None):
        plans[0] = "the agreed plan"   # the App re-applied the label the owner removed: it is the latest actor
        return True

    monkeypatch.setattr(tick.Tick, "spec_loop", spec_loop)
    test_tick.label_history(devrun, 300, [test_tick.label_event(1, "owner"), test_tick.label_event(2, "owner", "unlabeled"),
                                          test_tick.label_event(3, "app/baton")])
    monkeypatch.setattr(tick.Tick, "child_authorized", lambda self, n: False)
    t, rc = devrun.go()
    assert rc == 80 and not devrun.runs


def test_an_accepted_spec_without_a_plan_comment_is_an_error(devrun, monkeypatch):
    monkeypatch.setattr(spec, "verdict_plan", lambda env, n, listed=None: "")
    monkeypatch.setattr(tick.Tick, "spec_loop", lambda self, n, session=None: True)
    t, rc = devrun.go()
    assert rc == 1 and "spec accepted but no plan comment found" in devrun.log()


@pytest.mark.parametrize("step, reason", [
    (lambda cwd, out: {**DONE, "outcome": "RESULT: blocked no plan", "reply": "stuck\nRESULT: blocked no plan"}, "blocked no plan"),
    (lambda cwd, out: {**DONE, "outcome": "RESULT: failed boom", "reply": "x"}, "RESULT: failed boom"),
    (implements(commit=False), "reported ready but made no commit"),
    (implements(commit=True, body="", title="").__class__ and (lambda cwd, out: (implements()(cwd, out), Path(out).unlink(), dict(DONE))[2]), "wrote no PR description"),
    (implements(title=" "), "has no title on its first line")])
def test_a_run_that_is_not_ready_goes_to_the_owner(devrun, step, reason):
    devrun.script = [step]
    t, rc = devrun.go()
    assert rc == 80 and not devrun.gh.ran("pr", "create")
    note, = [c for c in devrun.gh.ran("issue", "comment")]
    assert body_of(note).startswith("<!-- baton-note by=codex model=gpt-x -->\ncodex stopped: ") and reason in body_of(note)
    assert devrun.gh.ran("issue", "edit", "300", "-R", "owner/app", "--remove-label", "agent-wip", "--add-label", "ready-for-human")
    assert "#300: codex stopped" in devrun.log()
