"""baton.agents: every vendor adapter against fake CLIs replaying stream-json.

The streams follow logs recorded on a runner host (2026-10): Claude and Codex quota probes, a
Grok dev run, a Grok weekly-limit error. Claude/Codex quota and auth errors have
not happened there yet; those use the shapes cooldown.sh already relies on.
"""
from dataclasses import replace
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from baton import agents, claude_cli, config, grok_cli, prompts, readonly, scratch, session
from baton.common import MARKER_PREFIX, Request, defang_markers
from conftest import FULL as FULL_CONFIG, grok_stream, lines

REVIEW_SETTINGS = str(Path(agents.__file__).resolve().parents[1] / "bin" / "review-settings.json")

FAKE_CLI = f"""#!{sys.executable}
import json, os, pathlib, sys
fake = pathlib.Path(os.environ["FAKE_DIR"])
name, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
if args == ["login", "status"]:
    sys.exit(int(os.environ.get("FAKE_LOGIN_RC", "0")))
(fake / "calls").open("a").write(name + "\\n")
(fake / "args.json").write_text(json.dumps(args))
(fake / "env.json").write_text(json.dumps(dict(os.environ)))
(fake / "cwd.txt").write_text(os.getcwd())
(fake / "stdin.txt").write_text(sys.stdin.read())
plan =json.loads((fake / "plan.json").read_text())
model = args[args.index("-m") + 1] if "-m" in args else ""
plan.update(plan.get("by_model", {{}}).get(model, {{}}))
sys.stdout.write(plan.get("stream", ""))
cwd = pathlib.Path(args[args.index("-C") + 1]) if "-C" in args else pathlib.Path.cwd()
if plan.get("dirty"):
    (cwd / "stray.txt").write_text("written by a read-only run")
if plan.get("last") is not None:
    pathlib.Path(args[args.index("--output-last-message") + 1]).write_text(plan["last"])
for token in args[-1].split():
    if plan.get("base") and token.endswith("/" + plan["base"]):
        for suffix, content in plan.get("artifacts", {{}}).items():
            pathlib.Path(token + suffix).write_text(content)
sys.exit(plan.get("rc", 0))
"""


def claude_stream(text, subtype="success"):
    return lines({"type": "system", "subtype": "init", "model": "claude-opus-5-5", "permissionMode": "dontAsk"},
                 {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}},
                 {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
                     "five_hour": {"utilization": 0.3, "resetsAt": 1793027400}}}},
                 {"type": "result", "subtype": subtype, "is_error": subtype != "success", "result": text,
                  "total_cost_usd": 0.0025, "usage": {"input_tokens": 2, "output_tokens": 4}})


THREAD = "01a10000-0000-7000-8000-000000000002"
CODEX_STREAM = lines("Reading additional input from stdin...",
                     {"type": "thread.started", "thread_id": THREAD},
                     {"type": "turn.started"},
                     {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "ok"}},
                     {"type": "turn.completed", "usage": {"input_tokens": 14984, "cached_input_tokens": 12288,
                                                          "output_tokens": 5}})


def install_fake_clis(fake, clis=("claude", "grok", "codex", "stub-agent")):
    """The fake CLIs and a timeout(1) that just runs its command, in the directory FAKE."""
    for cli in clis:
        (fake / cli).write_text(FAKE_CLI)
        (fake / cli).chmod(0o755)
    (fake / "timeout").write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    (fake / "timeout").chmod(0o755)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Fake claude/grok/codex and timeout(1) first on PATH; a real git worktree."""
    fake = tmp_path / "fake"
    (fake / "bin").mkdir(parents=True)
    for cli in ("claude", "grok", "codex"):
        (fake / "bin" / cli).write_text(FAKE_CLI)
        (fake / "bin" / cli).chmod(0o755)
    (fake / "bin" / "timeout").write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    (fake / "bin" / "timeout").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DIR", str(fake))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("VIRTUAL_ENV", "/runner/.venv")
    wt = tmp_path / "wt"
    wt.mkdir()
    git = ["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git[:3], "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    (tmp_path / "logs").mkdir()

    class Env:
        root, worktree = tmp_path, wt

        def plan(self, **plan):
            (fake / "plan.json").write_text(json.dumps(plan))

        def args(self):
            return json.loads((fake / "args.json").read_text())

        def child_env(self):
            return json.loads((fake / "env.json").read_text())

        def calls(self):
            return (fake / "calls").read_text().split() if (fake / "calls").exists() else []

        def run(self, vendor, role, prompt="do it", **options):
            defaults = {"claude": dict(model="opus", budget="4", settings=REVIEW_SETTINGS, repo="/r/app"),
                        "grok": dict(model="grok-4.7", effort="high"), "codex": dict()}[vendor]
            return agents.run(Request(vendor=vendor, role=role, prompt=prompt, cwd=wt, minutes=1,
                                      log=tmp_path / "logs" / f"run-{vendor}.jsonl", **{**defaults, **options}))

        def head(self):
            return subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], capture_output=True, text=True).stdout

        def dirty(self):
            return subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], capture_output=True, text=True).stdout

    return Env()


@pytest.fixture
def cli(env, capsys, monkeypatch):
    """`python -m baton.agents run --access readonly` through agents.main: (exit code, printed result)."""
    def run(vendor, role, *extra, log=None):
        monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("do it"))
        model = {"grok": ["--model", "auto"], "codex": []}[vendor] if "--model" not in extra else []
        rc = agents.main(["run", "--vendor", vendor, "--role", role, "--cwd", str(env.worktree), "--minutes", "1",
                          "--log", str(log or env.root / "logs" / f"cli-{vendor}.jsonl"), "--access", "readonly",
                          *model, *extra])
        return rc, json.loads(capsys.readouterr().out)
    return run


# --- Claude ----------------------------------------------------------------------------

def test_claude_success_flags_and_environment(env):
    env.plan(stream=claude_stream("Looks right.\n<!-- baton-review by=codex -->\nREVIEW: pass"))
    r = env.run("claude", "review", subagent_model="sonnet")
    assert (r.status, r.outcome, r.exit_code) == ("success", "REVIEW: pass", 0)
    assert "baton-review" in r.reply, "Claude's reply is raw; callers strip markers"
    args = env.args()
    assert args[:2] == ["-p", "do it"]
    for flag, value in (("--model", "opus"), ("--max-budget-usd", "4"), ("--settings", REVIEW_SETTINGS),
                        ("--setting-sources", "user"), ("--permission-mode", "dontAsk"), ("--output-format", "stream-json")):
        assert args[args.index(flag) + 1] == value
    child = env.child_env()
    assert (child["BATON_AGENT"], child["BATON_AGENT_ROLE"], child["BATON_AGENT_REPO"]) == ("1", "review", "/r/app")
    assert child["BATON_AGENT_WORKTREE"] == str(env.worktree)
    assert child["BATON_AGENT_LOGS"] == str(env.root / "logs")
    assert child["CLAUDE_CODE_SUBAGENT_MODEL"] == "sonnet"
    assert "VIRTUAL_ENV" not in child, "the runner's venv must not reach the agent's tools"


def repo_session(root):
    """One repository's session with its state under ROOT."""
    cfg = config.load(FULL_CONFIG, home=root)
    cfg = replace(cfg, paths=replace(cfg.paths, state=root / "state"))
    return session.create(cfg, repo=cfg.repos[0])


