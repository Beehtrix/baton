"""#435: dispatch tells an interrupted run (the CLI ended without a RESULT/SPEC line) from a
failed one, and a step's same-vendor second attempt is shared between the denial retry and
the recovery. Driven through the real dispatch.dispatch with a fake adapter."""
import json
import subprocess
import time

import pytest

from baton import agents, claude_cli, common
from test_dispatch import runner  # noqa: F401  (fixture)
from test_agents import CODEX_STREAM, FULL, claude_stream, grok_stream, env, lines, rollout  # noqa: F401


class Fake:
    """Delegates to a real adapter; run() plays back scripted Runs and records the requests."""

    def __init__(self, base, runs, fallback="", busy_rerun=None, work_started=False):
        self._base, self.runs, self.requests = base, list(runs), []
        self.fallback = fallback
        self.work = work_started
        if busy_rerun is not None:
            self.BUSY_RERUN = busy_rerun

    def __getattr__(self, name):
        return getattr(self._base, name)

    def configure(self, role, route, settings, env):
        model, minutes, suffix, options = self._base.configure(role, route, settings, env)
        if self.fallback:
            options = {**options, "fallback_models": self.fallback}
        return model, minutes, suffix, options

    def work_started(self, text):
        return self.work

    def run(self, req):
        self.requests.append(req)
        run, log = self.runs.pop(0)
        req.log.write_text(log)
        return run


def install(monkeypatch, vendor, runs, **options):
    base = agents.ADAPTERS[vendor]
    fake = Fake(base, runs, **options)
    monkeypatch.setitem(agents.ADAPTERS, vendor, fake)
    return fake


def cut_off(**fields):
    return (common.Run(1, "RESULT: failed rc=1 (log x)", "", **fields), "")


def with_result(line="RESULT: failed tests broke", **fields):
    return (common.Run(0 if line == "RESULT: ready" else 1, line, line, **fields), "")


def busy_run():
    return (common.Run(1, "RESULT: failed rc=1", "", no_result_line=True, no_verdict=True), "overloaded_error: at capacity\n")


def dev(runner, **options):  # noqa: F811
    return runner.run(vendor="claude", role="dev", **options)


def test_a_cut_off_run_of_a_recovering_caller_is_interrupted(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [cut_off(no_result_line=True)])
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], out["interrupted"], len(fake.requests)) == ("failure", True, 1)


def test_a_caller_that_did_not_ask_gets_interrupted_false(runner, monkeypatch):
    install(monkeypatch, "claude", [cut_off(no_result_line=True)])
    assert dev(runner)["interrupted"] is False


def test_a_run_with_its_own_result_line_is_not_interrupted(runner, monkeypatch):
    install(monkeypatch, "claude", [with_result()])
    assert dev(runner, recover_interrupt=True)["interrupted"] is False


def test_a_success_is_not_interrupted(runner, monkeypatch):
    install(monkeypatch, "claude", [(common.Run(0, "RESULT: ready", "RESULT: ready"), "")])
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], out["interrupted"]) == ("success", False)


def test_a_quota_stop_is_not_interrupted(runner, monkeypatch):
    install(monkeypatch, "claude", [(common.Run(1, "RESULT: failed rc=1", "", no_result_line=True, no_verdict=True),
                                     '{"type":"error","error":"usage limit reached, resets in 2 hours"}\n')])
    out = dev(runner, recover_interrupt=True)
    assert (out["rc"], out["interrupted"]) == (75, False)


def test_a_timeout_is_not_interrupted(runner, monkeypatch):
    install(monkeypatch, "claude", [(common.Run(124, "RESULT: failed rc=124", "", no_result_line=True), "")])
    out = dev(runner, recover_interrupt=True)
    assert out["interrupted"] is False


def test_a_claude_budget_stop_is_not_interrupted(runner, monkeypatch):
    install(monkeypatch, "claude", [(common.Run(1, "RESULT: failed budget $4 exceeded (log x)", "",
                                                no_result_line=True), "")])
    assert dev(runner, recover_interrupt=True)["interrupted"] is False


