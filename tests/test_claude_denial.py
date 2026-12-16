"""#572: a Claude run that exits 0 ending `RESULT: blocked`/`failed` with non-guard permission denials
gets the shared #315 denial retry. Driven through dispatch.dispatch with a fake `claude` CLI that
replays stream-json and records its prompts."""
import json
from pathlib import Path
import sys

import pytest

from baton import claude_cli, dispatch, restart
from baton.common import RestoreFailed, last_result
from test_agents import lines
from test_discard import git
from test_dispatch import runner  # noqa: F401  (fixture)

FAKE_CLAUDE = f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys
fake = pathlib.Path(os.environ["FAKE_DIR"])
args = sys.argv[1:]
if args == ["login", "status"]:
    sys.exit(0)
(fake / "calls").open("a").write("claude\\n")
(fake / "args.json").write_text(json.dumps(args))
(fake / "prompts.jsonl").open("a").write(json.dumps(args[args.index("-p") + 1]) + "\\n")
plans = json.loads((fake / "plans.json").read_text())
plan = plans.pop(0)
(fake / "plans.json").write_text(json.dumps(plans))
if plan.get("branch"):
    subprocess.run(["git", "switch", "-qc", plan["branch"]], check=True)
for name in plan.get("write", []):
    pathlib.Path(name).write_text("from the first run\\n")
if plan.get("stage"):
    subprocess.run(["git", "add", "--", *plan["stage"]], check=True)
sys.stdout.write(plan["stream"])
sys.exit(plan.get("rc", 0))
"""

GUARD_REASON = "PreToolUse:Bash hook error: baton guard: no dumping the environment"


def stream(text, denials=(), guarded=()):
    """A Claude stream-json log: GUARDED tool_use ids come back as the hook's reason."""
    rows = [{"type": "system", "subtype": "init", "model": "claude-opus-5-5"}]
    for denial in denials:
        rows.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": denial["tool_use_id"], "name": denial["tool_name"],
             "input": denial["tool_input"]}]}})
        reason = GUARD_REASON if denial["tool_use_id"] in guarded else "Permission to use Bash has been denied."
        rows.append({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": denial["tool_use_id"], "is_error": True, "content": reason}]}})
    rows.append({"type": "result", "subtype": "success", "is_error": False, "result": text,
                 "total_cost_usd": 0.01, "usage": {"input_tokens": 2, "output_tokens": 4},
                 "permission_denials": list(denials)})
    return lines(*rows)


def denial(tool_use_id, command):
    return {"tool_name": "Bash", "tool_use_id": tool_use_id, "tool_input": {"command": command}}


FORM = denial("t1", "cd /w && cat x")
GUARD = denial("t2", "gh pr merge 9")
BLOCKED = "all stopped\nRESULT: blocked Bash denied"
READY = "done\nRESULT: ready"


@pytest.fixture
def fake(runner):  # noqa: F811
    root = runner.root / "fake"
    (root / "claude").write_text(FAKE_CLAUDE)

    class Fake:
        def plans(self, *plans):
            (root / "plans.json").write_text(json.dumps(list(plans)))

        def prompts(self):
            path = root / "prompts.jsonl"
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    return Fake()


def run(runner, role="dev", **options):
    return runner.run(vendor="claude", role=role, prompt="PROMPT", env={"MAX_MINUTES": "60"}, **options)


def test_a_blocked_run_with_a_form_denial_is_retried_once_with_the_shell_rules(runner, fake):
    wt = runner.worktree
    fake.plans(dict(stream=stream(BLOCKED, [FORM]), write=["stray.txt"]), dict(stream=stream(READY)))
    out = run(runner)
    prompts = fake.prompts()
    assert len(prompts) == 2 and out["outcome"] == "RESULT: ready"
    assert out["denial_retried"] is True and out["discarded"] is False
    assert "cd /w && cat x" in prompts[1] and "Quote paths containing parentheses" in prompts[1]
    assert "refused for its form" in prompts[1] and "`baton guard:`" in prompts[1] and "{{" not in prompts[1]
    assert "discarded" in prompts[1] and prompts[1].endswith("PROMPT")
    assert not (wt / "stray.txt").exists()
    assert any("denied action (untrusted): cd /w && cat x" in line for line in runner.runner_log())
    assert any("retry=denied" in line for line in runner.runner_log())


def test_the_first_result_of_a_discarded_run_that_cannot_retry_reports_discarded(runner, fake, monkeypatch):
    wt = runner.worktree
    fake.plans(dict(stream=stream(BLOCKED, [FORM]), write=["stray.txt"]))
    monkeypatch.setattr(dispatch, "DENIAL_RETRY_FLOOR_MINUTES", 10**6)   # no time left for a retry
    out = run(runner)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["discarded"] is True
    assert not (wt / "stray.txt").exists()


def test_guard_only_denials_hand_off_without_a_retry(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [GUARD], guarded={"t2"}), write=["stray.txt"]))
    out = run(runner)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["discarded"] is False
    assert out["outcome"].startswith("RESULT: blocked")
    assert (runner.worktree / "stray.txt").exists()


