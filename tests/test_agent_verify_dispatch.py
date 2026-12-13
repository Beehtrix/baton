"""The launcher's wiring (#638): dispatch writes the verify request and sets the agent's environment, bin/guard.sh
and bin/settings.json allow exactly the pinned path, and a Claude run reaches the checks through it."""
import fnmatch
import json
import os
from dataclasses import replace
from pathlib import Path
import subprocess
import sys

import pytest

from baton import agents, dispatch, hooks as telemetry, prompts
from conftest import read_verify_records
from test_agents import claude_stream
from test_claude_oauth import host, TOKEN  # noqa: F401  (the fixture)

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = str(ROOT / "bin" / "agent-verify.sh")
SETTINGS = ROOT / "bin" / "settings.json"
# A claude that runs the launcher exactly as the prompt it received names it, and records what it saw.
FAKE_CLAUDE = f"""#!{sys.executable}
import json, os, pathlib, re, subprocess, sys
fake = pathlib.Path(os.environ["FAKE_DIR"])
prompt = sys.argv[sys.argv.index("-p") + 1]
found = re.search(r"`(/\\S+/agent-verify\\.sh)`", prompt)
done = subprocess.run([found[1]], capture_output=True, text=True) if found else None
(fake / "agent.json").write_text(json.dumps({{"launcher": found and found[1], "env": dict(os.environ), "rc": done and done.returncode,
                                           "out": done and done.stdout + done.stderr}}))
sys.stdout.write(json.loads((fake / "plan.json").read_text())["stream"])
"""


def committed(wt, name, text):
    (wt / name).write_text(text)
    subprocess.run(["git", "-C", str(wt), "add", name], check=True)
    subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", name],
                   check=True)


@pytest.fixture
def agent(host):  # noqa: F811
    (host.fake / "claude").write_text(FAKE_CLAUDE)
    (host.fake / "claude").chmod(0o755)
    host.plan(stream=claude_stream("done\nRESULT: fixed"))

    class Agent:
        def run(self, ci_command, role="dev", verify_base="", pr="", hooks_pr=""):
            repo = replace(host.session.repo, ci_command=ci_command, verify_hook=None)
            base = verify_base or subprocess.run(["git", "-C", str(host.wt), "rev-parse", "HEAD"], capture_output=True,
                                                 text=True).stdout.strip()
            env = replace(host.session, repo=repo).with_runtime(issue="7", pr=pr, verify_base=base)
            adapter = agents.ADAPTERS["claude"]
            prompt = prompts.render(ROOT / "bin" / "dev-prompt.md", [("BASE", base)], env=env, adapter=adapter)
            hooks = telemetry.from_env(env, issue="7", pr=hooks_pr, round="") if hooks_pr else None
            out = dispatch.dispatch("claude", role, prompt, "t", str(host.wt), str(SETTINGS), env=env, hooks=hooks)
            return out, json.loads((host.fake / "agent.json").read_text()), base

    return Agent()


def test_a_dev_run_sees_a_new_clone_from_its_own_launcher_call(agent, host):  # noqa: F811
    committed(host.wt, "check-dup.sh", "echo 'jscpd: clone found in a.py'\nexit 1\n")
    out, seen, base = agent.run("bash check-dup.sh && true")
    assert out["rc"] == 0 and seen["launcher"] == LAUNCHER == seen["env"]["BATON_AGENT_VERIFY"]
    assert seen["rc"] == 1 and "jscpd: clone found in a.py" in seen["out"] and "full log: " in seen["out"]
    assert list(host.session.dirs.logs.glob("*-issue-7-agent-verify-*.log"))
    request = json.loads(Path(seen["env"]["BATON_AGENT_VERIFY_REQUEST"]).read_text())
    assert request["worktree"] == str(host.wt) and request["base"] == base and request["verify_tag"] == "issue-7-agent-verify"
    assert request["ci_command"] == "bash check-dup.sh && true"
    assert {"CLAUDE_CODE_OAUTH_TOKEN", "BATON_GUARD", "BATON_AGENT_WORKTREE"} <= set(request["unset"])
    assert TOKEN not in json.dumps(request)


@pytest.mark.parametrize("var, with_app", [("CLAUDE_CODE_OAUTH_TOKEN", False), ("BATON_AGENT_APP_KEY", True)])
def test_the_checks_do_not_see_the_agents_secret_variables(agent, host, tmp_path, var, with_app):  # noqa: F811
    value = str(tmp_path / "keys" / "app.pem") if with_app else TOKEN
    if with_app:
        host.configure(host.env_file, app_key=value)
    out, seen, _ = agent.run(f'echo "v=[${{{var}-unset}}]"')
    assert seen["env"][var] == value and seen["rc"] == 0
    request = json.loads(Path(seen["env"]["BATON_AGENT_VERIFY_REQUEST"]).read_text())
    assert var in request["unset"]
    (log,) = host.session.dirs.logs.glob("*-issue-7-agent-verify-*.log")
    assert "v=[unset]" in log.read_text() and value not in log.read_text()


