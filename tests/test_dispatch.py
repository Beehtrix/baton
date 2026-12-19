"""baton.dispatch and baton.hooks: one run from start to settled, with the telemetry
record around it, against fake CLIs and a fake bin/telemetry.py. Ported from the telemetry
and dispatch sections of tests/roles.sh and tests/cooldown.sh."""
from conftest import fake_agent_run, grok_stream, runner_log, runs_counter
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from baton import dispatch, hooks
from conftest import in_flight, without_tier_tables
from test_agents import CODEX_STREAM, FAKE_CLI, GROK_INIT, TRANSPORT_DIAGNOSTICS, claude_stream, lines

REAL_SETTINGS = str(Path(dispatch.__file__).resolve().parents[1] / "bin" / "settings.json")
FAKE_TELEMETRY = f"""#!{sys.executable}
import json, os, pathlib, sys
root = pathlib.Path(os.environ["FAKE_TELEMETRY"])
args = sys.argv[3:]
with open(root / "calls", "a") as f:
    f.write(json.dumps(args) + "\\n")
if (root / "fails").exists():
    sys.exit(1)
action = args[2]
if action == "begin":
    print("12345678-1234-1234-1234-123456789abc 1234567890abcdef1234567890abcdef 1234567890abcdef pipe-1")
elif action == "task":
    print("pipe-1")
elif action == "must-fix":
    print(2)
elif action == "fix-answers":
    print("3 1")
elif action == "ci-result":
    print("pass")
"""


@pytest.fixture
def runner(tmp_path, monkeypatch):
    fake, bin_dir, state, logs = tmp_path / "fake", tmp_path / "bin", tmp_path / "state", tmp_path / "logs"
    for directory in (fake, bin_dir, state, logs, tmp_path / "tel"):
        directory.mkdir()
    for cli in ("claude", "grok", "codex"):
        (fake / cli).write_text(FAKE_CLI)
        (fake / cli).chmod(0o755)
    (fake / "timeout").write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    (fake / "timeout").chmod(0o755)
    (bin_dir / "telemetry.py").write_text(FAKE_TELEMETRY)
    (bin_dir / "telemetry.py").chmod(0o755)
    for name, value in (("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}"), ("FAKE_DIR", str(fake)),
                        ("FAKE_TELEMETRY", str(tmp_path / "tel")), ("HOME", str(tmp_path / "home")),
                        ("CODEX_HOME", str(tmp_path / "codex-home")), ("STATE", str(state)),
                        ("LOGS", str(logs)), ("GH_REPO", "owner/app")):
        monkeypatch.setenv(name, value)
    wt = tmp_path / "wt"
    wt.mkdir()
    git = ["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git[:3], "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True)

    class Runner:
        env = {"STATE": str(state), "LOGS": str(logs), "SELF_DIR": str(bin_dir), "GH_REPO": "owner/app",
               "MAX_MINUTES": "1", "GROK_MAX_MINUTES": "1", "MODEL_REVIEW": "opus", "BUDGET_REVIEW": "4",
               "MODEL_GROK": "auto", "MODEL_CODEX_REVIEW": "gpt-test", "MODEL_SPEC": "opus", "BUDGET_SPEC": "4",
               "COOLDOWN_HOURS": "5", "ISSUE": "142", "PR": "168", "ROUND": "0",
               "BATON_TELEMETRY_ITEM": str(tmp_path / "item.json")}
        root, state_dir, worktree = tmp_path, state, wt

        def plan(self, **plan):
            (fake / "plan.json").write_text(json.dumps(plan))

        def enable_telemetry(self):
            (bin_dir / "telemetry-enabled").touch()

        def run(self, vendor="claude", role="review", tag="t", prompt="p", **options):
            return dispatch.dispatch(vendor, role, prompt, tag, str(wt), env={**self.env, **options.pop("env", {})},
                                     settings=options.pop("settings", REAL_SETTINGS), **options)

        def runner_log(self):
            return [line.split(" ", 3)[3] for line in runner_log(logs).splitlines()]   # after time and [owner/name]

        def child_env(self):
            return json.loads((fake / "env.json").read_text())

        def calls(self):
            path = tmp_path / "tel" / "calls"
            return [json.loads(line)[2:] for line in path.read_text().splitlines()] if path.exists() else []

        def fail_telemetry(self):
            (tmp_path / "tel" / "fails").touch()

    return Runner()


# --- dispatch ----------------------------------------------------------------------------

