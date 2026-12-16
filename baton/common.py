"""What every vendor adapter shares: the CLI process, its stream-json log, git."""
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .transient import push_transient

# The spec reviser words of a CLI with Write and Edit tools and a per-command denial (bin/spec-prompt.md).
TOOL_SPEC_TEXT = {
    "SPEC_WRITE_TOOL": " with the Write tool", "SPEC_FILE_NOTE": "",
    "SPEC_SHELL_RULES": ("Shell commands: keep them simple, one command per call. A denied command blocks only that "
                         "command, not the shell: `git add`, `git commit`, `git log`, `ls`, `grep` and `find` stay "
                         "allowed, and Read, Edit and Write work anywhere you need. Use one of them instead; a denied "
                         "command is never a reason for `RESULT: failed`.")}

MAINTENANCE_PREFIX = "maintenance: "


class Deferred(Exception):
    """The item must yield: VENDOR (or "pool") cannot run now, for REASON. The bash caller
    rests the vendor (defer_vendor exits the item's subshell, so it stays in bash).
    Dispatch uses its direct reason by default; vendor selection supplies the slot decision."""
    def __init__(self, vendor, reason, *, lends_slot=None):
        super().__init__(f"{vendor}: {reason}")
        self.vendor, self.reason = vendor, reason
        if lends_slot is None:
            lends_slot = not reason.startswith(MAINTENANCE_PREFIX)
        self.lends_slot = lends_slot


class Exhausted(Exception):
    """No role-eligible vendor can run this step (author/fixer exclusions with no fallback)."""
    def __init__(self, role, reason=""):
        super().__init__(reason or f"no eligible vendor for {role}")
        self.role, self.reason = role, reason or f"no eligible vendor for {role}"


# What cites an ADR: `docs/adr/<file>.md`, or `ADR` plus an optional space or hyphen and a number.
ADR_CITATION = re.compile(r"docs/adr/([A-Za-z0-9][A-Za-z0-9._-]*\.md)|\bADR[ -]?0*(\d{1,4})\b", re.IGNORECASE)


def cited_adr_keys(texts):
    """The ADRs TEXTS cite, as a set: a number (`38`) or, for a file without a number prefix, its name."""
    keys = set()
    for text in texts:
        for match in ADR_CITATION.finditer(text or ""):
            if match.group(2):
                keys.add(str(int(match.group(2))))
                continue
            prefix = re.match(r"(\d+)-", match.group(1))
            keys.add(str(int(prefix.group(1))) if prefix else match.group(1))
    return keys


READONLY_ROLES = {"review", "screenshot_review", "spec_review"}
# dev and fix may need package downloads to run tests; GitHub credentials stay invalid.
NETWORK_ROLES = {"dev", "fix"}


@dataclass(frozen=True)
class Resume:
    """The session and model of the specific CLI invocation that was interrupted."""
    session_id: str
    model: str
    artifacts: str = ""


