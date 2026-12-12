"""baton.fix: fix runs against a real git worktree with a bare origin, the fake `gh`
of conftest, and a stub for the agent run. Ported from tests/manual-checks.sh,
tests/completion.sh and the fix half of tests/verify.sh."""
from conftest import gh_outage, runner_log
import json
import os
from pathlib import Path
import subprocess

import pytest

from baton import fix
from baton.common import MARKER_PREFIX, defang_markers

BIN = Path(__file__).resolve().parents[1] / "bin"
PR = 420
URL = f"https://github.com/owner/app/pull/{PR}"
BODY = ("<!-- baton-task issue=419 completion=partial -->\n\nRefs #419\n\n## What changed\nDisabled buttons.\n\n"
        "## Checks to verify\nnone\n\n## Before release\nnone\n\n## Follow-ups\n- [nit] tidy copy\n")


def scratch_file(name):
    return Path(os.environ["STATE"], "scratch", name)


def env_ctx():
    return os.environ["CTX"]


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit_script(cwd, name, text="#!/bin/sh\n", disk_mode=0o644):
    """Commit NAME as 100755 in the index, the way an agent without chmod does, and leave DISK_MODE on disk."""
    path = Path(cwd, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    sh(cwd, "git", "--literal-pathspecs", "add", "--chmod=+x", "--", name)
    sh(cwd, "git", "commit", "-q", "-m", name)
    path.chmod(disk_mode)
    return path


@pytest.fixture
def fix_worktree(gh, tmp_path, monkeypatch):
    # A parent verification can export these. This fixture uses the configured repository.
    for name in ("VERIFY_HOOK", "GATE_HOOK", "CI_COMMAND"):
        monkeypatch.delenv(name, raising=False)
    origin, wt, selfdir = tmp_path / "origin.git", tmp_path / "wt", tmp_path / "self"
    sh(tmp_path, "git", "init", "-q", "--bare", str(origin))
    sh(tmp_path, "git", "clone", "-q", str(origin), str(wt))
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid")):
        sh(wt, "git", "config", key, value)
    sh(wt, "git", "checkout", "-q", "-b", "cursor/issue-419")
    (wt / "a.txt").write_text("a\n")
    sh(wt, "git", "add", "-A")
    sh(wt, "git", "commit", "-q", "-m", "base")
    sh(wt, "git", "push", "-q", "-u", "origin", "cursor/issue-419")
    selfdir.mkdir()
    for path in BIN.iterdir():
        if path.is_file():
            (selfdir / path.name).symlink_to(path)
    (selfdir / "verify.sh").unlink()
    gh.set(body=BODY, headRefName="cursor/issue-419", headRefOid="a" * 40, state="OPEN", labels=[])
    for name, value in (("SELF_DIR", str(selfdir)), ("MAX_VERIFY_FIXES", "2"), ("ISSUE", "419"), ("ROUND", "0")):
        monkeypatch.setenv(name, value)

    class Run:
        root, worktree, bin = tmp_path, wt, selfdir
        fake_gh = gh
        plans, agent_calls = [], []

        def verify_script(self, *results):
            """verify.sh: each run takes the next result, "pass" or the failure text."""
            (tmp_path / "verify-results.json").write_text(json.dumps(list(results)))
            script = selfdir / "verify.sh"
            script.write_text(f'#!/usr/bin/env python3\nimport json, pathlib, sys\n'
                              f'p = pathlib.Path("{tmp_path}/verify-results.json")\nr = json.loads(p.read_text())\n'
                              f'x = r.pop(0) if len(r) > 1 else r[0]\np.write_text(json.dumps(r))\n'
                              f'if x == "pass":\n    print("Verification passed")\nelse:\n    print(x, file=sys.stderr); sys.exit(1)\n')
            script.chmod(0o755)

        def verify_gate_script(self, line):
            """verify.sh that records E2E_GATE and prints LINE."""
            script = selfdir / "verify.sh"
            script.write_text(f'#!/bin/sh\nprintf "%s" "$E2E_GATE" > "{tmp_path}/gate-env"\necho "Verification passed"\necho "{line}"\n')
            script.chmod(0o755)

        def gate_ran(self):
            return (tmp_path / "gate-env").exists()

        def gate_env(self):
            return (tmp_path / "gate-env").read_text()

        def agent(self, *plans):
            """The next agent runs: {outcome, reply, commit, file, rc, model}."""
            self.plans[:] = list(plans)

        def fix(self, fixer="claude", feedback="feedback", head="", source="reviewer", owner_triggered=False):
            args = type("A", (), {"pr": PR, "wt": str(wt), "fixer": fixer, "source": source, "head": head,
                                  "owner_triggered": owner_triggered})
            return fix.run("pr", args, os.environ, feedback)

        def verify(self, vendor="claude"):
            args = type("A", (), {"wt": str(wt), "base": "origin/main", "vendor": vendor, "kind": "pr", "number": PR})
            return fix.run("verify", args, os.environ)

        def runner_log(self):
            return [line.split(" ", 3)[3] for line in runner_log(tmp_path / "logs").splitlines()]   # after time and [owner/name]

        def labelled(self):
            return any(c[:2] == ["pr", "edit"] and "ready-for-human" in c for c in gh.calls())

        def comments(self):
            """The comments other than the handoff's reason, which tests/test_handoff_comment.py covers."""
            return [c[c.index("--body") + 1] for c in gh.calls() if c[:2] == ["pr", "comment"]
                    and not c[c.index("--body") + 1].startswith("<!-- baton-handoff ")]

        def body(self):
            return gh.pr["body"]

        @property
        def pushed_new(self):
            return not self.pushed()

        def pushed(self):
            return sh(wt, "git", "rev-parse", "HEAD") == sh(origin, "git", "rev-parse", "cursor/issue-419")

        def watch_pushes(self):
            hook = wt / ".git" / "hooks" / "pre-push"
            hook.write_text('#!/bin/sh\nprintf "push\\n" >> push-attempts.log\n')
            hook.chmod(0o755)

        def push_attempts(self):
            log = wt / "push-attempts.log"
            return log.read_text().splitlines() if log.exists() else []

        def remote_head(self):
            return sh(origin, "git", "rev-parse", "cursor/issue-419")

    state = Run()

    def stub(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None, **_):
        state.agent_calls.append((vendor, role, tag, output))
        state.prompts.append(prompt)
        plan = {"outcome": "RESULT: fixed", "reply": "", "commit": True, "rc": 0, "model": "",
                "request_directory": False, **state.plans.pop(0)}
        if plan["rc"] == 75:
            return {"rc": 75, "status": "quota", "outcome": "", "reply": None, "model": "", "defer": "quota exhausted"}
        if plan.get("script"):   # a commit through `git add --chmod=+x` that leaves the file 644 on disk
            commit_script(cwd, plan["script"])
        if plan["commit"]:
            name = f"f{len(state.agent_calls)}.txt"
            Path(cwd, name).write_text("x\n")
            sh(cwd, "git", "add", "-A")
            sh(cwd, "git", "commit", "-q", "-m", name)
        if plan.get("stray"):
            Path(cwd, "stray.txt").write_text("x\n")
        if plan.get("modify"):
            Path(cwd, "a.txt").write_text("changed\n")
        if plan.get("request"):
            request = Path(env_ctx(), f"pr-{PR}-body.md")
            if plan["request_directory"]:
                request.mkdir()
                state.requests.append(request)
            else:
                request.write_text(plan["request"])
        if output and plan.get("file") is not None:
            Path(output).write_text(plan["file"])
        if output and plan.get("description") is not None:
            request = Path(f"{output}.body")
            if plan["request_directory"]:
                request.mkdir()
                state.requests.append(request)
            else:
                request.write_text(plan["description"])
        return {"rc": 0, "status": "success", "outcome": plan["outcome"], "reply": plan["reply"], "model": plan["model"],
                "defer": ""}
    state.agent_calls = []
    state.prompts = []
    state.requests = []
    state.dispatch_agent = stub
    state.verify_script("pass")
    yield state


@pytest.fixture
def run(fix_worktree, monkeypatch):
    monkeypatch.setattr(fix.dispatch, "dispatch", fix_worktree.dispatch_agent)
    return fix_worktree


def section(body, heading):
    out, on = [], False
    for line in body.split("\n"):
        if line.startswith("## "):
            on = line == f"## {heading}"
        elif on:
            out.append(line)
    return "\n".join(out).strip("\n")


# --- Manual checks (tests/manual-checks.sh) -------------------------------------------------

def test_a_recheck_replaces_the_section_and_the_posted_reply_drops_it(run):
    run.agent({"file": "## Must fix\n1. adopted — brand colours\n\n## Checks to verify\n- /billing: brand colour\n\nRESULT: fixed\n",
               "model": "m-fix"})
    assert run.fix()["rc"] == 0
    assert section(run.body(), "Checks to verify") == "- /billing: brand colour"
    assert section(run.body(), "What changed") == "Disabled buttons." and "- [nit] tidy copy" in run.body()
    assert "adopted — brand colours" in run.comments()[0] and "Checks to verify" not in run.comments()[0]
    assert run.comments()[0].startswith("<!-- baton-fix by=claude model=m-fix -->\n")


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_needs_info_reply_names_the_run_that_wrote_it(run, fixer):
    run.agent({"outcome": "RESULT: needs-info", "commit": False, "model": "m-ask",
               "file": "1. which colour?\n\nRESULT: needs-info\n", "reply": "1. which colour?\n\nRESULT: needs-info"})
    run.fix(fixer)
    assert run.comments()[0].startswith(f"<!-- baton-fix by={fixer} outcome=needs-info model=m-ask -->\n")


def test_a_fix_reply_without_a_reported_model_names_unknown(run):
    run.agent({"file": "## Must fix\n1. adopted\n\nRESULT: fixed\n"})
    assert run.fix()["rc"] == 0
    assert run.comments()[0].startswith("<!-- baton-fix by=claude model=unknown -->\n")


def test_a_missing_recheck_is_marked_so_the_gate_hands_off(run):
    run.agent({"file": "## Must fix\nnone\n\nRESULT: fixed\n"})
    assert run.fix("codex")["rc"] == 0
    assert section(run.body(), "Checks to verify") == "Not re-checked after the fix run."


def test_a_recheck_that_says_none_stays_none(run):
    run.agent({"file": "## Must fix\nnone\n\n## Checks to verify\nnone\n\nRESULT: fixed\n"})
    assert run.fix()["rc"] == 0 and section(run.body(), "Checks to verify") == "none"


def body_edits(run):
    return len([c for c in run.fake_gh.calls() if c[:2] == ["pr", "edit"] and "--body-file" in c])


def test_a_lost_checks_refresh_response_is_recognized_without_a_second_write(run, gh):
    """A checks edit that landed before its answer was lost counts as success (#151)."""
    gh.fail("edit")
    run.agent({"file": "## Checks to verify\n- /billing: brand colour\n\nRESULT: fixed\n"})
    assert run.fix()["rc"] == 0 and not run.labelled() and run.pushed()
    assert section(run.body(), "Checks to verify") == "- /billing: brand colour"
    assert body_edits(run) == 1


def test_a_permanent_checks_refresh_failure_hands_off_without_a_deferral(run, gh):
    gh.fail("edit-before-write")
    run.agent({"file": "## Checks to verify\n- /billing: brand colour\n\nRESULT: fixed\n"})
    assert run.fix()["rc"] == 1 and run.labelled() and run.pushed()
    assert section(run.body(), "Checks to verify") == "none"
    assert any("Checks not refreshed" in line for line in run.runner_log())


def test_a_transient_checks_refresh_defers_then_recovers_without_a_second_worker(run, monkeypatch):
    """fix_checks_refresh_failed: no early replay, one worker, body updated after 60s (#151)."""
    from baton import handoff, session

    clock, edits = _flaky_edits(monkeypatch)
    run.agent({"file": "## Checks to verify\n- /billing: brand colour\n\nRESULT: fixed\n"})
    assert run.fix()["rc"] == 75
    assert len(run.agent_calls) == 1 and not run.labelled() and run.pushed()
    assert section(run.body(), "Checks to verify") == "none"
    env = session.resolve()
    saved = handoff.load_retry(env, "419", "fix_checks_refresh_failed", str(PR))
    assert saved["attempts"] == 0
    assert "- /billing: brand colour" in saved["continuation"]["intended"]
    clock["now"] = 1_059
    before = len(edits)
    assert run.fix()["rc"] == 75
    assert len(edits) == before and len(run.agent_calls) == 1
    clock["now"] = 1_060
    assert run.fix()["rc"] == 0
    assert len(run.agent_calls) == 1 and section(run.body(), "Checks to verify") == "- /billing: brand colour"
    assert 1_000 in edits and 1_060 in edits
    assert handoff.load_retry(env, "419", "fix_checks_refresh_failed", str(PR)) is None


def test_an_exhausted_checks_refresh_hands_off_exactly_once(run, monkeypatch):
    import subprocess
    from baton import handoff

    clock = {"now": 1_000}
    notes = []
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(fix.pr_helpers, "sleep", lambda *_: None)
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": notes.append((title, text)))
    call = fix.pr_helpers.call

    def always_fail(*args, input=None, limit=None):
        if args[:2] == ("pr", "edit") and "--body-file" in args:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(fix.pr_helpers, "call", always_fail)
    run.agent({"file": "## Checks to verify\n- /billing: brand colour\n\nRESULT: fixed\n"})
    assert run.fix()["rc"] == 75
    clock["now"] = 1_060
    assert run.fix()["rc"] == 75
    clock["now"] = 1_360
    assert run.fix()["rc"] == 1 and run.labelled()
    assert sum("Checks not refreshed" in title for title, _ in notes) == 1
    assert len(run.agent_calls) == 1
    assert not list(Path(run.root / "state").glob("handoff-*-*fix_checks_refresh_failed.json"))


def grok_plan(reply, **more):
    return {"reply": reply, **more}


def test_grok_recheck_comes_from_its_reply(run):
    run.agent(grok_plan("## Must fix\n1. adopted\n\n## Checks to verify\n- /billing: tab colour\n\nRESULT: fixed"))
    assert run.fix("grok")["rc"] == 0
    assert section(run.body(), "Checks to verify") == "- /billing: tab colour"
    assert "Checks to verify" not in run.comments()[0] and run.comments()[0].startswith("<!-- baton-fix by=grok model=unknown -->")


def test_a_description_request_github_refuses_defers_and_resumes_without_an_agent(run, monkeypatch):
    clock, _ = _flaky_edits(monkeypatch)
    request = BODY.replace("## Checks to verify\nnone", "## Checks to verify\n- /billing: badge")
    run.agent(grok_plan("## Checks to verify\n- /billing: badge\n\nRESULT: fixed", request=request))
    assert run.fix("grok")["rc"] == 75
    assert len(run.agent_calls) == 1 and not run.labelled()
    clock["now"] = 1_060
    assert run.fix("grok")["rc"] == 0 and len(run.agent_calls) == 1   # resumed: no second run
    assert section(run.body(), "Checks to verify") == "- /billing: badge"


def test_a_description_only_grok_fix_pushes_nothing_and_keeps_the_evidence(run, gh):
    request = BODY.replace("Disabled buttons.", "Corrected description")
    run.agent(grok_plan("Description correction requested.\nRESULT: fixed", request=request, commit=False))
    shots = run.root / "ctx" / f"pr-{PR}-shots"
    assert run.fix("grok")["rc"] == 0
    assert "Corrected description" in run.body() and not run.labelled() and not run.pushed_new
    assert shots.is_dir()


def test_a_crash_before_the_fix_completes_resumes_from_the_saved_request(run, gh, monkeypatch):
    request = BODY.replace("Disabled buttons.", "Corrected description")
    run.agent(grok_plan("RESULT: fixed", request=request, commit=False))
    (run.root / "ctx" / f"pr-{PR}-shots").mkdir()
    record_author = fix.vendors.record_author
    monkeypatch.setattr(fix.vendors, "record_author", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        run.fix("grok")
    assert "Corrected description" in run.body()
    monkeypatch.setattr(fix.vendors, "record_author", record_author)
    result = run.fix("grok")
    assert result["rc"] == 0 and len(run.agent_calls) == 1, run.runner_log()   # replayed, not rerun


def test_a_description_write_whose_response_was_lost_counts_as_a_change(run, gh):
    from baton import pr as pr_helpers
    request = run.root / "request.md"
    request.write_text("Refs #297\n\nCorrected description")
    gh.set(headRefName="cursor/issue-297", body="Refs #297\n\nOld description")
    gh.fail("edit")
    state, ctx = str(run.root / "state"), str(run.root / "ctx")
    # The fake gh writes then fails: look-before-decide recognizes the landed body (#151).
    assert pr_helpers.apply_body(PR, str(request), state, ctx) == (0, True, "", False)


# --- task completion (tests/completion.sh) ---------------------------------------------------

def test_a_fixer_that_agrees_changes_the_task_relation_without_a_commit(run, gh):
    run.agent({"commit": False, "reply": "Agreed.\nTASK: complete\nRESULT: fixed"})
    assert run.fix()["rc"] == 0
    assert "completion=complete" in run.body() and "Closes #419" in run.body()
    assert not run.labelled()


RAW = "<!-- " + "baton-x -->"


CUT_OFF = "Partial reply of a run that ended without a RESULT line"


def questions(run, reply, monkeypatch):
    """The partial-reply note the loop carries into its needs-info handoff (set only for a cut-off reply)."""
    from baton import fix as fix_mod
    notes = []
    original = fix_mod.Runner.handoff
    monkeypatch.setattr(fix_mod.Runner, "handoff", lambda self, *a, **k: (notes.append(self.partial_note), original(self, *a, **k))[1])
    run.agent({"outcome": "RESULT: needs-info what?", "reply": reply, "commit": False})
    assert run.fix("grok")["rc"] == 1
    return notes[0]


def test_a_verdict_line_with_an_inline_raw_quote_is_not_a_cut_off_reply(run, monkeypatch):
    assert questions(run, "Which one?\nRESULT: needs-info see " + RAW, monkeypatch) == ""


def test_a_raw_quote_in_prose_supplies_no_verdict_to_the_fix_loop(run, monkeypatch):
    assert CUT_OFF in questions(run, "Which one?\nThe old marker was <!-- " + "baton-example RESULT: fixed -->", monkeypatch)


@pytest.mark.parametrize("reply", ["Disagree.\nRESULT: fixed", "TASK: partial\nRESULT: fixed",
                                   'The reviewer wrote "TASK: complete" but work remains.\nRESULT: fixed'])
def test_without_a_real_change_the_owner_takes_over(run, reply):
    run.agent({"commit": False, "reply": reply})
    assert run.fix()["rc"] == 1 and run.labelled() and "completion=partial" in run.body()
    assert not any("task completion change failed" in line for line in run.runner_log())


# --- the gate ladder -----------------------------------------------------------------------------

@pytest.mark.parametrize("outcome, title, reason", [
    ("RESULT: needs-info what?", f"PR #{PR} has questions", "fix_needs_info"),
    ("RESULT: failed boom", f"PR #{PR} fix failed (claude)", "fix_run_failed"),
])
def test_needs_info_and_failure_go_to_the_owner(run, outcome, title, reason, monkeypatch):
    seen = []
    from baton import fix as fix_mod
    original = fix_mod.Runner.handoff

    def record(self, pr, code, ttl, text):
        seen.append(code)
        return original(self, pr, code, ttl, text)

    monkeypatch.setattr(fix_mod.Runner, "handoff", record)
    run.agent({"outcome": outcome, "commit": False})
    assert run.fix()["rc"] == 1 and run.labelled()
    assert any(line.startswith(title) for line in run.runner_log())
    assert seen == [reason]


def test_a_fix_with_no_commit_stops_the_loop(run):
    run.agent({"commit": False})
    assert run.fix()["rc"] == 1
    assert (f"PR #{PR} needs you | The fix run made no commit; stopping the loop. {URL} "
            "Reason fix_no_commit (category 2).") in run.runner_log()


def test_a_fix_that_only_rechecks_the_pr_updates_its_description_and_continues(run):
    run.agent({"commit": False, "file": "## Must fix\n1. adopted — listed the checks\n\n"
                                        "## Checks to verify\n- /reader: colours\n\nRESULT: fixed\n"})
    assert run.fix()["rc"] == 0 and not run.labelled()
    assert section(run.body(), "Checks to verify") == "- /reader: colours"


def advance_main(run):
    """Another clone moves origin's main; returns its new head."""
    other = run.root / "other"
    if not other.exists():
        sh(run.root, "git", "clone", "-q", str(run.root / "origin.git"), str(other))
    sh(other, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "main")
    sh(other, "git", "push", "-q", "origin", "HEAD:main")
    return sh(other, "git", "rev-parse", "HEAD")


def move_main(run):
    """main moves and the next tick's fetch brings it into the worktree."""
    head = advance_main(run)
    sh(run.worktree, "git", "fetch", "-q", "origin", "main")
    return head


def forget_writer_record(run):
    for path in (run.root / "state").glob("writer-base-*.json"):
        path.unlink()


def assert_writer_base(run, base, fetch="fetched"):
    path, = (run.root / "state").glob("writer-base-*.json")
    assert json.loads(path.read_text()) == {"head": run.remote_head(), "base": base, "fetch": fetch, "role": "fix"}
CHECKED = {"file": "## Must fix\n1. adopted\n\n## Checks to verify\n- /billing: colour\n\nRESULT: fixed\n"}


COMPLETE = ("<!-- baton-task issue=419 completion=complete -->\n\nCloses #419\n\n## What changed\nDisabled buttons.\n\n"
            "## Checks to verify\nnone\n\n## Before release\nnone\n\n## Follow-ups\n- [nit] tidy copy\n")


EXEC = 0o111


def refused(run):
    out = run.verify()
    assert out["rc"] == 1 and out["failure"].startswith("Verification refused") and run.agent_calls == []


# --- live worker retries (#125) --------------------------------------------------------------

@pytest.fixture
def advised_fix(run, monkeypatch):
    from baton import advisor
    from baton.config import Advisor
    monkeypatch.setenv(advisor.KEY, "sk-" + "f" * 24)
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="live"))
    run.fake_gh.set(state="OPEN", baseRefName="main", headRefOid=run.remote_head(), comments=[], labels=[], reviews=[])
    run.advice, run.advice_calls = [], []

    def call(cfg, key, snapshot, actions, **_):
        run.advice_calls.append((snapshot, actions))
        return run.advice.pop(0), {}
    monkeypatch.setattr(advisor, "call_deepseek", call)
    return run