def test_a_run_is_counted_logged_and_settled(runner):
    runner.plan(stream=claude_stream("fine\nREVIEW: pass"))
    out = runner.run()
    assert (out["rc"], out["status"], out["outcome"], out["defer"]) == (0, "success", "REVIEW: pass", "")
    assert "fine" in out["reply"]
    assert runs_counter(runner.state_dir) == "1\n"
    log = runner.runner_log()
    assert log[0].startswith("start t (claude review, opus) in ") and log[1].startswith("end t rc=0 ")
    assert log[2] == "t: vendor=claude outcome=success rc=0"
    assert json.loads((runner.state_dir / "credential-claude.json").read_text())["result"] == "authenticated"


def test_a_vendor_in_cooldown_defers_without_running(runner):
    (runner.state_dir / "claude-cooldown-until").write_text("1999999999\n")
    out = runner.run()
    assert (out["rc"], out["status"], out["outcome"], out["reply"]) == (75, "deferred", "", None)
    assert out["defer"] == "cooldown until epoch 1999999999"
    assert not (runner.root / "fake" / "calls").exists() and runner.runner_log() == []
    assert not list(runner.state_dir.glob("runs-*"))


def test_an_unknown_vendor_fails_before_anything_else(runner, capsys):
    out = runner.run("gemini")
    assert (out["rc"], out["status"], out["outcome"]) == (1, "", "RESULT: failed unknown vendor gemini")
    assert "unknown vendor gemini" in capsys.readouterr().err and not list(runner.state_dir.glob("*runs-*"))


def test_a_quota_error_rests_the_vendor_and_defers(runner):
    runner.plan(stream="You have hit your usage limit\n", rc=1)
    out = runner.run()
    assert (out["rc"], out["status"]) == (75, "quota") and out["defer"].startswith("quota exhausted; cooldown until")
    assert (runner.state_dir / "claude-cooldown-until").read_text().strip().isdigit()
    assert runner.run()["status"] == "deferred"


def test_a_failed_login_before_the_run_is_an_auth_deferral(runner, monkeypatch):
    monkeypatch.setenv("FAKE_LOGIN_RC", "1")
    out = runner.run("codex", "review", env={"CODEX_MAX_MINUTES": "1"})
    assert (out["rc"], out["status"]) == (75, "auth") and out["defer"].startswith("authentication failed")
    assert json.loads((runner.state_dir / "credential-codex.json").read_text())["result"] == "auth_expired"


# --- telemetry around a run ------------------------------------------------------------------

def test_telemetry_is_off_without_the_enabled_file(runner):
    runner.plan(stream=claude_stream("REVIEW: pass"))
    runner.run()
    assert runner.calls() == [] and "TRACEPARENT" not in runner.child_env()


def test_codex_gets_the_run_context_in_its_child_only(runner):
    runner.enable_telemetry()
    day = runner.root / "codex-home" / "sessions" / "2026" / "10" / "26"
    day.mkdir(parents=True)
    (day / "rollout-2026-10-26T04-01-27-01a10000-0000-7000-8000-000000000002.jsonl").write_text(
        lines({"type": "turn_context", "payload": {"model": "gpt-5.5-codex", "effort": None}}))
    runner.plan(stream=CODEX_STREAM, last="ok\nREVIEW: pass\n")
    out = runner.run("codex", "review", env={"CODEX_MAX_MINUTES": "1"}, output=str(runner.root / "review.md"))
    assert out["status"] == "success"
    child = runner.child_env()
    assert child["TRACEPARENT"] == "00-1234567890abcdef1234567890abcdef-1234567890abcdef-01"
    assert child["OTEL_RESOURCE_ATTRIBUTES"] == ("baton.run_id=12345678-1234-1234-1234-123456789abc,baton.role=review,"
                                                 "baton.issue=142,baton.pr=168,baton.stage=review,baton.pipeline_id=pipe-1")
    assert child["OTEL_METRIC_EXPORT_INTERVAL"] == "1000"
    assert not {"TRACEPARENT", "OTEL_RESOURCE_ATTRIBUTES"} & set(os.environ)
    begin, end = runner.calls()[0], runner.calls()[-1]
    assert begin[:2] == ["begin", "codex"] and begin[2] == "review" and begin[begin.index("--repo") + 1] == "owner/app"
    assert end[0] == "end" and end[2:3] == ["success"]


def test_begin_carries_the_run_log_path(runner):
    runner.enable_telemetry()
    runner.plan(stream=claude_stream("REVIEW: pass"))
    out = runner.run()
    begin = next(call for call in runner.calls() if call[0] == "begin")
    assert out["log"]
    assert begin[begin.index("--log") + 1] == out["log"]


