"""Grok (`grok -p`). Grok has no hook like guard.sh, so it gets no GitHub
access at all: it edits and commits in its worktree; the runner pushes, opens the PR
and comments for it. A read-only run that changed anything is reset here, before a
quota deferral could leave the change behind."""
import contextlib
import json
import os
import re
import selectors
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from .common import (TOOL_SPEC_TEXT, Run, analyst_output, child_env, events, final_message, git, has_result_line,
                     init_log_model, last_result, log_objects, outcome_line, read, resumable, run_cli, usage_total)

ID = "grok"
DISPLAY_NAME = "Grok"
ANALYST_ALIAS = "grok_analyst"
# Retrospective analyst: approved models, its environment and how its budget is enforced.
ANALYST_FAMILY = r"grok-4\.7"
ANALYST_REQUEST_FAMILY = ANALYST_FAMILY
ANALYST_MIXED_MODELS = False
ANALYST_BUDGET = "deadline_and_call_caps"
ANALYST_ENV_KEEP = ()
ANALYST_ENV_STRIP = ()
ANALYST_ENV_SET = {}
SUPPORTED_ROLES = frozenset({
    "dev", "fixer", "reviewer", "screenshot_reviewer", "spec_reviewer", "retrospective",
})
QUOTA_SOURCE = "api"
QUOTA_WINDOWS = frozenset({"seven_day"})
QUOTA_ERROR = r"usage_limit_reached|usage_pool_exhausted"
CAPACITY_ERROR = r"global_rate_limit|concurrency_limit|rate_limited"
BUSY_ERROR = rf"{CAPACITY_ERROR}|service_unavailable"  # only a run with no verdict is busy
# What the CLI prints when it could not reach the vendor (ADR 0052), matched per diagnostic line:
# a 503 service_unavailable, a refused or reset connection, DNS, TLS and request/connect timeouts.
# `Cannot use this model` counts only when its `Available models:` list is empty.
HTTP_503 = r"(?:HTTP(?:/\d(?:\.\d)?)?|status(?:[_ ]?code)?)[ :=]*503"   # the whole status value, not `1503`
TRANSPORT_ERROR = re.compile(
    rf"{HTTP_503}\b.*service_unavailable|service_unavailable.*{HTTP_503}\b"
    r"|connection (?:refused|reset)|ECONN(?:REFUSED|RESET)|could not resolve host|ENOTFOUND|EAI_AGAIN"
    r"|no such host|name resolution|(?:TLS|SSL)\b.*(?:handshake|certificate|error)|certificate verify failed"
    r"|(?:request|connect(?:ion)?)[ _-]time(?:d[ _-]?out|out)|ETIMEDOUT"
    r"|Cannot use this model[^\n]*\n?[ \t]*Available models:[ \t]*(?:\[\s*\]|$(?!\n[ \t]*(?!\{|\x1e|(?:error|warn(?:ing)?|fatal|exiting)\b)\S))",
    re.IGNORECASE | re.MULTILINE)
IMAGES = True
ROUTE_FIELDS = frozenset({"model", "effort"})
EFFORT_REQUIRED = True   # config rejects a grok route without an effort: it is a flag, not part of the model name
NO_AUTO_MODEL = True     # config rejects the model `auto` on every grok route
EMPTY_MODEL_OK = False
RECORDS_AUTHOR_MODEL = True
SAME_VENDOR_REVIEW = True
DEFAULT_MAX_MINUTES = 60
PREFLIGHT_CHECKS = (("grok", "--version"),)
VERSION_EXECUTABLE = "grok"
PROBE_SENDS_MODEL = False
RUNS_STEM = "grok-runs"
LOG_SUFFIX = ""
CONFIG_FIELDS = frozenset()
BUSY_RERUN = False
REQUIRES_CACHE_DIRS = False
COMMIT_MARKERS = ("cursoragent@cursor.com",)   # old commits; grok adds none
LEGACY_SEED_WITH_OWNER = False
UNMARKED_AUTHOR_INFERENCE = False
GITHUB_ACCESS = "runner"
FIX_RESUMABLE_VIA_REPLY = True
FIX_TEMPLATE = "grok-fix-prompt.md"
READONLY_RESET = True
REVIEW_TEMPLATE = "grok-review-prompt.md"
REVIEW_DELIVERY = "reply"
REVIEW_SKILL_POLICY = "none"
SCREENSHOT_DELIVERY = "final_message"
SCREENSHOT_TOOL = "your file-read tool on each path"
CONTINUITY_PIN = True
FIX_SCOPE_POLICY = "must_fix_nits_optional"
FIVE_MINUTE_CACHE_ROLES = ()
KINDS = ("RESULT", "SPEC", "REVIEW")
USAGE_EVENT = "result"
USAGE_FIELDS = {"input_tokens": "input_tokens", "cache_read_tokens": "cache_read_input_tokens",
                "cache_write_tokens": "cache_creation_input_tokens", "output_tokens": "output_tokens"}
