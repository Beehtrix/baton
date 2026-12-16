"""The verification queue after a merge (ADR 0031, decisions 2 and 3): a PR merged with checks
the owner still has to look at records them before its ctx is removed, and `file` opens the one
`needs-verify` issue for them after the merge. The issue number goes into the record only after
the create succeeded, so a replay creates nothing twice and a failed create is retried
(docs/research/prior-art-recovery-and-execution.md §1, idempotency key = the PR number)."""
import json
import os
import re
import sys
import time
from pathlib import Path

from . import advisor as advisor_log, check_verdicts, design_findings, eligibility, notify, pr as pr_helpers

LABEL = "needs-verify"
ADVISOR_LABEL = "advisor-decision"
OVERTURNED_LABEL = "advisor-overturned"
ISSUE_URL = re.compile(r"/issues/(\d+)\s*$")


def path(state_dir, pr):
    return Path(str(state_dir), f"needs-verify-pr-{pr}.json")


def entries(listed, left, comment, design):
    """What the merge queues: each check of LEFT (not verified, or held by an open design finding)
    with the reviewer's reason and the findings on it, and the open findings no current check
    carries."""
    reasons = check_verdicts.reasons(comment, len(listed))
    queued = [{"check": check, "reason": reasons[n],
               "findings": [item["id"] for item in design if check in item["checks"]]}
              for n, check in enumerate(listed) if check in left]
    orphans = [item for item in design if any(check not in listed for check in item["checks"])]
    return queued, orphans


def finding_record(item):
    disagree = item.get("disagree") or {}
    return {"id": item["id"], "text": item["text"], "checks": list(item["checks"]),
            "answer": design_findings.answer_text(item).strip(),
            "reviewer": disagree.get("reviewer", ""), "fixer": disagree.get("fixer", "")}


def is_choice(record):
    """An advisor decision at a stop (the hand-off rule, not an observe-only profile such as intake) whose executed action is not the hand-off: the task continued on it. A
    decision with a failure and no executed action, or one that handed off, is no choice."""
    return (record.get("kind") == "decision" and bool(record.get("decision_id"))
            and record.get("rule", advisor_log.HANDOFF) == advisor_log.HANDOFF
            and record.get("executed") not in (None, "", advisor_log.HANDOFF))


def decision_record(record):
    """What a needs-verify record keeps of one choice decision (ADR 0032, decision 5)."""
    repo, item = record.get("repo") or "", str(record.get("item") or "")
    page = "pull" if record.get("task_kind") == "pr" else "issues"
    return {"decision_id": record["decision_id"], "ts": record.get("ts"), "repo": repo, "item": item,
            "task_kind": record.get("task_kind") or "", "point": record.get("point") or "",
            "stage": record.get("stage") or "", "actions": list(record.get("actions") or ()),
            "executed": record["executed"], "advised": record.get("advised") or "",
            "reason": record.get("reason") or "", "url": f"https://github.com/{repo}/{page}/{item}"}


def choices(records, repo, *, pr, issue):
    """The choice decisions of PR and of its linked ISSUE in REPO's records, once per decision_id."""
    tasks = {("pr", str(pr)), ("issue", str(issue or ""))}
    found = {}
    for item in records:
        if (is_choice(item) and item.get("repo") == repo and (item.get("task_kind"), str(item.get("item"))) in tasks):
            found.setdefault(item["decision_id"], decision_record(item))
    return sorted(found.values(), key=lambda d: d["ts"] or 0)


def record(state_dir, pr, *, title, url, issue, queued, design, shots, advisor=()):
    """Write the record (atomically) for a merged PR with at least one queued item or advisor choice."""
    ids = {fid for item in queued for fid in item["findings"]}
    found = [finding_record(item) for item in design if item["id"] in ids or
             not set(item["checks"]) <= {q["check"] for q in queued}]
    data = {"pr": str(pr), "title": title, "url": url, "issue": str(issue or ""), "checks": queued,
            "findings": found, "advisor": list(advisor), "shots": list(shots), "needs_verify_issue": None}
    write(path(state_dir, pr), data)
    return data


