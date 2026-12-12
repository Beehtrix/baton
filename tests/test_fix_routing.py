"""The fix step: capability routing (#113) and the push to the PR's head branch (#304).

Split from tests/test_fix.py (#897); the shared fixtures and helpers stay there.
"""

import json
import os
from pathlib import Path
import re
import sys

import pytest

from baton import fix
from test_fix import (  # noqa: F401  (fixtures)
    BODY, COMPLETE, PR, _flaky_edits, advised_fix, env_ctx, fix_worktree, grok_plan, run, scratch_file, section, sh,
)


# --- stage 2 fix capability routing (#113) -------------------------------------------------

def test_adapters_declare_fix_capabilities():
    from baton import agents
    expected = {
        "claude": ("fix-prompt.md", "settings", False),
        "codex": ("codex-fix-prompt.md", "denied", False),
        "grok": ("grok-fix-prompt.md", "runner", True),
        "stub": ("stub-fix-prompt.md", "runner", True),
    }
    for vendor, (template, access, reply) in expected.items():
        adapter = agents.ADAPTERS[vendor]
        assert adapter.FIX_TEMPLATE == template
        assert adapter.GITHUB_ACCESS == access
        assert adapter.FIX_RESUMABLE_VIA_REPLY is reply


def _admit_stub_fixer(run, monkeypatch):
    from dataclasses import replace
    from baton import config, session
    from conftest import full_text
    from test_adapter_capabilities import with_stub

    path = Path(run.root, "stub-fix.toml")
    path.write_text(with_stub(full_text()))
    cfg = config.load(path, home=run.root / "home")
    cfg = replace(cfg, paths=replace(cfg.paths, self_dir=run.bin,
                                     state=Path(os.environ["STATE"]),
                                     logs=Path(os.environ["LOGS"]),
                                     ctx=Path(os.environ["CTX"])))
    sess = session.create(cfg, repo=cfg.repos[0])
    sess = replace(sess, dirs=replace(
        sess.dirs, state=Path(os.environ["STATE"]), logs=Path(os.environ["LOGS"]),
        ctx=Path(os.environ["CTX"]), scratch=scratch_file("")))

    def resolve(value=None):
        if isinstance(value, session.Session):
            return value
        return sess

    monkeypatch.setattr(session, "resolve", resolve)
    return sess


@pytest.mark.parametrize("fixer,template_line", [
    ("claude", "4. Write one reply to `REPLY` with the Write tool; do not post it."
               " The runner posts it. Include no `<!-- baton-` markers."),
    ("codex", "4. Write one reply to `REPLY`; do not post it."
              " The runner posts it. Include no `<!-- baton-` markers."),
    ("grok", "5. The runner posts your final message on the PR."
               " Put the checks section above the `TASK:`/`RESULT:` lines."),
    ("stub", "5. The runner posts your final message on the PR."
             " Put the checks section above the `TASK:`/`RESULT:` lines."),
])
def test_fix_templates_come_from_the_adapter(run, monkeypatch, fixer, template_line):
    _admit_stub_fixer(run, monkeypatch)
    reply = "## Must fix\nnone\n\n## Checks to verify\nnone\n\nRESULT: fixed\n"
    run.agent(grok_plan(reply) if fixer in ("grok", "stub") else {"file": reply})
    assert run.fix(fixer)["rc"] == 0
    prompt = run.prompts[0]
    output = str(scratch_file(f"fix-{PR}.md"))
    assert template_line.replace("REPLY", output) in prompt.splitlines()
    if fixer in ("grok", "stub"):
        assert f"pr-{PR}-body.md" in prompt
        assert not run.agent_calls[0][3]
    else:
        assert run.agent_calls[0][3] == output
        assert f"pr-{PR}-description.md" in prompt
        assert f"{output}.body" in prompt
    assert run.comments()[0].startswith(f"<!-- baton-fix by={fixer} model=unknown -->")