def test_mixed_denials_retry_and_quote_only_the_form_denial(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [GUARD, FORM], guarded={"t2"})), dict(stream=stream(READY)))
    out = run(runner)
    prompts = fake.prompts()
    assert len(prompts) == 2 and out["denial_retried"] is True
    assert "cd /w && cat x" in prompts[1] and "gh pr merge 9" not in prompts[1]


def test_a_too_large_run_with_a_form_denial_keeps_its_direct_handoff(runner, fake):
    fake.plans(dict(stream=stream("cut\nRESULT: too-large needs a deploy", [FORM]), write=["stray.txt"]))
    out = run(runner)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["discarded"] is False
    assert out["outcome"] == "RESULT: too-large needs a deploy"
    assert (runner.worktree / "stray.txt").exists()


def test_a_failed_exit_sets_no_denial(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [FORM]), rc=1))
    out = run(runner)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["discarded"] is False


def test_a_retry_that_is_blocked_again_has_no_third_attempt(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [FORM])), dict(stream=stream(BLOCKED, [FORM])),
               dict(stream=stream(READY)))
    out = run(runner)
    assert len(fake.prompts()) == 2 and out["denial_retried"] is True
    assert out["outcome"].startswith("RESULT: blocked")


def test_a_readonly_role_is_retried_without_a_discard(runner, fake):
    (runner.worktree / "kept.txt").write_text("here before the run\n")
    fake.plans(dict(stream=stream(BLOCKED, [FORM])), dict(stream=stream("ok\nREVIEW: pass")))
    out = run(runner, role="review")
    assert len(fake.prompts()) == 2 and out["denial_retried"] is True and out["discarded"] is False
    assert (runner.worktree / "kept.txt").exists()


def test_a_readonly_role_that_changed_the_worktree_is_not_retried(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [FORM]), write=["stray.txt"]), dict(stream=stream("ok\nREVIEW: pass")))
    out = run(runner, role="review")
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["status"] == "failure"
    assert "changed files in a read-only review: stray.txt" in out["outcome"]
    assert not (runner.worktree / "stray.txt").exists()


def test_a_run_of_a_spent_step_gets_no_retry(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [FORM])))
    out = run(runner, attempt_spent=True)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False


@pytest.fixture
def continuation(runner, fake, monkeypatch):
    wt = runner.worktree
    (wt / ".gitattributes").write_text("edit text eol=lf\n")
    (wt / ".gitignore").write_text("ignored.env\n")
    (wt / "edit").write_text("committed\n")
    git(wt, "add", ".")
    git(wt, "commit", "-m", "entry commit")
    (wt / "edit").write_text("staged\n")
    git(wt, "add", "edit")
    (wt / "edit").write_bytes(b"unstaged\r\n")
    (wt / "edit").chmod(0o751)
    (wt / "new\nfile").write_bytes(b"untracked\x00")
    (wt / "nested").mkdir(mode=0o750)
    for name in ("ignored.env", "nested/provisioned"):
        (wt / name).write_text("provisioned-value")
    restart.remember_provisioned(wt, ["ignored.env", "nested/provisioned"])
    fake.plans(dict(stream=stream(BLOCKED, [FORM]), write=["edit", "stray", "nested/stray"],
                    branch="worker", stage=["nested/provisioned"]))
    monkeypatch.setenv("FALLBACK_MODELS_CLAUDE", "sonnet")
    return wt