def test_the_real_ledger_stores_the_run_log_path(runner):
    """The fake CLI only sees argv; here the real bin/telemetry.py opens the record (#992)."""
    from conftest import full_text
    config = runner.root / "runner.toml"
    config.write_text(full_text().replace('logs = "~/.local/state/baton/logs"', f'logs = "{runner.root / "logs"}"'))
    real = Path(dispatch.__file__).resolve().parents[1] / "bin" / "telemetry.py"
    wrapper = runner.root / "bin" / "telemetry.py"
    wrapper.write_text(f"#!{sys.executable}\nimport os, sys\n"
                       f"argv = [sys.executable, {str(real)!r}, '--runner-config', {str(config)!r}, *sys.argv[3:]]\n"
                       "os.execv(argv[0], argv)\n")
    runner.enable_telemetry()
    runner.plan(stream=claude_stream("REVIEW: pass"))
    out = runner.run()
    records = [json.loads(path.read_text()) for path in runner.state_dir.rglob("runs/*.json")]
    assert out["log"] and [record.get("log") for record in records] == [str(Path(out["log"]).resolve())]


def test_claude_exports_metrics_only_to_the_loopback_collector(runner):
    runner.enable_telemetry()
    runner.plan(stream=claude_stream("REVIEW: pass"))
    runner.run()
    child = runner.child_env()
    assert (child["CLAUDE_CODE_ENABLE_TELEMETRY"], child["OTEL_METRICS_EXPORTER"], child["OTEL_LOGS_EXPORTER"],
            child["OTEL_TRACES_EXPORTER"]) == ("1", "otlp", "none", "none")
    assert child["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"] == "http://127.0.0.1:4320/v1/metrics"
    assert "CLAUDE_CODE_ENABLE_TELEMETRY" not in os.environ


GROK_METRIC_ENV = {
    "GROK_EXTERNAL_OTEL": "1",
    "OTEL_METRICS_EXPORTER": "otlp",
    "OTEL_LOGS_EXPORTER": "none",
    "OTEL_TRACES_EXPORTER": "none",
    "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http/protobuf",
    "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE": "delta",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://127.0.0.1:4321/v1/metrics",
    "OTEL_METRICS_INCLUDE_SESSION_ID": "0",
    "OTEL_METRIC_EXPORT_INTERVAL": "1000",
}


def _grok_child(runner, role="review", **env):
    runner.plan(stream=grok_stream("RESULT: ready"))
    out = runner.run("grok", role, env=env)
    assert out["status"] == "success"
    return runner.child_env()


def test_grok_exports_metrics_only_to_the_loopback_collector(runner):
    runner.enable_telemetry()
    child = _grok_child(runner)
    assert {key: child[key] for key in GROK_METRIC_ENV} == GROK_METRIC_ENV
    assert "GROK_EXTERNAL_OTEL" not in os.environ


def test_grok_telemetry_stays_off_without_the_enabled_file(runner):
    child = _grok_child(runner)
    assert "GROK_EXTERNAL_OTEL" not in child
    assert "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT" not in child


def test_grok_credential_restrictions_win_over_secret_overrides(runner):
    secrets = runner.root / "secrets"
    secrets.write_text('GH_TOKEN="real-token"\nGITHUB_TOKEN=also-real\n'
                       'GIT_SSH_COMMAND=ssh\nGIT_TERMINAL_PROMPT=1\n')
    runner.enable_telemetry()
    child = _grok_child(runner, "dev", SECRET_ENV_FILE=str(secrets),
                        SECRET_ENV_KEYS="GH_TOKEN GITHUB_TOKEN GIT_SSH_COMMAND GIT_TERMINAL_PROMPT")
    assert (child["GH_TOKEN"], child["GITHUB_TOKEN"], child["GIT_SSH_COMMAND"],
            child["GIT_TERMINAL_PROMPT"]) == ("no-github-for-grok", "", "/bin/false", "0")
    assert child["GROK_EXTERNAL_OTEL"] == "1"
    assert child["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"] == "http://127.0.0.1:4321/v1/metrics"


@pytest.mark.parametrize("caller", ["worker", "standalone"])
def test_claude_quota_probe_alias_matches_cli_and_telemetry(runner, monkeypatch, caller):
    from dataclasses import replace
    from types import SimpleNamespace
    from baton import quota_worker, session, settle
    from baton.config import load

    env = session.resolve(runner.env)
    path = runner.root / "routes.toml"
    path.write_text(env.config.source.read_text().replace('claude_probe = "haiku"',
                                                         'claude_probe = "claude-haiku-4-5"'))
    loaded = load(path, home=runner.root / 'home')
    vendors = tuple(v for v in loaded.vendors if v.id == 'claude')
    quota = replace(loaded.quota, vendor_pool=('claude',), vendor_extra=(),
                    caps=(('claude', loaded.cap('claude')),))
    paths = replace(loaded.paths, state=runner.state_dir, logs=runner.root / 'logs')
    env.config = replace(loaded, quota=quota, vendors=vendors, paths=paths)
    resolve = session.resolve
    monkeypatch.setattr(session, "resolve", lambda value=None: resolve(env if value is None else value))
    runner.plan(stream=claude_stream("ok"))
    requests = []

    def begin(vendor, role, minutes, *, requested_model):
        requests.append((vendor, role, requested_model))

    monkeypatch.setattr(settle.telemetry, "from_env", lambda: SimpleNamespace(begin=begin, end=lambda *args: None))
    if caller == "worker":
        quota_worker.run(env.config)
    else:
        settle.main(["probe", "claude"])
    args = json.loads((runner.root / "fake" / "args.json").read_text())
    assert args[args.index("--model") + 1] == "claude-haiku-4-5"
    assert requests == [("claude", "probe", "claude-haiku-4-5")]


