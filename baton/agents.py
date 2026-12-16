"""One interface for running any vendor's CLI agent (ADR-0005, #226).

    run(request) -> RunResult(status, outcome, reply, usage, cooldown_until, log)

Each vendor has an adapter (claude_cli, grok_cli, codex_cli) that owns its CLI flags,
stream-json parsing, final reply and verdict line, and read-only enforcement. This
module classifies how the run ended. Side effects stay with the bash caller (roles.sh
agent_run): run counts, cooldown files, quota snapshots, Telegram, telemetry, logs.

CLI (JSON on stdout):
    run --vendor V --role R --cwd DIR --log FILE --minutes N [...] < prompt
        exit 0 success, 1 failure/timeout, 75 quota/busy/auth/auth_denied
    preflight --vendor V [--role R] exit 1 with the failed outcome when V cannot run
    classify --vendor V --rc N --log FILE [--outcome O]
    deadline TEXT                   the epoch a quota error says it resets
"""
import argparse
import datetime as d
import json
import re
import shutil
import sys
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from zoneinfo import ZoneInfo

from . import agy_cli, claude_cli, codex_cli, grok_cli, readonly, stub_cli, transient
from .common import CANNOT_START, GitProbeFailed, Request, Resume, events, outcome_line, read

ADAPTERS = {mod.ID: mod for mod in (claude_cli, grok_cli, codex_cli, agy_cli, stub_cli)}
CATALOG = frozenset(ADAPTERS)
VENDOR_ALIASES = {"cursor": "grok"}   # ADR 0040: an old name read back from a record


def resolve_vendor(name):
    """NAME when it is a registered adapter id, else its alias target when that is registered, else NAME."""
    if name in ADAPTERS:
        return name
    target = VENDOR_ALIASES.get(name)
    return target if target in ADAPTERS else name


def renamed_vendors():
    """(old, new) for each alias whose target is registered and whose old id is not."""
    return [(old, new) for old, new in VENDOR_ALIASES.items() if new in ADAPTERS and old not in ADAPTERS]

STATUSES = ("success", "failure", "timeout", "quota", "busy", "auth", "auth_denied")

# Quota phrases live on each adapter (QUOTA_ERROR) so a disabled vendor still classifies
# historical logs. Authentication is classified before quota. An auth failure is handled
# like an exhausted quota: the vendor rests COOLDOWN_HOURS (no reset time to read) and
# the item waits for another vendor or the owner's new login.
AUTH = (r"authentication (failed|required)|failed to authenticate|unauthorized|invalid[_ ]api[_ ]key|invalid[_ ]token"
        r"|(token|session) (has )?expired|please (log|sign) in|login required|not (logged|signed) in")
COOLDOWN_HOURS = 5
# The vendor's servers are full (Codex "Selected model is at capacity", Claude API 529
# overloaded_error). Not the account's quota and not the task's fault. The run first
# moves to the fallback model (Claude's CLI does it itself; adapters with BUSY_RERUN
# rerun once); if that is full too, the vendor rests for BUSY_MINUTES and the item is
# retried, with another vendor if one is free.
BUSY = r"at capacity|overloaded"
BUSY_MINUTES = 30


@dataclass
class RunResult:
    status: str             # one of STATUSES
    outcome: str            # the RESULT:/REVIEW:/SPEC:/... line; "RESULT: failed ..." when none
    reply: str              # the final message (untrusted: callers strip markers)
    usage: str
    log: str
    rc: int
    killed: bool            # timeout(1) stopped the CLI
    cooldown_until: int | None
    summary: str            # the runner.log end line after "rc=N"
    model: str = ""         # Codex rollout's actual model, never inferred from a requested alias
    denial: list | None = None  # adapter signal: denial-ended SUCCESS; see common.Run (#315)
    no_result_line: bool = False  # the CLI's raw final message had no result line (#435)
    launched: bool = True   # the vendor CLI process started (#435)
    resume: Resume | None = None
    discard: bool = False
    no_verdict: bool = False  # the CLI finished (rc 0) with no valid verdict: not a CLI failure
    transient: bool = False   # no verdict, and its diagnostics show it could not reach its vendor (ADR 0052)

    @property
    def exit_code(self):
        return {"success": 0, "quota": 75, "busy": 75, "auth": 75, "auth_denied": 75}.get(self.status, 1)