USAGE_CACHE_IN_INPUT = False
SPEC_STAGE = "spec-review"
SPEC_SAME_VENDOR = ""
SPEC_TEMPLATE = "spec-prompt.md"
SPEC_TEXT = TOOL_SPEC_TEXT
SPEC_UNMARKED_REVIEWER = False

OUTPUT_FORMAT = ["--output-format", "streaming-messages-json"]
# Every built-in tool id, so a tool-less run names them all and a screenshot run names all it must not have.
BUILTIN_TOOLS = ("run_terminal_cmd", "read_file", "grep", "list_dir", "search_replace", "write", "web_search",
                 "web_fetch", "task", "Agent")
READ_TOOLS = ("read_file", "list_dir", "grep")
SCREENSHOT_DENIED_TOOLS = tuple(tool for tool in BUILTIN_TOOLS if tool not in READ_TOOLS)
SCREENSHOT_DENY_RULES = ("Bash", "Edit", "WebFetch", "WebSearch", "MCPTool")
HOOK_MATCHER = "|".join((*READ_TOOLS, "Read", "Grep", "Glob"))
HOOK_NAME = "screenshot-paths"
BILLING_TIMEOUT = 30


def configure(role, route, settings, env):
    paths = {"shots_dir": env.runtime.shots_dir, "context_file": env.runtime.context_file,
             "effort": route.effort, "project_root": str(env.dirs.state)}
    return route.model, settings.max_minutes, LOG_SUFFIX, paths


def attach_dispatch_inputs(options, settings="", output=""):
    options["output"] = output
    return options


def request_otel(run):
    return False


def run_env(role, run):
    return {}


def telemetry_env(role, run):
    # Native delta metrics only, on the loopback collector. No per-session identity is needed (#1144).
    return {"GROK_EXTERNAL_OTEL": "1", "OTEL_METRICS_EXPORTER": "otlp",
            "OTEL_LOGS_EXPORTER": "none", "OTEL_TRACES_EXPORTER": "none",
            "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http/protobuf",
            "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE": "delta",
            "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://127.0.0.1:4321/v1/metrics",
            "OTEL_METRICS_INCLUDE_SESSION_ID": "0", "OTEL_METRIC_EXPORT_INTERVAL": "1000"}


def end_line_identity(model):
    return ""


def end_line_model(fields):
    return ""


def work_started(log_text):
    return False


def reported_model(run):
    return run.model


def probe_command(model, directory):
    return [], {}


def parse_quota_log(lines):
    return {}


class BillingError(RuntimeError):
    """`_x.ai/billing` could not be read: the probe fails."""


INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": True}}}
BILLING = {"jsonrpc": "2.0", "id": 2, "method": "_x.ai/billing", "params": {}}
NOT_LOGGED_IN = -32000   # "Authentication required"


