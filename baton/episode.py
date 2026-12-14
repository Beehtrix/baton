"""The episode block of an advisor stop (ADR 0032 Decision 1): the issue, the spec rounds, the PR with its
reviews and fix replies, CI, verify runs and earlier advisor records, appended after the caller's
decision-point text (the focus). Every part is read on its own and a failed read shows `unreadable`:
`build` never raises, and a failed read never blocks the hand-off."""
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import advisor, runner_facts, session
from . import pr as pr_helpers

HEADING = "Episode (runner-assembled, oldest first within each part):"
NO_ROOM = "[episode omitted: no room after the decision-point text]"
LOG_CAP = 3000
LOG_AFTER = 20           # lines kept after the last failure line
COMMENT_CAP = 1500
BODY_CAP = 2000
SLACK = 200              # room advise's redaction may add after the builder sized the block
MIN_ROOM = 500
FAILURE = re.compile(r"(?i)\b(fail(ed|ure|s)?|error|traceback)\b")
SPEC_MARKERS = ("<!-- baton-spec-review", "<!-- baton-spec-reply")
LOG_OFF = "log not included (advisor_ci_log_excerpts is off)"

# The drop order: a lower rank is dropped first. PR_COMMENT keeps its newest entry.
ADVISOR, SPEC, PR_COMMENT, ISSUE_OTHER, ISSUE_OWNER = range(5)


@dataclass
class Entry:
    rank: int
    text: str
    keep: bool = False
    stamp: str = ""


@dataclass
class Part:
    head: list
    entries: list = field(default_factory=list)
    omitted: int = 0

    def render(self):
        lines = list(self.head)
        if self.omitted:
            lines.append(f"[{self.omitted} earlier entries omitted]")
        return "\n".join(lines + [entry.text for entry in self.entries])


def gh_json(*args):
    """The one GitHub read seam: parsed JSON, None when the call fails."""
    from . import eligibility   # eligibility imports handoff, which imports this module
    return eligibility.default_gh_json(*args)


def quote(text, limit=None):
    """TEXT with every line prefixed `> `, so no quoted line reads as runner text."""
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    if limit and len(text) > limit:
        text = text[:limit] + "[…]"
    return "\n".join("> " + line for line in text.split("\n"))


def cut_log(text):
    """(text to quote, note) of a log: whole when within LOG_CAP, else its failing part or its tail."""
    if len(text) <= LOG_CAP:
        return text, ""
    lines = text.rstrip("\n").split("\n")
    total = len(lines)
    hit = max((i for i, line in enumerate(lines) if FAILURE.search(line)), default=None)
    if hit is None:
        start = end = total
        what = "its last lines"
    else:
        start, end = hit, min(total, hit + 1 + LOG_AFTER)
        what = "its failing part"
    size = sum(len(line) + 1 for line in lines[start:end])
    while start > 0 and size + len(lines[start - 1]) + 1 <= LOG_CAP:
        start -= 1
        size += len(lines[start]) + 1
    return "\n".join(lines[start:end]), f"[log cut to {what}: lines {start + 1}-{end} of {total}]"


def who(env, author):
    login = runner_facts.clean((author or {}).get("login", "") if isinstance(author, dict) else "", 60) or "unknown"
    return f"{login} (owner)" if login == env.owner else login


def comment_entry(env, rank, author, stamp, body, label=""):
    stamp = runner_facts.clean(stamp, 30)
    return Entry(rank, f"- {label}{who(env, author)}, {stamp}:\n{quote(body, COMMENT_CAP)}", stamp=stamp)


def rows(data, key):
    found = data.get(key) if isinstance(data, dict) else None
    if not isinstance(found, list):
        raise ValueError(f"no {key}")
    return [row for row in found if isinstance(row, dict) and isinstance(row.get("body"), str)]


def stop_part(reason):
    from . import handoff
    entry = handoff.REASONS.get(reason)
    category = f" (category {entry.category})" if entry else ""
    return Part([f"Stop reason: {runner_facts.clean(reason, 80)}{category}"])


