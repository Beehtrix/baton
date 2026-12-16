"""Codex (`codex exec`). Its sandbox enforces read-only and network access; GitHub
credentials are invalid. Codex writes artifacts into a scratch directory inside the
worktree; only the runner copies them out (markers stripped) to the path the caller
named, so only the runner publishes artifacts and markers."""
import glob
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from .common import (MODEL_CODE, Run, analyst_rows, analyst_tool_use, child_env, events, git,
                     TOO_LARGE_VERDICT, defang_markers, has_result_line, last_line, log_objects, read, resumable,
                     run_cli)

ID = "codex"
DISPLAY_NAME = "Codex"
ANALYST_ALIAS = "codex_fast"
# Retrospective analyst: approved models, its environment and how its budget is enforced.
ANALYST_FAMILY = r"gpt-6(?:\.[12])?-sol"
ANALYST_REQUEST_FAMILY = ANALYST_FAMILY
ANALYST_MIXED_MODELS = False
ANALYST_BUDGET = "deadline_and_call_caps"
ANALYST_ENV_KEEP = ("CODEX_HOME",)
ANALYST_ENV_STRIP = ()
ANALYST_ENV_SET = {}
SUPPORTED_ROLES = frozenset({
    "dev", "fixer", "reviewer", "screenshot_reviewer", "spec_reviewer", "reviser",
    "retrospective",
})
QUOTA_SOURCE = "probe-run"
QUOTA_WINDOWS = frozenset({"five_hour", "seven_day"})
QUOTA_ERROR = r"usage_limit_reached|hit your usage limit|usage limit (reached|exceeded)|insufficient_quota"
IMAGES = True
SCAN = False
ROUTE_FIELDS = frozenset({"model", "effort"})
EMPTY_MODEL_OK = True
RECORDS_AUTHOR_MODEL = True
SAME_VENDOR_REVIEW = True
DEFAULT_MAX_MINUTES = 60
PREFLIGHT_CHECKS = (("codex", "--version"), ("codex", "login", "status"))
VERSION_EXECUTABLE = "codex"
PROBE_SENDS_MODEL = True
RUNS_STEM = "codex-runs"
LOG_SUFFIX = "-codex"
CONFIG_FIELDS = frozenset({"fallback_models", "cache_dirs", "quota_probe_model"})
BUSY_RERUN = True
REQUIRES_CACHE_DIRS = True
COMMIT_MARKERS = ()
LEGACY_SEED_WITH_OWNER = False
UNMARKED_AUTHOR_INFERENCE = True
GITHUB_ACCESS = "denied"
FIX_RESUMABLE_VIA_REPLY = False
FIX_TEMPLATE = "codex-fix-prompt.md"
READONLY_RESET = True
REVIEW_TEMPLATE = "codex-review-prompt.md"
REVIEW_DELIVERY = "artifact"
REVIEW_SKILL_POLICY = "direct"
SCREENSHOT_DELIVERY = "final_message"
SCREENSHOT_TOOL = "view_image"
CONTINUITY_PIN = False
FIX_SCOPE_POLICY = "every_point"
FIVE_MINUTE_CACHE_ROLES = ()
USAGE_EVENT = "turn.completed"
USAGE_FIELDS = {"input_tokens": "input_tokens", "cache_read_tokens": "cached_input_tokens",
                "cache_write_tokens": "cache_write_input_tokens", "output_tokens": "output_tokens",
                "reasoning_tokens": "reasoning_output_tokens"}
# Codex counts cached tokens inside input_tokens; telemetry stores them separately.
USAGE_CACHE_IN_INPUT = True
SPEC_STAGE = "spec-reply"
SPEC_SAME_VENDOR = "known-distinct-model"
SPEC_TEMPLATE = "codex-spec-prompt.md"
SPEC_TEXT = {"SPEC_WRITE_TOOL": "", "SPEC_FILE_NOTE": "",
             "SPEC_SHELL_RULES": "Shell commands: keep them simple, one command per call."}