@pytest.mark.parametrize("pr,hooks_pr,recorded", [("12", "", "12"), ("", "33", "33"), ("", "", "")])
def test_the_request_names_the_issue_and_the_pr_the_hooks_know(agent, host, monkeypatch, pr, hooks_pr, recorded):  # noqa: F811
    marker = host.fake / "ran"
    monkeypatch.setenv("VERIFY_RUN_ID", "inherited-id")
    monkeypatch.setenv("VERIFY_SKIP_CHECKS", "1")
    host.configure(host.env_file)  # the session snapshots the child environment when it is created
    _, seen, _ = agent.run(f'echo ran >> "{marker}"', role="fix", pr=pr, hooks_pr=hooks_pr)
    # the agent inherited both, so the launcher is what cleared them
    assert (seen["env"].get("VERIFY_RUN_ID"), seen["env"].get("VERIFY_SKIP_CHECKS")) == ("inherited-id", "1")
    request = json.loads(Path(seen["env"]["BATON_AGENT_VERIFY_REQUEST"]).read_text())
    assert (request["issue"], request["pr"]) == ("7", recorded)
    # the launcher the fake agent ran, from this real request, wrote the run record
    (record,) = read_verify_records(host.session.dirs.logs / "verify-records.jsonl")
    assert (record["issue"], record["pr"], record["by"], record["scope"], record["rc"]) == ("7", recorded, "agent", "checks", 0)
    assert record["id"] not in ("", "inherited-id") and marker.read_text() == "ran\n"


@pytest.mark.parametrize("role,pr,tag", [("fix", "12", "pr-12"), ("fix", "", "issue-7")])
def test_a_fix_run_is_wired_the_same_way(agent, host, role, pr, tag):  # noqa: F811
    _, seen, _ = agent.run("true", role=role, pr=pr)
    assert seen["launcher"] == LAUNCHER and seen["rc"] == 0
    assert list(host.session.dirs.logs.glob(f"*-{tag}-agent-verify-*.log"))


def test_no_launcher_without_a_base_or_for_a_read_only_role(agent, host):  # noqa: F811
    _, seen, _ = agent.run("true", role="review")
    assert "BATON_AGENT_VERIFY" not in seen["env"] and "BATON_AGENT_VERIFY_REQUEST" not in seen["env"]


def test_an_inherited_launcher_variable_never_stands_in(agent, host, monkeypatch):  # noqa: F811
    monkeypatch.setenv("BATON_AGENT_VERIFY", "/evil/agent-verify.sh")
    _, seen, _ = agent.run("true", role="review")
    assert "BATON_AGENT_VERIFY" not in seen["env"]


@pytest.mark.parametrize("vendor", ["codex", "grok"])
def test_other_adapters_write_no_request(host, vendor):  # noqa: F811
    env = host.session.with_runtime(issue="7", verify_base="abc")
    adapter = agents.ADAPTERS[vendor]
    assert dispatch.write_verify_request(adapter, env, "dev", host.wt, host.logs / "x.jsonl", {}, "r") == ""


def test_fix_agent_passes_the_verify_base_to_dispatch(monkeypatch):
    from baton import fix
    seen = []
    monkeypatch.setattr(fix.dispatch, "dispatch", lambda *a, **k: seen.append(a[7].runtime.verify_base) or {"rc": 0})
    runner = object.__new__(fix.Runner)
    runner.round_reviewer = ""
    runner.self_dir = ROOT / "bin"
    runner.hooks = None
    runner.env = type("E", (), {"with_runtime": lambda self, **v: type("R", (), {"runtime": type("T", (), v)()})()})()
    runner.agent("claude", "fix", "p", "t", "/wt", verify_base="main-sha")
    assert seen == ["main-sha"]


# --- guard and settings ----------------------------------------------------------------------

def guard(command, pinned=LAUNCHER):
    environment = {**os.environ, "BATON_AGENT": "1", "BATON_AGENT_ROLE": "dev", "BATON_AGENT_WORKTREE": "/nonexistent/wt"}
    environment.pop("BATON_AGENT_LOGS", None)
    environment.pop("BATON_AGENT_VERIFY", None)
    if pinned:
        environment["BATON_AGENT_VERIFY"] = pinned
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    done = subprocess.run(["bash", str(ROOT / "bin/guard.sh")], input=payload, env=environment, capture_output=True, text=True)
    return json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] if done.stdout.strip() else "none"


def test_the_guard_allows_the_exact_pinned_path_and_the_settings_match_it():
    assert guard(LAUNCHER) == "none"
    allowed = json.loads(SETTINGS.read_text())["permissions"]["allow"]
    patterns = [rule[len("Bash("):-1] for rule in allowed if rule.startswith("Bash(") and "agent-verify" in rule]
    assert patterns == ["*/bin/agent-verify.sh"] and fnmatch.fnmatchcase(LAUNCHER, patterns[0])
    assert not any(fnmatch.fnmatchcase(f"{LAUNCHER} --x", p) for p in patterns)


@pytest.mark.parametrize("command", [
    "/srv/work/worktree/agent-verify.sh",
    "./bin/agent-verify.sh",
    f"{LAUNCHER} --help",
    f"{LAUNCHER} ''",
    f"BATON_AGENT_VERIFY_REQUEST=/tmp/r.json {LAUNCHER}",
    f"{LAUNCHER} < /tmp/in",
    f"{LAUNCHER} && true",
    '"$BATON_AGENT_VERIFY"',
    "bash $BATON_AGENT_VERIFY/../agent-verify.sh",
])
def test_the_guard_denies_every_other_form(command):
    assert guard(command) == "deny"


def test_the_guard_denies_the_launcher_when_the_run_has_none():
    assert guard(LAUNCHER, pinned="") == "deny"