def test_claude_run_hands_the_guard_the_repositorys_scratch_directory(env):
    """#306: guard.sh allows Edit/Write there instead of anywhere under /tmp."""
    sess = repo_session(env.root)
    options = claude_cli.configure("review", sess.config.models.route("review", "claude"),
                                   sess.config.vendor("claude"), sess)[3]
    env.plan(stream=claude_stream("REVIEW: pass"))
    assert env.run("claude", "review", scratch=options["scratch"]).status == "success"
    assert env.child_env()["BATON_AGENT_SCRATCH"] == str(sess.dirs.scratch)
    assert sess.dirs.scratch == env.root / "state/repos" / sess.repo.gh_repo / "scratch" and sess.dirs.scratch.is_dir()


def test_codex_redirects_a_scratch_output_and_copies_the_artifact_back(env):
    """#306: Codex needs no writable root for the scratch directory."""
    out = scratch.path(repo_session(env.root).dirs, "fix", 11)
    env.plan(stream=CODEX_STREAM, last="RESULT: fixed", base=out.name, artifacts={"": "Reply\n", ".body": "Body\n"})
    assert env.run("codex", "fix", prompt=f"write {out} and {out}.body now", output=str(out)).status == "success"
    prompt = env.args()[-1]
    assert str(out.parent) not in prompt and f"{env.worktree}/.baton-codex-" in prompt
    assert out.read_text() == "Reply\n" and Path(f"{out}.body").read_text() == "Body\n"
    assert str(out.parent) not in " ".join(env.args()[:-1])


def test_claude_can_run_shell_commands_on_the_context_directory(env):
    """dontAsk denied `wc -l <ctx>/...md` outside the worktree, and the spec reviser gave up (#53)."""
    env.plan(stream=claude_stream("Done.\nREVIEW: pass"))
    env.run("claude", "spec", context_dir="/state/ctx/owner/app")
    args = env.args()
    assert args[args.index("--add-dir") + 1] == "/state/ctx/owner/app"
    env.plan(stream=claude_stream("Done.\nREVIEW: pass"))
    env.run("claude", "spec")
    assert "--add-dir" not in env.args()


def test_claude_end_line_reports_usage_and_cost(env):
    env.plan(stream=claude_stream("Done.\nREVIEW: pass"))
    r = env.run("claude", "review")
    assert "REVIEW: pass in=2 out=4 cache_read=null cache_write=null cost=0.0025" in r.summary


def test_claude_end_line_reports_the_requested_effort(env):
    """Claude's stream does not echo the effort, so the end line shows what the route asked for (#63)."""
    env.plan(stream=claude_stream("Done.\nREVIEW: pass"))
    assert env.run("claude", "review", effort="high").summary.endswith(" effort=high")
    env.plan(stream=claude_stream("Done.\nREVIEW: pass"))
    assert env.run("claude", "review").summary.endswith(" effort=default")


def test_claude_records_the_fable_model_of_the_main_session(env):
    main = {"type": "assistant", "parent_tool_use_id": None,
            "message": {"model": "claude-fable-5-2", "content": [{"type": "text", "text": "REVIEW: pass"}]}}
    subagent = {"type": "assistant", "parent_tool_use_id": "tool",
                "message": {"model": "claude-haiku-4-5", "content": []}}
    env.plan(stream=lines({"type": "system", "subtype": "init", "model": "claude-fable-5-2"}, subagent, main,
                          {"type": "result", "subtype": "success", "is_error": False, "result": "REVIEW: pass"}))
    assert env.run("claude", "review", model="fable").model == "claude-fable-5-2"


def test_codex_runs_without_unused_features_and_is_told_not_to_reread_agents_md(env):
    env.plan(stream=CODEX_STREAM, final="Looks right.\nREVIEW: pass")
    rollout(env)
    env.run("codex", "review", output=str(env.root / "review.md"))
    args = env.args()
    for setting in ("skills.include_instructions=false", "features.plugins=false", "features.apps=false",
                    "features.image_generation=false", "features.browser_use=false", "features.computer_use=false"):
        assert setting in args
    assert "AGENTS.md is already in your instructions" in args[-1]


def test_claude_without_a_result_line_fails(env):
    env.plan(stream=claude_stream("ok"))   # the quota probe's whole reply
    r = env.run("claude", "review")
    assert r.status == "failure" and r.outcome.startswith("RESULT: failed rc=0 (log ")
    assert r.summary.startswith("no result line")


def test_claude_budget_exceeded(env):
    env.plan(stream=claude_stream("", subtype="error_max_budget_usd"), rc=1)
    r = env.run("claude", "dev")
    assert r.outcome.startswith("RESULT: failed budget $4 exceeded")
    assert r.status == "failure"


def test_claude_quota_defers_until_the_stated_reset(env):
    env.plan(stream="Claude AI usage limit reached|You've hit your limit · resets 3pm (America/Los_Angeles)\n", rc=1)
    r = env.run("claude", "dev")
    assert (r.status, r.exit_code) == ("quota", 75)
    assert time.time() < r.cooldown_until <= time.time() + 24 * 3600


