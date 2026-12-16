"""Test-double adapter (`stub-agent`): registered for capability-routing coverage (#112).

Declares runner-mediated GitHub access, reply-protocol fixes, after-run read-only
reset and no image support. Production hosts leave it undeclared; tests admit it with
`[vendors.stub]` and the four role grants.
"""
import json

from .common import TOOL_SPEC_TEXT, analyst_output
from .common import Run, child_env, events, final_message, init_log_model, last_result, outcome_line, read, run_cli

ID = "stub"
DISPLAY_NAME = "Stub"
ANALYST_ALIAS = "stub_fast"
ANALYST_FAMILY = r"stub-\d+"
ANALYST_REQUEST_FAMILY = ANALYST_FAMILY
ANALYST_MIXED_MODELS = False
ANALYST_BUDGET = "deadline_and_call_caps"
ANALYST_ENV_KEEP = ()
ANALYST_ENV_STRIP = ()
ANALYST_ENV_SET = {}
SUPPORTED_ROLES = frozenset({"dev", "fixer", "reviewer", "spec_reviewer", "retrospective"})
QUOTA_SOURCE = "probe-run"
QUOTA_WINDOWS = frozenset({"seven_day"})
QUOTA_ERROR = r"stub quota exhausted|stub_usage_limit"
IMAGES = False
ROUTE_FIELDS = frozenset({"model", "effort"})
EMPTY_MODEL_OK = False
RECORDS_AUTHOR_MODEL = False
SAME_VENDOR_REVIEW = False
DEFAULT_MAX_MINUTES = 30
PREFLIGHT_CHECKS = (("stub-agent", "--version"),)
VERSION_EXECUTABLE = "stub-agent"
PROBE_SENDS_MODEL = True
RUNS_STEM = "stub-runs"
LOG_SUFFIX = "-stub"
CONFIG_FIELDS = frozenset({"fallback_models", "quota_probe_model"})
BUSY_RERUN = False
REQUIRES_CACHE_DIRS = False
COMMIT_MARKERS = ()
LEGACY_SEED_WITH_OWNER = False
UNMARKED_AUTHOR_INFERENCE = True
GITHUB_ACCESS = "runner"
FIX_RESUMABLE_VIA_REPLY = True
FIX_TEMPLATE = "stub-fix-prompt.md"
READONLY_RESET = True
REVIEW_TEMPLATE = "stub-review-prompt.md"
REVIEW_DELIVERY = "reply"
REVIEW_SKILL_POLICY = "none"
SCREENSHOT_DELIVERY = ""
SCREENSHOT_TOOL = ""
CONTINUITY_PIN = True
FIX_SCOPE_POLICY = "must_fix_nits_optional"
FIVE_MINUTE_CACHE_ROLES = ()
KINDS = ("RESULT", "REVIEW", "SPEC")
USAGE_EVENT = "result"
USAGE_FIELDS = {"input_tokens": "input_tokens", "cache_read_tokens": "cache_read_input_tokens",
                "cache_write_tokens": "cache_creation_input_tokens", "output_tokens": "output_tokens"}
USAGE_CACHE_IN_INPUT = False
SPEC_STAGE = "spec-reply"
SPEC_SAME_VENDOR = ""
SPEC_TEMPLATE = "spec-prompt.md"
SPEC_TEXT = TOOL_SPEC_TEXT
SPEC_UNMARKED_REVIEWER = False
PROBE_PROMPT = "Reply with the word ok."


def configure(role, route, settings, env):
    return route.model, settings.max_minutes, LOG_SUFFIX, {
        "effort": route.effort,
        "fallback_models": " ".join(settings.fallback_models),
    }


def attach_dispatch_inputs(options, settings="", output=""):
    return options


def request_otel(run):
    return False


def run_env(role, run):
    return {"STUB_RUN_ROLE": role}


def telemetry_env(role, run):
    return {}


def end_line_identity(model):
    return ""


def end_line_model(fields):
    """The model the Stub's runner.log end line records (its summary ends in model=...)."""
    return next((field.split("=", 1)[1] for field in fields if field.startswith("model=")), "")


def work_started(log_text):
    return False


def reported_model(run):
    return run.model


def probe_command(model, directory):
    return ["stub-agent", "probe", "--model", model, "--output-format", "stream-json", PROBE_PROMPT], {}


def parse_quota_log(lines):
    """Weekly window from a stub probe/run line: {"type":"stub_quota","seven_day":{...}}."""
    windows = {}
    for line in lines:
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict) or event.get("type") != "stub_quota":
            continue
        week = event.get("seven_day") or {}
        if "used" in week and "resets_at" in week:
            windows["seven_day"] = {"used": float(week["used"]), "resets_at": int(week["resets_at"])}
    return windows


def main_model(text):
    for _, event in events(text):
        if isinstance(event, dict) and event.get("type") == "result" and isinstance(event.get("model"), str):
            return event["model"]
        if isinstance(event, dict) and event.get("type") == "system" and event.get("subtype") == "init":
            model = event.get("model")
            if isinstance(model, str) and model:
                return model
    return ""


def run(req):
    env = child_env(**req.env)
    effort = ["--effort", req.effort] if req.effort else []
    rc = run_cli(["stub-agent", "-p", "--model", req.model, *effort,
                  "--output-format", "stream-json", req.prompt],
                 req.log, req.minutes, env, cwd=req.cwd)
    text = read(req.log)
    result = last_result(text)
    reply = final_message(text) or (result.get("result") or "")
    if not isinstance(reply, str):
        reply = str(reply)
    outcome = outcome_line(reply, KINDS) or f"RESULT: failed rc={rc} (log {req.log})"
    model = main_model(text)
    return Run(rc, outcome, reply, "", f"{outcome} model={model or req.model}", model=model or req.model)


def reconnect_row(row):
    return False


def analyst_effort(model, default):
    return default


def analyst_command(settings, analyst, workspace, env):
    return ["stub-agent", "-p", "--model", analyst.model, "--effort", analyst.effort,
            "--output-format", "stream-json"]


def analyst_response(text):
    """(rows, reply, valid, actual model, models, tool_use) of the analyst's output."""
    return analyst_output(text, main_model(text))


def analyst_quota(lines, home):
    return parse_quota_log(lines)


log_model = init_log_model