@pytest.mark.parametrize("role", ["spec_review", "spec", "review", "screenshot_review", "fix"])
def test_short_read_mostly_claude_runs_write_five_minute_cache(runner, role):
    runner.plan(stream=claude_stream("fine\nREVIEW: pass"))
    runner.run(role=role)
    assert runner.child_env()["FORCE_PROMPT_CACHING_5M"] == "1"


def test_a_dev_run_that_waits_on_long_tests_keeps_the_longer_cache(runner):
    runner.plan(stream=claude_stream("fine\nRESULT: ready"))
    runner.run(role="dev", env={"MODEL_DEV": "sonnet", "BUDGET_DEV": "1"})
    assert "FORCE_PROMPT_CACHING_5M" not in runner.child_env()


def test_other_vendors_never_get_the_claude_cache_switch(runner):
    runner.plan(stream=CODEX_STREAM)
    runner.run(vendor="codex", role="review")
    assert "FORCE_PROMPT_CACHING_5M" not in runner.child_env()


def test_a_failing_telemetry_never_changes_the_result(runner):
    runner.enable_telemetry()
    runner.fail_telemetry()
    runner.plan(stream=claude_stream("REVIEW: pass"))
    out = runner.run()
    assert (out["rc"], out["outcome"]) == (0, "REVIEW: pass")
    assert "TRACEPARENT" not in runner.child_env() and "CLAUDE_CODE_ENABLE_TELEMETRY" not in runner.child_env()


# --- the hooks ---------------------------------------------------------------------------------

def make_hooks(runner, **context):
    runner.enable_telemetry()
    return hooks.Telemetry(runner.env["SELF_DIR"], runner.env["STATE"], "owner/app", runner.env["BATON_TELEMETRY_ITEM"],
                           **context)


def test_a_task_event_keeps_the_pipeline_for_the_next_one(runner):
    telemetry = make_hooks(runner, issue=142, pr=168)
    telemetry.task("handoff", "handoff", "--reason", "fix_run_failed")
    telemetry.task("merged", "merged")
    first, second = runner.calls()
    assert first[:9] == ["task", "handoff", "--repo", "owner/app", "--issue", "142", "--pr", "168", "--key"]
    assert "--pipeline" not in first and second[second.index("--pipeline") + 1] == "pipe-1"


@pytest.mark.parametrize("outcome, verdict", [("REVIEW: pass", "pass"), ("REVIEW: changes x", "changes"),
                                              ("SPEC: reject", "reject")])
def test_a_verdict_carries_only_codes_and_a_count(runner, outcome, verdict):
    telemetry = make_hooks(runner, pr=168)
    kind = "spec_review" if outcome.startswith("SPEC") else "review"
    telemetry.verdict(kind, "codex", "a" * 40, 2, outcome, "secret review text")
    call = runner.calls()[-1]
    assert call[call.index("--verdict") + 1] == verdict and call[call.index("--key") + 1] == f"{kind}:2:{'a' * 40}"
    assert ("--must-fix" in call) == (kind == "review")
    assert "secret review text" not in " ".join(call)


def test_no_verdict_line_records_nothing(runner):
    make_hooks(runner).verdict("review", "codex", "a" * 40, 1, "RESULT: failed", "")
    assert runner.calls() == []


def test_a_fix_event_needs_the_last_run(runner):
    telemetry = make_hooks(runner)
    telemetry.fix("claude", 1, "answers")
    assert runner.calls() == []
    telemetry._remember(last_run_id="run-7")
    telemetry.fix("claude", 1, "answers")
    call = runner.calls()[-1]
    assert call[call.index("--adopted") + 1:call.index("--adopted") + 2] == ["3"] and "run-7" in call


def test_ci_result_is_unknown_when_the_head_moved(runner, tmp_path, monkeypatch):
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "gh").write_text('#!/bin/sh\ncase "$*" in *headRefOid*) printf %040d 2;; *) echo "[]";; esac\n')
    (stubs / "timeout").write_text('#!/bin/sh\nshift\nexec "$@"\n')
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stubs}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GH_REPO", "owner/app")
    make_hooks(runner, pr=168).ci(168, 0, "%040d" % 1)
    call = runner.calls()[-1]
    assert call[call.index("--ci-result") + 1] == "unknown"