@pytest.mark.parametrize("message", ["Invalid API key · Please run /login",
                                     "Failed to authenticate: OAuth session expired and could not be refreshed"])
def test_claude_auth_defers_like_a_quota_without_a_reset(env, message):
    env.plan(stream=lines({"type": "result", "subtype": "success", "is_error": True, "result": message}), rc=1)
    r = env.run("claude", "review")
    assert (r.status, r.exit_code) == ("auth", 75)
    assert abs(r.cooldown_until - (time.time() + agents.COOLDOWN_HOURS * 3600)) < 60


def test_quota_talk_in_the_agents_own_text_is_not_a_quota(env):
    env.plan(stream=claude_stream("The usage limit reached banner needs a test.\nREVIEW: changes"))
    r = env.run("claude", "review")
    assert (r.status, r.outcome) == ("success", "REVIEW: changes")


def test_timeout_wins_over_everything(env):
    env.plan(stream="usage limit reached\n", rc=124)
    r = env.run("claude", "dev")
    assert (r.status, r.killed) == ("timeout", True)


# --- Grok ----------------------------------------------------------------------------

def test_grok_reply_is_the_last_assistant_message(env):
    env.plan(stream=grok_stream("Now the PR description.", "Committed on cursor/issue-297.\nRESULT: ready"))
    r = env.run("grok", "dev")
    assert (r.status, r.outcome) == ("success", "RESULT: ready")
    assert r.reply == "Committed on cursor/issue-297.\nRESULT: ready"
    assert r.usage == "262s in=86 out=42941 cache_read=5119599 cache_write=187325"
    args, child = env.args(), env.child_env()
    assert args[:2] == ["-p", "do it"]
    assert (child["GH_TOKEN"], child["GITHUB_TOKEN"], child["GIT_SSH_COMMAND"]) == ("no-github-for-grok", "", "/bin/false")
    assert "GROK_EXTERNAL_OTEL" not in child
    assert "CURSOR_CONFIG_DIR" not in child


@pytest.mark.parametrize("role", ["dev", "fix"])
def test_grok_write_roles_run_the_grok_cli_with_always_approve(env, role):
    env.plan(stream=grok_stream("RESULT: ready"))
    env.run("grok", role)
    args = env.args()
    assert args[:2] == ["-p", "do it"]
    for flag in ("--always-approve", "--no-auto-update", "--no-memory"):
        assert flag in args
    for flag, value in (("--output-format", "streaming-messages-json"), ("--sandbox", "off"),
                        ("-m", "grok-4.7"), ("--effort", "high")):
        assert args[args.index(flag) + 1] == value
    assert env.calls() == ["grok"]
    assert (env.root / "fake" / "stdin.txt").read_text() == ""
    assert Path((env.root / "fake" / "cwd.txt").read_text()).resolve() == env.worktree.resolve()


@pytest.mark.parametrize("role", ["review", "spec_review"])
def test_grok_review_roles_run_in_the_worktree_with_always_approve(env, role):
    env.plan(stream=grok_stream("REVIEW: pass"))
    env.run("grok", role)
    args = env.args()
    assert args[:2] == ["-p", "do it"] and "--always-approve" in args
    assert Path((env.root / "fake" / "cwd.txt").read_text()).resolve() == env.worktree.resolve()


def test_grok_run_model_is_the_one_init_reports(env):
    """ADR 0004: grok names its real model in init; the request does not stand in for it."""
    env.plan(stream=grok_stream("REVIEW: pass", model="grok-4.6"))
    assert env.run("grok", "review", model="grok-4.7").model == "grok-4.6"
    env.plan(stream="no stream at all\n")
    assert env.run("grok", "review", model="grok-4.7").model == "grok-4.7"


def test_grok_usage_quota_error_is_a_quota_stop(env):
    env.plan(stream=lines({"type": "system", "subtype": "init", "model": "grok-4.7"},
                          "Error: usage_limit_reached"), rc=1)
    assert env.run("grok", "review").status == "quota"


def test_grok_authentication_required_is_an_auth_stop(env):
    env.plan(stream=lines("Authentication required"), rc=1)
    assert env.run("grok", "review").status == "auth"


BUSY_ERROR = "Error: global_rate_limit"


def test_grok_busy_error_without_a_verdict_is_busy(env):
    env.plan(stream=lines({"type": "system", "subtype": "init", "model": "grok-4.7"}, BUSY_ERROR), rc=1)
    r = env.run("grok", "review")
    assert (r.status, r.exit_code) == ("busy", 75)
    assert abs(r.cooldown_until - (time.time() + agents.BUSY_MINUTES * 60)) < 10


def test_grok_other_error_without_a_busy_code_is_a_failure(env):
    env.plan(stream=lines({"type": "system", "subtype": "init", "model": "grok-4.7"}, "Error: oops"), rc=1)
    assert env.run("grok", "review").status == "failure"


def test_grok_busy_error_with_a_verdict_is_success(env):
    env.plan(stream=lines(BUSY_ERROR) + grok_stream("REVIEW: pass"))
    assert env.run("grok", "review").status == "success"


def test_grok_busy_error_with_an_explicit_failure_verdict_is_a_failure(env):
    env.plan(stream=lines(BUSY_ERROR) + grok_stream("RESULT: failed rc=1 while checking the diff"), rc=1)
    assert env.run("grok", "review").status == "failure"


GROK_INIT = {"type": "system", "subtype": "init", "model": "grok-4.7"}
TRANSPORT_DIAGNOSTICS = {
    "refused (event)": {"type": "error", "error": {"message": "connect ECONNREFUSED api.x.ai:443", "code": "ECONNREFUSED"}},
    "dns (event)": {"type": "error", "error": {"message": "getaddrinfo ENOTFOUND api.x.ai"}},
    "tls (event)": {"error": {"type": "tls_error", "message": "TLS handshake failed: certificate verify failed"}},
    "timeout (event)": {"type": "error", "message": "request timed out after 30s"},
    "503 (event)": {"type": "error", "error": {"status": 503, "code": "service_unavailable", "message": "Service Unavailable"}},
    "refused (raw)": "Error: connect ECONNREFUSED 127.0.0.1:443",
    "reset (raw)": "Error: read ECONNRESET: connection reset by peer",
    "dns (raw)": "Error: could not resolve host api.x.ai",
    "tls (raw)": "Error: TLS handshake timeout",
    "timeout (raw)": "Error: connect timeout while reaching api.x.ai",
    "503 (raw)": "Error: HTTP 503 service_unavailable",
    "503 (versioned status line)": "HTTP/1.1 503 service_unavailable",
    "legacy empty model list": "Cannot use this model: grok-9\nAvailable models:",
    "legacy empty model list, then a structured error": "Cannot use this model: grok-9\nAvailable models:\n"
                                                 + json.dumps({"type": "error", "message": "request failed"}),
    "legacy empty model list, trailing event": "Cannot use this model: grok-9\nAvailable models:\n"
                                               + json.dumps({"type": "error", "message": "exiting"}),
}