@dataclass
class Request:
    vendor: str
    role: str
    prompt: str
    cwd: Path
    log: Path               # the run's stream-json log; its directory is the runner's LOGS
    minutes: int
    model: str = ""
    effort: str = ""        # Codex model_reasoning_effort; empty: the model's default
    fallback_models: str = ""  # space-separated; see fallback
    access: str = ""        # readonly | write; empty: from the role
    network: str = ""       # on | off; empty: from the role (only Codex can enforce it)
    output: str = ""        # artifact path the prompt names (Codex writes a copy of it)
    settings: str = ""      # Claude settings file (its permissions are Claude's read-only)
    budget: str = ""        # Claude --max-budget-usd
    subagent_model: str = ""
    repo: str = ""          # the agent's clone of the repository, for guard.sh
    add_dirs: list[str] = field(default_factory=list)   # Codex dev/fix: shared caches
    shots_dir: str = ""     # screenshots outside the worktree: Codex dev writes, Grok screenshot review reads
    context_file: str = ""  # Grok screenshot review: the context file its prompt names
    project_root: str = ""  # Grok screenshot review: where its throwaway empty project is made
    context_dir: str = ""   # Claude: the runner's ctx directory, where prompts point at context files (#53)
    scratch: str = ""       # Claude: the repository's scratch directory, for guard.sh
    skills_dir: str = ""    # Codex: the Matt skills as plain files
    recover_interrupt: bool = False  # the caller recovers an interrupted run itself (#435)
    resume: Resume | None = None
    otel: bool = False      # a telemetry run is open: Codex exports to the loopback collector
    env: dict = field(default_factory=dict)   # extra environment for this CLI child only
    verify_request: str = ""  # Claude dev/fix: the verify request file bin/agent-verify.sh reads (#638)

    @property
    def readonly(self):
        return (self.access or ("readonly" if self.role in READONLY_ROLES else "write")) == "readonly"

    @property
    def fallback(self):
        """The model to use when this one is at capacity: the first of fallback_models
        that is not the run's own model, or ""."""
        return next((m for m in self.fallback_models.split() if m != self.model), "")

    @property
    def online(self):
        return (self.network or ("on" if self.role in NETWORK_ROLES else "off")) == "on"


@dataclass
class Run:
    """What an adapter hands back before classification."""
    rc: int
    outcome: str
    reply: str
    usage: str = ""
    summary: str = ""       # the runner.log end line after "rc=N"
    model: str = ""
    # None: not a denial-ended SUCCESS run. A list (possibly empty of quotable detail) means the
    # CLI exited 0 with status SUCCESS and non-empty denied_actions; dispatch may retry once (#315).
    denial: list | None = None
    # The CLI's own final message held no RESULT:/SPEC: line, before any outcome was invented
    # (`RESULT: failed rc=…`) or rewritten (#435). An interrupted run, if it also failed.
    no_result_line: bool = False
    no_verdict: bool = False
    resume: Resume | None = None
    discard: bool = False  # a writable run that failed: dispatch puts the worktree back once the git controls are verified (#454)


AUTHOR_MODEL = re.compile(r"[A-Za-z0-9._:/-]{1,80}")
MODEL_FIELD = rf"(?: model={AUTHOR_MODEL.pattern})?"   # the optional last field of a spec marker (#750)
AUTHOR_MARKER = re.compile(
    r"^<!-- baton-author: vendor=(?P<vendor>[A-Za-z0-9_-]+) model=(?P<model>[A-Za-z0-9._:/-]{1,80}) -->$"
)
AUTHOR_MARKER_LINE = re.compile(r"^\s*<!-- baton-(?:author|spec-body)\b.*-->\s*$")   # also the reviser's body marker (#750)


def is_author_marker_line(line):
    """True for a standalone HTML comment line carrying a baton-author or baton-spec-body marker."""
    return bool(AUTHOR_MARKER_LINE.match(line.rstrip("\r")))


def strip_author_markers(text):
    """Drop standalone baton-author and baton-spec-body lines so section parsers ignore them anywhere in a body."""
    return "\n".join(line for line in (text or "").split("\n") if not is_author_marker_line(line))


def parse_author_marker(text, configured_vendors):
    """Parse the single `<!-- baton-author: vendor=V model=M -->` line in TEXT.
    Returns (vendor, model) when exactly one baton-author line exists and is valid
    with vendor in configured_vendors, else ("", "")."""
    found = [line.rstrip("\r") for line in (text or "").split("\n") if "<!-- baton-author" in line]
    if len(found) != 1:
        return "", ""
    match = AUTHOR_MARKER.fullmatch(found[0])
    if not match:
        return "", ""
    from .agents import resolve_vendor   # agents imports common
    vendor = resolve_vendor(match["vendor"])
    if vendor not in configured_vendors:
        return "", ""
    return vendor, match["model"]


def valid_model(model):
    """MODEL when it is a well-formed model name, else 'unknown'."""
    return model if isinstance(model, str) and AUTHOR_MODEL.fullmatch(model) else "unknown"