def test_an_adapter_exception_is_not_interrupted(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [])
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], out["interrupted"], len(fake.requests)) == ("failure", False, 1)


def test_git_control_tampering_is_not_interrupted(runner, monkeypatch):
    hooks = runner.worktree / ".git" / "hooks"

    class Tamper(Fake):
        def run(self, req):
            (hooks / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
            return super().run(req)

    fake = Tamper(claude_cli, [cut_off(no_result_line=True)])
    monkeypatch.setitem(agents.ADAPTERS, "claude", fake)
    assert dev(runner, recover_interrupt=True)["interrupted"] is False


def flags(out):
    return (out["interrupted"], out["denial_retried"])


def test_an_admission_failure_is_not_interrupted(runner):
    assert flags(runner.run(vendor="nope", recover_interrupt=True)) == (False, False)


def test_a_vendor_cooldown_defers_with_both_flags_false(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [cut_off(no_result_line=True)])
    (runner.state_dir / "claude-cooldown-until").write_text("1999999999\n")
    out = dev(runner, recover_interrupt=True)
    assert (out["rc"], flags(out), len(fake.requests)) == (75, (False, False), 0)


def test_maintenance_defers_with_both_flags_false(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [cut_off(no_result_line=True)])
    (runner.state_dir / "maintenance").write_text(
        json.dumps({"expires": time.time() + 600, "reason": "reboot", "id": "t"}))
    out = dev(runner, recover_interrupt=True)
    assert (out["rc"], flags(out), len(fake.requests)) == (75, (False, False), 0)


def test_a_failed_preflight_is_not_interrupted(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [cut_off(no_result_line=True)])
    monkeypatch.setattr(agents, "preflight", lambda *_: "RESULT: failed claude is logged out")
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], flags(out), len(fake.requests)) == ("auth", (False, False), 0)


def test_a_cli_that_never_launched_is_not_interrupted(runner, monkeypatch):
    log = f"{common.CANNOT_START} claude: No such file or directory\n"
    fake = install(monkeypatch, "claude", [(common.Run(127, "RESULT: failed rc=127", "", no_result_line=True), log)])
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], flags(out), len(fake.requests)) == ("failure", (False, False), 1)


@pytest.mark.parametrize("rc", [126, 127])
@pytest.mark.parametrize("denial_first", [False, True])
def test_timeout_vendor_launch_failure_does_not_spend_an_attempt(runner, monkeypatch, rc, denial_first):
    # The wrapper emits the same diagnostic whether exec failed with EACCES or ENOENT.
    timeout = runner.root / "fake" / "timeout"
    timeout.write_text(
        f"#!/bin/sh\necho \"timeout: failed to run command 'claude': exec failed\" >&2\nexit {rc}\n")
    if denial_first:
        def run_with_denial_first(req):
            monkeypatch.setattr(claude_cli, "run", original)
            return with_result(denial=["rm x"])[0]

        original = claude_cli.run
        monkeypatch.setattr(claude_cli, "run", run_with_denial_first)
    out = dev(runner, recover_interrupt=True)
    assert (out["status"], flags(out)) == ("failure", (False, False))


@pytest.mark.parametrize("rc", [126, 127])
def test_rc_alone_does_not_make_an_exited_cli_a_launch_failure(runner, rc):
    runner.plan(claude={"rc": rc})
    out = dev(runner, recover_interrupt=True)
    assert out["interrupted"]


def test_a_denial_retry_that_stops_at_the_preflight_is_not_reported_as_retried(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [with_result("RESULT: failed x", denial=["rm x"])])
    answers = iter([None, None, "RESULT: failed claude is logged out"])
    monkeypatch.setattr(agents, "preflight", lambda *_: next(answers))
    out = dev(runner)
    assert (out["status"], flags(out), len(fake.requests)) == ("auth", (False, False), 1)


