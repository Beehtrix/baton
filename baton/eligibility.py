"""Read-only issue eligibility shared by the serve supervisor and the tick child (#291, ADR 0012).

The supervisor lists candidates and in-flight work; the child re-checks before it starts anything
and alone runs the writes, vendor probes and work locks.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
import re
import time
from typing import NamedTuple

from . import checkpoint, handoff, inherit, names

CALL_LIMIT = 20          # seconds per GitHub call
PASS_BUDGET = 60         # seconds for one listing pass
HOUR = 3600
NO_PARENT = object()   # a confirmed /parent 404, distinct from an unreadable response

SPEC_PENDING = (
    "spec_comments_read_failed", "spec_decisions_read_failed", "spec_adr_tracking_read_failed",
    "spec_pending_adr_read_failed",
    *handoff.SPEC_WRITE_POSTS, *handoff.ISSUE_PUSHES, handoff.SPEC_ADR_MERGE,
)
# Held PR writes: a PR with one of these is never preempted.
HELD_PR = (*handoff.COMMENT_POSTS, handoff.FIX_PUSH, *handoff.FIX_META_WRITES)
NEVER = -1               # the rank of in-flight work that is never preempted; ahead of P0


@dataclass
class Candidate:
    number: int
    priority: int
    parent: int | None = None    # the parent whose authorization an inherited child runs on
    closing: bool = False        # a parent with every sub-issue closed: it gets the closing check, not spec/dev


class InFlight(NamedTuple):
    """One item of work already in progress (ADR 0012, "Waiting steps yield to higher priority")."""
    kind: str            # "pr", "spec" (an issue number) or "opening" (an issue number)
    number: str
    issue: str           # the linked issue of a preemptible item, else ""
    rank: int | None     # NEVER, 0 to 4, or None when the issue's labels cannot be read


@dataclass
class RepoListing:
    name: str
    in_flight: bool = False
    candidates: list[Candidate] = field(default_factory=list)
    failed: bool = False
    rank: int = NEVER    # the best rank of the items
    waiting: str = ""    # the issue behind that rank
    items: list[InFlight] = field(default_factory=list)
    reason: str = ""     # for runner.log, set when list_repository itself failed: ` (exception TypeName)`


def open_blockers(item):
    """The open issues that block ITEM, from GitHub's issue dependencies (`blockedBy`, #70)."""
    blocked = item.get("blockedBy") or {}
    nodes = blocked.get("nodes") or []
    found = [n.get("number") for n in nodes if (n.get("state") or "").upper() != "CLOSED"]
    if (blocked.get("totalCount") or 0) > len(nodes):
        found.append("?")
    return found


def priority_of(labels):
    """The rank of an issue with these label names (ADR 0010): 0 for P0 to 3 for P3, the highest of
    several, and 4 (after P3) without one."""
    return min((int(name[1]) for name in labels if re.fullmatch(r"[Pp][0-3]", name)), default=4)


def owner_ready(gh_json, repo, issue, owner, *, cache=None, updated_at=None, after_close=False):
    """Whether the owner's latest ready-for-agent label event authorizes ISSUE. AFTER_CLOSE (a closing
    check, ADR 0021) also needs that event newer than the issue's latest `closed` event, so a reopened
    parent waits for a fresh label. CACHE keeps only answers read from a whole history: an unreadable
    one is asked again."""
    key = (repo, str(issue), updated_at, after_close)
    if cache is not None and key in cache:
        return cache[key]
    pages = gh_json("api", f"repos/{repo}/issues/{issue}/events?per_page=100", "--paginate", "--slurp")
    ready = False
    readable, latest = latest_label_event(pages, "ready-for-agent")
    if readable:
        closed = max((latest_closed(page) or {}).get("id", 0) for page in pages) if pages else 0
        ready = bool(latest and latest["event"] == "labeled" and (not after_close or latest["id"] > closed)
                     and ((latest.get("actor") or {}).get("login") or "").casefold() == owner.casefold())
        if cache is not None:
            cache[key] = ready
    return ready


def latest_label_event(pages, label, actor=None):
    """(readable, event): the `labeled`/`unlabeled` event of LABEL with the highest id in the --slurp
    PAGES of an issue timeline, from ACTOR's events only when given (else any actor's); event is None
    without one. readable is False when PAGES is not a list of pages of event objects with int ids."""
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        return False, None
    latest = None
    for event in (event for page in pages for event in page):
        if not isinstance(event, dict):
            return False, None
        if event.get("event") not in ("labeled", "unlabeled"):
            continue
        details = event.get("label")
        if not isinstance(details, dict) or not isinstance(details.get("name"), str):
            return False, None
        if details["name"] != label:
            continue
        author = event.get("actor")
        login = author.get("login", "") if isinstance(author, dict) else ""
        if (type(event.get("id")) is not int or (author is not None and not isinstance(author, dict))
                or not isinstance(login, str)):
            return False, None
        if actor is not None and login.casefold() != actor.casefold():
            continue
        if latest is None or event["id"] > latest["id"]:
            latest = event
    return True, latest