SPEC_UNMARKED_REVIEWER = False
OTEL = "http://127.0.0.1:4318/v1/"
OTEL_STAGE = {"spec": "spec-reply", "spec_review": "spec-review", "review": "review",
              "screenshot_review": "review", "fix": "fix"}
PROBE_PROMPT = "Reply with the word ok."


def configure(role, route, settings, env):
    return route.model, settings.max_minutes, LOG_SUFFIX, {
        "effort": route.effort, "fallback_models": " ".join(settings.fallback_models),
        "add_dirs": list(map(str, env.caches)), "shots_dir": env.runtime.shots_dir,
        "skills_dir": env.skills,
    }


def attach_dispatch_inputs(options, settings="", output=""):
    options["output"] = output
    return options


def request_otel(run):
    return bool(run)


def run_env(role, run):
    return {}


def telemetry_env(role, run):
    attrs = f"baton.run_id={run.run_id},baton.role={role}"
    if run.issue:
        attrs += f",baton.issue={run.issue}"
    if run.pr:
        attrs += f",baton.pr={run.pr}"
    if role in OTEL_STAGE:
        attrs += f",baton.stage={OTEL_STAGE[role]}"
    if run.pipeline_id:
        attrs += f",baton.pipeline_id={run.pipeline_id}"
    return {"TRACEPARENT": f"00-{run.trace_id}-{run.span_id}-01", "OTEL_RESOURCE_ATTRIBUTES": attrs,
            "OTEL_METRIC_EXPORT_INTERVAL": "1000"}


def end_line_identity(model):
    return ""


def end_line_model(fields):
    """The model a runner.log end line records, given its fields after "rc=N": Codex puts the
    reported model after the outcome and usage."""
    if fields and fields[0].startswith("claude_model="):
        return ""
    return next((field.split("=", 1)[1] for field in fields if field.startswith("model=")), "")


def work_started(log_text):
    return any(isinstance(obj, dict) and obj.get("type") in ("item.started", "item.completed")
               for _, obj in events(log_text))


def reported_model(run):
    actual = re.search(r"\bmodel=([^\s]+)", run.summary)
    return actual.group(1) if actual else run.model


def probe_command(model, directory):
    chosen = ["-m", model, "-c", 'model_reasoning_effort="low"'] if model else []
    return ["codex", "exec", "--ignore-user-config", "--ignore-rules", "-s", "read-only", "--skip-git-repo-check",
            "-C", str(directory), "--json", *chosen, PROBE_PROMPT], {
        "GH_TOKEN": "invalid", "GITHUB_TOKEN": "invalid", "GIT_SSH_COMMAND": "/bin/false"}


def _find_rate_limits(value):
    if isinstance(value, dict):
        if isinstance(value.get("rate_limits"), dict):
            return value["rate_limits"]
        for child in value.values():
            found = _find_rate_limits(child)
            if found:
                return found
    return None


def parse_quota_in(lines, home):
    """Windows from the last rate_limits in the run's session file under HOME (or in the log itself)."""
    from .quota import json_lines
    lines = list(lines)
    sources = [lines]
    for event in json_lines(lines):
        if isinstance(event, dict) and event.get("type") == "thread.started" and event.get("thread_id"):
            for path in glob.glob(os.path.join(home, "sessions", "**", f"rollout-*-{event['thread_id']}.jsonl"),
                                  recursive=True):
                sources.append(Path(path).read_text(errors="replace").splitlines())
    windows = {}
    for source in sources:
        for event in json_lines(source):
            limits = _find_rate_limits(event)
            if not limits or limits.get("limit_id", "codex") != "codex":
                continue
            for key in ("primary", "secondary"):
                window = limits.get(key)
                if not window or window.get("used_percent") is None:
                    continue
                name = "five_hour" if (window.get("window_minutes") or 0) <= 24 * 60 else "seven_day"
                windows[name] = {"used": float(window["used_percent"]) / 100, "resets_at": int(window["resets_at"])}
    return windows


