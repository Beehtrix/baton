"""Antigravity CLI (agy) as a Gemini-only vendor (#109): a fake `agy` on PATH replays stream-json.

The streams follow the CLI facts recorded on SER8 (antigravity-cli 1.5.13-1.5.15, 2026-11-20..24):
events keyed by `event` (init, step_update, result), a denied tool still exits 0 with an empty
response, and the model appears in `cli.log` as a display label when `init` has none. The
`cli.log` line shape and the usage keys are modelled on those notes, not copied from a real file.
"""
from conftest import fake_agent_run, runner_log_files, runs_counter
import json
import math
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from baton import agents, agy_cli, config, dispatch, quota, scratch, session, settle, vendors
from baton.common import Resume, RestoreFailed
from conftest import full_text, without_tier_tables
from test_agents import lines

# `agy -p /quota --output-format json`, agy 1.5.17 on SER8 (#252), trimmed as recorded in the issue.
QUOTA_FIXTURE = json.dumps({
    "status": "SUCCESS", "num_turns": 0,
    "response": "Gemini Models\tWeekly Limit Remaining\t42%\t2026-12-01T03:23:36Z\n",
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.42058518528938293,
             "reset_time": "2026-12-01T03:23:36Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.956117570400238,
             "reset_time": "2026-11-26T03:06:19Z"}]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"},
            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"}]}]}}})

OPERATIONS = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer")

FAKE_AGY = f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys
fake = pathlib.Path(os.environ["FAKE_DIR"])
args = sys.argv[1:]
if args == ["--version"]:
    sys.exit(0)
if args[:2] == ["-p", "/quota"]:
    # Every agy run ends with a quota refresh (#252): answer it without counting as an agent run.
    (fake / "quota-calls").open("a").write(json.dumps({{"args": args, "cwd": os.getcwd()}}) + "\\n")
    answer = json.loads((fake / "quota.json").read_text()) if (fake / "quota.json").exists() else {{}}
    sys.stdout.write(answer.get("stdout", {QUOTA_FIXTURE!r}))
    sys.stderr.write(answer.get("stderr", ""))
    sys.exit(answer.get("rc", 0))
(fake / "calls").open("a").write("agy\\n")
(fake / "args.json").write_text(json.dumps(args))
prompt = args[args.index("-p") + 1] if "-p" in args else ""
(fake / "prompts.jsonl").open("a").write(json.dumps(prompt) + "\\n")
(fake / "args.jsonl").open("a").write(json.dumps(args) + "\\n")
if (fake / "plans.json").exists():
    plans = json.loads((fake / "plans.json").read_text())
    plan = plans.pop(0)
    (fake / "plans.json").write_text(json.dumps(plans))
else:
    plan = json.loads((fake / "plan.json").read_text())
start = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], capture_output=True, text=True).stdout.strip()
(fake / "branches").open("a").write((start or "detached") + "\\n")
for command in plan.get("shell", []):
    subprocess.run(command, shell=True, capture_output=True)
ops = [n for n in {OPERATIONS!r} if os.path.lexists(subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-path", n], capture_output=True, text=True).stdout.strip())]
detached = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], capture_output=True).returncode != 0
(fake / "after-shell").write_text(json.dumps({{"ops": ops, "detached": detached}}))
if plan.get("commit"):
    pathlib.Path("committed.txt").write_text("x\\n")
    subprocess.run(["git", "add", "committed.txt"], check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "agy"], check=True)
if plan.get("dirty"):
    pathlib.Path("stray.txt").write_text("written by a read-only run")
for path in plan.get("write_files", []):
    pathlib.Path(path).write_text("from denied run\\n")