def format_author_marker(vendor, model=""):
    """Format a valid baton-author marker line; invalid or missing models become 'unknown'."""
    return f"<!-- baton-author: vendor={vendor} model={valid_model(model)} -->"


def model_suffix(model=""):
    """The ` model=M` field a pipeline role marker ends with, before ` -->` (#728)."""
    return f" model={valid_model(model)}"


MARKER_VENDOR = r"[A-Za-z0-9_-]+"   # the generic `by=` token of a runner marker


def marker_vendor(value):
    """The registered vendor id a marker's `by=` VALUE names (an old name resolves to its current id)."""
    from .agents import resolve_vendor   # agents imports common
    return resolve_vendor(value)


def format_spec_body_marker(vendor, model=""):
    """The runner's `baton-spec-body` line naming the run that revised an issue body (#750)."""
    return f"<!-- baton-spec-body by={vendor}{model_suffix(model)} -->"


def leading_scan_line(body):
    """The baton-scan line that opens BODY, else an empty string."""
    first = (body or "").split("\n", 1)[0].rstrip("\r")
    return first if first.startswith("<!-- baton-scan ") else ""


def rebuild_body_metadata(revised, original, author_marker, body_marker):
    """REVISED (a defanged reviser draft) under the metadata of ORIGINAL, in order: its leading
    baton-scan line, AUTHOR_MARKER when set, then the one BODY_MARKER."""
    scan = leading_scan_line(original)
    return "\n".join([line for line in (scan, author_marker, body_marker) if line] + [revised])


# Header line of a review or screenshot review comment; the model field is absent on historical ones.
ROLE_HEADER = re.compile(
    rf"<!-- baton-(?P<kind>screenshot-review|review) round=(?P<round>[1-9][0-9]*) by=(?P<vendor>{MARKER_VENDOR})"
    rf"(?: model=(?P<model>{AUTHOR_MODEL.pattern}))? -->")


def parse_role_header(text):
    """The ROLE_HEADER match of the first line of TEXT (exact, no trailing space), else None."""
    return ROLE_HEADER.fullmatch((text or "").split("\n", 1)[0])


def prepend_author_marker(body, marker):
    """Put MARKER at the top of BODY, after a leading baton-scan line when present."""
    if not marker:
        return body
    scan = leading_scan_line(body)
    if scan:
        return "\n".join([scan, marker, *body.split("\n")[1:]])
    return f"{marker}\n{body}" if body else f"{marker}\n"


# First line of an intake task profile (#238): advisor text posted from the owner's account, so no
# reader of owner input, evidence or issue text may take it (ADR 0008 provenance).
PROFILE_MARKER = "<!-- baton-profile "


def runner_authored(login, owner, bot_login=""):
    """Whether LOGIN is the runner: the owner (the author before the App cutover, ADR 0047) or the
    configured bot login in either form GitHub reports it, `<slug>[bot]` (REST) and `app/<slug>`
    (GraphQL, `gh`). Authorization checks compare with the owner login directly instead."""
    if not login:
        return False
    if login == owner:
        return True
    return bool(bot_login) and login in (bot_login, "app/" + bot_login.removesuffix("[bot]"))


def trusted_comment(login, body, owner, bot_login=""):
    """Whether an issue comment may steer the work: not a profile comment, and either the owner's or a
    marked runner comment. The one rule the spec context and the spec-step digest share."""
    if body.startswith(PROFILE_MARKER):
        return False
    return login == owner or body.startswith("<!-- baton") and runner_authored(login, owner, bot_login)


def bot_login_of(env):
    """The configured App's bot login, or '' with no App."""
    app = env.config.github_app
    return app.bot_login if app else ""


def strip_markers(text):
    """Drop every line carrying an baton marker; only the runner adds trusted ones."""
    return "\n".join(line for line in text.split("\n") if "<!-- baton-" not in line)


MARKER_PREFIX = "<!-- baton-"