def latest_closed(events):
    """The `closed` event of EVENTS (event objects) with the highest id, or None: the one both the
    authorization after a close and the closing summary's cutoff go by."""
    return max((e for e in events if e.get("event") == "closed" and type(e.get("id")) is int),
               key=lambda e: e["id"], default=None)


def pending_specs(state: Path):
    """{issue: reason} of the saved spec reads, comment posts and issue-scoped pushes."""
    found = {}
    for reason in SPEC_PENDING:
        for prefix in ("waiting", "retry"):
            for path in state.glob(f"handoff-{prefix}-*-{reason}.json"):
                issue = path.name.removeprefix(f"handoff-{prefix}-").removesuffix(f"-{reason}.json")
                if issue.isdecimal():
                    found[issue] = reason
    return found


def slot_markers(state: Path, unreadable=None):
    """{PR number: "vendor reason"} of the PRs that lend their slots. UNREADABLE gets each marker
    that cannot be read: only the child, which writes the state, removes it."""
    found = {}
    for path in state.glob("slot-deferred-*"):
        try:
            data = json.loads(path.read_text())
            found[path.name.removeprefix("slot-deferred-")] = f"{data['vendor']} {data['reason']}"
        except (OSError, ValueError, KeyError, TypeError):
            if unreadable:
                unreadable(path)
    return found


def with_owner_issues(prs):
    """Issues whose PR waits for the owner (ready-for-human)."""
    return {names.issue_of(p["headRefName"]) for p in prs
            if any(label.get("name") == "ready-for-human" for label in p.get("labels") or [])}


class Slots(NamedTuple):
    pending: list    # agent-wip issues that hold a max_pending_prs slot
    deferred: set    # of those, the ones whose PR lends its slot
    held: dict       # pending issue -> its PR number
    markers: dict    # slot_markers()


def counted_wip(prs, wip_numbers, markers, with_owner=None):
    """The max_pending_prs count: agent-wip issues with an open PR that does not wait for the owner."""
    with_owner = with_owner_issues(prs) if with_owner is None else with_owner
    branches = {p["headRefName"] for p in prs}
    pending = [n for n in wip_numbers if n not in with_owner and branches.intersection(names.branches(n))]
    pr_of = {names.issue_of(p["headRefName"]): str(p.get("number", "")) for p in prs
             if names.issue_of(p["headRefName"]) not in with_owner}
    held = {n: pr_of.get(n) for n in pending}
    deferred = {n for n, pr in held.items() if pr and pr in markers}
    return Slots(pending, deferred, held, markers)


def cap_allows(priority, pending, deferred, cap):
    """Whether a new issue of PRIORITY may start under the pending-PR cap (P0 always)."""
    if priority == 0:
        return True
    return len(pending) - len(deferred) < cap and len(pending) < cap + 1


HOLD_LABELS = ("ready-for-human", "needs-info", "agent-wip", "needs-verify", "decision", "owner-action")


class SubIssues(NamedTuple):
    open: list      # numbers of the open ones in the repository, None for an open one elsewhere
    closed: list    # {"number", "state_reason", "repo", "title"} of the closed ones
    nested: set     # the open ones GitHub reports sub-issues of their own for; only wording a log line


def read_sub_issues(gh_json, repo, parent):
    """PARENT's native sub-issues from one paginated read, or None when they cannot be read. An open
    sub-issue in another repository is a None entry of `open`: it holds the parent but is never walked."""
    pages = gh_json("api", f"repos/{repo}/issues/{parent}/sub_issues?per_page=100", "--paginate", "--slurp")
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        return None
    found = SubIssues([], [], set())
    for item in (item for page in pages for item in page):
        if not isinstance(item, dict) or type(item.get("number")) is not int \
                or item.get("state") not in ("open", "closed"):
            return None
        url = item.get("repository_url")
        here = url is None or (isinstance(url, str) and url.casefold().endswith(f"/{repo.casefold()}"))
        if item["state"] == "open":
            found.open.append(item["number"] if here else None)   # an open one elsewhere still makes a parent
            summary = item.get("sub_issues_summary")
            if here and isinstance(summary, dict) and summary.get("total"):
                found.nested.add(item["number"])
        else:
            where = repo if here else "/".join(str(url).split("/")[-2:])
            found.closed.append({"number": item["number"], "state_reason": item.get("state_reason"), "repo": where,
                                 "title": item["title"] if isinstance(item.get("title"), str) else ""})
    return found


def wait_reasons(children):
    """Why an issue waits instead of starting, from its open sub-issues CHILDREN (SubIssues.open): every
    reason that holds it, [] when nothing does (ADR 0021)."""
    if children is None:    # unreadable: it may be a parent, so neither it nor any child is admitted
        return ["its sub-issues cannot be read"]
    return ["has open sub-issues"] if children else []