sys.stdout.write(plan.get("stream", ""))
sys.stderr.write(plan.get("stderr", ""))
sys.exit(plan.get("rc", 0))
"""

MODEL = "gemini-4-neon-medium"
REVIEW_MODEL = "gemini-3.8-flash-high"


def stream(response="done\nRESULT: ready", *, model=MODEL, status="SUCCESS", denied=None, conversation="c1"):
    init = {"event": "init", "conversation_id": conversation, "init": {"cwd": "/w"}}
    if model:
        init["init"]["model"] = model   # the real CLI nests the model (#233)
    result = {"status": status, "response": response, "conversation_id": conversation,
              "usage": {"inputTokens": 100, "outputTokens": 7}}
    if denied:
        result["denied_actions"] = denied
    return lines(init, {"event": "step_update", "step": "x"}, {"event": "result", "result": result})


def with_agy(text, review=REVIEW_MODEL, dev=MODEL):
    text = text.replace('grok_analyst = "grok-4.7"\n',
                        f'grok_analyst = "grok-4.7"\nagy_dev = "{dev}"\nagy_review = "{review}"\n')
    for role, alias in (("dev", "agy_dev"), ("fix", "agy_dev"), ("review", "agy_review"),
                        ("spec_review", "agy_review")):
        text = text.replace(f"[models.routes.{role}]\n",
                            f"[models.routes.{role}]\nagy = {{ model = \"{alias}\" }}\n")
    return text.replace(
        "[vendors.grok]\n",
        '[vendors.agy]\nadapter = "agy"\nroles = ["dev", "fixer", "reviewer", "spec_reviewer"]\n'
        'quota = "extra"\ncap = 0.9\nmax_minutes = 30\n\n[vendors.grok]\n')


def with_agy_reviser(text, review=REVIEW_MODEL, dev=MODEL, spec_alias="agy_dev"):
    """agy holds reviser and a base `spec` route (#324)."""
    text = with_agy(text, review=review, dev=dev)
    text = text.replace(
        'roles = ["dev", "fixer", "reviewer", "spec_reviewer"]\nquota = "extra"',
        'roles = ["dev", "fixer", "reviewer", "spec_reviewer", "reviser"]\nquota = "extra"',
        1)
    return text.replace("[models.routes.spec]\n",
                        f"[models.routes.spec]\nagy = {{ model = \"{spec_alias}\" }}\n")


def write(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    return config.load(path, home=tmp_path / "home")


@pytest.fixture
def agy_runner(tmp_path, monkeypatch):
    fake, state, logs, home = tmp_path / "fake", tmp_path / "state", tmp_path / "logs", tmp_path / "home"
    for directory in (fake, state, logs, home):
        directory.mkdir()
    (fake / "agy").write_text(FAKE_AGY)
    (fake / "agy").chmod(0o755)
    (fake / "timeout").write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    (fake / "timeout").chmod(0o755)
    (home / ".gemini/antigravity-cli").mkdir(parents=True)   # cli.log lives here; no token file (#247)
    for name, value in (("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}"), ("FAKE_DIR", str(fake)),
                        ("HOME", str(home))):
        monkeypatch.setenv(name, value)
    cfg = write(tmp_path, with_agy_reviser(full_text()))
    cfg = replace(cfg, paths=replace(cfg.paths, state=state, logs=logs, self_dir=tmp_path / "bin"))
    sess = session.create(cfg, repo=cfg.repos[0])
    sess.dirs.logs.mkdir(parents=True, exist_ok=True)
    sess.dirs.state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(session, "resolve", lambda value=None: sess if value is None else value)
    wt = tmp_path / "wt"
    wt.mkdir()
    git = ["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git[:3], "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True)

    class Runner:
        env, state_dir, worktree, root, logs_dir, home_dir = sess, state, wt, tmp_path, logs, home

        def plan(self, **plan):
            (fake / "plan.json").write_text(json.dumps(plan))

        def plans(self, *plans):
            (fake / "plans.json").write_text(json.dumps(list(plans)))

        def head(self):
            return subprocess.run(["git", "-C", str(self.worktree), "rev-parse", "HEAD"], capture_output=True,
                                  text=True).stdout.strip()

        def run(self, role="dev", **options):
            """The result dict; a RestoreFailed (dispatch's terminal stop) is returned as its dict."""
            try:
                return dispatch.dispatch("agy", role, "p", "t", str(self.worktree), env=sess, **options)
            except RestoreFailed as stop:
                return stop.result

        def after_shell(self):
            """What the fake agent's setup commands left: the operation markers and whether HEAD is detached."""
            return json.loads((fake / "after-shell").read_text())

        def args(self):
            return json.loads((fake / "args.json").read_text())

        def all_args(self):
            path = fake / "args.jsonl"
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

        def branches(self):
            path = fake / "branches"
            return path.read_text().split() if path.exists() else []

        def prompts(self):
            path = fake / "prompts.jsonl"
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

        def calls(self):
            path = fake / "calls"
            return path.read_text().split() if path.exists() else []

        def quota(self, **answer):
            """What the fake answers to `agy -p /quota`: stdout, stderr, rc."""
            (fake / "quota.json").write_text(json.dumps(answer))

        def quota_calls(self):
            path = fake / "quota-calls"
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

        def runner_log(self):
            return "".join(path.read_text() for path in runner_log_files(logs))

        def run_logs(self):
            return sorted(p for p in logs.rglob("*.jsonl") if "-t" in p.name and p.name.endswith("-agy.jsonl"))

    return Runner()


# --- registration and config -------------------------------------------------------------------

def test_agy_is_registered_with_gemini_only_review_policy():
    agy = agents.ADAPTERS["agy"]
    assert agy.SAME_VENDOR_REVIEW is True and agy.RECORDS_AUTHOR_MODEL is True
    assert agy.ROUTE_FIELDS == frozenset({"model"})
    assert agy.COMMIT_MARKERS == ()
    assert agy.QUOTA_SOURCE == "api"
    assert agy.QUOTA_WINDOWS == {"five_hour", "seven_day"}
    assert agy.SUPPORTED_ROLES == {"dev", "fixer", "reviewer", "spec_reviewer", "reviser"}
    assert agy.SPEC_TEMPLATE == "agy-spec-prompt.md"
    assert agy.SPEC_STAGE == "spec-reply"
    assert agy.valid_model("gemini-4-neon-medium")
    assert not agy.valid_model("claude-opus-5-5-medium")
    assert not agy.valid_model("gpt-oss-120b-medium")
    assert not agy.valid_model("gemini-pro-orchestrator-neon")
    assert not agy.valid_model("gemini-pro-orchestrator-g1-pro")
    assert agy.distinct_models("gemini-4-neon-low", "gemini-4-neon-xhigh") is False
    assert agy.distinct_models("gemini-4-neon-high", "gemini-3.8-flash-high") is True
    assert agy.distinct_models("gemini-4-neon-high", "unknown") is False


def test_config_admits_agy_and_the_example_still_loads_without_it(tmp_path):
    cfg = write(tmp_path, with_agy(full_text()))
    assert cfg.allows("agy", "reviewer") and not cfg.allows("agy", "screenshot_reviewer")
    root = Path(__file__).resolve().parents[1]
    plain = config.load(root / "config.example.toml", home=tmp_path / "home")
    assert "agy" not in plain.declared()


def test_agy_reviser_with_a_spec_route_validates(tmp_path):
    cfg = write(tmp_path, with_agy_reviser(full_text()))
    assert cfg.allows("agy", "reviser")
    assert cfg.models.route("spec", "agy").model == MODEL


def test_agy_reviser_without_a_spec_route_fails_naming_the_route(tmp_path):
    text = with_agy(full_text()).replace(
        'roles = ["dev", "fixer", "reviewer", "spec_reviewer"]\nquota = "extra"',
        'roles = ["dev", "fixer", "reviewer", "spec_reviewer", "reviser"]\nquota = "extra"',
        1)
    with pytest.raises(config.ConfigError, match=r"models\.routes\.spec\.agy"):
        write(tmp_path, text)


def test_coverage_passes_when_only_an_extra_vendor_holds_reviser(tmp_path):
    text = with_agy_reviser(full_text())
    text = text.replace(
        'roles = ["dev", "fixer", "reviewer", "screenshot_reviewer", "spec_reviewer", "reviser", "retrospective"]',
        'roles = ["dev", "fixer", "reviewer", "screenshot_reviewer", "spec_reviewer", "retrospective"]')
    text = text.replace(
        '[models.routes.spec]\nagy = { model = "agy_dev" }\n'
        'claude = { model = "claude_strong", effort = "medium" }\n'
        'codex = { model = "codex_fast", effort = "medium" }\n',
        '[models.routes.spec]\nagy = { model = "agy_dev" }\n')
    text = text.replace(
        '[models.routes.spec_followup]\n'
        'claude = { model = "claude_fast", effort = "low" }\n',
        '[models.routes.spec_followup]\n')
    cfg = write(tmp_path, without_tier_tables(text))   # the baseline's spec tiers name the removed reviser entries
    assert cfg.for_role("reviser") == ("agy",)
    assert "agy" in cfg.extra()


@pytest.mark.parametrize("bad", ["claude-opus-5-5-high", "gpt-oss-120b-medium", "gemini-pro-orchestrator-neon"])
def test_config_rejects_a_non_gemini_route_model(tmp_path, bad):
    with pytest.raises(config.ConfigError, match="agy"):
        write(tmp_path, with_agy(full_text(), dev=bad))


def test_config_rejects_a_bad_followup_fallback_or_probe_model(tmp_path):
    text = with_agy(full_text())
    followup = text.replace("[models.routes.review_followup]\n",
                            '[models.routes.review_followup]\nagy = { model = "bad_model" }\n')
    for body in (followup,
                 text.replace('max_minutes = 30\n', 'max_minutes = 30\nfallback_models = ["bad_model"]\n', 1),
                 text.replace('max_minutes = 30\n', 'max_minutes = 30\nquota_probe_model = "bad_model"\n', 1)):
        body = body.replace('agy_review = ', 'bad_model = "claude-opus-5-5-high"\nagy_review = ')
        with pytest.raises(config.ConfigError, match="agy"):
            write(tmp_path, body)


def test_config_rejects_a_review_model_not_distinct_from_dev_or_fix(tmp_path):
    with pytest.raises(config.ConfigError, match="distinct"):
        write(tmp_path, with_agy(full_text(), review="gemini-4-neon-xhigh", dev="gemini-4-neon-low"))
    fix = with_agy(full_text()).replace('[models.routes.fix]\nagy = { model = "agy_dev" }',
                                        '[models.routes.fix]\nagy = { model = "agy_review" }')
    with pytest.raises(config.ConfigError, match="distinct"):
        write(tmp_path, fix)


@pytest.mark.parametrize("table, alias", [("review_light", "agy_dev"), ("spec_review_heavy", None),
                                          ("dev_heavy", "agy_review"), ("fix_light", "agy_review")])
def test_agy_tier_entries_keep_review_and_write_models_distinct(tmp_path, table, alias):
    text = without_tier_tables(with_agy(full_text()))
    if alias is None:   # spec_review is not a `review` entry: no distinct rule
        assert write(tmp_path, f'{text}\n[models.routes.{table}]\nagy = {{ model = "agy_dev" }}\n')
        return
    with pytest.raises(config.ConfigError, match="distinct"):
        write(tmp_path, f'{text}\n[models.routes.{table}]\nagy = {{ model = "{alias}" }}\n')


def test_agy_tier_review_entries_differ_from_tier_write_entries(tmp_path):
    text = without_tier_tables(with_agy(full_text())).replace('agy_review = ', 'agy_other = "gemini-4-pro-high"\nagy_review = ')
    tables = ('\n[models.routes.dev_light]\nagy = { model = "agy_other" }\n'
              '\n[models.routes.review_heavy]\nagy = { model = "agy_other" }\n')
    with pytest.raises(config.ConfigError, match="distinct"):
        write(tmp_path, text + tables)


# --- recorded streams through dispatch ---------------------------------------------------------

def test_dev_run_reports_the_init_model_and_builds_the_command(agy_runner):
    agy_runner.plan(stream=stream())
    out = agy_runner.run()
    assert (out["rc"], out["status"], out["outcome"], out["model"]) == (0, "success", "RESULT: ready", MODEL)
    args = agy_runner.args()
    assert args[-2] == "-p" and args[args.index("--model") + 1] == MODEL
    assert args[args.index("--mode") + 1] == "accept-edits" and "--sandbox" in args
    assert "--effort" not in args and "--dangerously-skip-permissions" not in args
    allow = json.loads(args[args.index("--settings") + 1])["permissions"]["allow"]
    assert "command(git)" in allow and "command(task ci:changed)" in allow
    added = [args[i + 1] for i, a in enumerate(args) if a == "--add-dir"]
    assert "/tmp" not in added and str(agy_runner.env.dirs.ctx) in added   # #306: no shared /tmp grant for dev
    git_dirs = [subprocess.run(["git", "-C", str(agy_runner.worktree), "rev-parse", *flag], capture_output=True,
                               text=True).stdout.strip()
                for flag in (["--path-format=absolute", "--git-common-dir"], ["--absolute-git-dir"])]
    assert all(git_dirs) and all(d in added for d in git_dirs)
    assert out["log"].endswith("-agy.jsonl")


@pytest.mark.parametrize("role,model,reply", [
    ("dev", MODEL, "RESULT: ready"), ("fix", MODEL, "RESULT: fixed"),
    ("review", REVIEW_MODEL, "ok\nREVIEW: pass"), ("spec_review", REVIEW_MODEL, "ok\nSPEC: accept")])
def test_linked_worktree_run_gets_both_git_dirs(agy_runner, role, model, reply):
    clone = agy_runner.worktree
    linked = agy_runner.root / "linked"
    subprocess.run(["git", "-C", str(clone), "worktree", "add", "-q", "-b", "agent", str(linked)], check=True)
    agy_runner.plan(stream=stream(reply, model=model))
    output = scratch.path(agy_runner.env.dirs, role, 9)
    dispatch.dispatch("agy", role, "p", "t", str(linked), env=agy_runner.env, output=str(output))
    args = agy_runner.args()
    added = [args[i + 1] for i, a in enumerate(args) if a == "--add-dir"]
    common, own = str(clone.resolve() / ".git"), str(clone.resolve() / ".git" / "worktrees" / "linked")
    assert common in added and own in added, added
    assert str(linked / ".git") not in added
    assert added[0] == str(agy_runner.env.dirs.ctx) and str(agy_runner.env.dirs.scratch) in added   # ctx and output dirs
    assert "/tmp" not in added


def test_cli_log_label_is_the_model_evidence_when_init_has_none(agy_runner):
    cli_log = agy_runner.home_dir / ".gemini/antigravity-cli/cli.log"
    cli_log.write_text(
        'I1124 10:00:00 other conversation=zzz Propagating selected model override label="Gemini 4 Neon (Low)"\n'
        'I1124 10:00:01 conversation=c1 Propagating selected model override label="Gemini 4 Neon (Medium)"\n'
        'I1124 10:00:02 conversation=c1 sir_flash_lite helper call\n')
    agy_runner.plan(stream=stream(model=""))
    out = agy_runner.run()
    assert (out["status"], out["model"]) == ("success", MODEL)


@pytest.mark.parametrize("label,model", [
    ("Gemini 4 Neon (High)", "gemini-4-neon-high"),
    ("Gemini 3.8 Flash (Low)", "gemini-3.8-flash-low"),
    ("Gemini 4 Neon", ""), ("Claude Opus 5.5 (High)", "claude-opus-5.5-high"), ("(High)", "")])
def test_label_conversion(label, model):
    from baton import agy_cli
    assert agy_cli.label_to_model(label) == model


@pytest.mark.parametrize("name,kwargs,why", [
    ("empty", dict(stream=stream("")), "empty"),
    ("no-evidence", dict(stream=stream(model="")), "no model"),
    ("non-gemini", dict(stream=stream(model="claude-opus-5-5-high")), "non-Gemini"),
    ("mismatch", dict(stream=stream(model="gemini-4-neon-high")), "requested"),
    ("no-result", dict(stream=lines({"event": "init", "model": MODEL, "conversation_id": "c1"})), "status missing"),
])
def test_unproven_runs_fail_and_leave_no_commit(agy_runner, name, kwargs, why):
    start = agy_runner.head()
    agy_runner.plan(commit=True, **kwargs)
    out = agy_runner.run()
    assert out["status"] == "failure" and out["rc"] == 1
    assert out["outcome"].startswith("RESULT: failed") and why.lower() in out["outcome"].lower()
    assert out["model"] == ""
    assert agy_runner.head() == start
    assert not (agy_runner.worktree / "committed.txt").exists()


def test_a_successful_run_without_a_verdict_is_flagged_no_verdict_but_an_empty_one_is_a_failure(agy_runner):
    agy_runner.plan(stream=stream("I looked at it.", model=REVIEW_MODEL))
    out = agy_runner.run("spec_review")
    assert out["no_verdict"] is True and out["outcome"].startswith("RESULT: failed")
    agy_runner.plan(stream=stream("ok\nSPEC: accept", model=REVIEW_MODEL))
    assert agy_runner.run("spec_review")["no_verdict"] is False
    agy_runner.plan(stream=stream("", model=REVIEW_MODEL))
    assert agy_runner.run("spec_review")["no_verdict"] is False   # a real failure keeps its handling


def test_read_only_run_that_changes_files_is_reset(agy_runner):
    start = agy_runner.head()
    agy_runner.plan(stream=stream("ok\nREVIEW: pass", model=REVIEW_MODEL), dirty=True)
    out = agy_runner.run("review")
    assert out["status"] == "failure" and "read-only" in out["outcome"]
    assert agy_runner.head() == start
    assert not (agy_runner.worktree / "stray.txt").exists()
    assert agy_runner.args()[agy_runner.args().index("--mode") + 1] == "plan"


def test_resource_exhausted_puts_agy_on_cooldown(agy_runner):
    agy_runner.plan(stream=lines({"event": "result", "result": {
        "status": "FAILED", "error": "RESOURCE_EXHAUSTED: quota exceeded", "response": ""}}), rc=1)
    out = agy_runner.run()
    assert (out["rc"], out["status"]) == (75, "quota")
    assert (agy_runner.state_dir / "agy-cooldown-until").read_text().strip().isdigit()


def test_untrusted_denied_action_text_is_not_a_quota_signal(agy_runner):
    agy_runner.plan(stream=stream("", denied=[{"command": "echo RESOURCE_EXHAUSTED 429"}]))
    out = agy_runner.run()
    assert out["status"] == "failure"


# --- denial retry (#315) -----------------------------------------------------------------------

def enable_telemetry(agy_runner, monkeypatch):
    bin_dir = agy_runner.env.config.paths.self_dir
    bin_dir.mkdir(parents=True, exist_ok=True)
    tel = agy_runner.root / "tel"
    tel.mkdir(exist_ok=True)
    # Path is baked in: run_process uses the session's tools env, not later os.environ changes.
    script = f"""#!{sys.executable}
import json, pathlib, sys
root = pathlib.Path({str(tel)!r})
args = sys.argv[3:]
with open(root / "calls", "a") as f:
    f.write(json.dumps(args) + "\\n")
action = args[2]
if action == "begin":
    print("12345678-1234-1234-1234-123456789abc 1234567890abcdef1234567890abcdef 1234567890abcdef pipe-1")
elif action == "task":
    print("pipe-1")
"""
    (bin_dir / "telemetry.py").write_text(script)
    (bin_dir / "telemetry.py").chmod(0o755)
    (bin_dir / "telemetry-enabled").touch()
    return tel


def telemetry_calls(tel):
    path = tel / "calls"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def run_denied_then_passing_review(agy_runner, denied):
    """A review whose first call is denied and whose retry passes; asserts both calls ran."""
    agy_runner.plans(
        dict(stream=stream("", model=REVIEW_MODEL, denied=denied)),
        dict(stream=stream("ok\nREVIEW: pass", model=REVIEW_MODEL)))
    out = agy_runner.run("review")
    assert (out["rc"], out["status"], out["outcome"]) == (0, "success", "REVIEW: pass")
    assert agy_runner.calls() == ["agy", "agy"]


def test_a_denied_run_retries_once_and_the_second_prompt_quotes_the_denial(agy_runner, monkeypatch):
    tel = enable_telemetry(agy_runner, monkeypatch)
    denied = [{"tool": "read_file", "path": "/outside/x"}]
    run_denied_then_passing_review(agy_runner, denied)
    assert runs_counter(agy_runner.state_dir, "agy-runs") == "2\n"
    logs = agy_runner.run_logs()
    assert len(logs) == 2 and logs[0] != logs[1]
    prompts = agy_runner.prompts()
    assert len(prompts) == 2
    assert "denied" in prompts[1].lower() and "untrusted" in prompts[1].lower()
    assert json.dumps(denied[0], separators=(",", ":")) in prompts[1].replace(" ", "") or \
        '"tool":"read_file"' in prompts[1].replace(" ", "")
    log = agy_runner.runner_log()
    assert "retry=denied" in log
    begins = [c for c in telemetry_calls(tel) if c[2] == "begin"]
    assert len(begins) == 2
    assert "--retry" in begins[1] and begins[1][begins[1].index("--retry") + 1] == "denied"
    assert "--retry" not in begins[0]


def test_a_denied_run_still_retries_when_maintenance_turns_on_mid_call(agy_runner, monkeypatch):
    """#337: the same-run denial retry is inside one dispatch call and does not recheck the flag."""
    import time
    denied = [{"tool": "read_file", "path": "/outside/x"}]
    armed = []

    def run_then_arm(request, real):
        result = real()
        if not armed:
            armed.append(1)
            (agy_runner.state_dir / "maintenance").write_text(
                json.dumps({"expires": time.time() + 600, "reason": "reboot", "id": "t"}))
        return result

    fake_agent_run(monkeypatch, run_then_arm)
    run_denied_then_passing_review(agy_runner, denied)
    assert (agy_runner.state_dir / "maintenance").exists()


def test_a_denied_action_is_sanitized_and_capped_in_the_retry_prompt(agy_runner):
    # U+2028 and a nested `<!-- baton` (revealed only after backtick removal) must not survive.
    nasty = ("line1\u2028line2 `code` nested-`<!-- baton` <!-- baton-marker --> " + ("x" * 400))
    step = {"event": "step_update", "step": {"message":
            'jetski: no output produced — a tool required the "read_file" permission that '
            "headless mode cannot prompt for, so it was auto-denied"}}
    denied_stream = lines(
        {"event": "init", "conversation_id": "c1", "init": {"cwd": "/w", "model": REVIEW_MODEL}},
        step,
        {"event": "result", "result": {"status": "SUCCESS", "response": "", "conversation_id": "c1",
                                      "denied_actions": [nasty],
                                      "usage": {"inputTokens": 1, "outputTokens": 0}}})
    agy_runner.plans(
        dict(stream=denied_stream),
        dict(stream=stream("ok\nREVIEW: pass", model=REVIEW_MODEL)))
    out = agy_runner.run("review")
    assert out["status"] == "success"
    note = agy_runner.prompts()[1]
    assert "\nline2" not in note and "\u2028" not in note
    assert "`code`" not in note and "<!-- baton" not in note
    assert "auto-denied" in note
    quoted = [line[2:] for line in note.splitlines() if line.startswith("- ") and line[2:].startswith("line1")]
    assert quoted and all(len(line) <= 300 for line in quoted)
    assert "xxx" in quoted[0] and len(quoted[0]) == 300
    assert "line1 line2" in quoted[0]  # U+2028 collapsed into one bullet line


def test_no_retry_when_a_read_only_denied_run_dirtied_the_tree(agy_runner):
    agy_runner.plans(
        dict(stream=stream("", model=REVIEW_MODEL, denied=[{"tool": "x"}]), dirty=True),
        dict(stream=stream("ok\nREVIEW: pass", model=REVIEW_MODEL)))
    out = agy_runner.run("review")
    assert out["status"] == "failure" and out["rc"] == 1
    assert "read-only" in out["outcome"]
    assert agy_runner.calls() == ["agy"]


def test_no_retry_when_a_denied_run_changed_git_control_files(agy_runner):
    agy_runner.plans(
        dict(stream=stream("", model=REVIEW_MODEL, denied=[{"tool": "x"}]),
             write_files=[".git/hooks/pre-push"]),
        dict(stream=stream("ok\nREVIEW: pass", model=REVIEW_MODEL)))
    out = agy_runner.run("review")
    # First failure returned (denial); tamper blocks the retry even when status was already failure.
    assert out["status"] == "failure" and out["rc"] == 1
    assert "denied" in out["outcome"].lower()
    assert agy_runner.calls() == ["agy"]
    assert not (agy_runner.worktree / ".git" / "hooks" / "pre-push").exists()


def test_two_denied_runs_return_todays_outcome_with_no_third_run(agy_runner):
    denied = dict(stream=stream("", model=REVIEW_MODEL, denied=[{"tool": "Bash"}]))
    agy_runner.plans(denied, denied, dict(stream=stream("ok\nREVIEW: pass", model=REVIEW_MODEL)))
    out = agy_runner.run("review")
    assert out["status"] == "failure" and out["rc"] == 1
    assert "denied" in out["outcome"].lower()
    assert agy_runner.calls() == ["agy", "agy"]
    assert runs_counter(agy_runner.state_dir, "agy-runs") == "2\n"


def review_denied_then_passing(agy_runner):
    """A review whose first call is denied and whose retry would pass; returns the dispatch result."""
    agy_runner.plans(
        dict(stream=stream("", model=REVIEW_MODEL, denied=[{"tool": "x"}])),
        dict(stream=stream("ok\nREVIEW: pass", model=REVIEW_MODEL)))
    return agy_runner.run("review")


def each_run_takes(monkeypatch, minutes):
    """Every agent run advances the wall clock by MINUTES."""
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(time, "time", lambda: clock["now"])

    def run_and_spend(req, real):
        out = real()
        clock["now"] += minutes * 60
        return out

    fake_agent_run(monkeypatch, run_and_spend)


def test_no_retry_when_the_vendor_is_blocked_after_the_first_run(agy_runner, monkeypatch):
    checks = {"n": 0}
    real = vendors.vendor_blocked

    def blocked(state, vendor, now=None):
        checks["n"] += 1
        if checks["n"] >= 2:
            return "cooldown until epoch 1999999999"
        return real(state, vendor, now)

    monkeypatch.setattr(vendors, "vendor_blocked", blocked)
    out = review_denied_then_passing(agy_runner)
    assert out["status"] == "failure" and out["rc"] == 1
    assert agy_runner.calls() == ["agy"]
    assert "denied" in out["outcome"].lower()


def test_no_retry_with_fewer_than_five_minutes_left(agy_runner, monkeypatch):
    each_run_takes(monkeypatch, minutes=26)
    # max_minutes is 30 in the fixture: 26 minutes spent leaves 4 whole minutes.
    out = review_denied_then_passing(agy_runner)
    assert out["status"] == "failure" and agy_runner.calls() == ["agy"]


def test_the_retry_time_limit_is_the_remaining_minutes(agy_runner, monkeypatch):
    each_run_takes(monkeypatch, minutes=10)
    out = review_denied_then_passing(agy_runner)
    assert out["status"] == "success"
    second = agy_runner.all_args()[1]
    # 30 - 10 = 20 whole minutes left → print-timeout max(20*60-60, 60) = 1140s
    assert second[second.index("--print-timeout") + 1] == "1140s"


@pytest.mark.parametrize("role", ["dev", "fix"])
def test_denied_write_run_preserves_edits_only_for_dev(agy_runner, role):
    start = agy_runner.head()
    output = agy_runner.root / "out.md"
    shots = agy_runner.root / "shots"
    body = agy_runner.root / "pr-body.md"
    shots.mkdir()
    keep = shots / "keep.png"
    keep.write_text("keep")
    new_shot = str(shots / "new.png")
    agy_runner.plans(
        dict(stream=stream("", denied=[{"tool": "command(rm)"}]), commit=True,
             write_files=[str(output), new_shot, str(body)]),
        dict(stream=stream("done\nRESULT: ready")))
    out = dispatch.dispatch(
        "agy", role, "p", "t", str(agy_runner.worktree),
        env=agy_runner.env.with_runtime(shots_dir=str(shots), pr_body_file=str(body)),
        output=str(output))
    if role == "dev":
        assert out["outcome"].startswith("RESULT: blocked tool permission denied")
        assert agy_runner.calls() == ["agy"] and agy_runner.head() != start
        assert output.exists() and body.exists() and Path(new_shot).exists()
    else:
        assert out["status"] == "success" and agy_runner.calls() == ["agy", "agy"]
        assert agy_runner.head() == start and not (agy_runner.worktree / "committed.txt").exists()
        assert not output.exists() and not body.exists() and not Path(new_shot).exists()
    assert keep.read_text() == "keep"


# --- a failed writable run leaves a git operation in progress (#454) -----------------------------

DENIED = {"tool": "command(rm)"}


def git_in(wt, *args):
    return subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True, check=True).stdout.strip()


def state_paths(wt):
    return [name for name in OPERATIONS
            if os.path.lexists(git_in(wt, "rev-parse", "--path-format=absolute", "--git-path", name))]


def conflict_history(agy_runner, monkeypatch):
    """The worktree on `work` (c1 a=1, c2 a=2) with a conflicting branch `side`; returns work's head."""
    for name in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{name}_NAME", "t")
        monkeypatch.setenv(f"GIT_{name}_EMAIL", "t@example.invalid")
    wt = agy_runner.worktree
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid")):
        git_in(wt, "config", key, value)   # child_env uses sess.tools, not monkeypatched os.environ
    linked = agy_runner.root / "linked"   # a real linked worktree, as production runs in
    git_in(wt, "worktree", "add", "-q", "--detach", str(linked))
    agy_runner.worktree = wt = linked
    base = agy_runner.head()
    git_in(wt, "checkout", "-q", "-b", "side")
    for branch, value in (("side", "side"), ("work", "1"), (None, "2")):
        if branch == "work":
            git_in(wt, "checkout", "-q", "-b", "work", base)
        (wt / "a.txt").write_text(f"{value}\n")
        git_in(wt, "add", "a.txt")
        git_in(wt, "commit", "-qm", value)
    return agy_runner.head()


def hooks_dir(agy_runner):
    return Path(git_in(agy_runner.worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "hooks"


def operation_command(agy_runner, name):
    if name == "am":
        patch = agy_runner.root / "side.patch"
        patch.write_text(git_in(agy_runner.worktree, "format-patch", "-1", "side", "--stdout") + "\n")
        return f"git am {patch}"
    return {"rebase": "git rebase side", "merge": "git merge side", "cherry-pick": "git cherry-pick side",
            "revert": "git revert --no-edit HEAD~1", "detached": "git checkout -q --detach side"}[name]


def after_controls(monkeypatch):
    """A list that fills once dispatch has put the git controls back (the runner's next git is under test)."""
    from baton import gitcontrol
    marks, real = [], gitcontrol.restore
    monkeypatch.setattr(gitcontrol, "restore", lambda saved: (marks.append(True), real(saved))[1])
    return marks


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("name", ["rebase", "merge", "cherry-pick", "revert", "am", "detached"])
def test_a_failed_writable_run_leaves_the_branch_at_its_head_with_no_operation_in_progress(
        agy_runner, monkeypatch, name, recover):
    start = conflict_history(agy_runner, monkeypatch)
    agy_runner.plan(stream=stream(status="FAILED"), shell=[operation_command(agy_runner, name)])
    out = agy_runner.run(recover_interrupt=recover)
    started = agy_runner.after_shell()   # the operation really began before the agent returned
    marker = {"rebase": "rebase-merge", "merge": "MERGE_HEAD", "cherry-pick": "CHERRY_PICK_HEAD",
              "revert": "REVERT_HEAD", "am": "rebase-apply"}.get(name)
    assert started["ops"] == ([marker] if marker else [])
    assert started["detached"] is (name in ("rebase", "detached"))
    assert out["status"] == "failure"
    wt = agy_runner.worktree
    assert git_in(wt, "symbolic-ref", "HEAD") == "refs/heads/work"
    assert agy_runner.head() == start
    assert git_in(wt, "status", "--porcelain") == ""
    assert state_paths(wt) == []


def test_a_rebase_left_by_a_denied_run_is_gone_before_the_retry_starts(agy_runner, monkeypatch):
    start = conflict_history(agy_runner, monkeypatch)
    agy_runner.plans(dict(stream=stream("", denied=[DENIED]), shell=["git rebase side"]),
                     dict(stream=stream("done\nRESULT: ready")))
    out = agy_runner.run("fix")
    assert out["status"] == "success"
    assert agy_runner.branches() == ["refs/heads/work", "refs/heads/work"]
    assert agy_runner.head() == start and state_paths(agy_runner.worktree) == []


def test_a_sequencer_alone_is_ambiguous_and_ends_in_restore_failed(agy_runner, monkeypatch):
    conflict_history(agy_runner, monkeypatch)
    agy_runner.plans(dict(stream=stream("done\nRESULT: ready", denied=[DENIED]),
                          shell=['mkdir -p "$(git rev-parse --git-path sequencer)"']),
                     dict(stream=stream("done\nRESULT: ready")))
    out = agy_runner.run("fix", recover_interrupt=True)
    assert out["status"] == "restore_failed" and out["interrupted"] is False and "resume" not in out
    assert "ambiguous git state: sequencer without CHERRY_PICK_HEAD or REVERT_HEAD" in out["restore_check"]
    assert out["outcome"].startswith("RESULT: failed restore after a failed run: ")
    assert agy_runner.calls() == ["agy"]
    assert state_paths(agy_runner.worktree) == ["sequencer"]


def test_a_run_that_started_inside_a_merge_is_not_restored_and_not_retried(agy_runner, monkeypatch):
    conflict_history(agy_runner, monkeypatch)
    subprocess.run(["git", "-C", str(agy_runner.worktree), "merge", "side"], capture_output=True)
    assert state_paths(agy_runner.worktree) == ["MERGE_HEAD"]
    agy_runner.plan(stream=stream("", denied=[DENIED]))
    out = agy_runner.run("fix")
    assert out["status"] == "failure"
    assert agy_runner.calls() == ["agy"]
    assert state_paths(agy_runner.worktree) == ["MERGE_HEAD"]


def test_a_hook_change_and_a_rebase_are_both_undone(agy_runner, monkeypatch):
    start = conflict_history(agy_runner, monkeypatch)
    hook = hooks_dir(agy_runner) / "pre-push"
    agy_runner.plan(stream=stream(status="FAILED"), shell=["git rebase side", f"echo x > {hook}"])
    out = agy_runner.run()
    assert out["status"] == "failure" and not hook.exists()
    assert agy_runner.head() == start and state_paths(agy_runner.worktree) == []


def record_git(monkeypatch, marks, fail=None):
    """Every git process the runner starts, at the subprocess boundary, whichever module's alias asked:
    (after the controls were put back, args after `-C cwd`). FAIL(args) -> True makes such a call fail."""
    class Seen(list):
        live = True   # False once the run is over, so the test's own git calls are neither recorded nor failed

    seen, real = Seen(), subprocess.run

    def spy(argv, *args, **kwargs):
        if seen.live and isinstance(argv, (list, tuple)) and argv and argv[0] == "git":
            rest = tuple(argv[3:]) if argv[1] == "-C" else tuple(argv[1:])
            seen.append((bool(marks), rest))
            if marks and fail and fail(rest):
                return subprocess.CompletedProcess(argv, 1, "", "")
        return real(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, "run", spy)
    return seen


def test_controls_not_restored_runs_no_further_git_and_keeps_the_rebase(agy_runner, monkeypatch):
    from baton import gitcontrol
    conflict_history(agy_runner, monkeypatch)
    hook = hooks_dir(agy_runner) / "pre-push"
    agy_runner.plans(dict(stream=stream("", denied=[DENIED]), shell=["git rebase side", f"echo x > {hook}"]),
                     dict(stream=stream("done\nRESULT: ready")))
    marks = after_controls(monkeypatch)
    seen = record_git(monkeypatch, marks)

    def refuse(path, state):
        raise OSError("read-only")
    monkeypatch.setattr(gitcontrol, "_put_back", refuse)
    out = agy_runner.run()
    seen.live = False
    after = [args for later, args in seen if later]
    assert out["status"] == "restore_failed" and out["controls_restored"] is False
    assert "git controls not restored: hooks/pre-push" in out["restore_check"]
    assert state_paths(agy_runner.worktree) == ["rebase-merge"] and agy_runner.calls() == ["agy"]
    assert not after


def test_controls_not_restored_after_an_adapter_exception(agy_runner, monkeypatch):
    from baton import gitcontrol
    conflict_history(agy_runner, monkeypatch)
    hook = hooks_dir(agy_runner) / "pre-push"

    def boom(request, real):
        hook.write_text("x")
        raise RuntimeError("adapter died")
    fake_agent_run(monkeypatch, boom)
    monkeypatch.setattr(gitcontrol, "_put_back", lambda path, state: (_ for _ in ()).throw(OSError("ro")))
    marks = after_controls(monkeypatch)
    seen = record_git(monkeypatch, marks)
    out = agy_runner.run()
    seen.live = False
    assert out["status"] == "restore_failed" and "git controls not restored" in out["restore_check"]
    assert not [args for later, args in seen if later]


def test_a_failed_operation_probe_after_the_run_stops_before_any_abort_or_reset(agy_runner, monkeypatch):
    conflict_history(agy_runner, monkeypatch)
    agy_runner.plans(dict(stream=stream("", denied=[DENIED]), shell=["git rebase side"]),
                     dict(stream=stream("done\nRESULT: ready")))
    marks = after_controls(monkeypatch)
    seen = record_git(monkeypatch, marks, fail=lambda args: "--git-path" in args)
    out = agy_runner.run("fix")
    seen.live, ran = False, list(seen)
    assert out["status"] == "restore_failed" and "rev-parse" in out["restore_check"]
    assert any(later and "--git-path" in args for later, args in ran)   # the helper resolved the paths afresh
    assert not [args for _, args in ran if args[0] in ("checkout", "reset", "rebase", "clean")]
    assert state_paths(agy_runner.worktree) == ["rebase-merge"] and agy_runner.calls() == ["agy"]


def test_an_unreadable_operation_marker_is_not_an_absent_one(agy_runner, monkeypatch):
    conflict_history(agy_runner, monkeypatch)
    agy_runner.plans(dict(stream=stream("", denied=[DENIED]), shell=["git rebase side"]),
                     dict(stream=stream("done\nRESULT: ready")))
    marks = after_controls(monkeypatch)
    seen = record_git(monkeypatch, marks)
    real = os.lstat

    def lstat(path, *args, **kwargs):
        if marks and str(path).endswith("rebase-merge"):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "lstat", lstat)
    out = agy_runner.run("fix")
    seen.live, ran = False, list(seen)
    assert out["status"] == "restore_failed" and "rebase-merge" in out["restore_check"]
    assert "Permission denied" in out["restore_check"]
    assert not [args for _, args in ran if args[0] in ("checkout", "reset", "rebase", "clean")]
    assert agy_runner.calls() == ["agy"]


def test_a_pre_run_probe_failure_stops_a_run_that_needs_a_restore(agy_runner, monkeypatch):
    conflict_history(agy_runner, monkeypatch)
    agy_runner.plan(stream=stream(status="FAILED"), shell=["git rebase side"])
    from baton import common
    real, ran = common.git, agy_runner.root / "fake" / "calls"

    def spy(cwd, *args):
        if "MERGE_HEAD" in args and not ran.exists():
            return None
        return real(cwd, *args)
    monkeypatch.setattr(common, "git", spy)
    out = agy_runner.run()
    assert out["status"] == "restore_failed"
    assert "git state probe failed before the run: git rev-parse --git-path MERGE_HEAD" in out["restore_check"]
    assert state_paths(agy_runner.worktree) == ["rebase-merge"]


def test_dispatch_raises_so_no_caller_goes_on_after_a_restore_that_cannot_be_trusted(agy_runner, monkeypatch):
    """The production entry point every caller (fix loop, dev, spec revision) uses: it raises RestoreFailed
    rather than returning a result a caller could publish, retry or record authorship from."""
    from baton import gitcontrol
    conflict_history(agy_runner, monkeypatch)
    hook = hooks_dir(agy_runner) / "pre-push"
    agy_runner.plans(dict(stream=stream("", denied=[DENIED]), shell=["git rebase side", f"echo x > {hook}"]),
                     dict(stream=stream("done\nRESULT: ready")))
    marks = after_controls(monkeypatch)
    seen = record_git(monkeypatch, marks)
    monkeypatch.setattr(gitcontrol, "_put_back", lambda path, state: (_ for _ in ()).throw(OSError("ro")))
    with pytest.raises(RestoreFailed) as stop:
        dispatch.dispatch("agy", "fix", "p", "t", str(agy_runner.worktree), env=agy_runner.env)
    seen.live = False
    assert stop.value.result["status"] == "restore_failed" and "git controls not restored" in str(stop.value)
    assert agy_runner.calls() == ["agy"] and not [args for later, args in seen if later]
    assert state_paths(agy_runner.worktree) == ["rebase-merge"]


def test_a_failed_control_write_back_ends_an_interruptible_run_without_a_resume(agy_runner, monkeypatch):
    from baton import gitcontrol
    conflict_history(agy_runner, monkeypatch)
    hook = hooks_dir(agy_runner) / "pre-push"
    agy_runner.plans(dict(stream=stream("half way", status="FAILED"), rc=1, shell=["git rebase side", f"echo x > {hook}"]),
                     dict(stream=stream("done\nRESULT: ready")))
    marks = after_controls(monkeypatch)
    seen = record_git(monkeypatch, marks)
    monkeypatch.setattr(gitcontrol, "_put_back", lambda path, state: (_ for _ in ()).throw(OSError("ro")))
    out = agy_runner.run(recover_interrupt=True)
    seen.live = False
    assert out["status"] == "restore_failed" and out["interrupted"] is False and "resume" not in out
    assert agy_runner.calls() == ["agy"] and not [args for later, args in seen if later]
    assert state_paths(agy_runner.worktree) == ["rebase-merge"]


def test_a_failed_git_directory_lookup_before_the_run_is_not_an_unchecked_reset(agy_runner, monkeypatch):
    conflict_history(agy_runner, monkeypatch)
    agy_runner.plan(stream=stream(status="FAILED"), shell=["git rebase side"])
    real, started = subprocess.run, agy_runner.root / "fake" / "calls"

    def refuse(argv, *args, **kwargs):
        if "--git-common-dir" in argv and not started.exists():
            return subprocess.CompletedProcess(argv, 1, "", "")
        return real(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, "run", refuse)
    out = agy_runner.run()
    monkeypatch.setattr(subprocess, "run", real)
    assert out["status"] == "restore_failed" and "git directory" in out["restore_check"]
    assert state_paths(agy_runner.worktree) == ["rebase-merge"] and agy_runner.calls() == ["agy"]


def test_the_cleanup_does_not_depend_on_the_adapters_own_head_read(agy_runner, monkeypatch):
    start = conflict_history(agy_runner, monkeypatch)
    agy_runner.plan(stream=stream(status="FAILED"), shell=["git rebase side"])
    real = agy_cli.git
    monkeypatch.setattr(agy_cli, "git", lambda cwd, *args: None if args == ("rev-parse", "HEAD") else real(cwd, *args))
    out = agy_runner.run()
    assert out["status"] == "failure"
    assert agy_runner.head() == start and state_paths(agy_runner.worktree) == []
    assert git_in(agy_runner.worktree, "symbolic-ref", "HEAD") == "refs/heads/work"


@pytest.mark.parametrize("attempt_spent", [True, False])
def test_a_failed_pre_run_probe_launches_no_read_only_run(agy_runner, monkeypatch, attempt_spent):
    from baton import common
    agy_runner.plan(stream=stream("", model=REVIEW_MODEL, denied=[DENIED]))
    real = common.git
    monkeypatch.setattr(common, "git", lambda cwd, *args: None if "MERGE_HEAD" in args else real(cwd, *args))
    out = agy_runner.run("review", attempt_spent=attempt_spent)
    assert out["status"] == "failure" and agy_runner.calls() == []
    assert "git state probe failed before a read-only run" in out["outcome"] and "MERGE_HEAD" in out["outcome"]


@pytest.mark.parametrize("role,model,reply", [
    ("dev", MODEL, "RESULT: ready"), ("fix", MODEL, "RESULT: fixed"),
    ("review", REVIEW_MODEL, "ok\nREVIEW: pass"), ("spec_review", REVIEW_MODEL, "ok\nSPEC: accept"),
    ("spec", MODEL, "done\nSPEC: revised")])
def test_every_agy_role_prompt_carries_the_path_rule_and_allowed_commands(agy_runner, role, model, reply):
    agy_runner.plan(stream=stream(reply, model=model))
    assert agy_runner.run(role)["status"] == "success"
    prompt = agy_runner.prompts()[0]
    assert "relative to the working directory" in prompt
    assert "absolute paths" in prompt.lower() or "The only absolute paths" in prompt
    allow = json.loads(agy_cli.permissions_settings(
        role, agy_runner.env.repo.ci_command, agy_runner.env.repo.verify_hook))["permissions"]["allow"]
    for rule in allow:
        assert rule in prompt


@pytest.mark.parametrize("role,allowed", [("dev", True), ("fix", True), ("review", False), ("spec", False)])
def test_agy_allows_the_e2e_hook_for_dev_and_fix_only(role, allowed):
    hook = "/opt/x/baton/hooks/e2e.sh"
    rule = agy_cli.command_rule(hook)
    assert rule
    allow = json.loads(agy_cli.permissions_settings(role, "task ci", "/x/verify.sh", hook))["permissions"]["allow"]
    assert (rule in allow) is allowed
    assert (rule in agy_cli.path_commands_note(role, "task ci", "/x/verify.sh", hook)) is allowed


def test_no_token_file_still_runs(agy_runner):
    """The SSH-session token file is not the login: agy runs from the keyring without it."""
    assert not (agy_runner.home_dir / ".gemini/antigravity-cli/antigravity-oauth-token").exists()
    agy_runner.plan(stream=stream())
    out = agy_runner.run()
    assert out["status"] == "success"
    assert agy_runner.calls()


def test_logged_out_result_is_an_auth_failure(agy_runner):
    """A real logout is the result error the CLI reports, read as auth with a cooldown."""
    agy_runner.plan(stream=(json.dumps({"event": "result", "result": {
        "conversation_id": "", "status": "ERROR", "response": "",
        "error": "authentication failed or timed out", "num_turns": 0}}) + "\n"))
    out = agy_runner.run()
    assert (out["rc"], out["status"]) == (75, "auth")
    assert (agy_runner.state_dir / "agy-cooldown-until").read_text().strip().isdigit()


def test_quota_source_none_runs_no_agent_and_records_no_quota(agy_runner, monkeypatch):
    """The `none` seam in settle._probe stays, though no registered adapter uses it (#252)."""
    monkeypatch.setattr(agy_cli, "QUOTA_SOURCE", "none")
    monkeypatch.setattr(agy_cli, "QUOTA_WINDOWS", frozenset())
    assert settle.probe(str(agy_runner.state_dir), str(agy_runner.logs_dir), "agy", "") is True
    assert agy_runner.calls() == [] and agy_runner.quota_calls() == []
    assert not list(agy_runner.logs_dir.glob("*quota-probe-agy*"))
    snap = quota.load(agy_runner.state_dir, "agy")
    assert snap.get("probed_at") and not snap.get("windows")
    assert quota.fresh(agy_runner.state_dir, "agy", time.time(), 60)
    assert quota.credential_current(agy_runner.state_dir, "agy", time.time())


# --- quota from `agy -p /quota` (#252) ---------------------------------------------------------

def epoch(text):
    from datetime import datetime
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())


NOW = epoch("2026-11-25T12:00:00Z")


def gemini(five=0.956117570400238, week=0.42058518528938293, five_reset="2026-11-26T03:06:19Z",
           week_reset="2026-12-01T03:23:36Z", status="SUCCESS", drop=(), omit_reset=(), extra=None, **fields):
    buckets = [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": week, "reset_time": week_reset},
               {"id": "gemini-5h", "window": "5h", "remaining_fraction": five, "reset_time": five_reset}]
    for bucket in buckets:
        bucket.update(extra or {})
        if bucket["window"] in omit_reset:
            del bucket["reset_time"]
    buckets = [b for b in buckets if b["window"] not in drop]
    return json.dumps({"status": status, "num_turns": 0, **fields,
                       "command": {"name": "usage", "data": {"groups": [
                           {"name": "Gemini Models", "buckets": buckets}]}}})


def answering(stdout=QUOTA_FIXTURE, stderr="", rc=0, calls=None):
    def run(command, *, cwd, env, timeout):
        if calls is not None:
            calls.append({"command": command, "cwd": cwd, "env": env, "timeout": timeout,
                          "cwd_exists": Path(cwd).is_dir()})
        return subprocess.CompletedProcess(command, rc, stdout, stderr)
    return run


def raising(error):
    def run(command, *, cwd, env, timeout):
        raise error
    return run


def metrics(agy_runner):
    values = {}
    t = bin_telemetry()
    t.quota_metrics(agy_runner.state_dir, t._runner_config(agy_runner.root / "config.toml"),
                    lambda name, value, labels: values.__setitem__((name, labels), value), NOW)
    return {(name, labels.split('window="')[1].rstrip('"}')): value
            for (name, labels), value in values.items() if 'agent="agy"' in labels and "window=" in labels}


def test_refresh_records_the_gemini_group_only(agy_runner):
    state = str(agy_runner.state_dir)
    calls = []
    windows = agy_cli.refresh_quota(state, NOW, run=answering(calls=calls))
    assert set(windows) == {"five_hour", "seven_day"}
    assert windows["five_hour"]["used"] == pytest.approx(1 - 0.956117570400238)
    assert windows["five_hour"]["resets_at"] == epoch("2026-11-26T03:06:19Z")
    assert windows["seven_day"]["used"] == pytest.approx(1 - 0.42058518528938293)
    assert windows["seven_day"]["resets_at"] == epoch("2026-12-01T03:23:36Z")
    [call] = calls
    assert call["command"] == ["agy", "-p", "/quota", "--output-format", "json"]
    assert call["timeout"] == 30 and call["cwd_exists"]
    assert str(agy_runner.worktree) not in call["cwd"]
    env = call["env"]
    assert (env["GH_TOKEN"], env["GITHUB_TOKEN"], env["GIT_SSH_COMMAND"], env["GIT_TERMINAL_PROMPT"]) == (
        "no-github-for-agy", "", "/bin/false", "0")
    saved = json.loads((agy_runner.state_dir / "quota-agy.json").read_text())
    assert {name: set(w) for name, w in saved["windows"].items()} == {
        "five_hour": {"used", "resets_at", "observed_at"}, "seven_day": {"used", "resets_at", "observed_at"}}
    assert json.loads((agy_runner.state_dir / "credential-agy.json").read_text())["result"] == "authenticated"
    assert quota.fresh(state, "agy", NOW, 60)
    got = metrics(agy_runner)
    for window in ("five_hour", "seven_day"):
        assert got[("quota_window_state", window)] == 1
        assert got[("quota_used_ratio", window)] == pytest.approx(windows[window]["used"])


def test_an_unused_gemini_window_resets_one_window_length_from_now(agy_runner):
    state = str(agy_runner.state_dir)
    epoch0 = "1970-01-01T00:00:00Z"
    windows = agy_cli.refresh_quota(state, NOW, run=answering(gemini(1, 1, epoch0, epoch0)))
    assert windows == {"five_hour": {"used": 0, "resets_at": NOW + quota.WINDOW_SECONDS["five_hour"]},
                       "seven_day": {"used": 0, "resets_at": NOW + quota.WINDOW_SECONDS["seven_day"]}}
    assert quota.fresh(state, "agy", NOW, 60)
    got = metrics(agy_runner)
    for window in ("five_hour", "seven_day"):
        assert got[("quota_window_state", window)] == 1
        assert got[("quota_used_ratio", window)] == 0


def test_a_null_reset_time_means_no_reset_is_pending(agy_runner):
    # Exhausted weekly with a reset; 5h still has headroom but reset_time is null (#366).
    state = str(agy_runner.state_dir)
    windows = agy_cli.refresh_quota(
        state, NOW,
        run=answering(gemini(week=0, five=0.97, week_reset="2026-12-03T07:01:53Z", five_reset=None)))
    assert windows["seven_day"] == {"used": 1, "resets_at": epoch("2026-12-03T07:01:53Z")}
    assert windows["five_hour"]["resets_at"] == NOW + quota.WINDOW_SECONDS["five_hour"]
    assert windows["five_hour"]["used"] == pytest.approx(1 - 0.97)
    saved = json.loads((agy_runner.state_dir / "quota-agy.json").read_text())
    assert saved["windows"]["seven_day"]["used"] == 1
    assert saved["windows"]["seven_day"]["resets_at"] == epoch("2026-12-03T07:01:53Z")
    assert saved["windows"]["five_hour"]["resets_at"] == NOW + quota.WINDOW_SECONDS["five_hour"]
    snap = quota.load(state, "agy")
    _, reason = quota.assess(snap, 0.9, 0.9, NOW)
    assert reason
    assert quota.horizon(snap, 0.9, 0.9, NOW) == "long"


def test_a_null_weekly_reset_time_resets_one_window_length_from_now(agy_runner):
    state = str(agy_runner.state_dir)
    windows = agy_cli.refresh_quota(state, NOW, run=answering(gemini(week_reset=None)))
    assert windows["seven_day"]["resets_at"] == NOW + quota.WINDOW_SECONDS["seven_day"]


def disabled_five_hour(**bucket):
    """The answer of a used-up week (#371): the 5h bucket is disabled and has no reset_time."""
    answer = json.loads(gemini(week=0, five=1, week_reset="2026-12-03T07:01:53Z", omit_reset=("5h",)))
    buckets = answer["command"]["data"]["groups"][0]["buckets"]
    next(b for b in buckets if b["window"] == "5h").update({"disabled": True, **bucket})
    return json.dumps(answer)


@pytest.mark.parametrize("extra", [{}, {"reset_time": "2026-11-26T03:06:19Z"}],
                         ids=["no-reset-time", "with-reset-time"])
def test_a_disabled_bucket_does_not_apply_and_the_used_up_week_stops_agy(agy_runner, extra):
    state = str(agy_runner.state_dir)
    windows = agy_cli.refresh_quota(state, NOW, run=answering(disabled_five_hour(**extra)))
    weekly_reset = epoch("2026-12-03T07:01:53Z")
    assert windows == {"seven_day": {"used": 1, "resets_at": weekly_reset},
                       "five_hour": {"used": 0, "resets_at": NOW + quota.WINDOW_SECONDS["five_hour"]}}
    snap = quota.load(state, "agy")
    assert quota.assess(snap, 1.0, 0.9, weekly_reset - 1)[1]
    assert quota.horizon(snap, 1.0, 0.9, weekly_reset - 1) == "long"
    assert quota.assess(snap, 1.0, 0.9, weekly_reset)[1] is None


def test_a_bucket_with_disabled_false_keeps_its_reset_time(agy_runner):
    state = str(agy_runner.state_dir)
    windows = agy_cli.refresh_quota(state, NOW, run=answering(gemini(extra={"disabled": False})))
    assert windows["five_hour"]["resets_at"] == epoch("2026-11-26T03:06:19Z")
    assert windows["seven_day"]["resets_at"] == epoch("2026-12-01T03:23:36Z")


FAILURES = {
    "timeout": raising(subprocess.TimeoutExpired(["agy"], 30)),
    "missing": raising(FileNotFoundError("agy")),
    "rc": answering(rc=1, stderr="boom"),
    "not-json": answering("Gemini Models\tWeekly Limit Remaining\t65%\n"),
    "status": answering(gemini(status="FAILED")),
    "no-gemini": answering(json.dumps({"status": "SUCCESS", "command": {"data": {"groups": [
        {"name": "Claude and GPT models", "buckets": []}]}}})),
    "no-5h": answering(gemini(drop=("5h",))),
    "no-weekly": answering(gemini(drop=("weekly",))),
    "numeric-reset": answering(gemini(week_reset=1764500000)),
    "missing-reset": answering(gemini(omit_reset=("weekly",))),
    "enabled-missing-reset": answering(gemini(omit_reset=("5h",), extra={"disabled": False})),
    "string-disabled": answering(disabled_five_hour(disabled="true")),
    "number-disabled": answering(gemini(extra={"disabled": 1})),
    "null-disabled": answering(gemini(extra={"disabled": None})),
    "no-zone": answering(gemini(week_reset="2026-12-03T07:01:53")),
    "bad-reset": answering(gemini(five_reset="soon")),
    "string-fraction": answering(gemini(five="0.5")),
    "bool-fraction": answering(gemini(week=True)),
    "nan-fraction": answering(gemini(five=float("nan"))),
    "above-one": answering(gemini(five=1.5)),
    "below-zero": answering(gemini(week=-0.1)),
}


@pytest.mark.parametrize("name", FAILURES)
def test_a_failed_refresh_raises_and_records_nothing(agy_runner, name):
    state = str(agy_runner.state_dir)
    with pytest.raises(Exception):
        agy_cli.refresh_quota(state, NOW, run=FAILURES[name])
    assert not (agy_runner.state_dir / "quota-agy.json").exists()
    assert not (agy_runner.state_dir / "credential-agy.json").exists()
    before = {"five_hour": {"used": 0.5, "resets_at": NOW + 600}, "seven_day": {"used": 0.25, "resets_at": NOW + 6000}}
    quota.record(state, "agy", before, NOW - 60)
    saved = (agy_runner.state_dir / "quota-agy.json").read_text()
    with pytest.raises(Exception):
        agy_cli.refresh_quota(state, NOW, run=FAILURES[name])
    assert (agy_runner.state_dir / "quota-agy.json").read_text() == saved


@pytest.mark.parametrize("kwargs", [dict(rc=1, stderr="Error: authentication failed or timed out"),
                                    dict(stdout=json.dumps({"status": "ERROR", "error": "not logged in"})),
                                    dict(stdout=json.dumps({"status": "ERROR", "message": "Please log in"}))])
def test_an_auth_failure_records_auth_expired_and_no_cooldown(agy_runner, kwargs):
    state = str(agy_runner.state_dir)
    with pytest.raises(Exception):
        agy_cli.refresh_quota(state, NOW, run=answering(**kwargs))
    assert json.loads((agy_runner.state_dir / "credential-agy.json").read_text())["result"] == "auth_expired"
    assert not (agy_runner.state_dir / "agy-cooldown-until").exists()
    assert not (agy_runner.state_dir / "quota-agy.json").exists()


def test_auth_text_in_the_response_alone_is_not_an_auth_failure(agy_runner):
    state = str(agy_runner.state_dir)
    answer = json.dumps({"status": "ERROR", "error": "quota service down",
                         "response": "please log in: authentication failed SECRET-REPLY"})
    with pytest.raises(Exception) as raised:
        agy_cli.refresh_quota(state, NOW, run=answering(answer))
    assert "SECRET-REPLY" not in str(raised.value)
    assert not (agy_runner.state_dir / "credential-agy.json").exists()


def test_an_agy_run_does_not_call_the_quota_api_but_a_worker_probe_does(agy_runner):
    agy_runner.plan(stream=stream())
    assert agy_runner.run()["status"] == "success"
    assert agy_runner.quota_calls() == []
    assert settle.probe(str(agy_runner.state_dir), str(agy_runner.logs_dir), "agy", "") is True
    [call] = agy_runner.quota_calls()
    assert call["args"] == ["-p", "/quota", "--output-format", "json"]
    assert call["cwd"] != str(agy_runner.worktree)
    assert set(quota.load(agy_runner.state_dir, "agy")["windows"]) == {"five_hour", "seven_day"}
    assert "quota agy: week 58%" in agy_runner.runner_log()


def test_a_failed_refresh_never_fails_the_step_and_logs_one_line(agy_runner):
    state, logs = str(agy_runner.state_dir), str(agy_runner.logs_dir)
    before = {"five_hour": {"used": 0.5, "resets_at": NOW + 600}, "seven_day": {"used": 0.25, "resets_at": NOW + 6000}}
    quota.record(state, "agy", before, NOW - 60)
    saved = (agy_runner.state_dir / "quota-agy.json").read_text()
    agy_runner.quota(rc=1, stderr="boom")
    assert settle.settle(state, "agy", "success", 0, "", "dev")[0] == 0
    assert settle.probe(state, logs, "agy", "") is True
    assert agy_runner.runner_log().count("quota: refreshing agy failed") == 1
    assert json.loads((agy_runner.state_dir / "quota-agy.json").read_text())["windows"] == json.loads(saved)["windows"]
    assert agy_runner.calls() == []


def test_a_logged_out_refresh_in_a_probe_records_auth_expired_without_cooldown(agy_runner):
    state = str(agy_runner.state_dir)
    agy_runner.quota(rc=1, stderr="authentication failed or timed out")
    assert settle.probe(state, str(agy_runner.logs_dir), "agy", "") is True
    assert quota.credential_expired(state, "agy")
    assert not (agy_runner.state_dir / "agy-cooldown-until").exists()


def test_quota_cli_refreshes_the_named_api_vendor_only(agy_runner, monkeypatch, capsys):
    from baton import grok_cli
    called = []
    for module in (agy_cli, grok_cli):
        monkeypatch.setattr(module, "refresh_quota",
                            lambda state, now, _id=module.ID, **kw: called.append(_id) or {})
    assert quota.main(["refresh", "agy"]) == 0
    assert quota.main(["refresh", "grok"]) == 0
    assert called == ["agy", "grok"]
    capsys.readouterr()
    for argv in (["refresh"], ["refresh", "nope"], ["refresh", "claude"]):
        assert quota.main(argv) == 2
        assert capsys.readouterr().err.strip()
    assert called == ["agy", "grok"]


def test_selection_reads_the_agy_snapshot(agy_runner):
    state = str(agy_runner.state_dir)
    agy_cli.refresh_quota(state, NOW, run=answering())
    details = vendors.selection_details(state, ["claude", "codex"], ["agy"], "agy", "dev", now=NOW)
    agy_part = details.split("agy[extra] ")[1]
    assert "week=57.9%" in agy_part and f"reset_in={epoch('2026-12-01T03:23:36Z') - NOW}s" in agy_part
    rate = agy_part.split("rate=")[1].split()[0]
    assert rate.endswith("%/d") and math.isfinite(float(rate.removesuffix("%/d"))) and "gate=open" in agy_part
    assert " 5h=4.4% 5h_reset_in=" in agy_part   # agy reports its 5-hour window too (#252)


def test_a_full_agy_five_hour_window_blocks_the_pick(agy_runner):
    state = str(agy_runner.state_dir)
    agy_cli.refresh_quota(state, NOW, run=answering(gemini(five=0)))
    details = vendors.selection_details(state, ["claude", "codex"], ["agy"], "agy", "dev", now=NOW)
    assert "gate=5h 100%" in details
    for vendor in ("claude", "codex", "grok"):
        Path(state, f"{vendor}-cooldown-until").write_text(str(NOW + 2 * 86400))
    result, rc = vendors.pick(state, ["claude", "codex"], "dev", ["claude", "codex", "grok", "agy"],
                              by="contrib", now=NOW)
    assert result["vendor"] != "agy" and "5h" in result["blocked"]["agy"]


def test_a_pool_agy_config_loads(tmp_path):
    cfg = write(tmp_path, with_agy(full_text()).replace('quota = "extra"\ncap = 0.9', 'quota = "pool"\ncap = 0.9'))
    assert "agy" in cfg.pool()
    assert '`[vendors.agy]`' in (ROOT / "README.md").read_text() and 'pool vendor\n    (`quota = "pool"`)' in (
        ROOT / "README.md").read_text()


def test_usage_of_a_recorded_result(agy_runner):
    from baton import agy_cli
    row = {"event": "result", "result": {"usage": {"inputTokens": 100, "outputTokens": 7}}}
    assert agy_cli.usage_of(row) == {"input_tokens": 100, "output_tokens": 7}


def bin_telemetry():
    import importlib.util
    spec = importlib.util.spec_from_file_location("bin_telemetry", ROOT / "bin/telemetry.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_telemetry_reads_usage_from_a_recorded_agy_stream(tmp_path):
    log = tmp_path / "agy.jsonl"
    log.write_text(stream())
    got = bin_telemetry().usage("agy", log, "success")
    assert (got["usage_state"], got["input_tokens"], got["output_tokens"]) == ("complete", 100, 7)


def test_telemetry_usage_is_unavailable_with_two_result_events(tmp_path):
    log = tmp_path / "agy.jsonl"
    log.write_text(stream() + stream())
    assert bin_telemetry().usage("agy", log, "success")["usage_state"] == "unavailable"


# --- allowlist ---------------------------------------------------------------------------------

def test_allowlist_is_derived_from_the_ci_command():
    from baton import agy_cli
    allow = lambda role, ci, hook=None: json.loads(agy_cli.permissions_settings(role, ci, hook))["permissions"]["allow"]
    reads = [f"command({name})" for name in agy_cli.READ_COMMANDS]
    assert allow("review", "task ci && rm -rf /") == reads   # read roles ignore the CI command
    assert allow("spec", "task ci && rm -rf /") == reads   # reviser: read allowlist, no CI (#324)
    assert {"command(find)", "command(sort)", "command(grep)", "command(head)"} <= set(reads)   # PR #244
    assert not {"command(rm)", "command(sed)", "command(python3)", "command(task ci)"} & set(reads)
    got = allow("dev", "uv run --frozen pytest -q && task ci:changed BASE=x; FOO=1 bash bin/verify.sh | tee out",
                "/r/hooks/verify.sh")
    assert got == [*reads, "command(python3)",
                   "command(mkdir)", "command(uv run)", "command(task ci:changed)", "command(bash bin/verify.sh)",
                   "command(tee out)", "command(/r/hooks/verify.sh)"]
    assert all("*" not in rule for rule in got)


def test_agy_spec_run_uses_accept_edits_read_allowlist_and_restores_on_failure(agy_runner):
    start = agy_runner.head()
    output = scratch.path(agy_runner.env.dirs, "spec", 9)
    agy_runner.plan(stream=stream("", denied=[{"tool": "command(rm)"}]), commit=True)
    out = dispatch.dispatch("agy", "spec", "p", "t", str(agy_runner.worktree),
                            env=agy_runner.env, output=str(output))
    assert out["status"] == "failure"
    args = agy_runner.args()
    assert args[args.index("--mode") + 1] == "accept-edits"
    allow = json.loads(args[args.index("--settings") + 1])["permissions"]["allow"]
    assert allow == [f"command({name})" for name in agy_cli.READ_COMMANDS]
    assert "command(python3)" not in allow and "command(mkdir)" not in allow
    added = [args[i + 1] for i, a in enumerate(args) if a == "--add-dir"]
    assert str(output.parent) in added or str(agy_runner.env.dirs.scratch) in added
    assert agy_runner.head() == start
    assert not (agy_runner.worktree / "committed.txt").exists()


# --- review independence and attribution ------------------------------------------------------

def test_agy_calls_a_same_model_self_review_fresh_context(tmp_path):
    state, pr = str(tmp_path), 7
    vendors.record_author(state, pr, "agy")
    vendors.record_author_model(state, pr, "agy", MODEL)
    assert vendors.same_vendor_review_mode(state, pr, "agy", REVIEW_MODEL) == "same-vendor-different-model"
    for same in ("gemini-4-neon-xhigh", ""):
        assert vendors.same_vendor_review_mode(state, pr, "agy", same) == "same-model-fresh-context"
        assert vendors.screenshot_allowed(state, pr, "agy", same) is False


def test_agy_reviews_another_vendors_pr_and_others_review_agy(tmp_path):
    state = str(tmp_path)
    vendors.record_author(state, 8, "claude")
    assert vendors.review_allowed(state, 8, "agy") is True
    vendors.record_author(state, 9, "agy")
    assert vendors.review_allowed(state, 9, "claude") is True


def pick_review(agy_runner, pr):
    state = str(agy_runner.state_dir)
    for vendor in ("claude", "codex", "grok"):
        Path(state, f"{vendor}-cooldown-until").write_text(str(int(time.time()) + 2 * 86400))
    return vendors.pick(state, ["claude", "codex"], "review", ["claude", "codex", "grok", "agy"],
                        pr=pr, by="contrib", review=True)


def test_agy_reviews_its_own_pr_on_a_distinct_model_when_every_other_reviewer_is_blocked(agy_runner):
    state = str(agy_runner.state_dir)
    vendors.record_author(state, "20", "agy")
    vendors.record_author_model(state, "20", "agy", MODEL)
    result, rc = pick_review(agy_runner, "20")
    assert (result["vendor"], rc, result["review_mode"]) == ("agy", 0, "same-vendor-different-model")


def test_agy_reviews_its_own_pr_when_its_review_model_wrote_it(agy_runner):
    state = str(agy_runner.state_dir)
    vendors.record_author(state, "21", "agy")
    vendors.record_author_model(state, "21", "agy", REVIEW_MODEL)   # the review route model wrote it
    result, rc = pick_review(agy_runner, "21")
    assert (result["vendor"], rc) == ("agy", 0)


def test_dev_opening_attributes_the_pr_to_agy_with_the_verified_model(agy_runner):
    from types import SimpleNamespace
    from baton import dev
    state = agy_runner.state_dir
    (state / "review-pending-30").touch()
    ctx = agy_runner.root / "ctx"
    ctx.mkdir()
    base = agy_runner.head()
    agy_runner.plan(stream=stream(), commit=True)
    out = agy_runner.run()
    assert out["model"] == MODEL
    tick = SimpleNamespace(ctx=ctx, state=state, active={"issue": "9"}, gh_repo="o/r", log=lambda *a: None,
                           notify=lambda *a: None, env=agy_runner.env)
    intent = {"issue": "9", "pr": "30", "vendor": "agy", "model": out["model"], "wt": str(agy_runner.worktree),
              "base": base}
    path = ctx / "opening.json"
    path.write_text("{}")
    assert dev.finish_opening(tick, intent, path) == 0
    assert (state / "pr-30-authors").read_text().split() == ["agy"]
    assert (state / "pr-30-author-models").read_text().strip() == f"agy {MODEL}"
    assert vendors.contrib_of(str(state), "30", "agy") > 0


def test_a_fix_commit_is_attributed_to_agy(agy_runner):
    from baton import fix
    state = str(agy_runner.state_dir)
    head = agy_runner.head()
    agy_runner.plan(stream=stream(), commit=True)
    out = agy_runner.run("fix")
    assert out["status"] == "success" and agy_runner.head() != head
    runner = fix.Runner(env=agy_runner.env, pr=31)
    state = runner.state
    assert runner.record("31", "agy", agy_runner.worktree, head, out["model"], "") is True
    assert Path(state, "pr-31-authors").read_text().split() == ["agy"]
    assert Path(state, "pr-31-author-models").read_text().strip() == f"agy {MODEL}"
    assert vendors.contrib_of(state, "31", "agy") > 0
    assert runner.attempt_authors == ["agy"]


# --- guard.sh, Alloy, docs ---------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[1]


def test_guard_and_alloy_vendor_lists_equal_the_adapter_sets():
    import re
    # cursor (the vendor's old id: historical series, late samples) stays allowed beside the adapter ids.
    expected_alloy = (set(agents.ADAPTERS) - {"stub"}) | {"cursor"}
    matches = re.findall(r'IsMatch\(attributes\["agent"\], "\^\(([^)]*)\)\$"\)',
                         (ROOT / "telemetry/runner.alloy").read_text())
    assert len(matches) == 2
    for match in matches:
        assert set(match.split("|")) == expected_alloy
    # cursor stays reserved for legacy markers.
    expected_guard = (set(agents.ADAPTERS) - {"stub", "claude"}) | {"cursor"}
    found = re.findall(r"by=\(([^)]*)\)", (ROOT / "bin/guard.sh").read_text())
    assert found and all(set(m.split("|")) == expected_guard for m in found)


def test_a_dev_push_handoff_by_agy_is_a_valid_binding():
    from test_handoff import issue_push_binding
    from baton import handoff
    binding = {**issue_push_binding("1"), "vendor": "agy", "model": MODEL,
               "attempts": [["agy", MODEL, "c" * 40, "a" * 40]]}
    assert handoff._binding_valid("dev_push_failed", "1", binding) is True


def test_docs_name_agy():
    assert "agy" in (ROOT / "README.md").read_text().lower()
    assert "Antigravity" in (ROOT / "SECURITY.md").read_text()


REAL_INIT = ('{"event":"init","conversation_id":"8d1f187b","init":{"model":"gemini-4-argon-high",'
             '"cwd":"/w","tools":["view_file"],"permission_mode":"request-review"}}\n')


def test_real_cli_nested_init_model_is_read():
    """#233: agy 1.5.16 nests the model under init; a top-level model still reads for old logs."""
    assert agy_cli.reported(REAL_INIT)[0] == "gemini-4-argon-high"
    assert agy_cli.reported(REAL_INIT)[1] == "init"
    assert agy_cli.log_model(json.loads(REAL_INIT)) == (True, "gemini-4-argon-high")
    legacy = '{"event":"init","conversation_id":"c","model":"gemini-4-neon-medium"}\n'
    assert agy_cli.reported(legacy)[0] == "gemini-4-neon-medium"
    assert agy_cli.log_model({"event": "init", "init": {}}) == (True, None)


def test_a_dev_tool_denial_without_a_result_line_does_not_resume(agy_runner):
    agy_runner.plan(stream=stream("half way", denied=[{"tool": "read_file", "path": "/outside/x"}]),
                    dirty=True)
    out = agy_runner.run("dev", recover_interrupt=True)
    assert (out["status"], out["interrupted"], out["denial_retried"]) == ("failure", False, False)
    assert out["outcome"].startswith("RESULT: blocked tool permission denied") and "resume" not in out
    assert (agy_runner.worktree / "stray.txt").exists()
    assert agy_runner.calls() == ["agy"]


@pytest.mark.parametrize("model", ["", "claude-sonnet-5-5", "gemini-4-orchestrator-high"])
def test_an_agy_run_without_a_gemini_worker_model_offers_no_resume(agy_runner, model):
    agy_runner.plan(stream=stream("half way", model=model), dirty=True)
    out = agy_runner.run("dev", recover_interrupt=True)
    assert out["interrupted"] is True and not out.get("resume")


def test_agy_resumes_the_conversation_on_the_reported_model(agy_runner):
    agy_runner.plan(stream=stream())
    out = agy_runner.run("dev", recovery="resume", resume=Resume("c1", MODEL))
    args = agy_runner.args()
    assert out["status"] == "success"
    assert args[args.index("--conversation") + 1] == "c1" and args[args.index("--model") + 1] == MODEL


def test_an_interrupted_agy_denial_retry_cannot_offer_a_resume(agy_runner):
    denied = [{"tool": "read_file", "path": "/outside/x"}]
    agy_runner.plans(dict(stream=stream(denied=denied), dirty=True),
                     dict(stream=stream("half way", conversation="c2", status="ERROR")))
    out = agy_runner.run("fix", recover_interrupt=True)
    assert (out["status"], out["interrupted"], out["denial_retried"]) == ("failure", True, True)
    assert not out.get("resume")
    assert not (agy_runner.worktree / "stray.txt").exists()
    assert agy_runner.calls() == ["agy", "agy"]
