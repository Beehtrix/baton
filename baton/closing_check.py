"""The closing check of a parent whose sub-issues are all closed (#483, ADR 0021).

A read-only `spec_reviewer` run on the `spec_review` route at the light tier, in a detached worktree at
`origin/main` (no branch, no commits, nothing pushed). It reads the parent and each sub-issue's result
and closing PRs, and ends with one verdict. Every read must succeed before a vendor is launched: the
check never runs on partial evidence (a failed read defers, 75).

A close verdict posts one `baton-closing-summary` comment, then closes the parent with the marker's
reason. `SPEC: handoff`, `SPEC: sub-issue` (the pipeline never splits, ADR 0043) and a reply without a
valid verdict go through `handoff.perform()` with `closing_check_handoff`."""
import json
import re

from . import dispatch, eligibility, git_retry, handoff as owner_handoff, notify, pr as pr_helpers, prompts, review
from .common import (MARKER_VENDOR, MODEL_FIELD, Deferred, bot_login_of, defang_markers, defang_value, last_line,
                     model_suffix, runner_authored)

GITHUB = "github"    # the "vendor" of a deferral caused by an unreadable read
WORKTREE = "closing-{issue}"
REASONS = {"SPEC: close completed": "completed", "SPEC: close not_planned": "not_planned"}
MARKER = "<!-- baton-closing-summary parent={issue} reason={reason} by={vendor}{model} -->"
MARKER_RE = re.compile(rf"<!-- baton-closing-summary parent=(\d+) reason=(completed|not_planned)(?: by={MARKER_VENDOR}{MODEL_FIELD})? -->")
CLOSING_PRS = """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      closedByPullRequestsReferences(first: 100, after: $endCursor) {
        nodes { number title url merged repository { nameWithOwner } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def well_formed(data):
    """Whether DATA has every field review.issue_context_from() consumes, well formed: a string `title`
    and `body` (an empty body is fine), a list `comments` of objects with a string `body` and an
    `author` that is null or an object whose `login` is a string or null."""
    if not isinstance(data, dict) or not isinstance(data.get("title"), str) or not isinstance(data.get("body"), str) \
            or not isinstance(data.get("comments"), list):
        return False
    for comment in data["comments"]:
        if not isinstance(comment, dict) or not isinstance(comment.get("body"), str):
            return False
        author = comment.get("author")
        if author is not None and (not isinstance(author, dict)
                                   or not (author.get("login") is None or isinstance(author["login"], str))):
            return False
    return True


def parent_context(env, issue):
    """The parent's title, body and trusted comments as the reviewers read them (external comments are
    left out), or None when the read failed or is malformed. Unlike review.issue_context(), a failed
    read is never an empty context."""
    result = pr_helpers.gh("issue", "view", str(issue), "-R", env.repo.gh_repo, "--json", "title,body,comments")
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except (TypeError, ValueError):
        return None
    if not well_formed(data):
        return None
    return review.issue_context(env, issue, data)


def closing_prs(repo, number):
    """The pull requests that closed ISSUE (REPO's issue NUMBER) as [{"number", "title", "url", "repo",
    "merged"}], every page followed, or None when any page fails, carries a GraphQL error, lacks the
    issue, or says there is another page without a cursor."""
    return read_closing_prs(repo, number)[0]


def read_closing_prs(repo, number):
    """(prs, transient): closing_prs() with whether a failed read is a `gh` failure worth retrying;
    a malformed answer is not."""
    owner, name = repo.split("/", 1)
    found, cursor = [], None
    while True:
        args = ["api", "graphql", "-f", f"query={CLOSING_PRS}", "-f", f"owner={owner}", "-f", f"name={name}",
                "-F", f"number={number}"]
        result = pr_helpers.gh(*args, *(["-f", f"endCursor={cursor}"] if cursor else []))
        if result.returncode != 0:
            return None, pr_helpers.transient(result)
        try:
            page = json.loads(result.stdout)
            if not isinstance(page, dict) or page.get("errors"):
                return None, False
            refs = page["data"]["repository"]["issue"]["closedByPullRequestsReferences"]
            nodes, info = refs["nodes"], refs["pageInfo"]
            if not isinstance(nodes, list) or not isinstance(info["hasNextPage"], bool):
                return None, False
            for node in nodes:
                found.append({"number": node["number"], "title": str(node["title"]), "url": str(node["url"]),
                              "repo": node["repository"]["nameWithOwner"], "merged": node.get("merged") is True})
        except (KeyError, TypeError, ValueError):
            return None, False
        if not info["hasNextPage"]:
            return found, False
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            return None, False


def evidence(gh_json, repo, issue):
    """The parent's closed sub-issues with their closing PRs, or None when any read is incomplete."""
    read = eligibility.read_sub_issues(gh_json, repo, issue)
    if read is None or read.open or not read.closed:
        return None
    rows = []
    for sub in read.closed:
        prs = closing_prs(sub["repo"], sub["number"])
        if prs is None:
            return None
        rows.append({**sub, "prs": prs})
    return rows