class Admission(NamedTuple):
    reasons: list    # why the issue waits; [] when it may start
    closing: bool    # an authorized parent with every sub-issue closed: it gets the closing check
    open: list       # its open sub-issues, None when unreadable
    nested: set = frozenset()   # SubIssues.nested


def never_closed(gh_json, repo, issue):
    """Whether ISSUE's whole event history is readable and holds no `closed` event."""
    pages = gh_json("api", f"repos/{repo}/issues/{issue}/events?per_page=100", "--paginate", "--slurp")
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        return False
    events = [event for page in pages for event in page]
    return all(isinstance(event, dict) and event.get("event") != "closed" for event in events)


def closing_authorized(gh_json, repo, issue, owner, labels=None, *, cache=None, updated_at=None):
    """Whether the parent ISSUE may get its closing check: no hold label, and either the owner's
    ready-for-agent newer than its latest close, or, for a middle parent that was never closed, an
    owner-created chain up to an issue the owner labelled (ADR 0051). A reopened parent waits for a
    label of its own. LABELS are its label names when the caller has them. Neither claude-found nor an
    assigned run authorizes it (ADR 0021)."""
    if labels is None:
        data = gh_json("issue", "view", str(issue), "-R", repo, "--json", "labels")
        labels = [label.get("name") for label in data.get("labels") or []
                  if isinstance(label, dict)] if isinstance(data, dict) else None
    if labels is None or any(x in labels for x in HOLD_LABELS):
        return False
    if owner_ready(gh_json, repo, issue, owner, cache=cache, updated_at=updated_at, after_close=True):
        return True
    return child_origin(gh_json, repo, issue, owner, cache=cache) is not None and never_closed(gh_json, repo, issue)


def label_names(labels):
    return {label.get("name") for label in labels if isinstance(label, dict)}


def owner_action_hold(gh_json, repo, issue, *, labels=None):
    """Why ISSUE waits for the owner's work (ADR 0053), or None. LABELS, when supplied, came
    from the open issue listing. A closed ancestor's label has no effect, and the walk continues."""
    number = int(issue)
    for depth in range(inherit.MAX_DEPTH + 1):
        if depth or labels is None:
            data = gh_json("issue", "view", str(number), "-R", repo, "--json", "labels,state")
            if not isinstance(data, dict) or data.get("state") not in ("OPEN", "CLOSED"):
                return f"#{number} cannot be read"
            labels = data.get("labels") if data["state"] == "OPEN" else []
            if not isinstance(labels, list) or any(not isinstance(label, dict)
                                                  or not isinstance(label.get("name"), str) for label in labels):
                return f"#{number} cannot be read"
            labels = label_names(labels)
        if "owner-action" in labels:
            return f"#{number} carries owner-action (ADR 0053)"
        if depth == inherit.MAX_DEPTH:
            break
        link, parent, _ = parent_link(repo, number, gh_json=gh_json)
        if link == "none":
            return None
        if link != "found":
            return f"parent of #{number} unreadable"
        number = parent
    return None


def admission(gh_json, repo, issue, owner, *, labels=None, cache=None, updated_at=None, check_hold=True):
    """Whether ISSUE may start, reading its sub-issues now: the guard before any vendor is launched.
    CHECK_HOLD False is for a caller that has already checked the issue's path for owner-action."""
    read = read_sub_issues(gh_json, repo, issue)
    reasons = wait_reasons(None if read is None else read.open)
    if check_hold and (hold := owner_action_hold(gh_json, repo, issue, labels=labels)):
        reasons.append(hold)
    closing = False
    if not reasons and read and read.closed:   # a parent, every sub-issue closed
        closing = closing_authorized(gh_json, repo, issue, owner, labels, cache=cache, updated_at=updated_at)
        if not closing:
            reasons.append("its closing check is not authorized")
    return Admission(reasons, closing, None if read is None else read.open,
                     frozenset() if read is None else frozenset(read.nested))


def log_wait_reasons(issue, reasons, log):
    if log:
        for reason in reasons:
            log(f"#{issue}: skipped; {reason}")


def child_data(gh_json, repo, child):
    """CHILD's author login, body, labels and blockers as `gh issue view` reads them, or None."""
    data = gh_json("issue", "view", str(child), "-R", repo, "--json", "number,author,labels,blockedBy,body,state")
    return data if isinstance(data, dict) and data.get("state") == "OPEN" else None


def held_by(data):
    """Why the issue of child_data() answer DATA is held: its hold labels or open blockers, "" for neither."""
    label_names = [label["name"] for label in data.get("labels") or []]
    if held := [x for x in HOLD_LABELS if x in label_names]:
        return f"carries {' '.join(held)}"
    if blockers := open_blockers(data):
        return f"blocked by {' '.join(f'#{n}' for n in blockers)}"
    return ""