def test_a_run_in_flight_does_not_defer_another_run_of_its_vendor(runner):
    runner.plan(stream=claude_stream("fine\nREVIEW: pass"))
    with in_flight(runner.state_dir, 'claude'):
        out = runner.run()
    assert (out['rc'], out['outcome'], out['defer']) == (0, 'REVIEW: pass', '')


def test_a_run_in_flight_does_not_stop_a_probe_and_a_probe_does_not_stop_a_run(runner, monkeypatch):
    from baton import settle
    runner.plan(stream=claude_stream("fine\nREVIEW: pass"))
    probes, during_probe = [], []

    def probe_request(state, logs, vendor, model, settings=None):
        probes.append(vendor)
        monkeypatch.setattr(dispatch.agents, "run", real_run)
        during_probe.append(runner.run())

    def run_and_probe(request, real):
        monkeypatch.setattr(settle, "_probe", probe_request)
        probes.append(settle.probe(str(runner.state_dir), str(runner.root / "logs"), "claude", "m",
                                   needed=lambda: True))
        return real()

    real_run = fake_agent_run(monkeypatch, run_and_probe)
    out = runner.run()
    assert probes == ["claude", True] and out["outcome"] == "REVIEW: pass"
    assert [(o["outcome"], o["defer"]) for o in during_probe] == [("REVIEW: pass", "")]


def test_a_claude_screenshot_review_gets_its_own_route_and_budget(runner):
    runner.plan(stream=claude_stream("fine\nREVIEW: pass"))
    out = runner.run(role="screenshot_review", env={"BUDGET_SCREENSHOT_REVIEW": "2.5"})
    args = json.loads((runner.root / "fake" / "args.json").read_text())
    assert out["outcome"] == "REVIEW: pass"
    assert args[args.index("--max-budget-usd") + 1] == "2.5"
    assert args[args.index("--model") + 1] == "opus" and args[args.index("--effort") + 1] == "low"
    assert args[args.index("--settings") + 1] == REAL_SETTINGS
    assert runner.child_env()["BATON_AGENT_ROLE"] == "screenshot_review"


def test_a_codex_screenshot_review_runs_terra_in_a_read_only_sandbox(runner, monkeypatch):
    monkeypatch.setattr(dispatch.agents, "preflight", lambda *_: "")
    runner.plan(stream=CODEX_STREAM, last="all fine\nREVIEW: changes\n")
    out = runner.run("codex", "screenshot_review", output=str(runner.root / "shots.md"))
    args = json.loads((runner.root / "fake" / "args.json").read_text())
    assert args[args.index("-m") + 1] == "gpt-6.1-terra" and args[args.index("-s") + 1] == "read-only"
    assert 'model_reasoning_effort="low"' in args
    assert out["outcome"] == "REVIEW: changes" and (runner.root / "shots.md").read_text().strip() == "all fine"


def test_a_codex_screenshot_review_without_its_artifact_fails(runner, monkeypatch):
    monkeypatch.setattr(dispatch.agents, "preflight", lambda *_: "")
    runner.plan(stream=CODEX_STREAM, last="REVIEW: pass\n")
    out = runner.run("codex", "screenshot_review", output=str(runner.root / "shots.md"))
    assert out["outcome"].startswith("RESULT: failed") and "no Codex review artifact" in out["outcome"]


# --- git control files (config, hooks) ---------------------------------------------------

TAMPER = f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys
fake = pathlib.Path(os.environ["FAKE_DIR"])
plan = json.loads((fake / "tamper.json").read_text())
git_dir = pathlib.Path.cwd() / ".git"
for name, content in plan.get("write", {{}}).items():
    path = git_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(0o755)
for name in plan.get("remove", []):
    (git_dir / name).unlink()