def pr_items(prs):
    """The closing PRs as `repo#N "title" url` items."""
    return [f'{pr["repo"]}#{pr["number"]} "{pr["title"]}" {pr["url"]}' for pr in prs]


def cell(text):
    """TEXT as one Markdown table cell: markers defanged, backslashes and pipes escaped, one line."""
    return " ".join(defang_value(str(text)).replace("\\", "\\\\").replace("|", "\\|").split())


def render_evidence(rows):
    lines = []
    for row in rows:
        closed_by = "; ".join(pr_items(row["prs"])) or "none"
        lines.append(f'- {row["repo"]}#{row["number"]} "{row["title"]}": state_reason={row["state_reason"]}; '
                     f"closing PRs: {closed_by}")
    return "\n".join(lines)


def remove_worktree(repo_dir, wt):
    return git_retry.run(["git", "-C", str(repo_dir), "worktree", "remove", "--force", str(wt)]).returncode == 0


def handoff(tick, issue, why):
    """The owner takes over the parent: ready-for-human, agent-wip removed."""
    url = f"https://github.com/{tick.gh_repo}/issues/{issue}"
    return owner_handoff.perform(
        tick.env, "closing_check_handoff", kind="issue", number=issue, remove=("agent-wip",),
        title=f"#{issue}: closing check needs you", text=f"{why} {url}", hooks=tick.hooks(issue),
        item=issue, episode=issue)


def runner_logins(env):
    """(is_runner, ok): is_runner tells whether a comment author is the runner. With an App configured the
    runner is the owner (pre-cutover summaries) or the bot login (ADR 0047), no `gh api user` call; with
    none it is the login `gh api user` reports. Every comparison ignores case. ok is False when the legacy
    login cannot be read."""
    bot = bot_login_of(env)
    if bot:
        owner, bot = env.owner.casefold(), bot.casefold()
        return (lambda author: runner_authored(author.casefold(), owner, bot)), True
    result = pr_helpers.gh("api", "user")
    try:
        login = json.loads(result.stdout)["login"] if result.returncode == 0 else None
    except (KeyError, TypeError, ValueError):
        login = None
    if not isinstance(login, str) or not login:
        return None, False
    return (lambda author: author.casefold() == login.casefold()), True


def counting_reasons(env, repo, issue):
    """The close reasons of the `baton-closing-summary` markers that count for ISSUE: in a comment by the
    runner (see runner_logins) created after the parent's latest `closed` event.
    None when the runner's login, the events or the comments cannot be read completely, or when a field that
    settles authorship or order (a `closed` event's id and time, a comment's author, time and body) is
    missing or malformed."""
    is_runner, ok = runner_logins(env)
    events = review.read_rows(repo, "issues", issue, "events")
    comments = review.read_rows(repo, "issues", issue, "comments")
    if not ok or events is None or comments is None:
        return None
    if any(e.get("event") == "closed" and (type(e.get("id")) is not int or not isinstance(e.get("created_at"), str))
           for e in events):
        return None
    closed_at = (eligibility.latest_closed(events) or {}).get("created_at", "")
    reasons = set()
    for comment in comments:
        user, created, body = comment.get("user"), comment.get("created_at"), comment.get("body")
        if not isinstance(user, dict) or not isinstance(user.get("login"), str) \
                or not isinstance(created, str) or not isinstance(body, str):
            return None
        if not is_runner(user["login"]) or created <= closed_at:
            continue
        reasons.update(reason for number, reason in MARKER_RE.findall(body) if number == str(issue))
    return reasons


def summary_comment(issue, reason, reply, rows, vendor, model):
    """The comment the runner posts: the agent's summary and the sub-issue table, both defanged, then the
    runner's own marker naming the run that wrote the summary."""
    table = ["| Sub-issue | Title | state_reason | Closing PRs |", "| --- | --- | --- | --- |"]
    for row in rows:
        prs = cell("; ".join(pr_items(row["prs"]))) if row["prs"] else "none"
        table.append(f'| {cell(row["repo"])}#{row["number"]} | {cell(row["title"])} | {cell(row["state_reason"])} | {prs} |')
    return f"{defang_markers(reply)}\n\n" + "\n".join(table) + "\n\n" + MARKER.format(issue=issue, reason=reason, vendor=vendor, model=model_suffix(model))


def confirmed_closed(tick, issue, reason):
    data = tick.gh_json("api", f"repos/{tick.gh_repo}/issues/{issue}")
    return isinstance(data, dict) and data.get("state") == "closed" and data.get("state_reason") == reason