@pytest.mark.parametrize("fixer,ref,prefix", [("grok", "HEAD", "Grok "), ("claude", "HEAD", "")])
def test_verification_resume_uses_the_fixer_protocol_and_clears_grok_state(
    advised_fix, monkeypatch, gh, fixer, ref, prefix,
):
    from baton import recovery, session
    from baton.common import Deferred

    run = advised_fix
    state = Path(os.environ["STATE"])
    cursor_base = state / f"grok-fix-base-{PR}"
    grok_task = state / f"grok-fix-task-{PR}"
    reply = "## Checks to verify\nnone\n\nRESULT: fixed"
    original_base = run.remote_head()
    if fixer == "claude":
        request = BODY.replace("## Checks to verify\nnone", "## Checks to verify\n- /billing: grok badge")
        run.agent(grok_plan(reply, request=request))
        clock, _ = _flaky_edits(monkeypatch, fail_until=1_001)
        assert run.fix("grok")["rc"] == 75
        assert cursor_base.exists() and grok_task.exists()
        clock["now"] = 1_001  # GitHub is back; Grok's retry is still inside its budget

    run.verify_script("lint broke", "lint broke", "lint broke", "pass")
    run.advice = [{"action": "retry_step", "reason": "transient verification",
                   "evidence": ["Decision point: fix_verify_failed"]}]
    run.agent(grok_plan(reply) if fixer == "grok" else {"file": reply},
              {"commit": True}, {"commit": True})
    verify = fix.Runner.verify

    def defer_once(self, *args, **kwargs):
        if kwargs.get("repairs") == 0 and not defer_once.used:
            defer_once.used = True
            raise Deferred(fixer, "short block")
        return verify(self, *args, **kwargs)

    defer_once.used = False
    monkeypatch.setattr(fix.Runner, "verify", defer_once)
    assert run.fix(fixer)["rc"] == 75
    saved = recovery.load(session.resolve(os.environ), "419", PR)
    assert saved["reason"] == "fix_verify_failed"
    # The base survives the deferral: Grok's own file, or the owner record once Claude took over.
    assert (cursor_base.exists() if fixer == "grok"
            else _owner() == {"fixer": "claude", "base": original_base})

    pushes = []
    push = fix.Runner.push_with_retry

    def capture_push(self, pr, wt, push_ref, **kwargs):
        pushes.append((push_ref, kwargs["who"], kwargs["fixer"], kwargs["clear_cursor"]))
        return push(self, pr, wt, push_ref, **kwargs)

    monkeypatch.setattr(fix.Runner, "push_with_retry", capture_push)
    calls = list(run.agent_calls)
    assert run.fix(fixer)["rc"] == 0
    assert pushes == [(ref, prefix, fixer, fixer == "grok")] and run.pushed()
    assert not cursor_base.exists() and not grok_task.exists()
    assert run.agent_calls == calls


def test_stub_reply_fix_discards_a_pending_grok_request(run, monkeypatch, gh):
    _admit_stub_fixer(run, monkeypatch)
    request = BODY.replace("Disabled buttons.", "Grok's superseded description.")
    run.agent(grok_plan("## Checks to verify\n- /billing: grok badge\n\nRESULT: fixed", request=request))
    clock, _ = _flaky_edits(monkeypatch, fail_until=1_001)
    assert run.fix("grok")["rc"] == 75
    clock["now"] = 1_001  # GitHub is back, but Grok's retry (due +60s) is not yet due

    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed"))
    assert run.fix("stub")["rc"] == 0
    assert [call[0] for call in run.agent_calls] == ["grok", "stub"]
    assert section(run.body(), "What changed") == "Disabled buttons."
    assert section(run.body(), "Checks to verify") == "none"
    assert not (Path(env_ctx()) / f"pr-{PR}-body.md").exists()
    assert not (Path(os.environ["STATE"]) / f"grok-fix-task-{PR}").exists()

    feedback = "Round two: explain when the button becomes available."
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed"))
    assert run.fix("grok", feedback=feedback)["rc"] == 0
    assert [call[0] for call in run.agent_calls] == ["grok", "stub", "grok"]
    feedback_file = re.search(rf"`([^`]+/pr-{PR}-grok-fix-[^`]+\.md)`", run.prompts[-1])
    assert feedback_file and Path(feedback_file[1]).read_text().startswith(feedback + "\n")


