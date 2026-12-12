"""PR/issue relation protocol shared by creation, fix, review and merge recovery."""
import argparse
import json
import re
import sys

from . import checks as checks_section, names
from .common import defang_markers

MARKER = re.compile(r"<!-- baton-task issue=(\d+) completion=(partial|complete) -->")
LINK = re.compile(r"(?im)^\s*(refs?|closes|fixes|resolves)\s+#(\d+)\s*$")
CLOSING = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+"
    r"(?:(?:[\w.-]+/[\w.-]+)?#|https://github\.com/[\w.-]+/[\w.-]+/issues/)(\d+)\b"
)
FIELD = re.compile(r"(?im)^Task completion:\s*(partial|complete)\s*$")
ADVANCED = re.compile(r"(?ims)^##\s+Acceptance advanced:?\s*$(.*?)(?=^##\s|\Z)")
NOT_RECHECKED = "Not re-checked after the fix run."


def relation(pr):
    body = pr.get("body") or ""
    markers = MARKER.findall(body)
    branch = names.BRANCH_RE.fullmatch(pr.get("headRefName", ""))
    if markers:
        if branch and any(n != branch[1] for n, _ in markers):
            raise ValueError("task marker disagrees with the cursor/ branch")
        if len(set(markers)) != 1:
            raise ValueError("conflicting task relation markers")
        return markers[0]
    # Existing cursor/ branches identify their issue even if the body cites others.
    issue = branch[1] if branch else ""
    links = LINK.findall(body)
    if not issue and links:
        issue = links[0][1]
    if not issue:
        return "", ""
    # Old runners prepended Closes even when the agent explicitly wrote Refs.
    # Honor that conservative, markerless partial intent so its description is repairable.
    return issue, completion_evidence(body, issue) or "partial"


def task_pr(body, branch):
    """Whether a PR with BODY on head branch BRANCH is tied to an issue through the task contract:
    a `baton-task` marker or an `agent/issue-N` style branch."""
    return bool(MARKER.search(body or "") or names.BRANCH_RE.fullmatch(branch or ""))


def partial_task(body, branch):
    """Whether BODY, on head branch BRANCH, is a partial task PR: tied to an issue through the task
    contract (a `baton-task` marker or an `agent/issue-N` style branch) with relation `partial`.
    An owner branch whose body only says `Refs #N` is no task PR."""
    if not task_pr(body, branch):
        return False
    try:
        return relation({"body": body, "headRefName": branch})[1] == "partial"
    except ValueError:
        return False


def creates_partial_task(live, intended, branch):
    """Whether publishing INTENDED over LIVE would turn a PR that is not a partial task PR into one."""
    return partial_task(intended, branch) and not partial_task(live, branch)


def completion_evidence(body, issue):
    """The completion a body's own Refs/Closes text states for ISSUE: "partial" for an explicit
    Refs, "complete" for a closing keyword, None when the body says nothing about it."""
    links = LINK.findall(body)
    if any(word.lower() in {"ref", "refs"} and n == issue for word, n in links):
        return "partial"
    if issue in CLOSING.findall(body):
        return "complete"
    return "partial" if any(n == issue for _, n in links) else None


def prepare(body, issue, required_completion=None):
    if not issue.isdigit() or int(issue) <= 0:
        raise ValueError("invalid issue number")
    # ADR 0045: agent and owner text is defanged before it is read. A copied runner header
    # is a standalone marker line and drops; a quoted marker stays as text and is no metadata.
    body = defang_markers(body)
    fields = FIELD.findall(body)
    if len(set(fields)) > 1:
        raise ValueError("conflicting task completion values")
    if len(re.findall(r"(?im)^Task completion:", body)) != len(fields):
        raise ValueError("Task completion must be partial or complete")
    completion = fields[0] if fields else None
    if completion is None:
        completion = completion_evidence(body, issue) or required_completion or "partial"
    if required_completion and completion != required_completion:
        raise ValueError("a body edit cannot change task completion; a fix needs a matching TASK: line")
    closing_issues = CLOSING.findall(body)
    if any(n != issue for n in closing_issues):
        raise ValueError("a task PR cannot close an unrelated issue")
    if completion == "partial" and closing_issues:
        raise ValueError("a partial PR cannot contain issue-closing keywords")
    body = FIELD.sub("", body)
    # Keep trailing spaces on the last line, which may be an owner's check.
    body = LINK.sub(lambda match: "" if match[2] == issue else match[0], body).lstrip().rstrip("\r\n")
    keyword = "Closes" if completion == "complete" else "Refs"
    return f"<!-- baton-task issue={issue} completion={completion} -->\n\n{keyword} #{issue}\n\n{body}\n"