def authorization_path(gh_json, repo, child, owner, *, cache=None):
    """The open authorization links above CHILD, nearest first as (ancestor, owner_labelled).
    Walk at most inherit.MAX_DEPTH links that pass inherit.decide, stopping at an unreadable link
    or a held middle parent (ADR 0051). Consumers stop once their authorization is verified."""
    issue = int(child)
    for depth in range(inherit.MAX_DEPTH):
        parent = inherit.parent_of(gh_json, repo, issue)
        data = child_data(gh_json, repo, issue) if parent is not None else None
        if data is None or depth and held_by(data):
            return
        if inherit.decide(gh_json, repo, parent, issue, owner,
                          author=((data.get("author") or {}).get("login") or ""), body=data.get("body"),
                          parent_ready=True) is None:
            return
        yield parent, owner_ready(gh_json, repo, parent, owner, cache=cache)
        issue = parent


def child_origin(gh_json, repo, child, owner, *, cache=None):
    """How CHILD runs on an ancestor's authorization right now ("owner"), or None."""
    for _, labelled in authorization_path(gh_json, repo, child, owner, cache=cache):
        if labelled:
            return "owner"
    return None


def effective_priority(gh_json, repo, issue, owner, labels, *, cache=None):
    """ISSUE's own P label or the nearest P label on a path verified up to an owner-labelled
    ancestor (ADR 0055). An owner-labelled ancestor without a priority can also inherit one."""
    rank = priority_of(labels)
    if rank < 4:
        return rank
    for ancestor, labelled in authorization_path(gh_json, repo, issue, owner, cache=cache):
        if rank == 4:
            data = gh_json("issue", "view", str(ancestor), "-R", repo, "--json", "labels")
            found = data.get("labels") if isinstance(data, dict) else None
            if not isinstance(found, list) or any(not isinstance(label, dict)
                                                  or not isinstance(label.get("name"), str) for label in found):
                return 4
            rank = priority_of(label_names(found))
        if labelled and rank < 4:
            return rank
    return 4


def inherited(gh_json, repo, issue, owner):
    """Whether ISSUE runs on inheritance: it has a native parent and no owner ready-for-agent event of
    its own. Spec acceptance and slice settlement then leave ready-for-agent off (ADR 0021)."""
    return inherit.parent_of(gh_json, repo, issue) is not None and not owner_ready(gh_json, repo, issue, owner)


def parent_request(args):
    return len(args) == 2 and args[0] == "api" and args[1].endswith("/parent")


def parent_link(repo, issue, *, gh_json=None):
    """The state, number and author login of ISSUE's parent using the caller's GitHub reader."""
    path = f"repos/{repo}/issues/{issue}/parent"
    data = default_gh_json("api", path, limit=None) if gh_json is None else gh_json("api", path)
    if data is NO_PARENT:
        return "none", None, ""
    if not isinstance(data, dict) or type(data.get("number")) is not int:
        return "failed", None, ""
    number = inherit.parent_number(data, repo)
    if number is None:
        return "foreign", None, ""
    user = data.get("user")
    return "found", number, (user.get("login") or "") if isinstance(user, dict) else ""


def inherited_now(repo, issue, owner, state=None):
    """Whether ISSUE runs on inheritance, read through the shared GitHub client without a failure log:
    for the writers that decide whether to add ready-for-agent (spec acceptance, slice settlement).
    True: leave it off. False: the issue confirmably has no parent (HTTP 404) and is no runner-created
    sub-issue, or has its own owner label event. None: the parent link cannot be read or is not a
    same-repo parent, so the caller must retry rather than grant. A runner-created sub-issue (STATE
    holds its `split-child-N`) never gets ready-for-agent, even when it was detached. That record is
    legacy: nothing writes it any more, and this check is its only reader."""
    if state is not None and Path(state, f"split-child-{issue}").exists():
        return True
    state, _, _ = parent_link(repo, issue)
    if state != "found":
        return False if state == "none" else None
    return not owner_ready(lambda *args: default_gh_json(*args, quiet=True), repo, issue, owner)