def test_stub_fix_posts_its_marker_and_retries_a_description_update_without_a_cli_run(fix_worktree, monkeypatch, gh):
    run = fix_worktree
    _admit_stub_fixer(run, monkeypatch)
    replacement = "Buttons stay disabled until billing details are saved."
    request = BODY.replace("Disabled buttons.", replacement)
    reply = "Updated the description.\n\n## Checks to verify\nnone\n\nRESULT: fixed"
    calls = run.root / "stub-fix-calls"
    cli = run.root / "stubs" / "stub-agent"
    cli.write_text(f'''#!{sys.executable}
import json, re, sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("stub-agent 1")
    sys.exit(0)
with Path({str(calls)!r}).open("a") as log:
    log.write("stub-agent\\n")
destination = re.search(r"PR-description artifact `([^`]+)`", sys.argv[-1])[1]
Path(destination).write_text({request!r})
print(json.dumps({{"type": "result", "subtype": "success", "model": "stub-1", "result": {reply!r}}}))
''')
    cli.chmod(0o755)
    (cli.parent / "timeout").unlink()

    clock, _ = _flaky_edits(monkeypatch)
    assert run.fix("stub")["rc"] == 75
    assert replacement not in run.body()
    assert calls.read_text().splitlines() == ["stub-agent"]
    assert run.comments()[0].startswith("<!-- baton-fix by=stub model=stub-1 -->")

    clock["now"] = 1_060
    assert run.fix("stub")["rc"] == 0
    assert section(run.body(), "What changed") == replacement
    assert calls.read_text().splitlines() == ["stub-agent"]
    state = Path(os.environ["STATE"])
    assert (state / f"pr-{PR}-authors").read_text().split() == ["stub"]
    assert not (state / f"stub-fix-base-{PR}").exists()
    assert not (state / f"stub-fix-task-{PR}").exists()
    assert not (state / f"grok-fix-base-{PR}").exists()
    assert not (state / f"pr-{PR}-fix-owner").exists()


def _owner(pr=PR):
    path = Path(os.environ["STATE"]) / f"pr-{pr}-fix-owner"
    return json.loads(path.read_text()) if path.exists() else None


@pytest.mark.parametrize("fixer", ["grok", "stub"])
def test_a_pending_request_without_an_owner_record_dispatches_instead_of_resuming(run, monkeypatch, fixer):
    _admit_stub_fixer(run, monkeypatch)
    state = Path(os.environ["STATE"])
    (state / f"pr-body-base-{PR}").write_text(BODY)
    Path(os.environ["CTX"], f"pr-{PR}-body.md").write_text(BODY)
    (state / f"grok-fix-base-{PR}").write_text(run.remote_head() + "\n")
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed"))
    assert run.fix(fixer)["rc"] == 0
    assert [call[0] for call in run.agent_calls] == [fixer]
    assert (state / f"pr-{PR}-authors").read_text().split() == [fixer]


def test_a_deferred_reply_fix_records_its_owner_and_clears_it_on_success(run, monkeypatch):
    base = run.remote_head()
    request = BODY.replace("Disabled buttons.", "Grok's description.")
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", request=request))
    clock, _ = _flaky_edits(monkeypatch, fail_until=1_060)
    assert run.fix("grok")["rc"] == 75
    assert _owner() == {"fixer": "grok", "base": base}
    clock["now"] = 1_060
    assert run.fix("grok")["rc"] == 0
    assert len(run.agent_calls) == 1
    assert _owner() is None