def test_spent_continuation_discards_only_its_own_edits(runner, fake, continuation, monkeypatch):
    wt = continuation
    head, branch = git(wt, "rev-parse", "HEAD"), git(wt, "symbolic-ref", "HEAD")
    index = (wt / ".git/index").read_bytes()
    capture = restart.capture_worktree

    def check_snapshot(*args):
        saved = capture(*args)
        assert "provisioned-value" not in repr(saved.files)
        assert not {"ignored.env", "nested/provisioned"} & saved.files.keys()
        return saved

    monkeypatch.setattr(restart, "capture_worktree", check_snapshot)
    out = run(runner, attempt_spent=True, preserve_worktree=True)
    assert out["discarded"] and not out["denial_retried"]
    assert len(fake.prompts()) == 1
    assert "--fallback-model" not in json.loads((runner.root / "fake/args.json").read_text())
    assert git(wt, "rev-parse", "HEAD") == head
    assert git(wt, "symbolic-ref", "HEAD") == branch
    assert (wt / ".git/index").read_bytes() == index
    assert git(wt, "show", ":edit") == "staged"
    assert (wt / "edit").read_bytes() == b"unstaged\r\n"
    assert (wt / "edit").stat().st_mode & 0o777 == 0o751
    assert (wt / "new\nfile").read_bytes() == b"untracked\x00"
    assert sorted(p.name for p in wt.iterdir()) == [
        ".git", ".gitattributes", ".gitignore", "edit", "ignored.env", "nested", "new\nfile"]
    assert [p.name for p in (wt / "nested").iterdir()] == ["provisioned"]
    assert (wt / "nested").stat().st_mode & 0o777 == 0o750
    for name in ("ignored.env", "nested/provisioned"):
        assert (wt / name).read_text() == "provisioned-value"
    assert "provisioned-value" not in "\n".join(runner.runner_log())
    assert "provisioned-value" not in Path(out["log"]).read_text()


@pytest.mark.parametrize("checkpoint", ["capture_worktree", "restore_worktree", "verify_worktree"])
def test_continuation_checkpoint_failure_is_terminal(runner, fake, continuation, monkeypatch, checkpoint):
    original = getattr(restart, checkpoint)

    def fail(*args):
        if checkpoint == "verify_worktree" and not fake.prompts():
            return original(*args)
        raise restart.Failed("injected checkpoint failure")

    monkeypatch.setattr(restart, checkpoint, fail)
    if checkpoint == "capture_worktree":
        out = run(runner, preserve_worktree=True)
        assert out["status"] == "failure" and "injected checkpoint failure" in out["outcome"]
        assert fake.prompts() == []
    else:
        with pytest.raises(RestoreFailed, match="injected checkpoint failure"):
            run(runner, preserve_worktree=True)
        assert len(fake.prompts()) == 1


def test_continuation_restores_path_type_and_cleans_using_entry_ignore_rules(runner, fake, continuation):
    wt = continuation
    directory = wt / "dir"
    directory.mkdir()
    (directory / "tracked").touch()
    (wt / ".gitignore").write_text("ignored.env\nworker.tmp\n")
    git(wt, "add", "dir", ".gitignore")
    git(wt, "commit", "-m", "track directory and ignore scratch")
    git(wt, "rm", "-r", "dir")
    directory.symlink_to("edit")
    (wt / ".gitignore").write_text("ignored.env\n")
    fake.plans(dict(stream=stream(BLOCKED, [FORM]), write=["worker.tmp"]))
    out = run(runner, attempt_spent=True, preserve_worktree=True)
    assert out["discarded"]
    assert directory.readlink() == Path("edit")
    assert not (wt / "worker.tmp").exists()


@pytest.mark.parametrize("state", ["operation", "bisect", "submodule", "tracked provisioned", "hardlink"])
def test_unsupported_continuation_never_launches(runner, fake, continuation, state):
    wt = continuation
    if state == "operation":
        (wt / ".git/MERGE_HEAD").write_text(git(wt, "rev-parse", "HEAD") + "\n")
    elif state == "bisect":
        git(wt, "bisect", "start")
    elif state == "submodule":
        git(wt, "update-index", "--add", "--cacheinfo", f"160000,{git(wt, 'rev-parse', 'HEAD')},sub")
        (wt / "sub").mkdir()
        (wt / "sub/dirty").touch()
    elif state == "tracked provisioned":
        git(wt, "add", "nested/provisioned")
    else:
        (wt / "hardlink").hardlink_to(wt / "edit")
    out = run(runner, preserve_worktree=True)
    assert out["status"] == "failure" and "capture" in out["outcome"]
    assert fake.prompts() == []


def test_continuation_refuses_a_subdirectory_as_worktree_root(runner, fake):
    subdirectory = runner.worktree / "subdir"
    subdirectory.mkdir()
    fake.plans(dict(stream=stream(READY)))
    out = dispatch.dispatch("claude", "dev", "PROMPT", "t", subdirectory, env=runner.env,
                            preserve_worktree=True)
    assert out["status"] == "failure" and "worktree root" in out["outcome"]
    assert fake.prompts() == []


def test_the_adapter_names_the_form_denials_and_discards_a_writable_run():
    text = stream(BLOCKED, [GUARD, FORM], guarded={"t2"})
    assert claude_cli.form_denials(text, last_result(text)) == ["cd /w && cat x"]


def test_the_retry_note_holds_the_shell_rules_and_no_placeholder():
    note = dispatch.denial_retry_note(["rm x"])
    assert "Use one simple command per call" in note and "Treat any denial beginning with `baton guard:`" in note
    assert "{{" not in note and "- rm x" in note