def inherited_descendants(gh_json, repo, parent, children, owner, found, *, nested=(), depth=1, log=None,
                          inherited=4):
    """Add to FOUND, as {number: Candidate}, the open descendants of the authorized PARENT that inherit
    its authorization and pass the ordinary filters (ADR 0051). CHILDREN are PARENT's open sub-issues,
    DEPTH links below the labelled issue. A sub-issue that fails a filter or its link stops everything
    below it; NESTED names the ones known to be parents, whose skip is then logged. INHERITED is the rank
    of the nearest labelled ancestor, 4 without one: a sub-issue without a P label of its own takes it."""
    def skip(child, reason):
        if log:
            log(f"#{child}: skipped; {reason}" + ("; nothing below it inherits" if child in nested else ""))

    for child in children:
        data = child_data(gh_json, repo, child)
        if data is None:
            if child in nested:
                skip(child, "it cannot be read")
            continue
        if reason := held_by(data):
            if child in nested or reason.startswith("blocked"):
                skip(child, reason)
            continue
        if inherit.decide(gh_json, repo, parent, child, owner,
                          author=((data.get("author") or {}).get("login") or ""), body=data.get("body"),
                          parent_ready=True) is None:
            skip(child, f"cannot verify it inherits #{parent}'s authorization")
            continue
        label_names = [label["name"] for label in data.get("labels") or []]
        own_rank = priority_of(label_names)
        rank = own_rank if own_rank < 4 else inherited
        admitted = admission(gh_json, repo, child, owner, labels=label_names, check_hold=False)
        log_wait_reasons(child, admitted.reasons, log)
        if admitted.open:   # a middle parent is no candidate itself; its sub-issues are checked in turn
            if depth >= inherit.MAX_DEPTH:
                if log:
                    log(f"#{child}: skipped; its sub-issues are more than {inherit.MAX_DEPTH} levels below "
                        "the labelled issue")
                continue
            local = [number for number in admitted.open if number is not None]
            inherited_descendants(gh_json, repo, child, local, owner, found, nested=admitted.nested,
                                  depth=depth + 1, log=log, inherited=rank)
        if not admitted.reasons:
            candidate = found.setdefault(child, Candidate(child, rank, parent, admitted.closing))
            candidate.priority = min(candidate.priority, rank)


def ready_candidates(gh_json, repo, *, owner, only=None, cache=None, log=None):
    """Ready-for-agent issues the child would accept, plus the sub-issues at every depth that inherit an
    owner-authorized issue (ADR 0051), ordered by (priority, number). ONLY keeps these
    numbers of the expanded set; a listed issue outside it is still walked for its sub-issues."""
    listed = gh_json("issue", "list", "-R", repo, "--state", "open", "--label", "ready-for-agent",
                     "--limit", "1000", "--json", "number,author,labels,blockedBy,updatedAt")
    if not isinstance(listed, list):
        return None
    found, inherited_found = {}, {}
    for item in listed:
        number = item["number"]
        label_names = [label["name"] for label in item["labels"]]
        if any(x in label_names for x in HOLD_LABELS):
            continue
        if blockers := open_blockers(item):
            if log:
                log(f"#{number}: skipped; blocked by {' '.join(f'#{n}' for n in blockers)}")
            continue
        if not owner_ready(gh_json, repo, number, owner, cache=cache,
                           updated_at=item.get("updatedAt")):
            if log:
                log(f"#{number}: skipped; cannot verify ready-for-agent was applied by {owner}")
            continue
        if hold := owner_action_hold(gh_json, repo, number, labels=label_names):
            if log:
                log(f"#{number}: skipped; {hold}")
            continue
        admitted = admission(gh_json, repo, number, owner, labels=label_names, cache=cache,
                             updated_at=item.get("updatedAt"), check_hold=False)
        children, reasons = admitted.open, admitted.reasons
        log_wait_reasons(number, reasons, log)
        if children:    # a parent with an open sub-issue is no candidate itself; its sub-issues may be
            local = [child for child in children if child is not None]
            inherited_descendants(gh_json, repo, number, local, owner, inherited_found, nested=admitted.nested,
                                  log=log, inherited=priority_of(label_names))
        if reasons:
            continue
        found[number] = Candidate(number, priority_of(label_names), None, admitted.closing)
    for number, candidate in inherited_found.items():   # an issue's own owner label comes first
        listed_own = found.setdefault(number, candidate)
        if listed_own is not candidate and listed_own.priority == 4:   # no P label of its own: the ancestor's
            listed_own.priority = candidate.priority
    return [c for c in sorted(found.values(), key=lambda c: (c.priority, c.number))
            if only is None or str(c.number) in only]


def every_page(gh_json, repo, query):
    """Every item of a REST list, for an admission list that reached its limit; None on failure."""
    pages = gh_json("api", f"repos/{repo}/{query}&per_page=100", "--paginate", "--slurp")
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        return None
    return [item for page in pages for item in page]


def list_open_prs(gh_json, repo):
    """Every open PR (number, headRefName, labels), or None when they cannot be listed."""
    prs = gh_json("pr", "list", "-R", repo, "--state", "open", "--limit", "100",
                  "--json", "number,headRefName,labels")
    if isinstance(prs, list) and len(prs) == 100:
        pulls = every_page(gh_json, repo, "pulls?state=open")
        prs = None if pulls is None else [
            {"number": pr["number"], "headRefName": pr["head"]["ref"], "labels": pr["labels"]} for pr in pulls]
    return prs if isinstance(prs, list) else None


class VerifyIssue(NamedTuple):
    number: int
    title: str
    created: float   # epoch seconds
    url: str