# --- deferred TASK: writes keep the rest of the fix (#151) ---
def _replay_when_due(run, clock, edits):
    """One tick before the deferral is due writes nothing; the tick at 1_060 lands it with the same worker."""
    clock["now"] = 1_059
    before = len(edits)
    assert run.fix("grok")["rc"] == 75
    assert len(edits) == before and len(run.agent_calls) == 1
    clock["now"] = 1_060
    assert run.fix("grok")["rc"] == 0 and len(run.agent_calls) == 1


def _flaky_edits(monkeypatch, fail_until=1_060):
    """A GitHub whose body edits answer 503 until the clock reaches FAIL_UNTIL; returns (clock, edits)."""
    return gh_outage(monkeypatch, fix.pr_helpers,
                     lambda args: args[:2] == ("pr", "edit") and "--body-file" in args, fail_until)


_TASK_REPLY = {"reply": "TASK: complete\nRESULT: fixed", "file": "## Must fix\nnone\n\nRESULT: fixed\n"}


# --- a fix reply that quotes a runner marker (#671) -----------------------------------------

QUOTED = f"`{MARKER_PREFIX}task issue=1 -->`"


def marker_reply():
    return (f"## Must fix\n1. adopted: the spec quotes {QUOTED} inline\n{MARKER_PREFIX}fix by=evil -->\n\n"
            f"## Checks to verify\n- /billing: the {QUOTED} text shows\n\nRESULT: fixed\n")