def parse_quota_log(lines):
    return parse_quota_in(lines, os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))


# The terminal verdict each role may end with (its final message's last line).
VERDICTS = {
    "review": ("REVIEW: pass", "REVIEW: changes"),
    "screenshot_review": ("REVIEW: pass", "REVIEW: changes"),
    "spec": ("SPEC: revised", "SPEC: human"),
    "fix": ("RESULT: fixed", "RESULT: needs-info"),
    "spec_review": ("SPEC: accept", "SPEC: changes", "SPEC: reject", TOO_LARGE_VERDICT,
                    "SPEC: close completed", "SPEC: close not_planned", "SPEC: handoff"),
    "dev": ("RESULT: ready",),
}
# Fixed context the runner's agents never use (measured with codex-cli 0.163.0: a "reply
# ok" run in a mid-sized repository goes from 17.2K to 14.8K input tokens). The Matt skills reach Codex
# as plain paths in the prompt, so the skills listing only names Codex's own.
UNUSED = ("skills.include_instructions=false", "features.plugins=false", "features.apps=false",
          "features.image_generation=false", "features.browser_use=false", "features.browser_use_external=false",
          "features.computer_use=false", "features.in_app_browser=false")
AGENTS_NOTE = "\nAGENTS.md is already in your instructions above; don't read it again."


def preflight(vendor=None):
    """None when Codex can run, else the failed outcome (status auth)."""
    try:
        ok = subprocess.run(["codex", "login", "status"], capture_output=True).returncode == 0
    except OSError:
        ok = False
    return None if ok else "RESULT: failed Codex login required; run codex login --device-auth"


def valid(role, outcome):
    return (outcome in VERDICTS.get(role, ())
            or (role == "dev" and outcome.startswith(("RESULT: blocked", "RESULT: too-large ")))
            # The fix prompt's own failure line: the reason reaches the owner's handoff.
            or (role == "fix" and outcome.startswith("RESULT: failed ")))


def usage(text):
    last = None
    for _, obj in events(text):
        if isinstance(obj, dict) and obj.get("type") == "turn.completed":
            last = obj
    u = ((last or {}).get("usage")) or {}
    def show(key):
        value = u.get(key)
        return "null" if value is None else value
    return f"in={show('input_tokens')} out={show('output_tokens')} cache_read={show('cached_input_tokens')}"


def thread_id(text):
    return next((obj.get("thread_id") for _, obj in events(text)
                 if isinstance(obj, dict) and obj.get("type") == "thread.started"), None)


def model(text):
    """"model=M effort=E" as the session rollout recorded them (without -m, Codex picks
    its default model, which a CLI upgrade can change)."""
    if thread := thread_id(text):
        for rollout in rollouts(thread):
            for _, obj in events(read(rollout)):
                if isinstance(obj, dict) and obj.get("type") == "turn_context":
                    p = obj.get("payload") or {}
                    return f"model={p.get('model') or 'unknown'} effort={p.get('effort') or p.get('reasoning_effort') or 'default'}"
            break
    return "model=unknown"


def defanger(role, suffix, dest):
    """How an artifact copy keeps a quoted marker as text: the fix reply logs its drops, every other copy is quiet."""
    if role == "fix" and not suffix:
        from . import notify   # imported late: notify reads the session, which adapters do not need at import
        return lambda text: notify.defang_logged(text, f"Codex artifact {Path(dest).name}")
    return defang_markers


def copy_defanged(src, dest, defang):
    """Copy SRC to DEST through DEFANG (a text -> text function): standalone marker lines drop, quoted ones stay as text."""
    Path(dest).write_text(defang(read(src)))


def skill_paths(skills_dir):
    """(name, path) for every Matt skill (skills/GROUP/NAME/SKILL.md). Given a glob,
    Codex guessed skills/NAME/ and read nothing; exact paths leave nothing to guess."""
    return sorted((p.parent.name, str(p)) for p in Path(skills_dir).glob("*/*/SKILL.md")
                  if p.parent.parent.name != "deprecated")