def list_verify_queue(gh_json, repo):
    """Every open needs-verify issue of REPO (ADR 0032), oldest first, or None when the read fails
    or any page or item is malformed: the queue is then unavailable, never taken as empty."""
    try:
        items = every_page(gh_json, repo, "issues?state=open&labels=needs-verify")
    except Exception:   # a read that raises (its failure log needs a missing directory) is unavailable too
        return None
    if items is None:
        return None
    found = []
    for item in items:
        if not isinstance(item, dict):
            return None
        if "pull_request" in item:
            continue
        number, title, url = item.get("number"), item.get("title"), item.get("html_url")
        if type(number) is not int or type(title) is not str or type(url) is not str:
            return None
        try:
            stamp = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
        except (KeyError, AttributeError, ValueError):
            return None
        if stamp.tzinfo is None or not re.search(r"T.*(Z|[+-]\d\d:?\d\d)$", item["created_at"]):
            return None   # a date alone, or a time without an offset, would read as local time
        created = stamp.timestamp()
        found.append(VerifyIssue(number, title, created, url))
    return sorted(found, key=lambda row: (row.created, row.number))


def verify_gate(gh_json, repo, limit):
    """(count, open): the needs-verify queue size (None when unreadable) and whether it leaves room
    for a new issue. An unreadable queue leaves none."""
    rows = list_verify_queue(gh_json, repo)
    if rows is None:
        return None, False
    return len(rows), len(rows) < limit


def list_wip_numbers(gh_json, repo):
    """Every open agent-wip issue number, as strings, or None when they cannot be listed."""
    listed = gh_json("issue", "list", "-R", repo, "--state", "open", "--label", "agent-wip",
                     "--limit", "100", "--json", "number")
    if isinstance(listed, list) and len(listed) == 100:
        issues = every_page(gh_json, repo, "issues?state=open&labels=agent-wip")
        listed = None if issues is None else [item for item in issues if "pull_request" not in item]
    if not isinstance(listed, list):
        return None
    return [str(item["number"]) for item in listed]


def list_open_issues(gh_json, repo, fields):
    """Every open issue (pull requests excluded) as the `gh issue list --json FIELDS` rows, or None when they
    cannot be listed. A full first page is read again through the REST list, so FIELDS must be names
    its rows share (`number`, `title`, `body`, `labels`)."""
    listed = gh_json("issue", "list", "-R", repo, "--state", "open", "--limit", "100", "--json", fields)
    if isinstance(listed, list) and len(listed) == 100:
        issues = every_page(gh_json, repo, "issues?state=open")
        listed = None if issues is None else [item for item in issues if "pull_request" not in item]
    return listed if isinstance(listed, list) else None


def list_open_issue_labels(gh_json, repo):
    """{number: label names} of every open issue, or None when they cannot be listed or a row is malformed."""
    listed = list_open_issues(gh_json, repo, "number,labels")
    if listed is None:
        return None
    found = {}
    for item in listed:
        if not isinstance(item, dict) or type(item.get("number")) is not int or not isinstance(item.get("labels"), list):
            return None
        found[str(item["number"])] = [label["name"] for label in item["labels"] if isinstance(label, dict) and "name" in label]
    return found


def in_flight_items(gh_json, repo, state: Path, prs, *, owner):
    """The in-flight work of one repository, for the supervisor and the child. PRS is
    list_open_prs(); without it, what needs it has rank None, as has what needs unreadable labels. An
    issue without a P label ranks with its nearest labelled ancestor (effective_priority)."""
    found = [InFlight("opening", p.name.removeprefix("pr-opening-").removesuffix(".json"), "", NEVER)
             for p in state.glob("pr-opening-*.json")]
    held = set(handoff.episodes_in(state, HELD_PR))
    held.update(p.name.removeprefix("fix-push-waiting-") for p in state.glob("fix-push-waiting-*"))
    open_prs = {str(pr.get("number")): pr for pr in prs or []}
    linked = []          # (kind, number, issue): preemptible while that issue is open

    def link(number):
        issue = names.issue_of(open_prs[number].get("headRefName") or "")
        if issue:
            linked.append(("pr", number, issue))
        else:
            found.append(InFlight("pr", number, "", NEVER))

    for path in state.glob("review-pending-*"):
        number = path.name.removeprefix("review-pending-")
        if not number.isdecimal():
            continue
        try:
            saved = checkpoint.read(path) or {}
        except (OSError, ValueError):
            held.add(number)
            continue
        if saved.get("post_waiting") or saved.get("post_outcome"):
            held.add(number)
        elif prs is None:
            found.append(InFlight("pr", number, "", None))
        elif number in open_prs:
            link(number)
        else:
            found.append(InFlight("pr", number, "", NEVER))
    for number, pr in open_prs.items():
        labels = {label.get("name") for label in pr.get("labels") or []}
        if "agent-review" in labels or "agent-fix" in labels and names.issue_of(pr.get("headRefName") or ""):
            link(number)
    found += [InFlight("pr", number, "", NEVER) for number in held]
    linked += [("spec", issue, issue) for issue in pending_specs(state)]
    if linked:
        labels = list_open_issue_labels(gh_json, repo)
        for kind, number, issue in linked:
            if labels is None:
                found.append(InFlight(kind, number, issue, None))
            elif issue in labels:
                found.append(InFlight(kind, number, issue,
                                       effective_priority(gh_json, repo, issue, owner, labels[issue])))
            else:
                found.append(InFlight(kind, number, "", NEVER))
    return found