def write(target, data):
    temp = Path(f"{target}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    temp.replace(target)


def empty(data):
    """A record with nothing to file."""
    return not data.get("checks") and not data.get("findings") and not data.get("advisor")


def decision_lines(item):
    stage = f" ({item['stage']})" if item["stage"] else ""
    choice = item["executed"] + (f" (advised: {item['advised']})" if item["advised"] not in ("", item["executed"]) else "")
    return [f"### {item['point']}{stage}", "",
            f"- Question: {item['point']}{stage}", f"- Options: {', '.join(item['actions'])}",
            f"- Choice: {choice}", f"- Why: {item['reason']}", f"- Stop: {item['url']}",
            f"- Decision: {item['decision_id']} at {item['ts']}", ""]


def finding_lines(item):
    line = f"- {item['id']}: {item['text']}"
    if item["reviewer"] or item["fixer"]:
        line += f"\n  - reviewer: {item['reviewer']}\n  - fixer: {item['fixer']}"
    elif item["answer"]:
        line += f" {item['answer']}"
    return line


def render(data):
    pr, src = data["pr"], data["issue"]
    decisions = data.get("advisor") or []
    only_decisions = bool(decisions) and not data["checks"] and not data["findings"]
    lines = [f"PR #{pr} merged " + ("after advisor decisions the owner may overturn" if only_decisions
                                    else "with checks only a person can settle") + f": {data['url']}"]
    if src:
        lines.append(f"Source issue: #{src}")
    if not only_decisions:
        lines += ["", "## Checks to verify", ""]
    by_id = {item["id"]: item for item in data["findings"]}
    for item in data["checks"]:
        lines.append(f"- {item['check']}" + (f" — {item['reason']}" if item["reason"] else ""))
        lines += [("  " + finding_lines(by_id[fid]).replace("\n", "\n  ")) for fid in item["findings"] if fid in by_id]
    carried = {fid for item in data["checks"] for fid in item["findings"]}
    loose = [item for item in data["findings"] if item["id"] not in carried]
    if loose:
        lines += ["", "## Open design findings", ""] + [finding_lines(item) for item in loose]
    if decisions:
        lines += ["", "## Advisor decisions", "", f"Apply `{OVERTURNED_LABEL}` to this issue to mark its recorded decisions as overturned.", ""]
        for item in decisions:
            lines += decision_lines(item)
    if data["shots"]:
        lines += ["", "## Screenshots", "", "Sent on Telegram (GitHub cannot attach files to an issue): "
                  + ", ".join(data["shots"])]
    lines += ["", "Close this issue when the checks are settled, or open a new issue for what is wrong."]
    return "\n".join(lines) + "\n"


def existing(repo, pr, *, backoff=pr_helpers.BACKOFF):
    """The row (number, labels) of an open or closed `Verify #PR:` issue labelled needs-verify; None
    when there is none, False when the lookup failed."""
    found = pr_helpers.gh("issue", "list", "-R", repo, "--state", "all", "--label", LABEL,
                          "--limit", "200", "--json", "number,title,labels", **pr_helpers.retry(backoff))
    if found.returncode != 0:
        return False
    try:
        rows = json.loads(found.stdout or "[]")
    except ValueError:
        return False
    for row in rows:
        if str(row.get("title", "")).startswith(f"Verify #{pr}:"):
            return row
    return None


def settled(state_dir, pr):
    """True when the PR has no record, or its record has an issue or nothing to file."""
    try:
        data = json.loads(path(state_dir, pr).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except ValueError:
        return False
    return bool(data.get("needs_verify_issue") or empty(data))


def file(state_dir, repo, pr, *, backoff=pr_helpers.BACKOFF):
    """File the issue once. True when the PR has nothing (left) to file; False when a retry is due."""
    target = path(state_dir, pr)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except ValueError:
        notify.log(f"PR #{pr}: needs-verify record unreadable")
        return False
    if data.get("needs_verify_issue") or empty(data):
        return True
    advisor_labels = [ADVISOR_LABEL] if data.get("advisor") else []
    row = existing(repo, pr, **pr_helpers.retry(backoff))
    if row is False:
        notify.log(f"PR #{pr}: needs-verify lookup failed; retried on the next replay")
        return False
    if row is None:
        if advisor_labels:   # so the owner can apply it to a decision; "already exists" is fine
            pr_helpers.gh("label", "create", OVERTURNED_LABEL, "-R", repo)
        result, _ = pr_helpers.create_issue(repo, title=f"Verify #{pr}: {data['title']}", labels=[LABEL, *advisor_labels],
                                            body=render(data), context=f"PR #{pr}", **pr_helpers.retry(backoff))
        match = ISSUE_URL.search(result.stdout or "") if result.returncode == 0 else None
        if not match:
            notify.log(f"PR #{pr}: needs-verify issue not created{pr_helpers.why(result)}; retried on the next replay")
            return False
        found = int(match.group(1))
    else:   # a replay after a create whose state write was lost: the decisions are already in its body
        found = row["number"]
        names = [item.get("name") if isinstance(item, dict) else item for item in row.get("labels") or ()]
        if advisor_labels and ADVISOR_LABEL not in names:
            edited = pr_helpers.gh("issue", "edit", str(found), "-R", repo, "--add-label", ADVISOR_LABEL,
                                   **pr_helpers.retry(backoff))
            if edited.returncode != 0:
                notify.log(f"PR #{pr}: advisor-decision label not added{pr_helpers.why(edited)}; retried on the next replay")
                return False
    data["needs_verify_issue"] = found
    data["filed_at"] = int(time.time())
    write(target, data)
    return True


def list_command(repo, now=None, out=None, err=None):
    """`python -m baton [--repo OWNER/NAME] verify-queue` (ADR 0032, decision 7): one row per open
    needs-verify issue, oldest first. Read-only; exit 0 for an empty queue, 1 for a nonempty one, 2
    when the queue cannot be read completely (nothing is printed then)."""
    out, err = out or sys.stdout, err or sys.stderr
    now = time.time() if now is None else now
    rows = eligibility.list_verify_queue(lambda *args: eligibility.default_gh_json(*args, quiet=True), repo.gh_repo)
    if rows is None:
        print(f"verify-queue: the open needs-verify issues of {repo.gh_repo} could not be read completely", file=err)
        return 2
    for row in rows:
        days = int(max(0, now - row.created) // 86400)
        print(f"#{row.number}\t{row.title}\t{days}d\t{row.url}", file=out)
    return 1 if rows else 0