@pytest.mark.parametrize("diagnostic", TRANSPORT_DIAGNOSTICS.values(), ids=TRANSPORT_DIAGNOSTICS)
def test_grok_transport_diagnostic_without_a_verdict_is_a_transient_failure(env, diagnostic):
    env.plan(stream=lines(GROK_INIT, diagnostic), rc=1)
    r = env.run("grok", "review")
    assert (r.status, r.exit_code, r.cooldown_until, r.transient) == ("failure", 1, None, True)


@pytest.mark.parametrize("diagnostic", TRANSPORT_DIAGNOSTICS.values(), ids=TRANSPORT_DIAGNOSTICS)
@pytest.mark.parametrize("verdict", ["REVIEW: pass", "RESULT: ready", "RESULT: failed rc=1 while checking"])
def test_grok_transport_diagnostic_before_a_verdict_keeps_the_verdict(env, diagnostic, verdict):
    env.plan(stream=lines(GROK_INIT, diagnostic) + grok_stream(verdict))
    r = env.run("grok", "review")
    assert r.outcome == verdict and not r.transient


def test_grok_transport_diagnostic_in_a_run_the_runner_killed_is_a_timeout_not_transient(env):
    env.plan(stream=lines(GROK_INIT, "Error: connect ECONNREFUSED 127.0.0.1:443"), rc=124)
    r = env.run("grok", "review")
    assert (r.status, r.transient) == ("timeout", False)


NOT_EVIDENCE = {
    "assistant text": lines(GROK_INIT, {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "the request failed: connection refused (ECONNREFUSED)"}]}}),
    "tool output": lines(GROK_INIT, {"type": "tool_result", "content": "curl: (7) Failed: Connection refused"}),
    "failed result text": lines(GROK_INIT, {"type": "result", "subtype": "error", "is_error": True,
                                            "result": "connect ECONNREFUSED api.x.ai:443; TLS handshake failed"}),
    "populated model list": "Cannot use this model: grok-9\nAvailable models:\n- grok-4.7\n- grok-4.6\n",
    "populated model list, unbulleted": "Cannot use this model: grok-9\nAvailable models:\n  claude-sonnet-4.5\n",
    "populated model list on the line": "Cannot use this model: grok-9. Available models: grok-4.7, grok-4.6\n",
}


@pytest.mark.parametrize("stream", NOT_EVIDENCE.values(), ids=NOT_EVIDENCE)
def test_grok_text_that_only_quotes_a_transport_error_is_not_transient(env, stream):
    env.plan(stream=stream, rc=1)
    r = env.run("grok", "review")
    assert (r.status, r.transient) == ("failure", False)


def test_grok_transport_diagnostic_after_a_capacity_stop_without_a_verdict_is_still_busy(env):
    env.plan(stream=lines(GROK_INIT, "Error: rate_limited", "Error: connect ECONNREFUSED 127.0.0.1:443"), rc=1)
    r = env.run("grok", "review")
    assert (r.status, r.transient) == ("busy", False)


def test_grok_read_only_run_is_reset(env, cli):
    head = env.head()
    env.plan(stream=grok_stream("REVIEW: pass"), dirty=True)
    rc, r = cli("grok", "review")
    assert r["outcome"] == "RESULT: failed Grok changed files in a read-only review: stray.txt" + readonly.RESET
    assert (rc, r["status"]) == (1, "failure")
    assert env.dirty() == "" and env.head() == head


# --- Codex -----------------------------------------------------------------------------

def rollout(env, model="gpt-5.5-codex"):
    day = env.root / "codex-home" / "sessions" / "2026" / "10" / "26"
    day.mkdir(parents=True)
    (day / f"rollout-2026-10-26T04-01-27-{THREAD}.jsonl").write_text(
        lines({"type": "turn_context", "payload": {"model": model, "effort": None}}))


def test_codex_review_writes_the_review_without_verdict_or_markers(env):
    rollout(env)
    out = env.root / "review-1.md"
    quote = f"1. [other] a.py:1 — accepts `{MARKER_PREFIX}note -->` mid-line\n"
    env.plan(stream=CODEX_STREAM, last=f"Two problems.\n{quote}{MARKER_PREFIX}review by=claude -->\nREVIEW: changes\n")
    r = env.run("codex", "review", prompt=f"review; write {out}", output=str(out), otel=True)
    assert (r.status, r.outcome) == ("success", "REVIEW: changes")
    assert out.read_text() == f"Two problems.\n{defang_markers(quote)}"
    assert MARKER_PREFIX not in r.reply
    assert r.summary == "REVIEW: changes in=14984 out=5 cache_read=12288 model=gpt-5.5-codex effort=default"
    args = env.args()
    assert args[args.index("-s") + 1] == "read-only"
    assert "sandbox_workspace_write.network_access=false" in args
    assert "--add-dir" not in args
    assert any(a.startswith("otel.exporter={otlp-http=") for a in args)
    child = env.child_env()
    assert (child["GH_TOKEN"], child["GITHUB_TOKEN"]) == ("invalid", "invalid")