def test_a_switched_fixer_verifies_and_pushes_the_earlier_commits_from_the_original_base(run, monkeypatch):
    _admit_stub_fixer(run, monkeypatch)
    state = Path(os.environ["STATE"])
    base = run.remote_head()
    request = BODY.replace("Disabled buttons.", "Grok's superseded description.")
    run.agent(grok_plan("## Checks to verify\n- /billing: grok badge\n\nRESULT: fixed", request=request))
    clock, _ = _flaky_edits(monkeypatch, fail_until=1_001)
    assert run.fix("grok")["rc"] == 75
    assert not run.pushed()
    clock["now"] = 1_001

    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", commit=False))
    assert run.fix("stub")["rc"] == 0
    assert [call[0] for call in run.agent_calls] == ["grok", "stub"]
    assert run.pushed() and run.remote_head() != base
    assert "Grok's superseded description." not in run.body()
    assert _owner() is None
    assert (state / f"pr-{PR}-authors").read_text().split() == ["grok", "stub"]
    contrib = (state / f"pr-{PR}-contrib").read_text().split("\n")
    assert any(row.startswith("grok ") for row in contrib)
    assert not (state / f"grok-fix-base-{PR}").exists() and not (state / f"stub-fix-base-{PR}").exists()
    assert not (state / f"grok-fix-task-{PR}").exists()


def test_a_fixer_switch_chain_keeps_the_original_base_and_reaches_an_artifact_fixer(run, monkeypatch):
    _admit_stub_fixer(run, monkeypatch)
    base = run.remote_head()
    request = BODY.replace("Disabled buttons.", "Grok's superseded description.")
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", request=request))
    clock, _ = _flaky_edits(monkeypatch, fail_until=2_000)
    assert run.fix("grok")["rc"] == 75
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", request=request, commit=False))
    assert run.fix("stub")["rc"] == 75
    assert _owner() == {"fixer": "stub", "base": base}
    assert not (Path(os.environ["STATE"]) / f"grok-fix-task-{PR}").exists()

    run.agent({"commit": False, "file": "## Must fix\nnone\n\n## Checks to verify\nnone\n\nRESULT: fixed\n"})
    assert run.fix("claude")["rc"] == 0
    assert [call[0] for call in run.agent_calls] == ["grok", "stub", "claude"]
    assert run.pushed() and run.remote_head() != base
    assert "Grok's superseded description." not in run.body()
    assert _owner() is None
    assert not (Path(os.environ["STATE"]) / f"stub-fix-base-{PR}").exists()


def test_a_stale_request_without_an_owner_record_is_cleared_on_a_fresh_dispatch(run, monkeypatch):
    _admit_stub_fixer(run, monkeypatch)
    state, ctx = Path(os.environ["STATE"]), Path(env_ctx())
    base = run.remote_head()
    (state / f"pr-body-base-{PR}").write_text(BODY + "\n")
    (ctx / f"pr-{PR}-body.md").write_text(BODY.replace("Disabled buttons.", "Legacy Grok text."))
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed"))
    assert run.fix("stub", head=base)["rc"] == 0
    assert run.pushed() and run.remote_head() != base
    assert [call[0] for call in run.agent_calls] == ["stub"]
    assert "Legacy Grok text." not in run.body()
    assert (state / f"pr-{PR}-authors").read_text().split() == ["stub"]


def _retry_files(reason):
    return list(Path(os.environ["STATE"]).glob(f"handoff-*-*{reason}.json"))


def test_a_switched_fixer_drops_the_former_producers_pending_task_write(run, monkeypatch):
    _admit_stub_fixer(run, monkeypatch)
    clock, _ = _flaky_edits(monkeypatch, fail_until=1_060)
    initial = BODY.replace("## Checks to verify\nnone", "## Checks to verify\n- /billing: badge")
    run.fake_gh.set(body=initial, headRefName="cursor/issue-419")
    run.agent(grok_plan("Agreed.\nTASK: complete\nRESULT: fixed", commit=False))
    assert run.fix("grok")["rc"] == 75
    assert _retry_files("fix_task_write_failed")

    clock["now"] = 1_060   # a same-fixer re-entry would now replay Grok's task write
    run.agent(grok_plan("## Checks to verify\n- /billing: badge\n\nRESULT: fixed"))
    assert run.fix("stub")["rc"] == 0
    assert [call[0] for call in run.agent_calls] == ["grok", "stub"]
    assert "completion=complete" not in run.body()
    assert not _retry_files("fix_task_write_failed")