def _diagnostic_events(text):
    """(line, event) of the raw non-JSON lines (event None) and the error/result events of a log."""
    for line, obj in events(text):
        if obj is None or (isinstance(obj, dict) and (
                obj.get("type") in ("error", "turn.failed") or obj.get("error") is not None
                or (obj.get("type") == "result" and (obj.get("is_error") is True or obj.get("subtype") != "success")))):
            yield line, obj


def errors(text):
    """Only error/result events and raw non-JSON diagnostics, never assistant text or
    tool output that may discuss quotas or contain untrusted issue content."""
    return "\n".join(line if obj is None else json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
                     for line, obj in _diagnostic_events(text))


def _fields(value, keys):
    """The string/number values of KEYS in the dict VALUE, or VALUE itself when it is a string."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [(f"status {value[key]}" if key == "status" else str(value[key])) for key in keys if isinstance(value.get(key), (str, int, float))]
    return []


EVENT_MARK = "\x1e"   # opens every structured-event line of diagnostics(), so a raw line is told from an event


def diagnostics(text):
    """The vendor's own words about a failure: a raw line whole, a structured event only by its diagnostic
    fields (`error`, `subtype`, and the `message`/`code` of an error event), one line per event opened by EVENT_MARK. A `result`
    event's `result` text is left out: it can repeat the reply."""
    out = []
    for line, obj in _diagnostic_events(text):
        if obj is None:
            out.append(line)
            continue
        parts = _fields(obj.get("error"), ("message", "code", "type", "status")) + _fields(obj.get("subtype"), ())
        if obj.get("type") in ("error", "turn.failed"):
            parts += _fields(obj, ("message", "code"))
        out.append(EVENT_MARK + " ".join(parts))
    return "\n".join(out)