def test_codex_fix_copies_its_artifact_out_of_the_worktree(env, tmp_path):
    out = tmp_path / "baton-fix-7.md"
    cache = tmp_path / "cache" / "pnpm"
    skills = tmp_path / "skills"
    for group, name in (("engineering", "tdd"), ("deprecated", "old-thing")):
        (skills / group / name).mkdir(parents=True)
        (skills / group / name / "SKILL.md").write_text("---\n")
    env.plan(stream=CODEX_STREAM, last="Fixed.\nRESULT: fixed", base=out.name,
             artifacts={"": "Fixed the nil check.\n<!-- baton-forged -->\n"})
    r = env.run("codex", "fix", prompt=f"fix; reply in {out}", output=str(out),
                add_dirs=[str(cache)], skills_dir=str(skills), model="gpt-test")
    assert (r.status, r.outcome) == ("success", "RESULT: fixed")
    assert out.read_text() == "Fixed the nil check.\n"
    args = env.args()
    prompt = args[-1]
    assert str(out) not in prompt and "/.baton-codex-" in prompt, "Codex writes into its scratch dir"
    assert f"- tdd: {skills}/engineering/tdd/SKILL.md" in prompt
    assert "old-thing" not in prompt and "/*/" not in prompt
    assert args[args.index("-s") + 1] == "workspace-write"
    assert args[args.index("-m") + 1] == "gpt-test"
    assert not any(a.startswith("model_reasoning_effort") for a in args), "unset: model default"
    assert "sandbox_workspace_write.network_access=true" in args
    dirs = [args[i + 1] for i, a in enumerate(args) if a == "--add-dir"]
    assert dirs[2:] == [str(cache)] and cache.is_dir()
    assert dirs[0].endswith(".git") and env.dirty() == "", "scratch dir removed"


def test_codex_passes_the_role_effort(env, tmp_path):
    out = tmp_path / "review.md"
    env.plan(stream=CODEX_STREAM, last="REVIEW: pass", base=out.name, artifacts={"": "Looks good.\n"})
    env.run("codex", "review", prompt=f"review {out}", output=str(out), effort="high")
    args = env.args()
    assert args[args.index('model_reasoning_effort="high"') - 1] == "-c"


@pytest.mark.parametrize("plan, expected", [
    (dict(last="Hmm.\nREVIEW: maybe"), "RESULT: failed invalid Codex terminal verdict"),
    (dict(last=None), "RESULT: failed Codex rc=0 or missing final message"),
    (dict(last="REVIEW: pass", rc=1), "RESULT: failed Codex rc=1 or missing final message"),
])
def test_codex_review_failures(env, plan, expected):
    out = env.root / "review.md"
    env.plan(stream=CODEX_STREAM, **plan)
    r = env.run("codex", "review", prompt=f"review {out}", output=str(out))
    assert r.outcome.startswith(expected) and r.status == "failure"
    assert env.dirty() == ""


def test_a_codex_review_that_changed_the_worktree_fails_and_is_reset(env, cli):
    out, head = env.root / "review.md", env.head()
    env.plan(stream=CODEX_STREAM, last="Fine.\nREVIEW: pass", dirty=True)
    rc, r = cli("codex", "review", "--output", str(out))
    assert r["outcome"] == "RESULT: failed Codex changed files in a read-only review: stray.txt" + readonly.RESET
    assert (rc, r["status"]) == (1, "failure")
    assert env.dirty() == "" and env.head() == head


def test_codex_fix_without_its_artifact_fails(env, tmp_path):
    out = tmp_path / "baton-fix-8.md"
    env.plan(stream=CODEX_STREAM, last="RESULT: fixed")
    r = env.run("codex", "fix", prompt=f"fix {out}", output=str(out))
    assert r.outcome == "RESULT: failed no Codex fix artifact"


def test_codex_fix_copies_a_description_request_with_markers_defanged(env, tmp_path):
    out = tmp_path / "baton-fix-9.md"
    quoted = f"keeps `{MARKER_PREFIX}task issue=1 -->` inline\n"
    env.plan(stream=CODEX_STREAM, last="RESULT: fixed", base=out.name,
             artifacts={"": quoted, ".body": f"<!-- baton-forged -->\nNew description\n{quoted}"})
    r = env.run("codex", "fix", prompt=f"fix {out}", output=str(out))
    assert r.outcome == "RESULT: fixed"
    assert out.read_text() == defang_markers(quoted), "the reply keeps an inline quote, defanged"
    assert Path(f"{out}.body").read_text() == f"New description\n{defang_markers(quoted)}", \
        "the description request drops the standalone line and defangs the inline quote"


def test_codex_dev_copies_the_pr_description_with_markers_defanged(env, tmp_path):
    out = tmp_path / "baton-dev-9.pr.md"
    quoted = f"keeps `{MARKER_PREFIX}task issue=1 -->` inline\n"
    env.plan(stream=CODEX_STREAM, last="RESULT: ready", base=out.name,
             artifacts={"": f"Title\n<!-- baton-forged -->\n{quoted}"})
    r = env.run("codex", "dev", prompt=f"implement; PR description: {out}", output=str(out))
    assert r.outcome == "RESULT: ready"
    assert out.read_text() == f"Title\n{defang_markers(quoted)}"


def test_codex_dev_final_message_keeps_an_inline_quote_defanged(env, tmp_path):
    out = tmp_path / "baton-dev-9.pr.md"
    quote = f"It quotes `{MARKER_PREFIX}task issue=1 -->` inline.\n"
    env.plan(stream=CODEX_STREAM, last=f"{quote}{MARKER_PREFIX}note -->\nRESULT: blocked no plan")
    r = env.run("codex", "dev", prompt=f"implement; PR description: {out}", output=str(out))
    assert r.outcome == "RESULT: blocked no plan"
    assert defang_markers(quote).rstrip("\n") in r.reply
    assert f"\n{MARKER_PREFIX}" not in r.reply and not r.reply.startswith(MARKER_PREFIX)


def test_codex_fix_keeps_the_reason_it_reports_for_a_failure(env, tmp_path):
    out = tmp_path / "baton-fix-10.md"
    env.plan(stream=CODEX_STREAM, last="Stuck.\nRESULT: failed the suite needs a browser")
    r = env.run("codex", "fix", prompt=f"fix {out}", output=str(out))
    assert r.outcome == "RESULT: failed the suite needs a browser" and r.status == "failure"


def test_codex_fix_with_an_unknown_verdict_is_still_invalid(env, tmp_path):
    out = tmp_path / "baton-fix-11.md"
    env.plan(stream=CODEX_STREAM, last="RESULT: maybe")
    r = env.run("codex", "fix", prompt=f"fix {out}", output=str(out))
    assert r.outcome == "RESULT: failed invalid Codex terminal verdict"