def retarget(body, issue, completion):
    """Switch an existing task PR between partial and complete. Only the runner calls
    this, after a fixer agreed with a reviewer; the next review checks the result."""
    body = MARKER.sub("", body)
    body = FIELD.sub("", body)
    # The runner's own Refs/Closes line is rewritten; closing words in prose still fail.
    body = LINK.sub(lambda match: "" if match[2] == issue else match[0], body)
    return prepare(f"Task completion: {completion}\n\n{body}", issue)


def split_checks(reply):
    """A fix reply's last checks block, under either heading,, and the reply without it (#155).
    The block ends at the next heading or the TASK:/RESULT: lines."""
    lines = reply.replace("\r\n", "\n").split("\n")
    starts = [i for i, line in enumerate(lines) if checks_section.is_heading(line)]
    if not starts:
        return None, reply
    start = end = starts[-1]
    end += 1
    while end < len(lines) and not re.match(r"## |(RESULT|TASK): ", lines[end]):
        end += 1
    checks = "\n".join(lines[start + 1:end]).strip() or None
    return checks, "\n".join(lines[:start] + lines[end:])


def set_checks(body, checks):
    """Replace the body's checks sections with one canonical section holding the fixer's
    re-check of the whole PR. No answer reads as not re-checked, which the merge gate hands off."""
    checks = re.sub(r"<!-- baton-.*?-->", "", checks or "", flags=re.S).strip() or NOT_RECHECKED
    return checks_section.set_checks(body, checks)


def preflight(pr):
    """Raise ValueError when the live PR must not merge: a partial slice that advances
    no acceptance item, or that GitHub would still read as closing its issue."""
    _, completion = relation(pr)
    if completion != "partial":
        return
    # A partial slice must finish at least one acceptance item of its issue, or the
    # chain can merge dormant pieces forever (#484).
    advanced = ADVANCED.search(pr.get("body") or "")
    items = advanced[1].strip() if advanced else ""
    if not items or re.fullmatch(r"(?i)none\.?", items):
        raise ValueError("partial PR body has no `## Acceptance advanced` item; a slice must meet at least one acceptance item of its issue")
    if CLOSING.search(pr.get("body") or ""):
        raise ValueError("partial PR body contains closing keywords (negation does not disable them); use neutral wording")
    for commit in pr.get("commits", []):
        message = commit.get("messageHeadline", "") + "\n" + commit.get("messageBody", "")
        if CLOSING.search(message):
            raise ValueError("partial PR commit contains closing keywords; resolve before merging")
    if pr.get("closingIssuesReferences"):
        raise ValueError("partial PR still has GitHub closing references; unlink them before merging")


def route(pr, owner):
    """How a PR may be reviewed: "agent" (the owner's PR on an agent branch), "owner" (the owner's
    own branch) or "reject". Only open, non-draft PRs from this repository qualify."""
    branch = pr.get("headRefName", "")
    login = (pr.get("author") or {}).get("login", "")
    if (pr.get("state") == "OPEN" and not pr.get("isDraft")
            and not pr.get("isCrossRepository") and branch != "main"
            and login == owner):
        if names.issue_of(branch):
            return "agent"
        if not names.is_agent_prefix(branch):
            return "owner"
    return "reject"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "retarget", "relation", "relations", "describe", "preflight",
                                                       "split-checks", "set-checks"])
    parser.add_argument("issue_or_owner", nargs="?")
    parser.add_argument("--completion", choices=["partial", "complete"])
    args = parser.parse_args()
    raw = sys.stdin.read()
    if args.command == "prepare":
        print(prepare(raw, args.issue_or_owner or "", args.completion), end="")
        return
    if args.command == "retarget":
        if not args.completion:
            raise ValueError("retarget needs --completion")
        print(retarget(raw, args.issue_or_owner or "", args.completion), end="")
        return
    if args.command == "split-checks":
        checks, reply = split_checks(raw)
        print(json.dumps({"checks": checks, "reply": reply}))
        return
    data = json.loads(raw)
    if args.command == "set-checks":
        print(set_checks(data["body"], data.get("checks")), end="")
        return
    if args.command == "preflight":
        preflight(data)
    elif args.command == "relations":
        for pr in data:
            issue, completion = relation(pr)
            print(pr["number"], issue or "-", completion or "-")
    elif args.command == "relation":
        issue, completion = relation(data)
        print(issue or "-", completion or "-")
    else:
        issue, completion = relation(data)
        print(data.get("headRefName", "") or "-", route(data, args.issue_or_owner),
              issue or "-", completion or "-")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