def test_a_denial_retry_whose_cli_cannot_start_is_not_reported_as_retried(runner, monkeypatch):
    log = f"{common.CANNOT_START} claude: No such file or directory\n"
    fake = install(monkeypatch, "claude", [with_result("RESULT: failed x", denial=["rm x"]),
                                           (common.Run(127, "RESULT: failed rc=127", ""), log)])
    out = dev(runner)
    assert (out["denial_retried"], len(fake.requests)) == (False, 2)


def test_an_interrupted_run_with_denial_metadata_gets_no_denial_retry(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [cut_off(no_result_line=True, denial=["rm -rf x"]),
                                           with_result()])
    out = dev(runner, recover_interrupt=True)
    assert (out["interrupted"], out["denial_retried"], len(fake.requests)) == (True, False, 1)


def test_a_denial_retry_is_reported_and_an_interrupted_retry_is_flagged(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [with_result("RESULT: ready", denial=["rm x"]),
                                           cut_off(no_result_line=True)])
    out = dev(runner, recover_interrupt=True)
    assert (out["denial_retried"], out["interrupted"], len(fake.requests)) == (True, True, 2)


def test_a_denial_retry_still_runs_for_a_first_run_without_recovery(runner, monkeypatch):
    fake = install(monkeypatch, "claude", [with_result(denial=["x"]), with_result()])
    out = dev(runner)
    assert (out["denial_retried"], len(fake.requests)) == (True, 2)


@pytest.mark.parametrize("flags", [{"recovery": "resume"}, {"recovery": "redo"}, {"attempt_spent": True}])
def test_a_second_attempt_gets_no_denial_retry(runner, monkeypatch, flags):
    fake = install(monkeypatch, "claude", [with_result(denial=["x"]), with_result()])
    out = dev(runner, recover_interrupt=True, **flags)
    assert (out["denial_retried"], len(fake.requests)) == (False, 1)


def test_attempt_spent_strips_the_fallback_model(runner, monkeypatch):
    fake = install(monkeypatch, "codex", [busy_run(), with_result()], fallback="gpt-fallback", busy_rerun=True)
    out = runner.run(vendor="codex", role="dev", attempt_spent=True, recover_interrupt=True)
    assert (out["rc"], len(fake.requests), fake.requests[0].fallback_models) == (75, 1, "")


def test_a_busy_resume_starts_one_cli_and_defers(runner, monkeypatch):
    fake = install(monkeypatch, "codex", [busy_run(), with_result()], fallback="gpt-fallback", busy_rerun=True)
    out = runner.run(vendor="codex", role="dev", recovery="resume")
    assert (out["rc"], len(fake.requests), fake.requests[0].fallback_models) == (75, 1, "")


def test_a_first_busy_run_still_falls_back(runner, monkeypatch):
    fake = install(monkeypatch, "codex", [busy_run(), with_result("RESULT: ready")], fallback="gpt-fallback",
                   busy_rerun=True)
    out = runner.run(vendor="codex", role="dev", recover_interrupt=True)
    assert (out["rc"], len(fake.requests)) == (0, 2)
    assert fake.requests[1].model == "gpt-fallback"


def test_the_denial_retry_of_a_recovering_request_carries_no_fallback(runner, monkeypatch):
    fake = install(monkeypatch, "codex", [with_result("RESULT: failed x", denial=["d"]), busy_run()],
                   fallback="gpt-fallback", busy_rerun=True)
    out = runner.run(vendor="codex", role="dev", recover_interrupt=True)
    assert (out["denial_retried"], out["rc"], len(fake.requests)) == (True, 75, 2)
    assert fake.requests[1].fallback_models == ""


@pytest.mark.parametrize("retry", ["fallback", "denial", "none"])
def test_dispatch_requires_no_launch_evidence_from_every_attempt(runner, monkeypatch, retry):
    no_launch = (common.Run(127, "RESULT: failed to start", ""), "timeout: failed to run command codex\n")
    earlier = {"fallback": [busy_run()], "denial": [with_result(denial=["d"])], "none": []}
    fake = install(monkeypatch, "codex", [*earlier[retry], no_launch],
                   fallback="gpt-fallback", busy_rerun=True)
    out = runner.run(vendor="codex", role="dev", recover_interrupt=True)
    assert len(fake.requests) == len(earlier[retry]) + 1
    assert out["no_cli_started"] is (retry == "none")