class _Stdio:
    """`grok agent stdio`: newline-delimited JSON-RPC 2.0 over a child's stdin and stdout."""

    def __init__(self, deadline):
        self.deadline, self.buffer = deadline, b""
        self.process = subprocess.Popen(["grok", "agent", "stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.process.kill()
        self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()

    def ask(self, request):
        """The answer envelope to REQUEST (matched by id)."""
        self.process.stdin.write(json.dumps(request).encode() + b"\n")
        self.process.stdin.flush()
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            while True:
                while b"\n" in self.buffer:
                    line, self.buffer = self.buffer.split(b"\n", 1)
                    try:
                        answer = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(answer, dict) and answer.get("id") == request["id"]:
                        return answer
                left = self.deadline - time.monotonic()
                if left <= 0:
                    raise BillingError(f"no answer to {request['method']} in {BILLING_TIMEOUT}s")
                if selector.select(left):
                    chunk = os.read(self.process.stdout.fileno(), 65536)
                    if not chunk:
                        raise BillingError(f"grok agent stdio closed before answering {request['method']}")
                    self.buffer += chunk


def _billing():
    """Grok's weekly window from `_x.ai/billing`, or None when it is logged out. Raises BillingError
    (or OSError) when the answer can't be read."""
    with _Stdio(time.monotonic() + BILLING_TIMEOUT) as grok:
        first = grok.ask(INITIALIZE)
        if "error" in first:
            raise BillingError(f"initialize: {first['error']}")
        answer = grok.ask(BILLING)
    error = answer.get("error")
    if isinstance(error, dict) and error.get("code") == NOT_LOGGED_IN:
        return None
    if error is not None:
        raise BillingError(f"_x.ai/billing: {error}")
    try:
        config = answer["result"]["config"]
        used = config["creditUsagePercent"]
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            raise TypeError("creditUsagePercent")
        ends = datetime.fromisoformat(config["currentPeriod"]["end"])
        return {"seven_day": {"used": used / 100, "resets_at": int(ends.timestamp())}}
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise BillingError(f"unexpected answer, missing or invalid {error}") from None


def refresh_quota(state, now):
    """Record Grok's weekly usage and login from `_x.ai/billing`; {} when it is logged out. A failed
    read raises, records probe_failed (never over a live auth cooldown's auth_expired) and keeps the saved
    window; a read that works is also the login check that can end an auth cooldown (#658)."""
    from . import notify, quota
    try:
        windows = _billing()
    except Exception as error:
        notify.log(f"quota: grok _x.ai/billing failed: {error}")
        quota.credential(state, ID, "probe_failed", now)
        raise
    if windows is None:
        quota.credential(state, ID, "auth_expired", now)
        return {}
    quota.record(state, ID, windows, now)
    quota.credential(state, ID, "authenticated", now)
    return windows


def init_event(text):
    """The `system`/`init` event of a log, or {}."""
    return next((row for _, row in events(text) if isinstance(row, dict)
                 and (row.get("type"), row.get("subtype")) == ("system", "init")), {})


def usage_so_far(log, run):
    """This invocation's cumulative usage in baton's field names: the sum of `usage` over the log's
    `assistant` events, which equals the result usage. None when the log is missing or no event has usage."""
    try:
        return usage_total((row["usage"] for row in log_objects(log)
                            if row.get("type") == "assistant" and isinstance(row.get("usage"), dict)), USAGE_FIELDS)
    except OSError:
        return None


def usage(result):
    try:
        u = result.get("usage") or {}
        def show(key):
            value = u.get(key)
            return "null" if value is None else value
        return (f"{int(result['duration_ms'] // 1000)}s in={show(USAGE_FIELDS['input_tokens'])}"
                f" out={show(USAGE_FIELDS['output_tokens'])} cache_read={show(USAGE_FIELDS['cache_read_tokens'])}"
                f" cache_write={show(USAGE_FIELDS['cache_write_tokens'])}")
    except (KeyError, TypeError):
        return ""


# The hook script of a screenshot run. It reads a PreToolUse event on stdin and allows a read tool only
# when the path it names resolves (symlinks and `..` included) to the worktree, the shots directory or the
# context file, or to something under the first two; anything else is denied with exit 2 and a reason.
HOOK_SCRIPT = r'''import json
import os
import sys

TOOLS = {"read_file", "list_dir", "grep", "Read", "Grep", "Glob"}
PATH_KEYS = ("file_path", "path", "target_file", "target_directory", "directory", "dir")


def deny(reason):
    sys.stderr.write("screenshot review may only read its worktree, shots and context file: " + reason + "\n")
    sys.exit(2)


def main():
    with open(sys.argv[1]) as handle:
        allowed = json.load(handle)
    dirs = [os.path.realpath(path) for path in allowed["dirs"]]
    files = [os.path.realpath(path) for path in allowed["files"]]
    try:
        event = json.load(sys.stdin)
    except ValueError:
        deny("unreadable event")
    if not isinstance(event, dict):
        deny("unreadable event")
    tool = event.get("toolName", event.get("tool_name"))
    tool_input = event.get("toolInput", event.get("tool_input"))
    if event.get("toolInputTruncated") is True:
        deny("truncated tool input")
    if tool not in TOOLS:
        deny(f"tool {tool!r} is not a read tool")
    if not isinstance(tool_input, dict):
        deny("no tool input")
    given = [tool_input[key] for key in PATH_KEYS if key in tool_input]
    if not given or not all(isinstance(value, str) and value for value in given):
        deny("no path")
    cwd = event.get("cwd") if isinstance(event.get("cwd"), str) else "."
    for value in given:
        target = os.path.realpath(os.path.join(cwd, value))
        if target in files or target in dirs or any(target.startswith(directory + os.sep) for directory in dirs):
            continue
        deny(f"{value} is outside the allowed paths")
    print(json.dumps({"decision": "allow"}))


main()
'''


def write_screenshot_hook(project, worktree, shots_dir, context_file):
    """The project hook that limits a screenshot run's reads: failClosed, so a crash or timeout denies."""
    directory = Path(project, ".grok", "hooks")
    directory.mkdir(parents=True)
    script, paths = directory / f"{HOOK_NAME}.py", directory / f"{HOOK_NAME}.paths"
    script.write_text(HOOK_SCRIPT)
    paths.write_text(json.dumps({"dirs": [d for d in (worktree, shots_dir) if d],
                                 "files": [f for f in (context_file,) if f]}))
    handler = {"type": "command", "command": sys.executable, "args": [str(script), str(paths)],
               "failClosed": True, "timeout": 10}
    (directory / f"{HOOK_NAME}.json").write_text(json.dumps(
        {"hooks": {"PreToolUse": [{"matcher": HOOK_MATCHER, "hooks": [handler]}]}}))


def _screenshot_command(req, project):
    # An empty path would turn into Read(/**), so it is left out.
    rules = [rule for path in (req.cwd, req.shots_dir) if path for rule in (f"Read({path}/**)", f"Grep({path}/**)")]
    rules += [f"Read({req.context_file})"] if req.context_file else []
    allow = [argument for rule in rules for argument in ("--allow", rule)]
    # No Read deny: deny entries win over allow entries.
    deny = [argument for rule in SCREENSHOT_DENY_RULES for argument in ("--deny", rule)]
    return ["--trust", "--permission-mode", "dontAsk", "--sandbox", "read-only", "--tools", ",".join(READ_TOOLS),
            "--disallowed-tools", ",".join(SCREENSHOT_DENIED_TOOLS), *allow, *deny, "--disable-web-search",
            "--no-subagents"]


@contextlib.contextmanager
def _invocation(req):
    """(command, working directory) of one run. A screenshot review is read-only by its invocation
    (ADR 0005): a runner-owned empty project of its own (a git repository, so no enclosing repository's
    hooks apply) whose hook limits reads, removed after the run."""
    model = req.resume.model if req.resume else req.model
    head = ["grok", "-p", req.prompt, *OUTPUT_FORMAT, "--no-auto-update", "--no-memory", "-m", model,
            *(["--effort", req.effort] if req.effort else [])]
    if req.role != "screenshot_review":
        write = ["--sandbox", "off"] if not req.readonly else []
        resume = ["-r", req.resume.session_id] if req.resume else []
        yield [*head, "--always-approve", *write, *resume], req.cwd
        return
    Path(req.project_root).mkdir(parents=True, exist_ok=True)
    project = Path(tempfile.mkdtemp(prefix="grok-screenshot-", dir=req.project_root))
    try:
        git(project, "init", "-q")
        write_screenshot_hook(project, str(req.cwd), req.shots_dir, req.context_file)
        yield [*head, *_screenshot_command(req, project)], project
    finally:
        shutil.rmtree(project, ignore_errors=True)


def run(req):
    # GitHub restrictions win over Request.env, including secret overrides (#1144).
    env = child_env(**{**req.env, "GH_TOKEN": "no-github-for-grok", "GITHUB_TOKEN": "",
                       "GIT_SSH_COMMAND": "/bin/false", "GIT_TERMINAL_PROMPT": "0"})
    with _invocation(req) as (command, cwd):
        rc = run_cli(command, req.log, req.minutes, env, cwd=cwd)
    text = read(req.log)
    result = last_result(text)
    reply = final_message(text)
    if not reply.strip():
        reply = result.get("result") or ""
    outcome = outcome_line(reply, KINDS)
    used = usage(result)
    summary = f"{outcome or 'no result line'} {used}"
    no_verdict = not outcome
    outcome = outcome or f"RESULT: failed rc={rc} (log {req.log})"
    if req.role == "screenshot_review" and req.output and outcome.startswith("REVIEW:"):
        # The runner posts this file: the whole review, without its verdict line.
        body = "\n".join(line for line in reply.split("\n") if not line.startswith("REVIEW: ")).strip("\n")
        if body:
            Path(req.output).write_text(f"{body}\n")
        else:
            Path(req.output).unlink(missing_ok=True)
    init = init_event(text)
    # init names the real model; the request stands in only when the log has no init.
    model = init.get("model") or (req.model if req.model else "unknown")
    no_result = not has_result_line(reply)
    resume_data = None
    if req.recover_interrupt and not req.resume and no_result:
        resume_data = resumable(result.get("session_id") or init.get("session_id"), model)
    return Run(rc, outcome, reply, used, summary, model=model, no_result_line=no_result, resume=resume_data,
               no_verdict=no_verdict)


def reconnect_row(row):
    return False


log_model = init_log_model


def analyst_effort(model, default):
    return default


def analyst_command(settings, analyst, workspace, env):
    """No tools at all; the prompt is the `input.json` the analyst runner wrote in the workspace."""
    return ["grok", "--prompt-file", "input.json", *OUTPUT_FORMAT, "--no-auto-update", "--no-memory",
            "-m", analyst.model, "--effort", analyst.effort, "--disallowed-tools", ",".join(BUILTIN_TOOLS),
            "--deny", "MCPTool", "--disable-web-search", "--no-subagents"]


def analyst_response(text):
    """(rows, reply, valid, actual model, models, tool_use) of the analyst's output."""
    return analyst_output(text, str(init_event(text).get("model", "")))


def analyst_quota(lines, home):
    return {}