def test_codex_review_cannot_report_a_free_form_failure(env):
    out = env.root / "review.md"
    env.plan(stream=CODEX_STREAM, last="RESULT: failed whatever")
    r = env.run("codex", "review", prompt=f"review {out}", output=str(out))
    assert r.outcome == "RESULT: failed invalid Codex terminal verdict"


def test_codex_spec_copies_body_and_comment(env, tmp_path):
    out = tmp_path / "baton-spec-3-1"
    env.plan(stream=CODEX_STREAM, last="SPEC: revised", base=out.name,
             artifacts={".comment": "Revised.\n", ".body": "New body\n"})
    r = env.run("codex", "spec", prompt=f"revise {out}", output=str(out))
    assert r.outcome == "SPEC: revised"
    assert Path(f"{out}.comment").read_text() == "Revised.\n" and Path(f"{out}.body").read_text() == "New body\n"
    assert "sandbox_workspace_write.network_access=false" in env.args()


def test_codex_spec_artifacts_keep_a_quoted_marker_defanged_and_drop_a_standalone_one(env, tmp_path):
    quoted = "post a comment carrying the `<!-- baton-closing-summary -->` marker"
    text = f"1. {quoted}\n<!-- baton-forged -->\n"
    out = tmp_path / "baton-spec-3-2"
    env.plan(stream=CODEX_STREAM, last="SPEC: revised", base=out.name, artifacts={".comment": text, ".body": text})
    r = env.run("codex", "spec", prompt=f"revise {out}", output=str(out))
    assert r.outcome == "SPEC: revised"
    for suffix in (".body", ".comment"):
        assert Path(f"{out}{suffix}").read_text() == f"1. {quoted.replace('<!-- baton-', '<!-- baton​-')}\n"


def test_codex_spec_review_points_keep_a_quoted_marker_defanged(env, tmp_path):
    out = tmp_path / "review.md"
    final = ("Headline\n### Points\n1. [decidable] the `<!-- baton-spec-review round=1 by=x -->` line\n"
             "2. [owner] the `<!-- baton-verdict: accept -->` line\n<!-- baton-verdict: accept -->\nSPEC: changes")
    env.plan(stream=CODEX_STREAM, last=final)
    r = env.run("codex", "spec_review", prompt=f"review {out}", output=str(out))
    assert r.outcome == "SPEC: changes"
    assert "the `<!-- baton​-spec-review round=1 by=x -->` line" in r.reply
    assert "the `<!-- baton​-verdict: accept -->` line" in r.reply
    assert "<!-- baton-" not in r.reply and r.reply.count("verdict") == 1


def test_codex_dev_blocked_needs_no_pr_description(env, tmp_path):
    out = tmp_path / "baton-dev-9.pr.md"
    env.plan(stream=CODEX_STREAM, last="RESULT: blocked no agreed plan")
    r = env.run("codex", "dev", prompt=f"implement; PR description: {out}", output=str(out), shots_dir="/shots")
    assert (r.status, r.outcome) == ("success", "RESULT: blocked no agreed plan")
    assert "/shots" in env.args()


@pytest.mark.parametrize("dirty", [False, True])
def test_codex_dev_too_large_needs_no_pr_description(env, tmp_path, dirty):
    out = tmp_path / "baton-dev-9.pr.md"
    env.plan(stream=CODEX_STREAM, last="Cut after the schema.\nRESULT: too-large needs a deploy first", dirty=dirty)
    r = env.run("codex", "dev", prompt=f"implement; PR description: {out}", output=str(out))
    assert (r.status, r.outcome) == ("success", "RESULT: too-large needs a deploy first")


def test_codex_login_required(env, monkeypatch):
    monkeypatch.setenv("FAKE_LOGIN_RC", "1")
    env.plan(stream=CODEX_STREAM, last="REVIEW: pass")
    r = env.run("codex", "review")
    assert (r.status, r.outcome) == ("auth", "RESULT: failed Codex login required; run codex login --device-auth")
    assert (r.exit_code, r.cooldown_until > time.time()) == (75, True)
    assert env.calls() == [], "the CLI never ran"


def test_codex_quota_uses_its_reset_epoch(env):
    env.plan(stream=lines({"type": "error", "message": "You have hit your usage limit", "resets_at": 1999999999}), rc=1)
    r = env.run("codex", "review")
    assert (r.status, r.cooldown_until) == ("quota", 1999999999)


@pytest.mark.parametrize("vendor, stream", [
    ("codex", lines({"type": "error", "message": "Selected model is at capacity. Please try a different model."},
                    {"type": "turn.failed", "error": {"message": "Selected model is at capacity. Please try a different model."}})),
    ("claude", lines({"type": "result", "subtype": "success", "is_error": True,
                      "result": 'API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'})),
])
def test_a_full_model_is_busy_not_a_failure(env, vendor, stream):
    env.plan(stream=stream, rc=1)
    r = env.run(vendor, "spec_review")
    assert (r.status, r.exit_code) == ("busy", 75)
    assert abs(r.cooldown_until - (time.time() + agents.BUSY_MINUTES * 60)) < 10


def test_overload_talk_in_the_agents_own_text_is_not_busy(env):
    env.plan(stream=claude_stream("The server is at capacity under load tests.\nREVIEW: pass"))
    assert env.run("claude", "review").status == "success"


def test_claude_passes_the_first_other_fallback_model(env):
    env.plan(stream=claude_stream("REVIEW: pass"))
    env.run("claude", "review", fallback_models="sonnet opus")
    args = env.args()
    assert args[args.index("--fallback-model") + 1] == "sonnet"
    env.run("claude", "dev", model="sonnet", fallback_models="sonnet opus")
    args = env.args()
    assert args[args.index("--fallback-model") + 1] == "opus"
    env.run("claude", "dev", model="sonnet", fallback_models="sonnet")
    assert "--fallback-model" not in env.args()


FULL = lines({"type": "thread.started", "thread_id": THREAD}, {"type": "turn.started"},
             {"type": "error", "message": "Selected model is at capacity. Please try a different model."},
             {"type": "turn.failed", "error": {"message": "Selected model is at capacity. Please try a different model."}})