def eligible_candidates(gh_json, repo, state: Path, *, owner, cap, only=None, cache=None, log=None):
    """Candidates that may start now (no open agent PR, no pending spec, under the cap; P0 uncapped)."""
    ready = ready_candidates(gh_json, repo, owner=owner, only=only, cache=cache, log=log)
    if ready is None:
        return None
    prs = list_open_prs(gh_json, repo)
    if prs is None:
        return None
    wip = list_wip_numbers(gh_json, repo)
    if wip is None:
        return None
    branches = {p["headRefName"] for p in prs}
    waiting = pending_specs(state)
    slots = counted_wip(prs, wip, slot_markers(state))
    out = []
    for candidate in ready:
        issue = str(candidate.number)
        if issue in waiting or any(names.issue_of(b) == issue for b in branches):
            continue
        if not cap_allows(candidate.priority, slots.pending, slots.deferred, cap):
            continue
        out.append(candidate)
    return out, prs


def list_repository(gh_json, repo, state: Path, *, owner, cap, cache=None, log=None, verify_limit=None):
    """One repository's read-only listing for the supervisor."""
    try:
        result = eligible_candidates(gh_json, repo, state, owner=owner, cap=cap, cache=cache, log=log)
        items = None if result is None else in_flight_items(gh_json, repo, state, result[1], owner=owner)
    except Exception as error:
        return RepoListing(name=repo, failed=True, reason=f" (exception {type(error).__name__})")
    if items is None or any(item.rank is None for item in items):
        return RepoListing(name=repo, failed=True)
    best = min(items, key=lambda item: (item.rank, int(item.issue or 0)), default=None)
    candidates = result[0]
    if candidates and verify_limit is not None:
        # After the in-flight read, so a queue read that runs out of time cannot fail that listing (ADR 0032):
        # none at or above the limit, or when the queue cannot be counted; the in-flight work still counts.
        count, room = verify_gate(gh_json, repo, verify_limit)
        if not room:
            if log:
                log(f"{repo}: needs-verify queue " + ("unreadable" if count is None else f"at {count} of {verify_limit}")
                    + "; offering no new issue")
            candidates = []
    return RepoListing(name=repo, in_flight=bool(items), candidates=candidates, items=items,
                       rank=best.rank if best else NEVER, waiting=best.issue if best else "")


def turn_key(name, issue=None, no_new=False, bar=None):
    """The suppression key of one assignment under resume bar BAR."""
    kind = ("issue", str(issue)) if issue else ("no-new" if no_new else "plain", "")
    return (name, *kind) if bar is None else (name, *kind, bar)


def assignable(listing, candidate):
    """Whether CANDIDATE may be assigned: in-flight work lets only a new P0 through (ADR 0010)."""
    return not listing.failed and (not listing.in_flight or candidate.priority == 0)


def resume_bar(chosen, due, listings, *, suppress=(), free=None):
    """(priority, repository, issue) of the best new issue that gets none of the FREE slots CHOSEN
    fills, or None. Its priority is the resume bar of this pass's children."""
    served = {turn[0] for turn in chosen[:free]}
    refused = {key[:3] for key in suppress}
    waiting = [(candidate.priority, i, candidate.number, name)
               for i, name in enumerate(due) if name not in served
               for candidate in listings[name].candidates
               if assignable(listings[name], candidate) and turn_key(name, candidate.number) not in refused]
    if not waiting:
        return None
    priority, _, number, name = min(waiting)
    return priority, name, str(number)


def rank(due, listings, *, order, last_child, born, now, suppress=(), hour=HOUR, weight=None, free=None):
    """Assignments that fill free slots: (repo, issue|None, no_new_issue). ORDER is rotation order.

    WEIGHT(name) -> int (≥ 1) breaks ties among new issues of one priority; default 1. FREE is the
    number of slots they fill (default: all), which decides the resume bar.
    """
    suppress, dropped = set(suppress), set()
    while True:
        chosen = _turns(due, listings, order=order, last_child=last_child, born=born, now=now,
                        dropped=dropped, hour=hour, weight=weight or (lambda name: 1))
        waiting = resume_bar(chosen, due, listings, suppress=suppress, free=free)
        bar = waiting[0] if waiting else None
        if bar is not None:      # yielded work gets no plain turn either
            chosen = [turn for turn in chosen
                      if turn[1] or turn[2] or not listings[turn[0]].in_flight or listings[turn[0]].rank <= bar]
        # Only the exact assignment is suppressed: a plain turn is its own, and so is each bar.
        refused = next((turn for turn in chosen
                        if turn_key(*turn, None if listings[turn[0]].failed else bar) in suppress), None)
        if refused is None:
            return chosen
        dropped.add(turn_key(*refused))