def defang_markers_counted(text):
    """(defang_markers(TEXT), how many standalone marker lines it dropped)."""
    kept = [line for line in text.split("\n") if not line.lstrip().startswith(MARKER_PREFIX)]
    return "\n".join(line.replace(MARKER_PREFIX, "<!-- baton\u200b-") for line in kept), len(text.split("\n")) - len(kept)


def defang_markers(text):
    """Like strip_markers, but a line that only quotes a marker keeps its text.

    A line that starts with the marker prefix (after whitespace) is dropped; in any other line each
    prefix gets a zero-width space after `baton`, so no runner parser takes it for a trusted marker."""
    return defang_markers_counted(text)[0]


def defang_value(value):
    """VALUE (a decoded JSON structure) with the marker prefix defanged in every string, keys included."""
    if isinstance(value, str):
        return value.replace(MARKER_PREFIX, "<!-- baton​-")
    if isinstance(value, list):
        return [defang_value(v) for v in value]
    if isinstance(value, dict):
        return {defang_value(k): defang_value(v) for k, v in value.items()}
    return value


def outcome_line(text, kinds):
    """The last `KIND: ...` line of an agent's final message (marker lines removed)."""
    found = ""
    pattern = re.compile(rf"\s*((?:{'|'.join(kinds)}): .*)")
    for line in defang_markers(text).split("\n"):
        if m := pattern.match(line):
            found = m.group(1)
    return found


TOO_LARGE_VERDICT = "SPEC: too-large"


def last_line(text):
    """The last non-blank line of TEXT, stripped; empty when there is none."""
    return next((line.strip() for line in reversed((text or "").split("\n")) if line.strip()), "")


RESULT_LINE = re.compile(r"\s*(?:RESULT|SPEC): ")
CANNOT_START = "baton: cannot start"


def has_result_line(text):
    """True when a line of TEXT itself is a `RESULT:` or `SPEC:` line, not prose that mentions one (#435)."""
    return any(RESULT_LINE.match(line) for line in defang_markers(text).split("\n"))


def events(text):
    """Every stream-json line of a log as (line, object); non-JSON lines give None."""
    for line in text.split("\n"):
        try:
            yield line, json.loads(line)
        except ValueError:
            yield line, None


def log_objects(log):
    """Read JSON-object lines from a run log, skipping malformed or partially written lines."""
    with open(log, "rb") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def usage_total(raws, fields):
    """Sum usage dicts (vendor keys) into baton's field names through FIELDS: int values within
    0..10**12 only, each sum capped at 10**12. None when no usage dict was given."""
    total = {}
    for raw in raws:
        for field, source in fields.items():
            value = raw.get(source)
            if type(value) is int and 0 <= value <= 10**12:
                total[field] = total.get(field, 0) + value
    return {field: min(value, 10**12) for field, value in total.items()} or None