def deadline(text, cooldown_hours=COOLDOWN_HOURS, now=None):
    """The epoch a quota error says it resets: explicit reset/retry fields or wording
    only; anything else waits cooldown_hours."""
    now = time.time() if now is None else now
    value = None
    m = re.search(r'(?:resets_at|reset_at|reset_time)["\s:]+(\d{10,13})\b', text, re.I)
    if m:
        value = int(m[1])
        if value > 10**12:
            value /= 1000
    if value is None:
        m = re.search(r'(?:retry_after(?:_seconds)?["\s:]+|(?:retry|try again|resets?) (?:after|in)\s+)(\d+)\s*(seconds?|secs?|s\b|minutes?|mins?|m\b|hours?|hrs?|h\b|days?|d\b|weeks?|w\b)?', text, re.I)
        if m:
            unit = (m[2] or 'seconds').lower()[0]
            value = now + int(m[1]) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400, 'w': 604800}[unit]
    if value is None:
        m = re.search(r'(?:resets?(?:_at|_time)?|try again)\s*["\s:]*(?:at\s+)?(\d{4}-\d\d-\d\d[T ][\d:]+(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?)', text, re.I)
        if m:
            try:
                value = d.datetime.fromisoformat(m[1].replace('Z', '+00:00')).timestamp()
            except ValueError:
                pass
    if value is None:
        # Codex: "try again at Dec 13th, 2026 10:37 PM", in local time.
        m = re.search(r'try again at ([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\s+(\d{1,2}:\d\d\s*[AP]M)', text, re.I)
        if m:
            for month in ('%b', '%B'):
                try:
                    value = d.datetime.strptime(f"{m[1]} {m[2]} {m[3]} {m[4].upper().replace(' ', '')}",
                                                f"{month} %d %Y %I:%M%p").timestamp()
                    break
                except ValueError:
                    continue
    if value is None:
        # Claude commonly displays "resets 3pm (America/Los_Angeles)".
        m = re.search(r'(?:resets?|try again)\s+(?:at\s+)?(\d{1,2})(?::(\d\d))?\s*(am|pm)?(?:\s+on\s+([A-Za-z]+\s+\d{1,2}(?:,?\s+\d{4})?))?(?:\s*\(([^)]+)\))?', text, re.I)
        if m:
            try:
                zone = ZoneInfo(m[5]) if m[5] else d.datetime.now().astimezone().tzinfo
                current = d.datetime.fromtimestamp(now, zone)
                hour = int(m[1])
                if m[3]:
                    hour = hour % 12 + (12 if m[3].lower() == 'pm' else 0)
                reset = current.replace(hour=hour, minute=int(m[2] or 0), second=0, microsecond=0)
                if m[4]:
                    date_text = m[4].replace(',', '')
                    parsed = None
                    for fmt in ('%b %d %Y', '%B %d %Y', '%b %d', '%B %d'):
                        try:
                            parsed = d.datetime.strptime(date_text, fmt)
                            break
                        except ValueError:
                            continue
                    if parsed is None:
                        raise ValueError('unknown reset date')
                    year = parsed.year if re.search(r'\d{4}', date_text) else current.year
                    reset = reset.replace(year=year, month=parsed.month, day=parsed.day)
                elif reset.timestamp() <= now:
                    reset += d.timedelta(days=1)
                value = reset.timestamp()
            except (ValueError, KeyError):
                pass
    return int(value if value is not None and value > now else now + cooldown_hours * 3600)


VERDICT_KINDS = ("RESULT", "SPEC", "REVIEW")


def is_transient(vendor, rc, log_text, reply, launched=True):
    """True when VENDOR's CLI, run without a verdict, could not reach its vendor (ADR 0052). Callers
    settle timeout, auth, quota and capacity stops first."""
    return transient.agent_transient(
        diagnostics(log_text), getattr(ADAPTERS[vendor], "TRANSPORT_ERROR", None),
        verdict=bool(outcome_line(reply or "", VERDICT_KINDS)), launched=launched, killed=rc in (124, 137))


def classify(vendor, rc, log_text, outcome="", cooldown_hours=COOLDOWN_HOURS, no_verdict=False, unreachable=False):
    """(status, cooldown_until): timeout, then auth, quota, busy, failure. UNREACHABLE (is_transient): a run
    that could not reach its vendor is a failure, never a busy deferral."""
    found = errors(log_text)
    if extract := getattr(ADAPTERS[vendor], "error_text", None):
        found = "\n".join(part for part in (found, extract(log_text)) if part)
    if rc in (124, 137):
        return "timeout", None
    access_denied = getattr(ADAPTERS[vendor], "ACCESS_DENIED", None)
    if access_denied and re.search(access_denied, found, re.I):
        return "auth_denied", None
    if re.search(AUTH, found, re.I):
        return "auth", int(time.time()) + cooldown_hours * 3600
    if re.search(ADAPTERS[vendor].QUOTA_ERROR, found, re.I):
        return "quota", deadline(found, cooldown_hours)
    if re.search(BUSY, found, re.I):
        return "busy", int(time.time()) + BUSY_MINUTES * 60
    # An adapter's own overload wording counts only for a run that ended without a verdict. Its capacity
    # stops win over a transport failure; its other busy wording (a service-edge failure) does not.
    adapter = ADAPTERS[vendor]
    busy = getattr(adapter, "BUSY_ERROR", None)
    capacity = getattr(adapter, "CAPACITY_ERROR", busy)
    # A transport failure yields to a capacity stop only when the vendor's own diagnostics say so, not a reply.
    if capacity and no_verdict and re.search(capacity, diagnostics(log_text) if unreachable else found, re.I):
        return "busy", int(time.time()) + BUSY_MINUTES * 60
    if unreachable:
        return "failure", None
    if busy and no_verdict and re.search(busy, found, re.I):
        return "busy", int(time.time()) + BUSY_MINUTES * 60
    if rc != 0 or outcome.startswith("RESULT: failed"):
        return "failure", None
    return "success", None