def test_a_switched_fixer_drops_the_former_producers_pending_checks_refresh(run, monkeypatch):
    _admit_stub_fixer(run, monkeypatch)
    clock, _ = _flaky_edits(monkeypatch, fail_until=1_060)
    run.agent(grok_plan("## Checks to verify\n- /billing: brand colour\n\nRESULT: fixed", commit=False))
    assert run.fix("grok")["rc"] == 75
    assert _retry_files("fix_checks_refresh_failed")

    clock["now"] = 1_060
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed"))
    assert run.fix("stub")["rc"] == 0
    assert [call[0] for call in run.agent_calls] == ["grok", "stub"]
    assert "brand colour" not in run.body()
    assert not _retry_files("fix_checks_refresh_failed")
    assert not (Path(env_ctx()) / f"pr-{PR}-fix-checks.json").exists()


def test_a_switched_fixer_whose_verify_fails_then_retries_still_credits_the_earlier_producer(advised_fix, monkeypatch):
    run = advised_fix
    _admit_stub_fixer(run, monkeypatch)
    state = Path(os.environ["STATE"])
    request = BODY.replace("Disabled buttons.", "Grok's superseded description.")
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", request=request))
    clock, _ = _flaky_edits(monkeypatch, fail_until=1_001)
    assert run.fix("grok")["rc"] == 75
    clock["now"] = 1_001
    run.advice = [{"action": "retry_step", "reason": "flaky local check",
                   "evidence": ["Decision point: fix_verify_failed"]}]
    run.verify_script("lint broke", "lint broke", "lint broke", "pass")
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", commit=False),
              {"outcome": "RESULT: fixed", "commit": True},
              {"outcome": "RESULT: fixed", "commit": True})
    assert run.fix("stub")["rc"] == 0
    assert (state / f"pr-{PR}-authors").read_text().split() == ["grok", "stub"]
    contrib = (state / f"pr-{PR}-contrib").read_text().split("\n")
    assert any(row.startswith("grok ") for row in contrib)


def test_a_stub_fix_that_fails_a_task_write_leaves_no_reply_files(run, monkeypatch, gh):
    _admit_stub_fixer(run, monkeypatch)
    state = Path(os.environ["STATE"])
    initial = BODY.replace("## Checks to verify\nnone", "## Checks to verify\n- /billing: badge")
    gh.set(body=initial, headRefName="cursor/issue-419")
    run.agent(grok_plan("Agreed.\nTASK: complete\nRESULT: fixed", commit=False))
    gh.fail("edit-before-write")
    assert run.fix("stub")["rc"] == 1
    for name in (f"stub-fix-base-{PR}", f"stub-fix-task-{PR}", f"pr-{PR}-fix-owner", f"pr-body-base-{PR}"):
        assert not (state / name).exists(), name


def test_a_fixer_switch_over_a_pending_grok_request_applies_none_of_it_and_pushes_its_commits(run, monkeypatch):
    _admit_stub_fixer(run, monkeypatch)
    state, ctx = Path(os.environ["STATE"]), Path(env_ctx())
    base = run.remote_head()
    clock, _ = _flaky_edits(monkeypatch, fail_until=1_060)
    run.fake_gh.set(body=BODY)
    request = BODY.replace("Disabled buttons.", "Grok's superseded description.")
    run.agent(grok_plan("## Checks to verify\n- /billing: brand colour\nTASK: complete\nRESULT: fixed", request=request))
    assert run.fix("grok")["rc"] == 75
    assert run.pushed_new and run.remote_head() == base   # Grok's commit is local only
    # Pending Grok state with no deferred write to replay: request, baseline, task, checks, owner.
    for pending in _retry_files("fix_description_write_failed"):
        pending.unlink()
    assert (ctx / f"pr-{PR}-body.md").is_file() and (state / f"pr-body-base-{PR}").is_file()
    assert (state / f"grok-fix-task-{PR}").is_file() and (state / f"grok-fix-base-{PR}").is_file()
    assert _owner()["fixer"] == "grok"

    clock["now"] = 1_060   # a same-fixer re-entry would now apply Grok's description
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed", commit=False))
    assert run.fix("stub")["rc"] == 0
    assert [call[0] for call in run.agent_calls] == ["grok", "stub"]
    assert "Grok's superseded description." not in run.body() and "brand colour" not in run.body()
    assert "completion=complete" not in run.body()
    # Stub committed nothing, so the pushed head is Grok's earlier local commit.
    assert run.pushed() and run.remote_head() != base
    assert _owner() is None
    for name in (f"grok-fix-base-{PR}", f"grok-fix-task-{PR}", f"pr-body-base-{PR}"):
        assert not (state / name).exists(), name
    assert not (ctx / f"pr-{PR}-body.md").exists() and not (ctx / f"pr-{PR}-fix-checks.json").exists()