def test_a_grok_concurrency_limit_run_defers_without_a_resume(runner, monkeypatch):
    fake = install(monkeypatch, "grok", [(common.Run(1, "RESULT: failed rc=1", "", no_result_line=True, no_verdict=True),
                                            "error: concurrency_limit reached\n")])
    out = runner.run(vendor="grok", role="dev", recover_interrupt=True)
    assert (out["status"], out["rc"], out["interrupted"], len(fake.requests)) == ("busy", 75, False, 1)


def test_a_grok_concurrency_limit_review_defers_with_no_recovery_or_handoff(runner, monkeypatch):
    from baton import review
    from baton.common import Deferred
    fake = install(monkeypatch, "grok", [(common.Run(1, "RESULT: failed rc=1", "", no_result_line=True, no_verdict=True),
                                            "error: concurrency_limit reached\n")])
    stub = type("Loop", (), {"wt": runner.worktree, "env": runner.env, "hooks": None})()
    with pytest.raises(Deferred):
        review.Review.agent(stub, "grok", "review", "p", "t")
    assert len(fake.requests) == 1
    assert [p.name for p in runner.state_dir.iterdir()
            if "recover" in p.name or "handoff" in p.name or "pending" in p.name] == []


def test_claude_reports_a_missing_result_line(env):
    env.plan(stream=claude_stream("half way"), rc=1)
    assert env.run("claude", "dev").no_result_line is True
    env.plan(stream=claude_stream("done\nRESULT: ready"))
    assert env.run("claude", "dev").no_result_line is False


@pytest.mark.parametrize("final", ["I never reached RESULT: ready", "REVIEW: pass", "VERDICT: fine", ""])
def test_prose_or_an_unrelated_verdict_is_not_a_result_line(env, final):
    env.plan(stream=CODEX_STREAM, last=final, rc=1)
    assert env.run("codex", "dev").no_result_line is True


@pytest.mark.parametrize("final", ["RESULT: failed tests broke", "work\nSPEC: ready", "  RESULT: ready"])
def test_a_result_or_spec_line_is_a_result_line(env, final):
    env.plan(stream=CODEX_STREAM, last=final)
    assert env.run("codex", "dev").no_result_line is False


def test_grok_reports_a_missing_result_line(env):
    env.plan(stream=grok_stream("half way"), rc=1)
    assert env.run("grok", "dev").no_result_line is True
    env.plan(stream=grok_stream("done\nRESULT: ready"))
    assert env.run("grok", "dev").no_result_line is False


def test_codex_reports_a_missing_result_line_despite_its_dirty_tree_rewrite(env):
    env.plan(stream=CODEX_STREAM, last="half way", dirty=True)
    r = env.run("codex", "dev")
    assert r.outcome.startswith("RESULT: failed Codex left uncommitted changes")
    assert r.no_result_line is True
    env.plan(stream=CODEX_STREAM, last="RESULT: failed tests broke")
    assert env.run("codex", "dev").no_result_line is False


def test_a_writable_codex_capacity_fallback_leaves_no_artifact_directory_behind(env):
    rollout(env, model="gpt-6-sol")
    out = env.root / "pr.md"
    env.plan(stream=FULL, rc=1, by_model={"gpt-6-sol": dict(
        stream=CODEX_STREAM, rc=0, last="done\nRESULT: ready", base="pr.md", artifacts={"": "body"})})
    r = env.run("codex", "dev", prompt=f"write {out}", output=str(out), recover_interrupt=True,
                fallback_models="gpt-6-sol")
    assert (r.status, r.outcome, r.resume) == ("success", "RESULT: ready", None)
    assert env.calls() == ["codex", "codex"]
    assert not list(env.worktree.glob(".baton-codex-*"))