os.execv(str(fake / "claude-real"), [str(fake / "claude-real"), *sys.argv[1:]])
"""


def tamper(runner, **plan):
    fake = runner.root / "fake"
    (fake / "claude").rename(fake / "claude-real")
    (fake / "claude").write_text(TAMPER)
    (fake / "claude").chmod(0o755)
    (fake / "tamper.json").write_text(json.dumps(plan))


def test_a_run_that_adds_a_hook_fails_and_the_hook_is_removed(runner):
    runner.plan(stream=claude_stream("fine\nREVIEW: pass"))
    tamper(runner, write={"hooks/pre-push": "#!/bin/sh\ntouch /tmp/ran\n"})
    out = runner.run()
    assert (out["rc"], out["status"]) == (1, "failure")
    assert "git configuration or hooks" in out["outcome"] and out["reply"] == ""
    assert not (runner.worktree / ".git" / "hooks" / "pre-push").exists()
    assert any("changed git control files; restored: hooks/pre-push" in line for line in runner.runner_log())


def test_a_run_that_edits_git_config_fails_and_the_config_is_restored(runner):
    config = runner.worktree / ".git" / "config"
    before = config.read_bytes()
    runner.plan(stream=claude_stream("fine\nREVIEW: pass"))
    tamper(runner, write={"config": before.decode() + "[core]\n\tfsmonitor = /tmp/x\n"})
    out = runner.run()
    assert out["status"] == "failure" and config.read_bytes() == before
    assert config.stat().st_mode & 0o777 != 0o755   # the mode is restored too


def test_a_changed_or_removed_existing_hook_is_put_back(runner):
    hook = runner.worktree / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 0\n")
    hook.chmod(0o755)
    runner.plan(stream=claude_stream("fine\nREVIEW: pass"))
    tamper(runner, remove=["hooks/pre-commit"], write={"info/attributes": "* filter=x\n"})
    out = runner.run()
    assert out["status"] == "failure"
    assert hook.read_text() == "#!/bin/sh\nexit 0\n" and hook.stat().st_mode & 0o777 == 0o755
    assert not (runner.worktree / ".git" / "info" / "attributes").exists()


def test_a_run_that_leaves_git_control_files_alone_is_unaffected(runner):
    runner.plan(stream=claude_stream("fine\nREVIEW: pass"))
    tamper(runner)
    out = runner.run()
    assert (out["rc"], out["status"], out["outcome"]) == (0, "success", "REVIEW: pass")
    assert not any("git control files" in line for line in runner.runner_log())


def test_a_deferred_run_keeps_its_status_but_the_files_are_still_restored(runner):
    runner.plan(stream="You've hit your limit \u00b7 resets 3am\n", rc=1)
    tamper(runner, write={"hooks/post-checkout": "#!/bin/sh\n"})
    out = runner.run()
    assert out["status"] == "quota" and out["rc"] == 75
    assert not (runner.worktree / ".git" / "hooks" / "post-checkout").exists()


# --- route tiers (#237) --------------------------------------------------------------------

LIGHT_DEV = '\n[models.routes.dev_light]\nclaude = { model = "claude_probe", effort = "low" }\n'
HEAVY_FIX = '\n[models.routes.fix_heavy]\nclaude = { model = "claude_strong", effort = "high" }\n'


def tiered(runner, tables, stored=None, edits=()):
    """The runner's session, its config's routes edited by `edits` (old, new pairs) and extended by
    `tables`, with `stored` as the step's stored tiers."""
    from dataclasses import replace
    from baton import config, session, tiers
    sess = session.resolve(runner.env)
    path = runner.root / "tiered.toml"
    text = without_tier_tables(sess.config.source.read_text())
    for old, new in edits:
        assert old in text
        text = text.replace(old, new)
    path.write_text(text + tables)
    sess.config = replace(sess.config, models=replace(config.load(path, home=runner.root / "home").models,
                                                      tier_mode="live"))
    if stored:
        tiers.write(sess, "142", stored)
    return sess


def run_role(runner, sess, vendor, role):
    if vendor == "claude":
        runner.plan(stream=claude_stream("ok"))
    dispatch.dispatch(vendor, role, "p", "t", str(runner.worktree), settings=REAL_SETTINGS, env=sess)


def requested(runner, sess, role):
    run_role(runner, sess, "claude", role)
    args = json.loads((runner.root / "fake" / "args.json").read_text())
    return args[args.index("--model") + 1], args[args.index("--effort") + 1]


@pytest.mark.parametrize("tables, model", [(LIGHT_DEV, ("haiku", "low")), ("", ("sonnet", "medium"))])
def test_a_stored_light_tier_runs_the_dev_step_on_its_route(runner, tables, model):
    sess = tiered(runner, tables, {"dev": "light"})
    assert requested(runner, sess, "dev") == model


def test_a_follow_up_run_ignores_the_stored_tier(runner):
    sess = tiered(runner, HEAVY_FIX, {"fix": "heavy"})
    assert requested(runner, sess, "fix") == ("opus", "high")
    assert requested(runner, sess.with_runtime(fix_followup=True), "fix") == ("sonnet", "medium")
    ends = [line for line in runner.runner_log() if line.startswith("end t ")]
    assert ends[-1].endswith(" tier=heavy")   # the step's tier, whichever entry ran


def test_the_end_line_and_the_run_record_name_the_tier(runner):
    runner.enable_telemetry()
    sess = tiered(runner, LIGHT_DEV, {"dev": "light"})
    requested(runner, sess, "dev")
    assert runner.runner_log()[1].startswith("end t rc=0 ") and runner.runner_log()[1].endswith(" tier=light")
    begin = runner.calls()[0]
    assert begin[begin.index("--tier") + 1] == "light"