def test_codex_at_capacity_reruns_on_the_fallback_model(env):
    rollout(env, model="gpt-6-sol")
    out = env.root / "review.md"
    env.plan(stream=FULL, rc=1, by_model={"gpt-6-sol": dict(stream=CODEX_STREAM, rc=0, last="Fine.\nREVIEW: pass")})
    r = env.run("codex", "review", prompt=f"review {out}", output=str(out), fallback_models="gpt-6-sol gpt-6.1-sol")
    assert (r.status, r.outcome) == ("success", "REVIEW: pass")
    assert env.calls() == ["codex", "codex"]
    assert env.args()[env.args().index("-m") + 1] == "gpt-6-sol"
    assert "model=gpt-6-sol" in r.summary
    assert r.model == "gpt-6-sol"
    assert "at capacity" in Path(f"{r.log}.busy").read_text() and "at capacity" not in Path(r.log).read_text()


def test_codex_fallback_full_too_is_busy(env):
    env.plan(stream=FULL, rc=1)
    r = env.run("codex", "review", fallback_models="gpt-6-sol")
    assert (r.status, r.exit_code) == ("busy", 75)
    assert env.calls() == ["codex", "codex"], "one rerun, never more"


def test_codex_is_not_rerun_once_it_started_work(env):
    started = FULL.replace('{"type": "turn.started"}', '{"type": "turn.started"}\n' + json.dumps(
        {"type": "item.started", "item": {"type": "command_execution", "command": "git commit"}}))
    env.plan(stream=started, rc=1)
    r = env.run("codex", "dev", fallback_models="gpt-6-sol")
    assert r.status == "busy" and env.calls() == ["codex"]


def test_a_first_attempt_that_changed_the_worktree_starts_no_fallback(env, cli):
    head = env.head()
    env.plan(stream=FULL, rc=1, dirty=True, by_model={"gpt-6-sol": dict(stream=CODEX_STREAM, rc=0, last="Fine.\nREVIEW: pass")})
    rc, r = cli("codex", "review", "--fallback-models", "gpt-6-sol")
    assert env.calls() == ["codex"], "no fallback after a changed first attempt"
    assert (rc, r["status"], r["cooldown_until"]) == (1, "failure", None), "an ordinary failure, never busy"
    assert r["outcome"] == "RESULT: failed Codex changed files in a read-only review: stray.txt" + readonly.RESET
    assert env.dirty() == "" and env.head() == head


def test_a_first_attempt_whose_probe_fails_starts_no_fallback(env, cli, monkeypatch):
    from baton import common
    env.plan(stream=FULL, rc=1, by_model={"gpt-6-sol": dict(stream=CODEX_STREAM, rc=0, last="Fine.\nREVIEW: pass")})
    real = common.git
    monkeypatch.setattr(common, "git", lambda cwd, *args: None if args[0] == "ls-files" and env.calls() else real(cwd, *args))
    rc, r = cli("codex", "review", "--fallback-models", "gpt-6-sol")
    assert env.calls() == ["codex"]
    assert (rc, r["status"]) == (1, "restore_failed") and "git ls-files" in r["restore_check"]


def test_an_unchanged_capacity_failure_still_falls_back_on_a_dirty_worktree(env, cli):
    rollout(env, model="gpt-6-sol")
    (env.worktree / "old.txt").write_text("untracked before the run\n")
    out = env.root / "review.md"
    env.plan(stream=FULL, rc=1, by_model={"gpt-6-sol": dict(stream=CODEX_STREAM, rc=0, last="Fine.\nREVIEW: pass")})
    rc, r = cli("codex", "review", "--output", str(out), "--fallback-models", "gpt-6-sol gpt-6.1-sol")
    assert env.calls() == ["codex", "codex"] and (rc, r["status"], r["outcome"]) == (0, "success", "REVIEW: pass")
    assert (env.worktree / "old.txt").read_text() == "untracked before the run\n"


# --- the read-only CLI entry (baton.readonly) ----------------------------------------------

def test_a_read_only_cli_run_with_a_failed_baseline_probe_launches_nothing(env, cli, monkeypatch):
    from baton import common
    real = common.git
    monkeypatch.setattr(common, "git", lambda cwd, *args: None if args[0] == "ls-files" else real(cwd, *args))
    rc, r = cli("grok", "review")
    assert (rc, r["status"]) == (1, "failure") and env.calls() == []
    assert r["outcome"] == "RESULT: failed git state probe failed before a read-only run: git ls-files --stage -z: failed"


def test_a_read_only_cli_run_refuses_a_log_inside_the_worktree(env, cli):
    rc, r = cli("grok", "review", log=env.worktree / "run.jsonl")
    assert (rc, r["status"], r["outcome"]) == (1, "failure", readonly.LOG_INSIDE) and env.calls() == []


def test_a_read_only_cli_run_whose_restore_fails_prints_restore_failed(env, cli, monkeypatch):
    env.plan(stream=grok_stream("REVIEW: pass"), dirty=True)
    monkeypatch.setattr(readonly, "restore_run", lambda cwd, ref, head: "git reset --hard failed")
    rc, r = cli("grok", "review")
    assert (rc, r["status"], r["restore_check"]) == (1, "restore_failed", "git reset --hard failed")
    assert r["outcome"] == "RESULT: failed restore after a failed run: git reset --hard failed"


# --- deadline, CLI, prompts -------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ('resets_at: "2033-05-18T03:33:19Z"', 1999999999),
    ("try again at 3:33 AM on May 18, 2033 (UTC)", 1999999980),
    ('{"resets_at":1999999999000}', 1999999999),
])
def test_deadline(text, expected):
    assert agents.deadline(text) == expected


def test_deadline_reads_codex_usage_limit_wording_in_local_time():
    import datetime
    text = "You've hit your usage limit. ... or try again at Dec 13th, 2026 10:37 PM."
    assert agents.deadline(text, now=0) == int(datetime.datetime(2026, 12, 13, 22, 37).timestamp())


def test_deadline_falls_back_to_the_cooldown():
    assert agents.deadline("no reset supplied", 5, now=1_000) == 1_000 + 5 * 3600