def run(req):
    cwd, output, prompt = req.cwd, req.output, req.prompt
    base = Path(output).name if output else ""
    args, artifacts = [], None
    if req.model and not req.resume:
        args += ["-m", req.model]
    if req.effort:
        args += ["-c", f'model_reasoning_effort="{req.effort}"']
    if req.readonly:
        sandbox = "read-only"
    else:
        sandbox = "workspace-write"
        # Explicit metadata roots allow local commits in a linked worktree. Adding the
        # clone directory alone leaves its protected .git subtree read-only.
        common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
        gitdir = git(cwd, "rev-parse", "--absolute-git-dir")
        if not common or not gitdir:
            return Run(1, "RESULT: failed Codex did not complete", "", summary="no git metadata")
        args += ["--add-dir", common, "--add-dir", gitdir]
        if req.role in ("dev", "fix") and req.shots_dir:
            args += ["--add-dir", req.shots_dir]
        if req.online:
            for d in req.add_dirs:
                Path(d).mkdir(parents=True, exist_ok=True)
                args += ["--add-dir", d]
        artifacts = (Path(req.resume.artifacts) if req.resume and req.resume.artifacts
                     else Path(tempfile.mkdtemp(prefix=".baton-codex-", dir=cwd)))
        # The caller supplies the exact output path separately from untrusted context.
        if output:
            prompt = prompt.replace(output, str(artifacts / base))
        prompt += "\nDo not add or commit the .baton-codex-* artifact directory. Commit only the requested repository changes."
    if req.skills_dir and (paths := skill_paths(req.skills_dir)):
        prompt += ("\nSkills named in these instructions or AGENTS.md (e.g. `mattpocock-skills:tdd`) are plain files;"
                   " read the one named, at the path given here, and don't search for them:\n"
                   + "\n".join(f"- {name}: {path}" for name, path in paths))
    prompt += AGENTS_NOTE
    for setting in UNUSED:
        args += ["-c", setting]
    last = Path(f"{req.log}.last")
    last.unlink(missing_ok=True)
    otel = []
    if req.otel:
        otel += ["-c", "otel.log_user_prompt=false"]
        for key, signal in (("exporter", "logs"), ("metrics_exporter", "metrics"), ("trace_exporter", "traces")):
            otel += ["-c", f'otel.{key}={{otlp-http={{endpoint="{OTEL}{signal}",protocol="json"}}}}']
    env = child_env(GH_TOKEN="invalid", GITHUB_TOKEN="invalid", GIT_SSH_COMMAND="/bin/false", GIT_TERMINAL_PROMPT="0", **req.env)
    resume = ["resume", "-m", req.model, req.resume.session_id] if req.resume else []
    rc = run_cli(["codex", "exec", "-c", 'approval_policy="never"',
                  "-c", f"sandbox_workspace_write.network_access={'true' if req.online else 'false'}",
                  "-s", sandbox, "-C", str(cwd), *args, *otel,
                  *resume, "--json", "--output-last-message", str(last), prompt],
                 req.log, req.minutes, env, **({"cwd": cwd} if req.resume else {}))
    final = defang_markers(read(last)).rstrip("\n") if last.is_file() and last.stat().st_size else ""
    if rc == 0 and final.strip():
        outcome = final.split("\n")[-1]
        if req.role == "spec_review" and last_line(final) == TOO_LARGE_VERDICT:
            outcome = TOO_LARGE_VERDICT   # the same whitespace rule as Spec.review_round
        if not valid(req.role, outcome):
            outcome = "RESULT: failed invalid Codex terminal verdict"
    else:
        outcome = f"RESULT: failed Codex rc={rc} or missing final message (log {req.log})"
    failed = lambda: outcome.startswith("RESULT: failed")  # noqa: E731
    # The CLI finished (rc 0) but its final message has no valid verdict: not a CLI failure.
    no_verdict = rc == 0 and (not final.strip() or outcome == "RESULT: failed invalid Codex terminal verdict")
    if req.readonly:
        # Whether the run left the worktree alone is the shared check's to say (baton.readonly).
        if outcome.startswith("REVIEW:") and output:
            Path(output).write_text("".join(f"{line}\n" for line in final.split("\n")
                                            if not line.startswith("REVIEW: ")))
    elif not failed():
        need = {"fix": "", "spec": ".comment", "dev": "" if outcome == "RESULT: ready" else None}.get(req.role)
        what = {"fix": "no Codex fix artifact", "spec": "no Codex spec reply artifact", "dev": "no Codex PR description"}
        if need is not None and not _nonempty(artifacts / f"{base}{need}"):
            outcome = f"RESULT: failed {what[req.role]}"
        if not failed():
            suffixes = {"spec": (".body", ".comment"), "fix": ("", ".body"), "dev": ("",)}.get(req.role, ())
            for suffix in suffixes:
                src = artifacts / f"{base}{suffix}"
                if src.is_file():
                    try:
                        copy_defanged(src, f"{output}{suffix}", defang=defanger(req.role, suffix, f"{output}{suffix}"))
                    except OSError:
                        outcome = "RESULT: failed copying Codex artifact"
    text = read(req.log)
    identity = model(text)
    no_result = not has_result_line(final)
    resume_data = None
    if artifacts and req.recover_interrupt and not req.resume and no_result and failed():
        actual = identity.partition(" ")[0].removeprefix("model=")
        if data := resumable(thread_id(text), req.model if actual == "unknown" else actual):
            resume_data = replace(data, artifacts=str(artifacts))
    if artifacts and not resume_data:
        shutil.rmtree(artifacts, ignore_errors=True)
    if (not req.readonly and git(cwd, "status", "--porcelain")
            and not (req.role == "dev" and outcome.startswith("RESULT: too-large "))):   # the blocker's own stop stays terminal
        outcome = f"RESULT: failed Codex left uncommitted changes in {cwd}"
    if not failed():
        need = {"fix": "", "spec": ".comment", "review": "", "screenshot_review": ""}.get(req.role)
        what = {"fix": "no Codex fix artifact", "spec": "no Codex spec reply artifact", "review": "no Codex review artifact",
                "screenshot_review": "no Codex review artifact"}
        if need is not None and not _nonempty(f"{output}{need}"):
            outcome = f"RESULT: failed {what[req.role]}"
    used = usage(text)
    return Run(rc, outcome, final, used, f"{outcome} {used} {identity}",
               no_result_line=no_result, no_verdict=no_verdict, resume=resume_data)