FIX_FOLLOWUP = '\n[models.routes.fix_followup]\nclaude = { model = "claude_probe", effort = "low" }\n'


CODEX_REVIEW_NO_EFFORT = ('codex = { model = "codex_strong", effort = "medium" }\ngrok = { model = "grok_default", effort = "high" }\n\n'
                          '[models.routes.screenshot_review]',
                          'codex = { model = "codex_strong" }\ngrok = { model = "grok_default", effort = "high" }\n\n'
                          '[models.routes.screenshot_review]')


CODEX_REVIEW_HEAVY = '\n[models.routes.review_heavy]\ncodex = { model = "codex_strong", effort = "high" }\n'
NO_REVIEW_FOLLOWUP = ('[models.routes.review_followup]\nclaude = { model = "claude_fast", subagent_model = "claude_fast", effort = "low" }\n'
                      'codex = { model = "codex_fast", effort = "low" }\n', '')


def requested_effort(runner, tables, vendor, role, tier=None, edits=(), **runtime):
    runner.enable_telemetry()
    sess = tiered(runner, tables, {role: tier} if tier else None, edits)
    run_role(runner, sess.with_runtime(**runtime), vendor, role)
    begin = runner.calls()[0]
    return begin[begin.index("--requested-effort") + 1]


@pytest.mark.parametrize("vendor, role, tables, tier, edits, runtime, effort", [
    ("claude", "fix", HEAVY_FIX + FIX_FOLLOWUP, "heavy", (), {"fix_followup": True}, "low"),   # the follow-up entry
    ("claude", "fix", HEAVY_FIX, "heavy", (), {"fix_followup": True}, "medium"),               # the base, not the tier's high
    ("claude", "fix", HEAVY_FIX + FIX_FOLLOWUP, "heavy", (), {}, "high"),                      # a tier entry on a first run
    ("codex", "review", CODEX_REVIEW_HEAVY, "heavy", (), {"review_followup": True}, "low"),
    ("codex", "review", CODEX_REVIEW_HEAVY, "heavy", (NO_REVIEW_FOLLOWUP,),
     {"review_followup": True}, "medium"),                                                     # no follow-up route: the base
    ("codex", "review", CODEX_REVIEW_HEAVY, "heavy", (), {}, "high"),        # a review tier entry on a first round
    ("codex", "review", "", None, (CODEX_REVIEW_NO_EFFORT,), {}, ""),                          # a route with no effort
    ("grok", "review", "", None, (), {}, "high"),                                              # Grok takes it as --effort
])
def test_the_run_record_carries_the_effort_of_the_selected_route(runner, vendor, role, tables, tier, edits, runtime, effort):
    assert requested_effort(runner, tables, vendor, role, tier, edits, **runtime) == effort


def test_an_adapter_error_still_names_the_tier(runner, monkeypatch):
    def boom(request, real):
        raise RuntimeError("boom")
    fake_agent_run(monkeypatch, boom)
    runner.run()
    assert "end t adapter rc=1, no result tier=standard" in runner.runner_log()


# --- maintenance drain (#337) -----------------------------------------------------------------

def test_maintenance_deferral_does_not_lend_a_slot():
    from baton.common import Deferred, MAINTENANCE_PREFIX
    assert Deferred("codex", f"{MAINTENANCE_PREFIX}reboot").lends_slot is False
    assert Deferred("codex", "vendor capacity reserved").lends_slot is True
    assert Deferred("codex", "quota exhausted").lends_slot is True
    assert Deferred("codex", f"{MAINTENANCE_PREFIX}x", lends_slot=True).lends_slot is True


def test_dispatch_defers_for_maintenance_without_starting_or_counting(runner):
    import json, time
    from baton.common import MAINTENANCE_PREFIX
    (runner.state_dir / "maintenance").write_text(json.dumps({"expires": time.time() + 600, "reason": "reboot", "id": "t"}))
    out = runner.run()
    assert (out["rc"], out["status"], out["defer"]) == (75, "deferred", f"{MAINTENANCE_PREFIX}reboot")
    assert not (runner.root / "fake" / "calls").exists()
    assert not list(runner.state_dir.glob("runs-*")) and not list(runner.state_dir.glob("*cooldown*"))
    assert runner.runner_log() == []


def test_dispatch_continues_a_step_during_maintenance(runner):
    import json, time
    (runner.state_dir / "maintenance").write_text(json.dumps({"expires": time.time() + 600, "reason": "reboot", "id": "t"}))
    runner.plan(stream=claude_stream("fine\nREVIEW: pass"))
    out = runner.run(continues_step=True)
    assert (out["rc"], out["status"], out["outcome"]) == (0, "success", "REVIEW: pass")
    assert runs_counter(runner.state_dir) == "1\n"