def issue_parts(env, issue):
    """(Issue part, Spec rounds part) from one read of the issue."""
    data = gh_json("issue", "view", str(issue), "-R", env.repo.gh_repo, "--json", "body,comments")
    body = data.get("body") if isinstance(data, dict) else None
    if not isinstance(body, str):
        raise ValueError("unreadable issue")
    comments = rows(data, "comments")
    spec = [row for row in comments if row["body"].startswith(SPEC_MARKERS)]
    others = [row for row in comments if not row["body"].startswith(SPEC_MARKERS)]
    issue_part = Part([f"Issue: #{issue}", quote(body, BODY_CAP)], [
        comment_entry(env, ISSUE_OWNER if (row.get("author") or {}).get("login") == env.owner else ISSUE_OTHER,
                      row.get("author"), row.get("createdAt", ""), row["body"]) for row in others])
    spec_part = Part(["Spec rounds:"], [comment_entry(env, SPEC, row.get("author"), row.get("createdAt", ""), row["body"])
                                        for row in spec]) if spec else None
    return issue_part, spec_part


PR_FIELDS = "number,body,comments,reviews,statusCheckRollup,headRefName,closingIssuesReferences"


def pr_number(env, kind, number):
    """The PR of the task, None when it has none; raises when the open PRs cannot be listed."""
    from . import handoff
    scope = handoff._door_scope(env, kind, number)
    if scope is None:
        raise ValueError("unreadable PR listing")
    return max(scope, key=int) if scope else None


def pr_parts(env, pr):
    """(PR part, CI part, the issue the PR closes) from one read of the PR."""
    data = gh_json("pr", "view", str(pr), "-R", env.repo.gh_repo, "--json", PR_FIELDS)
    if not isinstance(data, dict) or not isinstance(data.get("body"), str):
        raise ValueError("unreadable PR")
    entries = [comment_entry(env, PR_COMMENT, row.get("author"), row.get("createdAt", ""), row["body"])
               for row in rows(data, "comments")]
    entries += [comment_entry(env, PR_COMMENT, row.get("author"), row.get("submittedAt", ""), row["body"],
                              f"review {runner_facts.clean(row.get('state', ''), 20)}, ")
                for row in rows(data, "reviews") if row["body"].strip()]
    entries.sort(key=lambda entry: entry.stamp)   # stable: equal stamps keep their read order
    if entries:
        entries[-1].keep = True
    part = Part([f"Pull request: #{pr}", quote(data["body"], BODY_CAP)], entries)
    checks = data.get("statusCheckRollup")
    lines = []
    for check in checks if isinstance(checks, list) else ():
        if isinstance(check, dict):
            name = check.get("name") or check.get("context") or "check"
            lines.append(f"- {runner_facts.clean(name, 80)}: "
                         f"{runner_facts.clean(check.get('conclusion') or check.get('state') or check.get('status') or 'unknown', 30)}")
    return part, Part(["CI:", *lines]) if lines else None, issue_of(env, data)


def issue_of(env, data):
    """The issue a PR closes, "" when none; raises when its marker conflicts."""
    refs = data.get("closingIssuesReferences")
    if not isinstance(refs, list) or not isinstance(data.get("headRefName"), str):
        raise ValueError("unreadable PR link")
    return pr_helpers.linked_task(data, env.repo.gh_repo)[0] or ""


def log_text(env, tag):
    """The newest LOGS/*-TAG.log, quoted and cut; raises when it cannot be read."""
    found = sorted(Path(str(env.dirs.logs)).glob(f"*-{tag}.log"))
    if not found:
        raise ValueError("no log")
    text, note = cut_log(found[-1].read_text(errors="replace"))
    return ([note] if note else []) + [quote(text)]