def resumable(session_id, model):
    """Use only explicit CLI ids and pinned models, never flags or a latest-session lookup."""
    if (isinstance(session_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", session_id)
            and isinstance(model, str) and model.lower() not in ("unknown", "auto") and AUTHOR_MODEL.fullmatch(model)):
        return Resume(session_id, model)
    return None


def last_result(text):
    """The last `"type":"result"` event of a Claude or Grok log, or {}."""
    found = {}
    for _, obj in events(text):
        if isinstance(obj, dict) and obj.get("type") == "result":
            found = obj
    return found


MODEL_CODE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')


def analyst_rows(text):
    """The JSON objects of an analyst CLI's output."""
    return [obj for _, obj in events(text) if isinstance(obj, dict)]


def analyst_result(rows):
    return next((r for r in reversed(rows) if r.get('type') == 'result'), {})


def analyst_tool_use(rows):
    """Any event showing the tool-free analyst used a tool."""
    return any(r.get('type') in ('tool_call', 'tool_use') or
               (isinstance(r.get('item'), dict) and r['item'].get('type') in
                ('command_execution', 'file_change', 'mcp_tool_call', 'web_search'))
               for r in rows)


def final_message(text):
    """The text of the last assistant event of a stream-json log: .result joins every text written
    between tool calls, the final message is only the last one."""
    last = None
    for _, obj in events(text):
        if isinstance(obj, dict) and obj.get("type") == "assistant":
            last = obj
    content = ((last or {}).get("message") or {}).get("content") or []
    return "".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")


def analyst_output(text, model):
    """(rows, reply, valid, actual model, models, tool_use) of a stream-json analyst log whose model is MODEL."""
    rows = analyst_rows(text)
    result = analyst_result(rows)
    actual = model if MODEL_CODE.fullmatch(model) else "unknown"
    reply = final_message(text) or result.get("result", "")
    valid = bool(result) and not result.get("is_error") and result.get("subtype") == "success"
    return rows, reply, valid, actual, [], analyst_tool_use(rows)


def init_log_model(row, codex_home=None):
    """(done, model) for one row of a stream-json log: the model its init event names."""
    if row.get("type") == "system" and row.get("subtype") == "init":
        return True, row.get("model")
    return False, None


def permission_denials(log):
    """The commands Claude's permission mode denied in that run, from its result event (#53)."""
    denied = last_result(read(log)).get("permission_denials") if log else None
    return [(d.get("tool_input") or {}).get("command") or d.get("tool_name") or "?"
            for d in denied if isinstance(d, dict)] if isinstance(denied, list) else []


def read(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def child_env(**overrides):
    """The CLI's environment: the runner's, without uv's virtualenv, plus overrides.

    uv run puts the runner's venv first on PATH; the agent's own tools (tests, linters)
    must see the machine's Python, not the runner's.
    """
    from . import session
    env = dict(session.resolve().tools)
    if sys.prefix != sys.base_prefix:
        venv_bin = str(Path(sys.prefix) / "bin")
        env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p != venv_bin)
    for name in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "UV_RUN_RECURSION_DEPTH"):
        env.pop(name, None)
    env.update(overrides)
    return env


def run_cli(cmd, log, minutes, env, cwd=None):
    """Run a CLI under timeout(1) with stdout and stderr in LOG; return its exit code.

    timeout exits 124 when the limit hit and 137 when it had to SIGKILL.
    """
    with open(log, "w") as out:
        try:
            return subprocess.run(["timeout", "--kill-after=60", f"{minutes}m", *cmd], cwd=cwd, env=env,
                                  stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT).returncode
        except OSError as e:
            out.write(f"{CANNOT_START} {cmd[0]}: {e}\n")
            return 127


def git_result(cwd, *args):
    """Run git -C CWD ARGS and return the CompletedProcess, stderr kept. A git that cannot start gives
    returncode 127 with the start error as stderr, so callers see one failure shape."""
    from . import git_retry
    try:
        return git_retry.run(["git", "-C", str(cwd), *args], runner=subprocess.run, capture_output=True, text=True,
                             env=child_env())
    except OSError as exc:
        return subprocess.CompletedProcess(["git", *args], 127, "", str(exc))


def git(cwd, *args):
    """Run git -C CWD ARGS; return stdout without the trailing newline, None on failure."""
    r = git_result(cwd, *args)
    return r.stdout.rstrip("\n") if r.returncode == 0 else None


def fetch_pull_head(cwd, number, sha):
    """Fetch refs/pull/NUMBER/head into CWD's object store; True only when it is SHA, the head the PR
    reported (the PR branch may be gone, and the pull ref may have moved)."""
    return git(cwd, "fetch", "-q", "origin", f"refs/pull/{number}/head") is not None and git(cwd, "rev-parse", "FETCH_HEAD") == sha


@dataclass(frozen=True)
class PushResult:
    """Outcome of one push: OK is truthy; TRANSIENT marks a category-1 retry (#151)."""
    ok: bool
    transient: bool = False
    detail: str = ""

    def __bool__(self):
        return self.ok