def claude_session(text, *, session="cl-1", assistant_model=""):
    message = {"content": [{"type": "text", "text": text}], **({"model": assistant_model} if assistant_model else {})}
    return lines({"type": "system", "subtype": "init", "model": "claude-opus-5-5", "session_id": session},
                 {"type": "assistant", "parent_tool_use_id": None, "message": message},
                 {"type": "result", "subtype": "success", "is_error": False, "result": text, "usage": {}})


@pytest.mark.parametrize("assistant_model, options, expected", [
    ("claude-sonnet-5-5", {}, common.Resume("cl-1", "claude-sonnet-5-5")),
    ("", {}, common.Resume("cl-1", "claude-opus-5-5")),
    ("", {"fallback_models": "sonnet opus"}, None),   # init names the selection before a fallback
    ("claude-sonnet-5-5", {"fallback_models": "sonnet opus"}, common.Resume("cl-1", "claude-sonnet-5-5")),
])
def test_claude_offers_the_interrupted_session_to_resume(env, assistant_model, options, expected):
    env.plan(stream=claude_session("half way", assistant_model=assistant_model), rc=1)
    assert env.run("claude", "dev", recover_interrupt=True, **options).resume == expected


def test_claude_offers_no_resume_after_a_result_line_or_to_a_resume(env):
    env.plan(stream=claude_session("done\nRESULT: ready"))
    assert env.run("claude", "dev", recover_interrupt=True).resume is None
    env.plan(stream=claude_session("half way"), rc=1)
    assert env.run("claude", "dev", recover_interrupt=True, resume=common.Resume("cl-1", "opus")).resume is None
    assert env.run("claude", "dev").resume is None


def test_claude_resumes_the_session_on_the_pinned_model(env):
    env.plan(stream=claude_stream("done\nRESULT: ready"))
    env.run("claude", "dev", model="opus", resume=common.Resume("cl-1", "opus"))
    args = env.args()
    assert args[args.index("--resume") + 1] == "cl-1" and args[args.index("--model") + 1] == "opus"


@pytest.mark.parametrize("role", ["dev", "fix"])
def test_grok_offers_the_interrupted_session_and_resumes_it_on_the_init_model(env, role):
    env.plan(stream=grok_stream("half way", session_id="cur-1"), rc=1)
    r = env.run("grok", role, model="grok-4.7", effort="high", recover_interrupt=True)
    assert r.resume == common.Resume("cur-1", "grok-4.7")
    assert r.model == "grok-4.7"
    env.plan(stream=grok_stream("done\nRESULT: ready"))
    env.run("grok", role, model="grok-4.7", effort="high", resume=r.resume)
    args = env.args()
    assert args[args.index("-r") + 1] == "cur-1" and args[args.index("-m") + 1] == "grok-4.7"


def test_grok_offers_no_resume_without_a_session_id(env):
    env.plan(stream=grok_stream("half way", session_id=None), rc=1)
    assert env.run("grok", "dev", recover_interrupt=True).resume is None


def test_grok_offers_no_resume_on_an_auto_init_model(env):
    env.plan(stream=grok_stream("half way", model="auto"), rc=1)
    assert env.run("grok", "dev", recover_interrupt=True).resume is None


def hurt(discard=False):
    return common.Run(1, "RESULT: failed rc=1", "", no_result_line=True, discard=discard)


@pytest.mark.parametrize("recovery, kept", [("", False), ("resume", True)])
def test_a_busy_run_restores_its_head_unless_it_is_an_unavailable_recovery(runner, monkeypatch, recovery, kept):
    wt = runner.worktree
    (wt / "stray.txt").write_text("edits of an earlier interrupted run\n")
    install(monkeypatch, "codex", [(hurt(True), "overloaded_error: at capacity\n")], busy_rerun=False)
    out = runner.run(vendor="codex", role="dev", recovery=recovery)
    assert (out["rc"], (wt / "stray.txt").exists()) == (75, kept)