def verify_part(env, pr, issue):
    runs = runner_facts.read_records(env.dirs.logs)[0]
    mine = [run for run in runs if (pr and str(run.get("pr", "")) == str(pr))
            or (issue and str(run.get("issue", "")) == str(issue))]
    if not mine:
        return None
    lines = [f"- {runner_facts.clean(run.get('tag', ''), 80)}, by {runner_facts.clean(run.get('by', ''), 20)}, "
             f"rc {runner_facts.clean(run.get('rc', ''), 10)}, finished {runner_facts.clean(run.get('finished', ''), 30)}"
             for run in mine]
    failed = next((run for run in reversed(mine) if str(run.get("rc")) not in ("0", "")), None)
    if failed:
        tag = str(failed.get("tag", ""))
        if not getattr(env.repo, "advisor_ci_log_excerpts", False):
            lines.append(LOG_OFF)
        elif re.fullmatch(r"[A-Za-z0-9_-]+", tag):
            try:
                lines += [f"Log of {tag}:", *log_text(env, tag)]
            except (OSError, ValueError):
                lines.append(f"Log of {tag}: unreadable")
    return Part(["Verify runs:", *lines])


def advisor_part(env, kind, number):
    entries = []
    for record in advisor.pending_decisions(env, kind, number):
        stamp = time.strftime("%FT%TZ", time.gmtime(record["ts"])) if isinstance(record.get("ts"), int) else "unknown time"
        entries.append(Entry(ADVISOR, f"- {runner_facts.clean(record.get('point', ''), 60)}: "
                                      f"{runner_facts.clean(record.get('executed', ''), 40)}, "
                                      f"{runner_facts.clean(record.get('reason', ''), 300)} (decided {stamp})"))
    return Part(["Earlier advisor records:"], entries) if entries else None


def attempt(name, read):
    """The part NAME read by READ(): none when READ gives None, unreadable when it raises."""
    try:
        part = read()
    except Exception:   # a failed read never blocks the hand-off
        return Part([f"{name}: unreadable"])
    return part if part is not None else Part([f"{name}: none"])


def drop_next(parts):
    """Drop the next entry in the stated order; False when nothing may be dropped."""
    for rank in range(ADVISOR, ISSUE_OWNER + 1):
        for part in parts:
            for index, entry in enumerate(part.entries):
                if entry.rank == rank and not entry.keep:
                    del part.entries[index]
                    part.omitted += 1
                    return True
    return False


def build(env, *, kind, number, reason, focus):
    """FOCUS followed by the episode block of the stop on KIND NUMBER. Never raises."""
    try:
        return _build(env, kind, number, reason, focus)
    except Exception:
        return focus


def _build(env, kind, number, reason, focus):
    if not getattr(env.repo, "advisor", True):
        return focus   # advise returns before it sends anything: no reads
    room = int(advisor.settings(session.resolve(env)).snapshot_chars) - len(focus) - SLACK - len("\n\n")
    stop = stop_part(reason)
    if room < MIN_ROOM:
        return f"{focus}\n\n{HEADING}\n{stop.render()}\n{NO_ROOM}"
    pr, ci, issue, pr_part, issue_part, spec_part = None, None, "", None, None, None
    # The PR is read first: a PR task takes its issue from the PR's link.
    pr_failed = False
    issue = str(number) if kind == "issue" else ""
    try:
        pr = str(number) if kind == "pr" else pr_number(env, kind, number)
        if pr is not None:
            pr_part, ci, linked = pr_parts(env, pr)
            issue = issue or linked
    except Exception:
        pr_failed = True
    issue_failed = kind == "pr" and pr_failed
    if issue and not issue_failed:
        try:
            issue_part, spec_part = issue_parts(env, issue)
        except Exception:
            issue_failed = True
    parts = [stop,
             Part(["Issue: unreadable"]) if issue_failed else issue_part or Part(["Issue: none"]),
             spec_part or Part([f"Spec rounds: {'unreadable' if issue_failed else 'none'}"]),
             Part(["Pull request: unreadable"]) if pr_failed else pr_part or Part(["Pull request: none"]),
             Part(["CI: unreadable"]) if pr_failed else ci or Part(["CI: none"]),
             attempt("Verify runs", lambda: verify_part(env, pr, issue)),
             attempt("Earlier advisor records", lambda: advisor_part(env, kind, number))]

    def block():
        return HEADING + "\n" + "\n".join(part.render() for part in parts)

    while len(block()) > room and drop_next(parts):
        pass
    return f"{focus}\n\n{block()}"