def push(wt, ref, *, upstream=False, signoff=False, lease=None):
    """Push an agent's work: `git push origin REF` from worktree WT.

    Returns a PushResult (truthy on success). Every rule about what may leave the host lives
    here (#44). With SIGNOFF (the repository's DCO), the unpushed commits first get a
    Signed-off-by for their author where they lack it. With LEASE (a SHA), REF (`SRC:refs/heads/B`)
    may replace B only while origin still has it at LEASE: `--force-with-lease=refs/heads/B:LEASE`,
    the closed PR head a replacement overwrites (#303). A bare --force is never used. Failures
    report enough for category-1 classification (#151): transport and 5xx are transient; a
    rejected ref (also a lost lease), authentication, hook, sign-off or unclassified failure is
    permanent.
    """
    from . import session
    options = ["-u"] if upstream else []
    if lease is not None:
        dest = ref.partition(":")[2]
        if not re.fullmatch(r"[0-9a-f]{40}", lease or "") or not dest.startswith("refs/heads/"):
            return PushResult(False, detail="invalid push lease")
        options.append(f"--force-with-lease={dest}:{lease}")
    if signoff and not sign_off(wt):
        return PushResult(False, detail="sign-off failed")
    cmd = ["git", "-C", str(wt), "push", "-q", *options, "origin", ref]
    done = session.run_process(cmd, capture_output=True, text=True)
    if done.returncode == 0:
        return PushResult(True)
    stderr = (done.stderr or "") + (done.stdout or "")
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    detail = " | ".join(lines[-3:]) if lines else ""
    return PushResult(False, transient=push_transient(stderr), detail=detail)


def sign_off(wt):
    """Add `Signed-off-by: AUTHOR` to WT's unpushed commits that lack it; True on success.

    Each commit is rebuilt with its own tree, author and message plus the trailer, so nothing
    can conflict and `head..HEAD` diffs are unchanged. Merge commits keep their message and are
    rebuilt only when a parent was. The commits are unpushed, so no force push is needed.
    """
    pending = git(wt, "rev-list", "--reverse", "--topo-order", "--parents", "HEAD", "--not", "--remotes=origin")
    if pending is None:
        return False
    rewritten = {}
    for line in pending.splitlines():
        sha, *parents = line.split()
        fields = git(wt, "log", "-1", "--format=%T%x00%an%x00%ae%x00%ad", "--date=raw", sha)
        raw = git(wt, "cat-file", "commit", sha)
        if fields is None or raw is None:
            return False
        tree, name, email, date = fields.split("\0")
        message = raw.partition("\n\n")[2] + "\n"   # git() strips the final newline
        trailer = f"Signed-off-by: {name} <{email}>"
        sign = len(parents) == 1 and trailer not in message.splitlines()
        if not sign and not any(p in rewritten for p in parents):
            continue
        if sign:
            r = subprocess.run(["git", "-C", str(wt), "interpret-trailers", "--if-exists", "addIfDifferent",
                                "--trailer", trailer], input=message, capture_output=True, text=True, env=child_env())
            if r.returncode != 0:
                return False
            message = r.stdout
        args = [a for p in parents for a in ("-p", rewritten.get(p, p))]
        r = subprocess.run(["git", "-C", str(wt), "commit-tree", tree, *args], input=message, capture_output=True,
                           text=True, env=child_env(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_AUTHOR_DATE=date))
        if r.returncode != 0:
            return False
        rewritten[sha] = r.stdout.strip()
    head = git(wt, "rev-parse", "HEAD")
    if head in rewritten:
        return git(wt, "update-ref", "-m", "baton: sign off", "HEAD", rewritten[head], head) is not None
    return True


def changed(cwd, head):
    """True when the worktree is dirty or HEAD is no longer HEAD."""
    return bool(git(cwd, "status", "--porcelain")) or git(cwd, "rev-parse", "HEAD") != head


