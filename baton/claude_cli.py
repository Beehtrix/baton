"""Claude Code (`claude -p`). Read-only and GitHub access come from the settings file
and guard.sh (a PreToolUse hook that reads BATON_AGENT_*), not from this adapter."""
import json
import os
from pathlib import Path
import re

from . import credentials, scratch
from .common import (CANNOT_START, MODEL_CODE, TOOL_SPEC_TEXT, Run, analyst_result, analyst_rows, analyst_tool_use, child_env,
                     events, has_result_line, init_log_model, last_result, log_objects, outcome_line, read, resumable,
                     run_cli, usage_total)

ID = "claude"
DISPLAY_NAME = "Claude"
ANALYST_ALIAS = "claude_strong"
SUPPORTED_ROLES = frozenset({
    "dev", "fixer", "reviewer", "screenshot_reviewer", "spec_reviewer", "reviser",
    "retrospective",
})
QUOTA_SOURCE = "probe-run"
QUOTA_WINDOWS = frozenset({"five_hour", "seven_day"})
# Organization policy rejects the subscription even when the OAuth credential is valid.
ACCESS_DENIED = r"\boauth_org_not_allowed\b|your organization has disabled claude subscription access"
QUOTA_ERROR = r"usage limit|session limit|hit your .*limit|limit reached|out of (extra )?usage|rate_limit_error"
IMAGES = True
ROUTE_FIELDS = frozenset({"model", "effort", "subagent_model"})
EMPTY_MODEL_OK = False
RECORDS_AUTHOR_MODEL = True
# The pipeline never stalls on review independence (ADR 0002): as the last resort Claude reviews
# Claude-written code, on a distinct model when one is configured, else in a fresh session.
SAME_VENDOR_REVIEW = True
DEFAULT_MAX_MINUTES = 150
PREFLIGHT_CHECKS = (("claude", "--version"),)
VERSION_EXECUTABLE = "claude"
PROBE_SENDS_MODEL = True
RUNS_STEM = "runs"
LOG_SUFFIX = ""
CONFIG_FIELDS = frozenset({"fallback_models", "quota_probe_model", "env_file"})
OAUTH_KEY = "CLAUDE_CODE_OAUTH_TOKEN"
APP_KEY_ENV = "BATON_AGENT_APP_KEY"   # the App key file's path for bin/guard.sh, never its contents
BUSY_RERUN = False
REQUIRES_CACHE_DIRS = False
COMMIT_MARKERS = ()
LEGACY_SEED_WITH_OWNER = True
UNMARKED_AUTHOR_INFERENCE = True
GITHUB_ACCESS = "settings"
FIX_RESUMABLE_VIA_REPLY = False
FIX_TEMPLATE = "fix-prompt.md"
READONLY_RESET = False
REVIEW_TEMPLATE = "review-prompt.md"
REVIEW_DELIVERY = "artifact"
REVIEW_SKILL_POLICY = "diff_size"
SCREENSHOT_DELIVERY = "write"
SCREENSHOT_TOOL = "the Read tool"
CONTINUITY_PIN = False
FIX_SCOPE_POLICY = "every_point"
# Short roles finish in minutes; a five-minute cache avoids writing the hour-long cache at 2x.
FIVE_MINUTE_CACHE_ROLES = ("spec_review", "spec", "review", "screenshot_review", "fix")
KINDS = ("RESULT", "REVIEW", "VERDICT", "SPEC")
USAGE_EVENT = "result"
USAGE_FIELDS = {"input_tokens": "input_tokens", "cache_read_tokens": "cache_read_input_tokens",
                "cache_write_tokens": "cache_creation_input_tokens", "output_tokens": "output_tokens"}