# --- fix push to PR headRefName, including detached worktrees (#304) --------------------------

def _detach_on_pr_branch(run, branch="cursor/issue-419"):
    """Seed origin with BRANCH at current HEAD, set PR headRefName, and detach the worktree."""
    sh(run.worktree, "git", "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    run.fake_gh.set(headRefName=branch)
    sh(run.worktree, "git", "checkout", "-q", "--detach")
    return branch


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_detached_worktree_verified_fix_pushes_to_pr_head_branch(run, fixer):
    branch = _detach_on_pr_branch(run)
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed") if fixer == "grok" else {})
    assert run.fix(fixer)["rc"] == 0 and not run.labelled()
    head = sh(run.worktree, "git", "rev-parse", "HEAD")
    assert sh(run.root / "origin.git", "git", "rev-parse", branch) == head
    if fixer == "grok":
        assert branch in run.prompts[0]


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_detached_worktree_partial_fix_pushes_then_hands_off_fix_run_failed(run, fixer):
    branch = _detach_on_pr_branch(run)
    run.agent({"outcome": "RESULT: failed ran out of time", "commit": True})
    assert run.fix(fixer)["rc"] == 1 and run.labelled()
    head = sh(run.worktree, "git", "rev-parse", "HEAD")
    assert sh(run.root / "origin.git", "git", "rev-parse", branch) == head
    log = run.runner_log()
    assert any("handoff fix_run_failed" in line for line in log)
    assert not any("handoff fix_push_failed" in line for line in log)


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_detached_worktree_needs_info_fix_with_commit_pushes_then_hands_off_fix_needs_info(run, fixer):
    branch = _detach_on_pr_branch(run)
    run.agent({"outcome": "RESULT: needs-info clarify spec", "commit": True})
    assert run.fix(fixer)["rc"] == 1 and run.labelled()
    head = sh(run.worktree, "git", "rev-parse", "HEAD")
    assert sh(run.root / "origin.git", "git", "rev-parse", branch) == head
    log = run.runner_log()
    assert any("handoff fix_needs_info" in line for line in log)
    assert not any("handoff fix_push_failed" in line for line in log)


def test_detached_worktree_non_fast_forward_push_is_rejected(run, monkeypatch):
    from baton import handoff
    branch = _detach_on_pr_branch(run)
    other = run.root / "other"
    sh(run.root, "git", "clone", "-q", str(run.root / "origin.git"), str(other))
    for k, v in (("user.name", "t"), ("user.email", "t@example.invalid")):
        sh(other, "git", "config", k, v)
    sh(other, "git", "checkout", "-q", branch)
    (other / "diverge.txt").write_text("diverge\n")
    sh(other, "git", "add", "-A")
    sh(other, "git", "commit", "-q", "-m", "diverge")
    sh(other, "git", "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    diverged = sh(run.root / "origin.git", "git", "rev-parse", branch)

    sent = []
    monkeypatch.setattr(handoff.notify, "notify", lambda title, text="": sent.append((title, text)))
    run.watch_pushes()
    run.agent({})
    assert run.fix("claude")["rc"] == 1 and run.labelled()
    assert len(run.push_attempts()) == 1
    assert sh(run.root / "origin.git", "git", "rev-parse", branch) == diverged
    assert any("handoff fix_push_failed" in line for line in run.runner_log())
    assert sent and "fast-forward" in sent[0][1]


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_unreadable_head_branch_hands_off_without_push_or_reply_agent(run, monkeypatch, fixer):
    branch = "cursor/issue-419"
    before = sh(run.root / "origin.git", "git", "rev-parse", branch)
    run.watch_pushes()
    real_view = fix.pr_helpers.view
    monkeypatch.setattr(fix.pr_helpers, "view", lambda pr, fields: None if fields == "headRefName" else real_view(pr, fields))
    run.agent(grok_plan("## Checks to verify\nnone\n\nRESULT: fixed") if fixer == "grok" else {})
    assert run.fix(fixer)["rc"] == 1 and run.labelled()
    assert run.push_attempts() == []
    assert sh(run.root / "origin.git", "git", "rev-parse", branch) == before
    assert any("handoff fix_push_failed" in line for line in run.runner_log())
    if fixer == "grok":
        assert run.agent_calls == []


def test_worktree_on_wrong_branch_refuses_push_and_leaves_origin_unchanged(run):
    branch = "cursor/issue-419"
    sh(run.worktree, "git", "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    run.fake_gh.set(headRefName=branch)
    sh(run.worktree, "git", "checkout", "-q", "-b", "other/branch")
    sh(run.worktree, "git", "push", "-q", "origin", "HEAD:refs/heads/other/branch")
    before_head = sh(run.root / "origin.git", "git", "rev-parse", branch)
    before_other = sh(run.root / "origin.git", "git", "rev-parse", "other/branch")
    run.watch_pushes()

    run.agent({})
    assert run.fix("claude")["rc"] == 1 and run.labelled()
    assert run.push_attempts() == []
    assert sh(run.root / "origin.git", "git", "rev-parse", branch) == before_head
    assert sh(run.root / "origin.git", "git", "rev-parse", "other/branch") == before_other
    assert any("handoff fix_push_failed" in line for line in run.runner_log())


def test_replay_on_detached_worktree_whose_head_moved_hands_off_without_push(run, monkeypatch):
    from baton import common, handoff
    branch = _detach_on_pr_branch(run)
    before = sh(run.root / "origin.git", "git", "rev-parse", branch)
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    pushes = []

    def flaky(*args, **kwargs):
        pushes.append(clock["now"])
        return common.PushResult(False, transient=True, detail="connection refused")

    monkeypatch.setattr(fix, "push", flaky)
    run.agent({})
    assert run.fix("claude")["rc"] == 75 and not run.labelled()
    assert pushes == [1_000]

    # Replay must not re-read headRefName, and must hand off without pushing when HEAD moved.
    real_view = fix.pr_helpers.view
    head_reads = []

    def watch_view(pr, fields):
        if fields == "headRefName":
            head_reads.append(pr)
        return real_view(pr, fields)

    monkeypatch.setattr(fix.pr_helpers, "view", watch_view)
    (run.worktree / "extra.txt").write_text("moved\n")
    sh(run.worktree, "git", "add", "-A")
    sh(run.worktree, "git", "commit", "-q", "-m", "moved head")
    clock["now"] = 1_060
    assert run.fix("claude")["rc"] == 1 and run.labelled()
    assert head_reads == []
    assert pushes == [1_000]
    assert sh(run.root / "origin.git", "git", "rev-parse", branch) == before
    assert any("handoff fix_push_failed" in line for line in run.runner_log())


def test_replay_on_detached_worktree_succeeds_without_rereading_head_branch(run, monkeypatch):
    from baton import common, handoff
    branch = _detach_on_pr_branch(run)
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    pushes = []

    def flaky(*args, **kwargs):
        pushes.append(clock["now"])
        if clock["now"] == 1_000:
            return common.PushResult(False, transient=True, detail="connection refused")
        return common.push(*args, **kwargs)

    monkeypatch.setattr(fix, "push", flaky)
    run.agent({})
    assert run.fix("claude")["rc"] == 75 and not run.labelled()
    real_view = fix.pr_helpers.view
    monkeypatch.setattr(fix.pr_helpers, "view", lambda pr, fields: None if fields == "headRefName" else real_view(pr, fields))
    clock["now"] = 1_060
    assert run.fix("claude")["rc"] == 0 and not run.labelled()
    assert pushes == [1_000, 1_060]
    assert sh(run.root / "origin.git", "git", "rev-parse", branch) == sh(run.worktree, "git", "rev-parse", "HEAD")