class RestoreFailed(Exception):
    """A failed run's worktree could not be put back and verified (#454). RESULT is dispatch's result dict.
    Callers let it end the step: the worktree is left for the owner."""

    def __init__(self, result):
        super().__init__(f"{result['outcome']} (worktree left as it is; log {result['log']})")
        self.result = result


class GitProbeFailed(Exception):
    """A read of git's operation state failed: the state is unknown, not absent."""


# Enclosing operations first; each is a path under the worktree's own git directory.
OPERATION_STATE = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer")
MAX_ABORTS = 3


def _git_here(cwd, *args):
    return git(cwd, *args)   # looked up at call time, so a caller's `git` stays replaceable


def _git_path(cwd, name, git):
    probe = f"git rev-parse --git-path {name}"
    found = git(cwd, "rev-parse", "--path-format=absolute", "--git-path", name)   # None, or GitProbeFailed
    if not found:
        raise GitProbeFailed(f"{probe}: failed")
    return found


def _lstat_present(path):
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise GitProbeFailed(f"lstat {path}: {exc.strerror or exc}") from exc
    return True


def git_operations(cwd, git=None):
    """The OPERATION_STATE names present in CWD's worktree. GIT runs git: it returns None on failure
    (as `git` does) or raises GitProbeFailed. Raises GitProbeFailed when any probe fails: a state
    that cannot be read is never reported as absent."""
    run = git or _git_here
    return [name for name in OPERATION_STATE if _lstat_present(_git_path(cwd, name, run))]


def _abort_for(cwd, found):
    """(git args of the abort to run, "") or ("", the check that stops the restore)."""
    if "rebase-merge" in found or "rebase-apply" in found:
        if "rebase-merge" not in found and _lstat_present(Path(_git_path(cwd, "rebase-apply", _git_here)) / "applying"):
            return ("am", "--abort"), ""
        return ("rebase", "--abort"), ""
    for marker, command in (("MERGE_HEAD", "merge"), ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert")):
        if marker in found:
            return (command, "--abort"), ""
    return (), "ambiguous git state: sequencer without CHERRY_PICK_HEAD or REVERT_HEAD"


def restore_run(cwd, ref, head, *, clean=True):
    """Put CWD back on REF (`refs/heads/<branch>`; "HEAD" or "" when it started detached) at HEAD,
    clean unless CLEAN is false, with no git operation in progress. "" on success, else the check that failed. Nothing
    is aborted, checked out or reset once a probe fails; operation state is never deleted by hand."""
    try:
        found, aborts = git_operations(cwd), 0
        while found:
            command, check = _abort_for(cwd, found)
            if check:
                return check
            if aborts == MAX_ABORTS:
                return f"git operation still in progress after {MAX_ABORTS} aborts: {', '.join(found)}"
            aborts += 1
            if git(cwd, *command) is None:
                return f"git {' '.join(command)} failed"
            again = git_operations(cwd)
            if again == found:
                return f"git {' '.join(command)} left the operation in progress: {', '.join(found)}"
            found = again
        branch = ref.removeprefix("refs/heads/") if ref not in ("", "HEAD") else ""
        if branch:
            moved = git(cwd, "checkout", "-qf", "-B", branch, head)
        else:
            moved = git(cwd, "checkout", "-qf", "--detach", head)
        if moved is None:
            return f"git checkout of {branch or 'the detached head'} failed"
        if git(cwd, "reset", "-q", "--hard", head) is None:
            return "git reset --hard failed"
        if clean:
            git(cwd, "clean", "-qfd")
            if git(cwd, "status", "--porcelain") != "":
                return "the worktree is not clean after the restore"
        if git(cwd, "rev-parse", "--symbolic-full-name", "HEAD") != (f"refs/heads/{branch}" if branch else "HEAD"):
            return "the branch was not restored"
        if git(cwd, "rev-parse", "HEAD") != head:
            return "HEAD was not restored"
        if git_operations(cwd):
            return "a git operation is still in progress after the restore"
    except GitProbeFailed as exc:
        return str(exc)
    return ""