def _turns(due, listings, *, order, last_child, born, now, dropped, hour, weight):
    """rank() without the assignments in DROPPED."""
    used, chosen = set(), []
    index = {name: i for i, name in enumerate(order)}

    def take(name, issue=None, no_new=False):
        if name in used or turn_key(name, issue, no_new) in dropped:
            return
        chosen.append((name, str(issue) if issue else None, no_new))
        used.add(name)

    listed = [name for name in order if name in due and not listings[name].failed]
    for name in listed:                  # work that is never preempted
        if listings[name].in_flight and listings[name].rank == NEVER:
            take(name, no_new=True)
    for name in listed:                  # the hourly housekeeping turn
        if now - last_child.get(name, born) >= hour:
            take(name, no_new=True)
    pool = []
    for name in due:
        listing = listings[name]
        # (rank, in-flight before new, −weight of a new issue, rotation, issue number, repository)
        if not listing.failed and listing.in_flight and listing.rank != NEVER:
            pool.append((listing.rank, 0, 0, index.get(name, 0), 0, name, None))
        for candidate in listing.candidates:
            if assignable(listing, candidate):
                pool.append((candidate.priority, 1, -weight(name), index.get(name, 0), candidate.number,
                             name, candidate.number))
    for *_, name, number in sorted(pool, key=lambda entry: entry[:6]):
        take(name, issue=number, no_new=number is None)
    for name in order:
        if name in due:
            take(name)
    return chosen


def default_gh_json(*args, limit=CALL_LIMIT, until=None, quiet=False, on_failure=None, **app):
    """GitHub JSON via baton.pr.gh; NO_PARENT on a /parent 404, None on failure. Calls end by UNTIL
    (`time.time()`). APP carries pr.gh's `app` and `on_mint_failure` when the caller has them.
    ON_FAILURE(reason) hears why a call failed: ` (gh: <stderr>)` or ` (unreadable response)`."""
    from . import pr as pr_helpers
    parent = parent_request(args)
    result = pr_helpers.gh(*args, limit=limit, until=until, quiet=quiet or parent, **app)
    if result.returncode != 0:
        if parent and not pr_helpers.mint_failed(result):
            status = re.search(r"\bHTTP (\d{3})\b", f"{result.stderr or ''}\n{result.stdout or ''}")
            if (status and status[1] == "404") or (not status and (result.stderr or "").strip()
                                                  in ("Not Found", "gh: Not Found")):
                return NO_PARENT
        if on_failure:
            on_failure(pr_helpers.why(result) or f" (gh exited {result.returncode})")
        return None
    try:
        return json.loads(result.stdout) if result.stdout is not None else None
    except ValueError:
        if on_failure:
            on_failure(UNREADABLE)
        return None


UNREADABLE = " (unreadable response)"


def list_due(config, names, *, gh_json=None, clock=None, stop=None, cache=None, log=None,
             call_limit=CALL_LIMIT, budget=PASS_BUDGET, on_mint_failure=None):
    """List each due repository. Stop between calls; bound each call and the pass; never write.
    A repository not listed in time, or after a stop, comes back failed. The calls use CONFIG's
    GitHub App, so a reloaded config changes them (#883); ON_MINT_FAILURE(repository, reason) hears a failed mint."""
    clock = clock or time.monotonic
    cache = {} if cache is None else cache
    deadline = clock() + budget
    found = {}
    gh_failed, fallback = [""], [UNREADABLE]   # for the repository being listed; reset for each one:
    # the last non-zero gh result (it wins), else why the listing stopped or the body was unreadable

    def note(reason):
        if reason == UNREADABLE:
            fallback[0] = reason
        else:
            gh_failed[0] = reason

    def log_failed(name, reason):
        if log:
            log(f"{name}: listing failed{reason}")

    if gh_json is None:
        def gh_json(*args):   # one call and its retries get what is left of both bounds
            until = time.time() + min(call_limit, deadline - clock())
            return default_gh_json(*args, limit=call_limit, until=until, app=config.github_app,
                                   on_mint_failure=on_mint_failure, on_failure=note)

    def bounded(*args):
        if clock() >= deadline or stop and stop():
            fallback[0] = " (pass budget reached)" if clock() >= deadline else " (stopped)"
            return None
        return gh_json(*args)

    cap = int(config.scheduling.max_pending_prs or 1)
    for name in names:
        if stop and stop():
            break
        if clock() >= deadline:
            found[name] = RepoListing(name=name, failed=True, reason=" (pass budget reached)")
            log_failed(name, found[name].reason)
            continue
        gh_failed[0], fallback[0] = "", UNREADABLE
        from .config import repo_dirs
        repo = config.repo(name)
        state = repo_dirs(config.paths, repo).state
        listing = list_repository(bounded, name, state, owner=repo.owner, cap=cap, cache=cache, log=log,
                                  verify_limit=repo.needs_verify_limit)
        found[name] = listing
        if listing.failed:
            log_failed(name, listing.reason or gh_failed[0] or fallback[0])
    for name in names:
        found.setdefault(name, RepoListing(name=name, failed=True))
    return found