def close(tick, issue, outcome, reply, rows, vendor, model):
    """Act on a close verdict: the summary once, then the close, then the labels. Returns the owner's
    handoff text when the verdict cannot be acted on, else None; Deferred when a read is incomplete."""
    reason = REASONS[outcome]
    if reason == "completed" and not any(row["state_reason"] == "completed" for row in rows):
        return "No sub-issue was closed as `completed`, so the parent cannot be closed as completed."
    reasons = counting_reasons(tick.env, tick.gh_repo, issue)
    if reasons is None:
        raise Deferred(GITHUB, f"#{issue}: its closing summary and close events cannot be read")
    if not reasons:
        # Sent once: the shared wrapper's resend, after its own lookup misses a landed comment, would post a
        # second summary, so a lost response is settled by the paginated read-back below.
        pr_helpers.gh("issue", "comment", issue, "-R", tick.gh_repo, "--body", summary_comment(issue, reason, reply, rows, vendor, model),
                      repeat=lambda result: False)
        reasons = counting_reasons(tick.env, tick.gh_repo, issue)
        if not reasons:
            raise Deferred(GITHUB, f"#{issue}: the closing summary is not visible yet")
    if reasons != {reason}:
        return (f"The closing check answered `{outcome}`, but the closing summary already posted names "
                f"{', '.join(sorted(reasons))}: close it by hand if you agree.\n\n{reply}")
    pr_helpers.gh("api", "-X", "PATCH", f"repos/{tick.gh_repo}/issues/{issue}", "-f", "state=closed",
                  "-f", f"state_reason={reason}")   # a lost response is settled by reading the issue back
    if confirmed_closed(tick, issue, reason):
        pr_helpers.remove_labels(tick.gh_repo, issue, "ready-for-agent", "agent-wip")
    else:
        notify.log(f"#{issue}: the close was not confirmed; the next tick retries it")
        pr_helpers.remove_labels(tick.gh_repo, issue, "agent-wip")
    return None


def ends_with(reply, outcome):
    """Whether the last non-blank line of REPLY is exactly the verdict OUTCOME."""
    return bool(outcome) and last_line(reply) == outcome


def run(tick, issue):
    """The closing check of the parent ISSUE (a string or number); the item's exit code: 80 when it ended,
    75 when a read failed or the vendor deferred (Deferred, nothing posted, retried next tick)."""
    issue = str(issue)
    tick.active["issue"] = issue
    env = tick.env.with_runtime(issue=issue, tiers={**tick.env.runtime.tiers, "spec_review": "light"})
    parent = parent_context(env, issue)
    if parent is None:
        raise Deferred(GITHUB, f"#{issue}: the parent's title, body and comments cannot be read")
    rows = evidence(tick.gh_json, tick.gh_repo, issue)
    if rows is None:
        raise Deferred(GITHUB, f"#{issue}: its sub-issues and their closing PRs cannot be read completely")
    vendor = tick.pick_vendor("spec_reviewer", "contrib", tick.all_vendors(), issue=issue, env=env)
    wt = tick.wt_root / WORKTREE.format(issue=issue)
    if git_retry.run(["git", "-C", str(tick.repo_dir), "worktree", "add", "-q", "--detach", str(wt),
                      "origin/main"]).returncode != 0:
        raise Deferred(GITHUB, f"#{issue}: the closing-check worktree cannot be created")
    try:
        prompt = prompts.render(tick.self_dir / "closing-check-prompt.md",
                                [("VENDOR", vendor), ("ISSUE", issue), ("GH_REPO", tick.gh_repo),
                                 ("PARENT", parent), ("EVIDENCE", render_evidence(rows))], env=env)
        out = dispatch.dispatch(vendor, "spec_review", prompt, f"closing-check-{issue}", str(wt),
                                str(tick.self_dir / "review-settings.json"), "", env, tick.hooks(issue))
    finally:
        remove_worktree(tick.repo_dir, wt)
    if out["rc"] == 75:
        raise Deferred(vendor, out["defer"])
    outcome, reply = out["outcome"], defang_markers(out["reply"] or "").strip()
    if out["rc"] != 0 and not out.get("no_verdict"):   # a CLI failure keeps the existing run-failure handling
        owner_handoff.perform(
            tick.env, "spec_review_run_failed", kind="issue", number=issue, remove=("agent-wip",),
            title=f"#{issue}: closing check failed", text=f"{vendor}'s closing check failed: {outcome}",
            hooks=tick.hooks(issue), item=issue, episode=issue)
        return 80
    if outcome in REASONS and not ends_with(reply, outcome):
        outcome = f"{outcome} (not the end of the reply)"   # an adapter may find a verdict inside prose
    if outcome in REASONS:
        notify.log(f"#{issue}: closing check verdict: {outcome}")
        why = close(tick, issue, outcome, reply, rows, vendor, out.get("model"))
        if why is None:
            return 80
    elif outcome == "SPEC: handoff":
        why = f"The closing check could not decide.\n\n{reply}"
    else:
        why = f"The closing check ended without a valid verdict (`{outcome}`).\n\n{reply}"
    handoff(tick, issue, why)
    return 80
