"""#572: a Claude run that exits 0 ending `RESULT: blocked`/`failed` with non-guard permission denials
hands dev runs off and gives other roles the shared #315 denial retry. Driven through dispatch.dispatch with a fake `claude` CLI that
replays stream-json and records its prompts."""
import json
import sys

import pytest

from baton import claude_cli, dispatch
from baton.common import last_result
from test_agents import lines
from test_dispatch import runner  # noqa: F401  (fixture)

FAKE_CLAUDE = f"""#!{sys.executable}
import json, os, pathlib, sys
fake = pathlib.Path(os.environ["FAKE_DIR"])
args = sys.argv[1:]
if args == ["login", "status"]:
    sys.exit(0)
(fake / "calls").open("a").write("claude\\n")
(fake / "prompts.jsonl").open("a").write(json.dumps(args[args.index("-p") + 1]) + "\\n")
plans = json.loads((fake / "plans.json").read_text())
plan = plans.pop(0)
(fake / "plans.json").write_text(json.dumps(plans))
for name in plan.get("write", []):
    pathlib.Path(name).write_text("from the first run\\n")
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
    out = run(runner, role="fix")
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
    out = run(runner, role="fix")
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False and out["discarded"] is True
    assert not (wt / "stray.txt").exists()


@pytest.mark.parametrize("outcome", [BLOCKED, "RESULT: failed Bash denied"])
@pytest.mark.parametrize("guarded", [False, True])
def test_dev_tool_denials_keep_worktree_edits(runner, fake, outcome, guarded):
    denials = stream(outcome, [GUARD], guarded={"t2"}) if guarded else stream(outcome, [FORM])
    fake.plans(dict(stream=denials, write=["stray.txt"]))
    out = run(runner, recover_interrupt=True)
    assert len(fake.prompts()) == 1 and not out["denial_retried"] and not out["discarded"]
    assert not out["interrupted"] and "resume" not in out
    assert out["outcome"] == "RESULT: blocked tool permission denied. Worktree preserved."
    assert (runner.worktree / "stray.txt").read_text() == "from the first run\n"


def test_mixed_denials_retry_and_quote_only_the_form_denial(runner, fake):
    fake.plans(dict(stream=stream(BLOCKED, [GUARD, FORM], guarded={"t2"})), dict(stream=stream(READY)))
    out = run(runner, role="fix")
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
    out = run(runner, role="fix")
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
    out = run(runner, role="fix", attempt_spent=True)
    assert len(fake.prompts()) == 1 and out["denial_retried"] is False


def test_the_adapter_names_the_form_denials_and_discards_a_writable_run():
    text = stream(BLOCKED, [GUARD, FORM], guarded={"t2"})
    assert claude_cli.tool_denials(text, last_result(text)) == ["cd /w && cat x"]


def test_the_retry_note_holds_the_shell_rules_and_no_placeholder():
    note = dispatch.denial_retry_note(["rm x"])
    assert "Use one simple command per call" in note and "Treat any denial beginning with `baton guard:`" in note
    assert "{{" not in note and "- rm x" in note