USAGE_CACHE_IN_INPUT = False
USAGE_FINAL_FROM_RESULT = True   # result.usage covers this invocation only and is larger than the stream's output sum
SPEC_STAGE = "spec-reply"
SPEC_SAME_VENDOR = "alternating-phase"
SPEC_TEMPLATE = "spec-prompt.md"
# The shared shell-denial instructions (bin/partials/shell-denials.md) are Claude's: the shared
# prompts resolve their shell guidance slot to that partial for an adapter that opts in (#463).
SHELL_PARTIAL = True
# Capability flag (ADR 0007): dev and fix runs reach the repository's checks through bin/agent-verify.sh
# and the verify request dispatch writes (#638); the allowlist cannot name a compound ci_command.
VERIFY_LAUNCHER = True
SPEC_TEXT = {key: value for key, value in TOOL_SPEC_TEXT.items() if key != "SPEC_SHELL_RULES"}
SPEC_UNMARKED_REVIEWER = True
PROBE_PROMPT = "Reply with the word ok."
# Retrospective analyst: approved models, its environment and how its budget is enforced.
ANALYST_FAMILY = r"(?:opus|claude-opus-[A-Za-z0-9._:-]+)"
ANALYST_REQUEST_FAMILY = ANALYST_FAMILY
ANALYST_MIXED_MODELS = True
ANALYST_BUDGET = "cli_usd"
ANALYST_ENV_KEEP = ("CLAUDE_CONFIG_DIR",)
ANALYST_ENV_STRIP = ("CLAUDE_CODE_", "ENABLE_CLAUDE")
ANALYST_ENV_SET = {"CLAUDE_CODE_ENABLE_TELEMETRY": "0", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
MODEL = re.compile(
    r"(?P<prefix>claude-)?(?P<family>opus|sonnet|haiku|fable)(?P<version>(?:-[0-9]+)*?)(?:-(?P<snapshot>[0-9]{8}))?"
)


def oauth_env(vendor):
    """The setup-token for one `claude` child (#255): {} without `env_file` (the stored /login
    credential), else the runner's CLAUDE_CODE_OAUTH_TOKEN or the file's. Raises CredentialError,
    naming the file and never its contents, for a file that must not be used. Starts no process."""
    path = getattr(vendor, "env_file", None)
    if path is None or getattr(vendor, "adapter", ID) != ID:
        return {}
    return credentials.load(path, (OAUTH_KEY,))


def preflight(vendor=None):
    """None when the configured env file can be used, else the failed outcome (status auth)."""
    try:
        oauth_env(vendor)
    except credentials.CredentialError as error:
        return f"RESULT: failed {error}"
    return None


def configure(role, route, settings, env):
    return route.model, settings.max_minutes, LOG_SUFFIX, {
        "fallback_models": " ".join(settings.fallback_models),
        "budget": str(getattr(env.config.models, "budget_" + role)),
        "repo": str(env.dirs.clone), "subagent_model": route.subagent_model,
        "context_dir": str(env.dirs.ctx), "effort": route.effort,
        "scratch": str(scratch.directory(env.dirs)),  # where guard.sh lets the run write files
    }


def attach_dispatch_inputs(options, settings="", output=""):
    options["settings"] = settings
    return options


def request_otel(run):
    return False


def run_env(role, run):
    return {"FORCE_PROMPT_CACHING_5M": "1"} if role in FIVE_MINUTE_CACHE_ROLES else {}


def telemetry_env(role, run):
    # Native metrics go to the loopback collector; logs/traces stay off until reviewed.
    return {"CLAUDE_CODE_ENABLE_TELEMETRY": "1", "OTEL_METRICS_EXPORTER": "otlp",
            "OTEL_LOGS_EXPORTER": "none", "OTEL_TRACES_EXPORTER": "none",
            "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http/protobuf",
            "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://127.0.0.1:4320/v1/metrics",
            "OTEL_METRICS_INCLUDE_SESSION_ID": "false", "OTEL_METRICS_INCLUDE_ACCOUNT_UUID": "false",
            "OTEL_METRICS_INCLUDE_VERSION": "false", "OTEL_METRIC_EXPORT_INTERVAL": "10000"}


def end_line_identity(model):
    return f"claude_model={model or 'unknown'} "


def end_line_model(fields):
    """The model a runner.log end line records, given its fields after "rc=N"."""
    first = fields[0] if fields else ""
    return first.split("=", 1)[1] if first.startswith("claude_model=") else ""


def work_started(log_text):
    return False


def reported_model(run):
    return run.model


def probe_command(model, directory):
    return ["claude", "-p", PROBE_PROMPT, "--model", model, "--max-turns", "1", "--permission-mode", "dontAsk",
            "--tools", "", "--disallowedTools", "mcp__*", "--output-format", "stream-json", "--verbose"], {}


def parse_quota_log(lines):
    """Windows from the last rate_limit_event: {name: {used, resets_at}}."""
    from .quota import json_lines
    windows = {}
    for event in json_lines(lines):
        if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
            continue
        info = event.get("rate_limit_info") or {}
        for name, window in (info.get("unifiedWindows") or {}).items():
            if "utilization" in window:
                windows[name] = {"used": float(window["utilization"]), "resets_at": int(window["resetsAt"])}
        if info.get("status") == "rejected" and info.get("rateLimitType"):
            windows[info["rateLimitType"]] = {"used": 1.0, "resets_at": int(info.get("resetsAt") or 0)}
    return windows


def distinct_models(first, second):
    """Compare concrete IDs, conservatively treating shorthand as the whole family."""
    a, b = MODEL.fullmatch(first), MODEL.fullmatch(second)
    if not (a and b):
        return False
    if a["family"] != b["family"]:
        return True
    if not (a["prefix"] and b["prefix"] and a["version"] and b["version"]):
        return False
    # An unpinned version can resolve to its dated snapshot.
    return a["version"] != b["version"] or bool(
        a["snapshot"] and b["snapshot"] and a["snapshot"] != b["snapshot"])


def main_model(text):
    # Init describes the selection before fallback. Result usage can include subagents.
    models = set()
    for _, event in events(text):
        if (isinstance(event, dict) and event.get("type") == "assistant"
                and "parent_tool_use_id" in event and event["parent_tool_use_id"] is None):
            message = event.get("message")
            model = message.get("model") if isinstance(message, dict) else None
            if not isinstance(model, str) or not MODEL.fullmatch(model):
                return ""
            models.add(model)
    return models.pop() if len(models) == 1 else ""


def usage_so_far(log, run):
    """This invocation's usage so far in baton's field names: `message.usage` of every `assistant` event,
    subagents included, each `message.id` once at its last occurrence in the log. The stream's
    `output_tokens` undercounts, so the live output is provisional (USAGE_FINAL_FROM_RESULT). None when
    the log is missing or no event has usage."""
    last = {}
    try:
        for row in log_objects(log):
            message = row.get("message")
            if row.get("type") != "assistant" or not isinstance(message, dict):
                continue
            message_id = message.get("id")
            if not isinstance(message_id, str):
                continue
            raw = message.get("usage")
            if isinstance(raw, dict):
                last[message_id] = raw
            else:
                last.pop(message_id, None)
    except OSError:
        return None
    return usage_total(last.values(), USAGE_FIELDS)


def usage(result):
    u = result.get("usage") or {}
    def show(key):
        value = u.get(key)
        return "null" if value is None else value
    return (f"in={show('input_tokens')} out={show('output_tokens')} cache_read={show('cache_read_input_tokens')}"
            f" cache_write={show('cache_creation_input_tokens')} cost={result.get('total_cost_usd', 'null')}")


def code_root():
    """The running code's physical root: the directory holding baton/ and bin/."""
    return Path(__file__).resolve().parents[1]


def verify_launcher():
    """The launcher's absolute path in the running release: what a run's prompt prints and BATON_AGENT_VERIFY holds."""
    return code_root() / "bin" / "agent-verify.sh"


def verify_unset_names(extra_env):
    """The variables this adapter's child environment adds over the verify environment: the launcher unsets
    them before it runs the checks, so no agent-only credential reaches a CI command or verify hook.
    EXTRA_ENV is the run's request environment (credentials, telemetry)."""
    return sorted({"BATON_AGENT", "BATON_AGENT_ROLE", "BATON_AGENT_WORKTREE", "BATON_AGENT_SCRATCH",
                   "BATON_AGENT_REPO", "BATON_AGENT_LOGS", "BATON_AGENT_VERIFY", "BATON_AGENT_VERIFY_REQUEST",
                   "BATON_GUARD", APP_KEY_ENV, OAUTH_KEY, "CLAUDE_CODE_SUBAGENT_MODEL", *extra_env})


def launch_problem(settings):
    """(settings path, why the run cannot start): the physical settings file and the guard of the
    running code. The guard is the code's own, never an inherited or configured one (#516)."""
    root = code_root()
    guard = root / "bin" / "guard.sh"
    if not (guard.is_file() and os.access(guard, os.X_OK)):
        return None, f"guard {guard} is missing or not executable"
    if not settings:
        return None, "no settings file"
    resolved = Path(settings).resolve()
    if not resolved.is_file():
        return None, f"settings file {resolved} is not a file"
    if os.getenv("BATON_RELEASE") and resolved.parent != root / "bin":
        return None, f"settings file {resolved} is outside this release's {root / 'bin'}"
    return resolved, ""


def run(req):
    settings, problem = launch_problem(req.settings)
    if problem:
        req.log.write_text(f"{CANNOT_START} claude: {problem}\n")
        return Run(127, f"RESULT: failed rc=127 (log {req.log})", "", usage({}), f"cannot start: {problem}",
                   no_result_line=True)
    env = child_env(BATON_AGENT="1", BATON_AGENT_ROLE=req.role, BATON_AGENT_WORKTREE=str(req.cwd),
                    BATON_AGENT_SCRATCH=req.scratch,
                    BATON_AGENT_REPO=req.repo, BATON_AGENT_LOGS=str(req.log.parent), **req.env)
    env["BATON_GUARD"] = str(code_root() / "bin" / "guard.sh")   # overrides anything inherited
    for name in ("BATON_AGENT_VERIFY", "BATON_AGENT_VERIFY_REQUEST", APP_KEY_ENV):
        env.pop(name, None)   # inherited values never stand in for this run's
    from . import session
    app = session.resolve().config.github_app
    if app:
        env[APP_KEY_ENV] = str(app.key_file)   # as configured, for guard.sh (ADR 0047); never the key's contents
    if req.verify_request:
        env["BATON_AGENT_VERIFY"] = str(verify_launcher())
        env["BATON_AGENT_VERIFY_REQUEST"] = req.verify_request
    if req.subagent_model:
        env["CLAUDE_CODE_SUBAGENT_MODEL"] = req.subagent_model
    fallback = ["--fallback-model", req.fallback] if req.fallback else []
    # Without it dontAsk denies shell commands on the context files the prompt names, which sit
    # outside the worktree (`wc -l <ctx>/...md`, #53); Read was never affected. guard.sh still
    # limits writes to the worktree and the repository's scratch directory.
    context = ["--add-dir", req.context_dir] if req.context_dir else []
    effort = ["--effort", req.effort] if req.effort else []
    resume = ["--resume", req.resume.session_id] if req.resume else []
    rc = run_cli(["claude", "-p", req.prompt,
                  "--model", req.model, *fallback, *context, *effort, *resume,
                  "--max-budget-usd", req.budget,
                  "--setting-sources", "user",
                  "--settings", str(settings),
                  "--permission-mode", "dontAsk",
                  "--permission-prompts", "none",
                  "--output-format", "stream-json", "--verbose"],
                 req.log, req.minutes, env, cwd=req.cwd)
    text = read(req.log)
    result = last_result(text)
    final = result.get("result") or ""
    if not isinstance(final, str):
        final = str(final)
    outcome = outcome_line(final, KINDS)
    if not outcome and result.get("subtype") == "error_max_budget_usd":
        outcome = f"RESULT: failed budget ${req.budget} exceeded (log {req.log})"
    used = usage(result)
    no_result = not has_result_line(final)
    model = main_model(text)
    resume_data = None
    if req.recover_interrupt and not req.resume and no_result:
        init = next((row for _, row in events(text) if isinstance(row, dict)
                     and (row.get("type"), row.get("subtype")) == ("system", "init")), {})
        resume_data = resumable(init.get("session_id") or result.get("session_id"),
                                model or (init.get("model") if not req.fallback else ""))
    denial = None
    if rc == 0 and outcome.startswith(("RESULT: blocked", "RESULT: failed")):
        denial = tool_denials(text, result, include_guard=req.role == "dev") or None
    return Run(rc, outcome or f"RESULT: failed rc={rc} (log {req.log})", final, used,
               f"{outcome or 'no result line'} {used} effort={req.effort or 'default'}", model=model,
               no_result_line=no_result, no_verdict=rc == 0 and not outcome, resume=resume_data, denial=denial,
               discard=denial is not None and not req.readonly)


def _result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(part.get("text", "") for part in content if isinstance(part, dict)
                        and isinstance(part.get("text"), str))
    return ""


def tool_denials(text, result, *, include_guard=False):
    """Denied commands from the CLI result. Only dev includes guard denials for human handoff.
    Other roles match tool results by tool_use_id to exclude guards from the form retry."""
    denied = result.get("permission_denials")
    if not isinstance(denied, list):
        return []
    guarded = set()
    if not include_guard:
        for _, row in events(text):
            content = (row.get("message") or {}).get("content") if isinstance(row, dict) and row.get("type") == "user" else None
            for part in content if isinstance(content, list) else []:
                if (isinstance(part, dict) and part.get("type") == "tool_result"
                        and "baton guard:" in _result_text(part.get("content"))):
                    guarded.add(part.get("tool_use_id"))
    return [(d.get("tool_input") or {}).get("command") or d.get("tool_name") or "?"
            for d in denied if isinstance(d, dict) and d.get("tool_use_id") not in guarded]


def reconnect_row(row):
    return False


log_model = init_log_model


def analyst_effort(model, default):
    return default


def analyst_command(settings, analyst, workspace, env):
    return ["claude", "--safe-mode", "-p", "--model", analyst.model, "--effort", analyst.effort,
            "--output-format", "json", "--tools", "", "--disallowedTools", "*",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
            "--setting-sources", "", "--settings", '{"disableAllHooks":true}',
            "--permission-mode", "dontAsk", "--no-session-persistence", "--max-turns", "1",
            "--max-budget-usd", str(settings.budget_usd)]


def advisor_command(model, effort, instructions):
    """One isolated, tool-less advisor call (#236); the snapshot goes on stdin, never argv."""
    return ["claude", "--safe-mode", "-p", "--model", model, *(["--effort", effort] if effort else []),
            "--system-prompt", instructions, "--output-format", "stream-json", "--verbose", "--tools", "",
            "--disallowedTools", "*", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--disable-slash-commands", "--setting-sources", "", "--settings", '{"disableAllHooks":true}',
            "--permission-mode", "dontAsk", "--no-session-persistence", "--max-turns", "1"]


def _tool_event(node):
    if isinstance(node, dict):
        return node.get("type") in ("tool_call", "tool_use", "tool_result") or any(
            _tool_event(value) for value in node.values())
    if isinstance(node, list):
        return any(_tool_event(value) for value in node)
    return False


def analyst_response(text):
    """(rows, reply, valid, actual model, models, tool_use) of the analyst's output."""
    rows = analyst_rows(text)
    # JSON output may be pretty-printed rather than JSON Lines.
    try:
        row = json.loads(text)
        rows = [row] if isinstance(row, dict) else []
    except ValueError:
        pass
    result = analyst_result(rows)
    models = result.get("modelUsage", {})
    actual = "unknown"
    if isinstance(models, dict) and models and all(MODEL_CODE.fullmatch(k) for k in models):
        actual = next(iter(models)) if len(models) == 1 else "mixed"
    elif MODEL_CODE.fullmatch(str(result.get("actual_model", ""))):
        actual = result["actual_model"]
    valid = bool(result) and not result.get("is_error") and result.get("subtype") == "success"
    tool_use = analyst_tool_use(rows) or any(_tool_event(row) for row in rows)
    return rows, result.get("result", ""), valid, actual, sorted(models) if isinstance(models, dict) else [], tool_use


def analyst_quota(lines, home):
    return parse_quota_log(lines)