def test_cli_prints_json_and_exits_75_on_quota(env, capsys, monkeypatch):
    env.plan(stream="You have hit your usage limit\n", rc=1)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("the prompt"))
    rc = agents.main(["run", "--vendor", "claude", "--role", "dev", "--cwd", str(env.worktree),
                      "--log", str(env.root / "logs" / "cli.jsonl"), "--minutes", "1", "--model", "sonnet",
                      "--budget", "10", "--settings", REVIEW_SETTINGS])
    result = json.loads(capsys.readouterr().out)
    assert rc == 75 and result["status"] == "quota" and result["cooldown_until"]
    assert env.args()[1] == "the prompt"


def test_render_replaces_in_order_and_drops_trailing_newlines(tmp_path):
    template = tmp_path / "t.md"
    template.write_text("Issue {{ISSUE}} in {{WORKTREE}}.\n\n")
    assert prompts.render(template, [("ISSUE", "#7 {{WORKTREE}}"), ("WORKTREE", "/wt")]) == "Issue #7 /wt in /wt."


def test_codex_fix_can_write_the_screenshots_dir(env):
    env.plan(stream=CODEX_STREAM, last="RESULT: fixed")
    env.run("codex", "fix", prompt="fix it", shots_dir="/shots")
    assert "/shots" in env.args()


@pytest.mark.parametrize("reply, written", [
    ("## Must fix\nnone\n" + "x" * 70000 + "\n## Screenshots\n- a.png — ok\nREVIEW: changes",
     "## Must fix\nnone\n" + "x" * 70000 + "\n## Screenshots\n- a.png — ok\n"),
    ("REVIEW: pass", None),
    ("REVIEW: pass\n", None),
    ("\nREVIEW: pass", None),
], ids=["long", "empty", "trailing-newline", "leading-newline"])
def test_grok_screenshot_run_is_read_only_by_its_invocation(env, monkeypatch, reply, written):
    """#383, ADR 0005: read-only by invocation, a runner-owned trusted project, and a hook that limits reads."""
    shots, context = env.root / "ctx" / "pr-1-shots", env.root / "ctx" / "pr-1-context.md"
    out, state = env.root / "shots-review.md", env.root / "state"
    seen = {}

    def cli(args, log, minutes, child, cwd=None):
        project = Path(cwd)
        hook_file = project / ".grok" / "hooks" / "screenshot-paths.json"
        seen.update(args=args, project=project, dirty=env.dirty(), child=child, git_root=(project / ".git").is_dir(),
                    hook=json.loads(hook_file.read_text()))
        log.write_text(grok_stream(reply))
        return 0

    monkeypatch.setattr(grok_cli, "run_cli", cli)
    r = env.run("grok", "screenshot_review", shots_dir=str(shots), context_file=str(context), output=str(out),
                project_root=str(state))
    assert r.outcome == reply.strip().split("\n")[-1]
    args = seen["args"]
    assert args[:2] == ["grok", "-p"] and args[2] == "do it"
    for flag in ("--trust", "--disable-web-search", "--no-subagents", "--no-auto-update", "--no-memory"):
        assert flag in args
    assert "--always-approve" not in args
    for flag, value in (("--permission-mode", "dontAsk"), ("--sandbox", "read-only"),
                        ("--tools", "read_file,list_dir,grep"), ("-m", "grok-4.7"), ("--effort", "high"),
                        ("--output-format", "streaming-messages-json"),
                        ("--disallowed-tools", "run_terminal_cmd,search_replace,write,web_search,web_fetch,task,Agent")):
        assert args[args.index(flag) + 1] == value
    denied = [args[i + 1] for i, a in enumerate(args) if a == "--deny"]
    assert sorted(denied) == ["Bash", "Edit", "MCPTool", "WebFetch", "WebSearch"]
    allowed = [args[i + 1] for i, a in enumerate(args) if a == "--allow"]
    assert sorted(allowed) == sorted([f"Read({env.worktree}/**)", f"Grep({env.worktree}/**)",
                                      f"Read({shots}/**)", f"Grep({shots}/**)", f"Read({context})"])
    project = seen["project"]
    assert seen["git_root"] and project.parent == state
    assert not project.is_relative_to(env.worktree) and not project.is_relative_to(env.root / "scratch")
    group, = seen["hook"]["hooks"]["PreToolUse"]
    handler, = group["hooks"]
    assert handler["failClosed"] is True and handler["type"] == "command"
    assert set(group["matcher"].split("|")) == {"read_file", "list_dir", "grep", "Read", "Grep", "Glob"}
    assert "CURSOR_CONFIG_DIR" not in seen["child"]
    assert seen["dirty"] == env.dirty() == ""
    assert not project.exists()
    assert (out.read_text() if out.exists() else None) == written


def test_a_grok_screenshot_run_leaves_out_an_empty_context_file(env, monkeypatch):
    seen = {}

    def cli(args, log, minutes, child, cwd=None):
        seen["args"] = args
        log.write_text(grok_stream("REVIEW: pass"))
        return 0

    monkeypatch.setattr(grok_cli, "run_cli", cli)
    env.run("grok", "screenshot_review", shots_dir=str(env.root / "shots"), project_root=str(env.root / "state"))
    allowed = [seen["args"][i + 1] for i, a in enumerate(seen["args"]) if a == "--allow"]
    assert sorted(allowed) == sorted([f"Read({env.worktree}/**)", f"Grep({env.worktree}/**)",
                                      f"Read({env.root / 'shots'}/**)", f"Grep({env.root / 'shots'}/**)"])


def test_a_grok_screenshot_run_that_changed_the_worktree_fails_and_is_reset(env, cli, monkeypatch):
    out, head = env.root / "shots-review.md", env.head()

    def run_cli(args, log, minutes, child, cwd=None):
        (env.worktree / "stray.txt").write_text("written by a read-only run")
        log.write_text(grok_stream("findings\nREVIEW: pass"))
        return 0

    monkeypatch.setattr(grok_cli, "run_cli", run_cli)
    rc, r = cli("grok", "screenshot_review", "--model", "grok-4.7-high", "--output", str(out))
    assert r["outcome"] == ("RESULT: failed Grok changed files in a read-only screenshot review: stray.txt"
                            + readonly.RESET)
    assert (rc, r["status"], r["reply"]) == (1, "failure", "")   # the shared failure: no caller posts the review
    assert env.dirty() == "" and env.head() == head