def _nonempty(path):
    try:
        return Path(path).stat().st_size > 0
    except OSError:
        return False


def reconnect_row(row):
    return False


def rollouts(thread, codex_home=None, day=None):
    """The session rollouts of THREAD under CODEX_HOME (the one place that finds them): all of them,
    or only those in DAY's date directory. Nothing for an id that is not a plain thread id."""
    if not isinstance(thread, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", thread):
        return iter(())
    sessions = Path(codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    pattern = f"rollout-*-{thread}.jsonl"
    return sessions.glob(f"{day:%Y/%m/%d}/{pattern}") if day else sessions.rglob(pattern)


def codex_model(thread, codex_home=None):
    for rollout in rollouts(thread, codex_home):
        for row in log_objects(rollout):
            if row.get("type") == "turn_context":
                return (row.get("payload") or {}).get("model")
    return None


def _rollout(thread, started):
    """The session rollout of THREAD: its date directories from the day before STARTED through today
    first, then every directory (a resumed run's rollout stays under the conversation's first day)."""
    day = datetime.fromtimestamp(started).date() - timedelta(days=1)
    while day <= datetime.now().date():
        found = next(rollouts(thread, day=day), None)
        if found:
            return found
        day += timedelta(days=1)
    return next(rollouts(thread), None)


def _token_totals(rollout, started):
    """(latest, base): the last cumulative `total_token_usage` in ROLLOUT, and the last one logged
    before STARTED (None when there is none). Both None when nothing was logged at or after STARTED."""
    latest = base = None
    for row in log_objects(rollout):
        payload = row.get("payload")
        info = payload.get("info") if isinstance(payload, dict) and payload.get("type") == "token_count" else None
        total = info.get("total_token_usage") if isinstance(info, dict) else None
        if not isinstance(total, dict):
            continue
        try:
            at = datetime.fromisoformat(str(row.get("timestamp")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            at = started
        if at < started:
            base = total
        else:
            latest = total
    return (latest, base) if latest else (None, None)


def usage_so_far(log, run):
    """This invocation's cumulative usage in baton's field names, from the `token_count` events of the
    thread's rollout (the run log reports usage only at `turn.completed`): the rollout's last total minus
    the last total logged before the run started. Cache is split out of input as `usage()` does for
    the record. None when the thread, the rollout or a total at or after the start is missing."""
    try:
        thread = thread_id(read(log))
        rollout = _rollout(thread, run["started"]) if thread else None
        latest, base = _token_totals(rollout, run["started"]) if rollout else (None, None)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not latest:
        return None
    used = {}
    for field, source in USAGE_FIELDS.items():
        now, before = latest.get(source), (base or {}).get(source, 0)
        if all(type(v) is int and 0 <= v <= 10**12 for v in (now, before)) and now >= before:
            used[field] = now - before
    if "input_tokens" in used and "cache_read_tokens" in used and used["cache_read_tokens"] <= used["input_tokens"]:
        used["input_tokens"] -= used["cache_read_tokens"]
    else:
        used.pop("input_tokens", None)
    return used or None


def log_model(row, codex_home=None):
    """(done, model) for one log row; done stops the scan."""
    if row.get("type") == "thread.started" and row.get("thread_id"):
        return True, codex_model(row["thread_id"], codex_home)
    return False, None


def analyst_effort(model, default):
    return default


def analyst_command(settings, analyst, workspace, env):
    disabled = ("shell_tool", "unified_exec", "view_image", "multi_agent", "hooks", "memories",
                "skill_mcp_dependency_install", "skill_search", "tool_suggest", "goals", "sleep_tool")
    command = ["codex", "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
               "--skip-git-repo-check", "-s", "read-only", "-m", analyst.model,
               "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
               "-c", "features.code_mode.enabled=false", "-c", "project_doc_max_bytes=0",
               "-c", "skills.bundled.enabled=false", "-c", "mcp_servers={}",
               "-c", "skills.include_instructions=false",
               "-c", f'model_reasoning_effort="{analyst.effort}"', "--json"]
    for setting in UNUSED:
        command += ["-c", setting]
    for feature in disabled:
        command += ["--disable", feature]
    return [*command, "-"]


def analyst_response(text):
    """(rows, reply, valid, actual model, models, tool_use) of the analyst's output."""
    rows = analyst_rows(text)
    contexts = [r["payload"] for r in rows if r.get("type") == "turn_context" and isinstance(r.get("payload"), dict)]
    actual = "unknown"
    if contexts and MODEL_CODE.fullmatch(str(contexts[-1].get("model", ""))):
        actual = contexts[-1]["model"]
    messages = [r.get("item", {}).get("text", "") for r in rows
                if r.get("type") == "item.completed" and isinstance(r.get("item"), dict)
                and r["item"].get("type") == "agent_message"]
    valid = any(r.get("type") == "turn.completed" for r in rows) and not any(
        r.get("type") in ("error", "turn.failed") for r in rows)
    return rows, messages[-1] if messages else "", valid, actual, [], analyst_tool_use(rows)


def analyst_quota(lines, home):
    return parse_quota_in(lines, home)