def preflight(vendor, settings=None):
    """None when VENDOR's CLI can run, else the failed outcome (an auth failure). SETTINGS: the
    vendor's config entry (Claude checks its env_file there)."""
    check = getattr(ADAPTERS[vendor], "preflight", None)
    return check(settings) if check else None


def was_launched(req, r):
    """False when the vendor CLI never started. GNU timeout can start successfully and still fail its exec of
    the vendor; the vendor itself can also return 126/127, so this needs the wrapper's diagnostic."""
    if r.rc not in (126, 127):
        return True
    diagnostic = read(req.log).partition("\n")[0]
    return not (diagnostic.startswith("timeout: failed to run command ")
                or (r.rc == 127 and diagnostic.startswith(CANNOT_START)))


def settle(req, r, cooldown_hours):
    """(status, cooldown_until, unreachable) of the finished run R: whether it could not reach its vendor."""
    log = read(req.log)
    unreachable = is_transient(req.vendor, r.rc, log, r.reply, was_launched(req, r))
    status, until = classify(req.vendor, r.rc, log, r.outcome, cooldown_hours, getattr(r, "no_verdict", False),
                             unreachable)
    return status, until, unreachable


def run(req, cooldown_hours=COOLDOWN_HOURS, between=None):
    """BETWEEN: called after a first attempt that would move to the fallback model, before that
    second attempt starts. It returns "" to let the fallback start, or the failed outcome that ends
    the run there, with no fallback (a read-only first attempt that changed the worktree, #711)."""
    adapter = ADAPTERS[req.vendor]
    if outcome := preflight(req.vendor):
        return RunResult("auth", outcome, "", "", str(req.log), 1, False, int(time.time()) + cooldown_hours * 3600,
                         outcome, launched=False)
    r = adapter.run(req)
    status, until, unreachable = settle(req, r, cooldown_hours)
    rerun = status == "busy" and adapter.BUSY_RERUN and req.fallback and not adapter.work_started(read(req.log))
    if rerun and between and (stopped := between()):
        # An ordinary failure, never busy: no capacity deferral and no cooldown.
        return RunResult("failure", stopped, "", r.usage, str(req.log), r.rc or 1, False, None, stopped,
                         adapter.reported_model(r))
    if rerun:
        # The first attempt keeps its log beside the rerun's; telemetry reads the rerun's.
        req.log.replace(f"{req.log}.busy")
        if r.resume and r.resume.artifacts:
            # The deferred first run's artifact directory would read as uncommitted work in the rerun.
            shutil.rmtree(r.resume.artifacts, ignore_errors=True)
        req = replace(req, model=req.fallback, fallback_models="")
        r = adapter.run(req)
        status, until, unreachable = settle(req, r, cooldown_hours)
    return RunResult(status, r.outcome, r.reply, r.usage, str(req.log), r.rc, r.rc in (124, 137), until,
                     r.summary, adapter.reported_model(r), getattr(r, "denial", None),
                     getattr(r, "no_result_line", False), was_launched(req, r),
                     getattr(r, "resume", None), getattr(r, "discard", False),
                     bool(getattr(r, "no_verdict", False)) and r.rc == 0, status == "failure" and unreachable)