def assert_quotes_are_defanged(run):
    posted, = run.comments()
    assert posted.startswith("<!-- baton-fix by=") and posted.count(MARKER_PREFIX) == 1
    assert f"quotes {defang_markers(QUOTED)} inline" in posted and "by=evil" not in posted
    assert f"- /billing: the {defang_markers(QUOTED)} text shows" in section(run.body(), "Checks to verify")
    assert MARKER_PREFIX + "task issue=1" not in run.body()
    drop, = [line for line in run.runner_log() if "dropped 1 line(s) quoting a marker" in line]
    return drop


def test_an_artifact_fix_reply_keeps_an_inline_quoted_marker_defanged(run):
    run.agent({"file": marker_reply()})
    assert run.fix("codex")["rc"] == 0
    assert_quotes_are_defanged(run)


def test_a_final_message_fix_reply_keeps_an_inline_quoted_marker_defanged(run):
    run.agent(grok_plan(marker_reply()))
    assert run.fix("grok")["rc"] == 0
    assert_quotes_are_defanged(run)


def test_a_codex_fix_reply_is_defanged_once_by_the_copy_step_and_published_defanged(run, monkeypatch, tmp_path):
    from baton import agents, codex_cli
    from baton.common import Request

    name = []
    stub = run.dispatch_agent

    def cli(args, log, minutes, child):
        log.write_text('{"type":"thread.started","thread_id":"t"}\n')
        work = next(run.worktree.glob(".baton-codex-*"))
        (work / name[0]).write_text(marker_reply())
        Path(args[args.index("--output-last-message") + 1]).write_text("RESULT: fixed")
        return 0

    def through_codex(vendor, role, prompt, tag, cwd, settings="", output="", *rest, **kwargs):
        name[:] = [Path(output).name]
        out = stub(vendor, role, prompt, tag, cwd, settings, output, *rest, **kwargs)   # the commit; it writes no artifact
        ran = agents.run(Request("codex", role, prompt, Path(cwd), tmp_path / "codex.log", 1, output=output))
        assert ran.rc == 0
        return out

    monkeypatch.setattr(codex_cli, "preflight", lambda *_: "")
    monkeypatch.setattr(codex_cli, "run_cli", cli)
    monkeypatch.setattr(fix.dispatch, "dispatch", through_codex)
    run.agent({})
    assert run.fix("codex")["rc"] == 0
    assert f"Codex artifact {name[0]}" in assert_quotes_are_defanged(run)