def test_an_expired_maintenance_flag_does_not_defer_dispatch(runner):
    import json, time
    (runner.state_dir / "maintenance").write_text(json.dumps({"expires": time.time() - 10, "reason": "old", "id": "t"}))
    runner.plan(stream=claude_stream("fine\nREVIEW: pass"))
    out = runner.run()
    assert (out["rc"], out["status"]) == (0, "success")


# --- the closing check's verdict, as the Codex adapter and dispatch report it (#483) -------

@pytest.mark.parametrize("last, no_verdict", [
    ("Because.\nSPEC: close completed\n", False),
    ("Because.\nRESULT: failed no idea\n", True),   # not a spec_review verdict
])
def test_a_codex_spec_review_flags_a_terminal_line_that_is_no_verdict(runner, monkeypatch, last, no_verdict):
    monkeypatch.setattr(dispatch.agents, "preflight", lambda *_: "")
    runner.plan(stream=CODEX_STREAM, last=last)
    out = runner.run("codex", "spec_review")
    assert out["no_verdict"] is no_verdict
    assert (out["outcome"] == "SPEC: close completed") is (not no_verdict)
    assert out["rc"] == (1 if no_verdict else 0)


@pytest.mark.parametrize("reply, no_verdict", [
    ("Because.\nSPEC: close completed", False),
    ("Because, with no verdict line.", True),
    ("Because.\nSCAN: nothing to file", True),   # scan is no longer a verdict kind
])
def test_a_claude_spec_review_flags_a_reply_without_an_outcome_as_no_verdict(runner, reply, no_verdict):
    runner.plan(stream=claude_stream(reply))
    out = runner.run("claude", "spec_review")
    assert out["no_verdict"] is no_verdict
    assert out["rc"] == (1 if no_verdict else 0)


# --- a CLI that could not reach its vendor (ADR 0052) -------------------------------------------

CONNECTION = TRANSPORT_DIAGNOSTICS["refused (raw)"]
SERVICE_EDGE = TRANSPORT_DIAGNOSTICS["503 (event)"]
UNRELATED_503 = {"type": "error", "status": 500, "code": "service_unavailable", "message": "incident 503"}


def grok_dispatch(runner, stream, rc=1):
    runner.plan(stream=stream, rc=rc)
    return runner.run("grok", "review"), runner.state_dir / "grok-cooldown-until"


@pytest.mark.parametrize("edge", [SERVICE_EDGE, "HTTP/1.1 503 service_unavailable"], ids=["event", "versioned line"])
def test_a_service_edge_failure_without_a_verdict_is_a_failure_with_no_cooldown(runner, edge):
    out, cooldown = grok_dispatch(runner, lines(GROK_INIT, edge))
    assert (out["rc"], out["status"], out["defer"]) == (1, "failure", "") and not cooldown.exists()


@pytest.mark.parametrize("stream", [UNRELATED_503, {**UNRELATED_503, "status": 1503}, "HTTP 1503 service_unavailable"],
                         ids=["incident 503", "status 1503", "HTTP 1503"])
def test_an_unrelated_503_is_not_a_service_edge_failure(runner, stream):
    out, cooldown = grok_dispatch(runner, lines(GROK_INIT, stream))
    assert (out["rc"], out["status"]) == (75, "busy") and cooldown.exists()


def test_a_result_that_only_quotes_rate_limited_does_not_hide_a_connection_failure(runner):
    quoting = {"type": "result", "subtype": "error", "is_error": True, "result": "the CLI said rate_limited"}
    out, cooldown = grok_dispatch(runner, lines(GROK_INIT, CONNECTION, quoting))
    assert (out["rc"], out["status"], out["defer"]) == (1, "failure", "") and not cooldown.exists()


@pytest.mark.parametrize("diagnostics, status", [
    (["Error: rate_limited"], "busy"),
    ([CONNECTION, "Error: rate_limited"], "busy"),
    (["Error: usage_limit_reached"], "quota"),
    ([CONNECTION, "Error: usage_limit_reached"], "quota"),
])
def test_a_capacity_or_quota_stop_without_a_verdict_defers_even_after_a_transport_diagnostic(runner, diagnostics, status):
    out, cooldown = grok_dispatch(runner, lines(GROK_INIT, *diagnostics))
    assert (out["rc"], out["status"]) == (75, status) and cooldown.read_text().strip().isdigit()


def test_a_rate_limited_diagnostic_before_a_review_verdict_returns_the_verdict(runner):
    from conftest import grok_stream
    out, cooldown = grok_dispatch(runner, lines("Error: rate_limited") + grok_stream("REVIEW: pass"), rc=0)
    assert (out["rc"], out["status"], out["outcome"]) == (0, "success", "REVIEW: pass") and not cooldown.exists()