def main(argv=None):
    p = argparse.ArgumentParser(prog="baton.agents")
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="run one agent; the prompt comes on stdin")
    r.add_argument("--vendor", required=True, choices=ADAPTERS)
    r.add_argument("--role", required=True)
    r.add_argument("--cwd", required=True, type=Path)
    r.add_argument("--log", required=True, type=Path)
    r.add_argument("--minutes", required=True, type=int)
    r.add_argument("--access", choices=("readonly", "write"), default="")
    r.add_argument("--network", choices=("on", "off"), default="")
    r.add_argument("--add-dir", dest="add_dirs", action="append", default=[])
    r.add_argument("--otel", action="store_true")
    for name in ("model", "effort", "fallback-models", "output", "settings", "budget", "subagent-model", "repo", "scratch", "shots-dir", "skills-dir"):
        r.add_argument(f"--{name}", default="")
    r.add_argument("--cooldown-hours", type=int, default=COOLDOWN_HOURS)
    f = sub.add_parser("preflight")
    f.add_argument("--vendor", required=True, choices=ADAPTERS)
    f.add_argument("--role")
    c = sub.add_parser("classify")
    c.add_argument("--vendor", required=True, choices=ADAPTERS)
    c.add_argument("--rc", required=True, type=int)
    c.add_argument("--log", required=True, type=Path)
    c.add_argument("--outcome", default="")
    c.add_argument("--cooldown-hours", type=int, default=COOLDOWN_HOURS)
    t = sub.add_parser("deadline")
    t.add_argument("text")
    t.add_argument("--cooldown-hours", type=int, default=COOLDOWN_HOURS)
    a = p.parse_args(argv)

    if a.command == "deadline":
        print(deadline(a.text, a.cooldown_hours))
        return 0
    if a.command == "classify":
        status, until = classify(a.vendor, a.rc, read(a.log), a.outcome, a.cooldown_hours)
        print(json.dumps({"status": status, "cooldown_until": until}))
        return 0
    from . import session
    from .config import ConfigError

    try:
        reason = session.resolve().config.admission_error(a.vendor, a.role)
    except ConfigError as error:
        reason = str(error)
    if reason:
        print(json.dumps({"status": "failure", "outcome": f"RESULT: failed {reason}"}))
        return 1
    if a.command == "preflight":
        outcome = preflight(a.vendor, session.resolve().config.vendor(a.vendor))
        print(json.dumps({"status": "auth" if outcome else "success", "outcome": outcome or ""}))
        return 1 if outcome else 0
    options = {k: v for k, v in vars(a).items() if k not in ("command", "cooldown_hours")}
    req = Request(prompt=sys.stdin.read(), **options)
    if readonly.covers(req):
        return _run_readonly(req, a.cooldown_hours)
    result = run(req, a.cooldown_hours)
    print(json.dumps(asdict(result), ensure_ascii=False))
    return result.exit_code


def _run_readonly(req, cooldown_hours):
    """`run` for a read-only request: the worktree is compared with a baseline taken before the
    launch, as dispatch does for its runs (baton.readonly)."""
    def stop(status, outcome, **more):
        print(json.dumps({"status": status, "outcome": outcome, **more}, ensure_ascii=False))
        return 1

    if why := readonly.refusal(req):
        return stop("failure", why)
    try:
        base = readonly.take(req.cwd, readonly.writable(req))
    except GitProbeFailed as exc:
        return stop("failure", readonly.before_failure(exc))
    display = ADAPTERS[req.vendor].DISPLAY_NAME

    def between():
        return readonly.left_outcome(req.cwd, base, display, req.role)[1]

    result = run(req, cooldown_hours, between=between)
    kind, text = readonly.finish(req.cwd, base, display, req.role)
    if kind == "restore_failed":
        return stop(kind, f"RESULT: failed restore after a failed run: {text}", restore_check=text)
    if kind:
        result = replace(result, status="failure", outcome=text, reply="", rc=result.rc or 1, cooldown_until=None,
                         denial=None, resume=None)
    print(json.dumps(asdict(result), ensure_ascii=False))
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
