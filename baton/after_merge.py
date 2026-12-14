"""After a merge (migration slice 3b, #263): side bugs and follow-up nits become GitHub
issues (principle P-2), "## Before release" items become Linear tasks (P-3).

Each runs once per PR (markers `$STATE/follow-ups-pr-N`, `owner-actions-pr-N`), and
Linear gets each owner action once per issue (`owner-actions-issue-N`, bug_key titles).
The Linear key is read here into a local variable; no agent inherits it.
"""

from . import session
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

from . import credentials, md, notify as notifier, review, vendors
from .common import format_author_marker, parse_role_header, prepend_author_marker, defang_markers
from .notify import log, notify
from .pr import body as pr_body, create_issue, gh, missing_requested_labels, view, why

REF = re.compile(r"([A-Za-z0-9_./-]+\.[A-Za-z0-9]+):([0-9]+)(?:[-–]([0-9]+))?")
HUNK = re.compile(r"\+[0-9]+(,[0-9]+)?")
ISSUE_BODY_MAX = 60000
REVIEW_MARKER = "<!-- baton-review "
SCREENSHOT_REVIEW_MARKER = "<!-- baton-screenshot-review "
FIX_MARKER = "<!-- baton-fix "
BY_RE = re.compile(r"\bby=([A-Za-z0-9_-]+)\b")
ADOPTED = re.compile(r"`?:?\s+adopted\b", re.I)
FILED_BUGS_MARKER = "<!-- baton-filed-bugs -->"
LINEAR_ERROR_MAX = 500
# A fix round writes the filed number at the start of the bug (`#650 — fixed by #656. ...`).
NAMED_ISSUE = re.compile(r"#[0-9]+\b")
BASE_FAILURE_KEY = re.compile(r"^\[([0-9a-f]{8})\]", re.I)
POSTED_BUG_NUMBER = re.compile(r"^- #([0-9]+)\b", re.M)


def repo():
    return session.resolve().repo.gh_repo


def stdout(*args):
    """gh's output with trailing newlines removed, as `$(gh ...)` gave it; None on failure."""
    result = gh(*args)
    return result.stdout.rstrip("\n") if result.returncode == 0 else None


# --- P-2: code the PR changed is fixed in the PR or dropped, never filed --------------

def own_code_ranges(pr):
    """(path, start, end) of each new-side hunk of the PR's diff."""
    ranges, path = [], ""
    for line in gh("pr", "diff", str(pr), "-R", repo()).stdout.split("\n"):
        if line.startswith("+++ "):
            path = line[4:].removeprefix("b/")
        elif line.startswith("@@ ") and path and (match := HUNK.search(line)):
            start, _, length = match.group()[1:].partition(",")
            length = int(length) if length else 1
            if length > 0:
                ranges.append((path, int(start), int(start) + length - 1))
    return ranges


def own_code(ranges, text):
    """Every path:line or path:start-end TEXT cites lies inside a hunk the PR changed."""
    refs = REF.findall(text)
    return bool(refs) and all(
        any((p == path or p.endswith("/" + path)) and start <= int(first) and int(last or first) <= end
            for p, start, end in ranges)
        for path, first, last in refs)


def adopted_nits(fixes):
    """The citations fix replies mark `path:line adopted`, exactly as the review wrote them."""
    found = set()
    for _, text in md.items("\n".join(review_sections(fixes, "Nits"))):
        ref = REF.match(text.lstrip("`"))
        if ref and ADOPTED.match(text.lstrip("`")[ref.end():]):
            found.add(ref.group())
    return found


def nit_to_file(pr, ranges, adopted, text):
    """The defanged TEXT of a nit when it is worth filing, else None: the text checked is the
    text filed."""
    clean = defang_markers(text)
    return clean if worth_filing(pr, ranges, adopted, clean) else None


def worth_filing(pr, ranges, adopted, text):
    """P-2: a nit is filed unless the PR's own code holds it or a fix round already did it."""
    line = text.split("\n", 1)[0]
    ref = REF.search(text)
    if ref and ref.group() in adopted:
        log(f"PR #{pr}: adopted nit not filed: {line}")
        return False
    if own_code(ranges, text):
        log(f"PR #{pr}: own-code nit not filed: {line}")
        return False
    return True


def is_follow_up(issue):
    if not re.fullmatch(r"[0-9]+", issue or ""):
        return False
    result = gh("issue", "view", issue, "-R", repo(), "--json", "labels")
    return result.returncode == 0 and any(
        label["name"] == "follow-up" for label in json.loads(result.stdout).get("labels", []))


def review_sections(reviews, heading):
    """The `## HEADING` sections of each review comment, each starting a new block."""
    out, on = [], False
    for review in reviews:
        on = False
        for line in review.split("\n"):
            if line.startswith("## "):
                on = line == f"## {heading}"
                if on:
                    out.append(line)
            elif on:
                out.append(line)
    return out


def filed_bugs_path(pr):
    return Path(str(session.resolve().dirs.state), f"filed-bugs-pr-{pr}")


def bug_dedup_key(title):
    """Shared dedup key for a `[bug]` title: the 8-hex base-failure test key when TITLE
    starts with `[<8 hex>]`, otherwise `md.bug_key(title)`."""
    if match := BASE_FAILURE_KEY.match(title.lstrip()):
        return match.group(1).lower()
    return md.bug_key(title)


def read_filed_bugs(pr):
    """Read `filed-bugs-pr-PR` as `(numbered, bare)`: NUMBERED maps `key -> issue number`
    for `key\\tnumber` lines and BARE holds legacy tab-less key lines."""
    numbered, bare = {}, set()
    try:
        lines = filed_bugs_path(pr).read_text().splitlines()
    except OSError:
        return numbered, bare
    for line in lines:
        if not line:
            continue
        if "\t" in line:
            key, number = line.rsplit("\t", 1)
            if key and number:
                numbered[key] = number
        else:
            bare.add(line)
    return numbered, bare


def _parse_open_issues(listed):
    """Decoded list of open-issue rows from a `gh issue list` result, or None on failure."""
    if listed.returncode != 0:
        return None
    try:
        rows = json.loads(listed.stdout or "[]")
    except ValueError:
        return None
    return rows if isinstance(rows, list) else None


def _list_open_issues():
    """First 200 open issues (`number,title`), or None when gh fails."""
    return _parse_open_issues(
        gh("issue", "list", "-R", repo(), "--state", "open", "--limit", "200", "--json", "number,title"))


def _open_keys_from(rows):
    """Whole-title `md.bug_key` and shared `bug_dedup_key` for every open issue in ROWS."""
    keys = set()
    for row in rows:
        title = row.get("title") or ""
        if title:
            keys.add(md.bug_key(title))
            keys.add(bug_dedup_key(title))
    return keys


def open_bug_keys():
    rows = _list_open_issues()
    return _open_keys_from(rows) if rows is not None else set()


def _match_open_issue(rows, key, title_key):
    """First open issue in ROWS matching shared KEY or whole-title TITLE_KEY, else None."""
    for row in rows:
        title = row.get("title") or ""
        if title and (bug_dedup_key(title) == key or md.bug_key(title) == title_key):
            return row
    return None


def _search_open_issue(key, title_key):
    """Search open issues on GitHub for KEY (beyond the first 200 titles).
    Returns `(ok, matched_row)` where OK is False on lookup failure."""
    rows = _parse_open_issues(
        gh("issue", "list", "-R", repo(), "--state", "open", "--search", f"{key} in:title",
           "--limit", "100", "--json", "number,title"))
    if rows is None:
        return False, None
    return True, _match_open_issue(rows, key, title_key)


def _pr_author(pr):
    """(vendor, model) when vendors.record_author holds exactly one configured vendor, else ('', '')."""
    env = session.resolve()
    state = str(env.dirs.state)
    authors = [line.strip() for line in vendors._lines(vendors.state_path(state, pr, "authors")) if line.strip()]
    if len(authors) != 1 or authors[0] not in env.config.declared():
        return "", ""
    vendor = authors[0]
    models = [row.split(maxsplit=1)[1] for row in vendors._lines(vendors.state_path(state, pr, "author-models"))
              if row.startswith(f"{vendor} ") and len(row.split(maxsplit=1)) == 2]
    unique = list(dict.fromkeys(models))
    return vendor, (unique[0] if len(unique) == 1 else "unknown")


def _comment_author(text):
    """(vendor, model) from a review or screenshot review comment's marker, else ('', '').
    The model is 'unknown' on a legacy marker or an invalid model field."""
    first = (text or "").split("\n", 1)[0]
    header = parse_role_header(first)
    match = header or BY_RE.search(first)
    if not match:
        return "", ""
    vendor = match["vendor"] if header else match.group(1)
    if vendor not in session.resolve().config.declared():
        return "", ""
    return vendor, (header["model"] or "unknown") if header else "unknown"


def _combined_author(authors):
    """(vendor, model) when every item came from the same configured vendor, else ('', '')."""
    if not authors:
        return "", ""
    vendors_seen = {v for v, _ in authors}
    if len(vendors_seen) != 1 or "" in vendors_seen:
        return "", ""
    vendor = next(iter(vendors_seen))
    models = {m for _, m in authors if m and m != "unknown"}
    return vendor, (next(iter(models)) if len(models) == 1 and all(m == next(iter(models)) for _, m in authors) else "unknown")


def _parse_bug(text):
    """`(title, shared_key, title_key, clean)` for a `[bug]` item. TITLE is the defanged,
    capped issue title and CLEAN is the defanged body text."""
    clean = defang_markers(text).rstrip("\n")
    bug = clean.split("\n", 1)[0].split(" — ", 1)[0]
    if len(bug) > 120:   # a cap must not merge distinct bugs sharing a prefix: keep a hash of the whole title
        tag = f" [{hashlib.sha1(md.bug_key(bug).encode()).hexdigest()[:8]}]"
        bug = bug[:120 - len(tag)].rstrip() + tag
    return bug, bug_dedup_key(bug), md.bug_key(bug), clean


def _should_not_create(text, bug, *, recorded, bare, open_keys=()):
    """Shared do-not-create rule for `file_pr_bugs` and `follow_ups`."""
    if NAMED_ISSUE.match(text):
        return True
    key, title_key = bug_dedup_key(bug), md.bug_key(bug)
    return key in recorded or key in bare or title_key in bare or key in open_keys or title_key in open_keys


def _posted_bug_numbers(pr):
    """Issue numbers already named in an owner or App-bot `FILED_BUGS_MARKER` comment on PR, or None
    when comments cannot be read."""
    rows = review.read_rows(repo(), "issues", pr, "comments")
    if rows is None:
        return None
    current = session.resolve()
    authors = {current.owner}
    if current.config.github_app:   # the runner's own comments carry the App's login (ADR 0047); only this scan trusts it
        authors.add(current.config.github_app.bot_login)
    found = set()
    for comment in rows:
        if (comment.get("user") or {}).get("login") not in authors:
            continue
        body = comment.get("body", "")
        if body.startswith(FILED_BUGS_MARKER):
            found.update(POSTED_BUG_NUMBER.findall(body))
    return found


def file_bug(pr, src, bug, clean, *, author=("", "")):
    """The new issue's number, or None when gh failed. BUG and CLEAN come from _parse_bug."""
    labels = ("needs-triage",)
    body = f"{clean}\n\nFound while working on {src}, outside its scope."
    if author[0]:
        body = prepend_author_marker(body, format_author_marker(author[0], author[1]))
    created, applied = create_issue(
        repo(), title=bug, labels=labels,
        body=body,
        allow_unlabelled=True, context=f"PR #{pr}: side bug")
    if created.returncode != 0:
        log(f"PR #{pr}: filing a side bug failed: {bug}{why(created)}")
        return None
    url = created.stdout.rstrip("\n")
    if not applied:
        notify(f"PR #{pr}: filed a side bug without label needs-triage — apply it", url)
    else:
        notify(f"PR #{pr}: filed a side bug", url)
    return url.rsplit("/", 1)[-1]


def file_pr_bugs(pr, issue, submitted=None):
    """File or reuse open issues for `[bug]` entries in PR's `## Follow-ups` (or in SUBMITTED, `- [bug] ...`
    lines, when the caller has them before they reach the body), record each `key<TAB>number`, post any
    unposted numbers on the PR, and return `{key: number}`."""
    done = filed_bugs_path(pr)
    numbered, bare = read_filed_bugs(pr)
    src = f"PR #{pr}" + (f" (issue #{issue})" if issue else "")
    author = _pr_author(pr)
    listed = md.section("Follow-ups", pr_body(pr) or "") if submitted is None else "\n".join(submitted) + "\n"
    items = [(kind, text) for kind, text in md.items(listed) if kind == "bug"]
    if not items:
        return dict(numbered)

    open_rows, open_loaded, open_keys = None, False, set()
    failed_keys, entries, seen_entries = set(), [], set()

    for _, text in items:
        bug, key, title_key, clean = _parse_bug(text)
        if NAMED_ISSUE.match(text):
            log(f"PR #{pr}: side bug already filed: {bug}")
            continue
        if key in numbered:
            if key not in seen_entries:
                entries.append((numbered[key], bug, "", False))
                seen_entries.add(key)
            continue
        if key in bare or title_key in bare:
            log(f"PR #{pr}: side bug already filed: {bug}")
            continue
        if key in failed_keys:
            continue

        if not open_loaded:
            open_rows = _list_open_issues()
            open_loaded = True
            if open_rows is not None:
                open_keys = _open_keys_from(open_rows)
        if open_rows is None:
            log(f"PR #{pr}: open-issue lookup failed, skipping side bug: {bug}")
            failed_keys.add(key)
            continue

        matched = _match_open_issue(open_rows, key, title_key)
        if matched is None:
            ok, matched = _search_open_issue(key, title_key)
            if not ok:
                log(f"PR #{pr}: open-issue search failed, skipping side bug: {bug}")
                failed_keys.add(key)
                continue

        number, suffix = None, ""
        if matched is not None:
            if matched.get("number") is not None:
                number, suffix = str(matched["number"]), " (reused)"
            else:
                log(f"PR #{pr}: side bug already filed: {bug}")
                continue
        elif not _should_not_create(text, bug, recorded=numbered, bare=bare, open_keys=open_keys):
            number = file_bug(pr, src, bug, clean, author=author)
        else:
            log(f"PR #{pr}: side bug already filed: {bug}")
            continue

        if number is not None:
            done.parent.mkdir(parents=True, exist_ok=True)
            with open(done, "a") as file:
                file.write(f"{key}\t{number}\n")
            numbered[key] = number
            entries.append((number, bug, suffix, True))
            seen_entries.add(key)

    if entries:
        posted = _posted_bug_numbers(pr)
        lines, queued = [], set()
        for number, bug, suffix, newly_known in entries:
            if number in queued:
                continue
            if posted is not None:
                if number in posted:
                    continue
            elif not newly_known:
                continue
            queued.add(number)
            lines.append(f"- #{number} {bug}{suffix}")
        if lines and gh("pr", "comment", str(pr), "-R", repo(), "--body",
                        f"{FILED_BUGS_MARKER}\nFiled from this PR's `## Follow-ups`; use these numbers where the "
                        "PR refers to the bug (for example in a `test.fixme`):\n" + "\n".join(lines)).returncode != 0:
            log(f"PR #{pr}: posting the filed bug numbers failed")
    return dict(numbered)


NO_CONFIRMED_ISSUE = "no confirmed issue number"


def file_confirmed_bugs(pr, issue, entries):
    """`[(title, number or None)]` for each `[bug]` entry of ENTRIES (one per key), filed through
    `file_pr_bugs`; None where the key has no returned number (a failed lookup, search or filing)."""
    parsed = [_parse_bug(text) for kind, text in md.items("\n".join(entries) + "\n") if kind == "bug"]
    if not parsed:
        return []
    try:
        numbered = file_pr_bugs(pr, issue, entries)
    except Exception as error:   # a partial success was recorded before the failure; read it back
        log(f"PR #{pr}: filing the base failures failed: {error}")
        numbered = read_filed_bugs(pr)[0]
    seen, out = set(), []
    for bug, key, _, _ in parsed:
        if key not in seen:
            seen.add(key)
            out.append((bug, numbered.get(key)))
    return out


def base_issue_note(filed=()):
    """The handoff sentence about the issues of the base failures: the number of each FILED `(title, number)`
    and each one without a number (or none at all) stated as having no confirmed issue number."""
    lines = [f"- {title}: " + (f"#{number}" if number else NO_CONFIRMED_ISSUE) for title, number in filed]
    if not lines:
        return f"No base-failure issue was filed: {NO_CONFIRMED_ISSUE}."
    return "Base-failure issues:\n" + "\n".join(lines)


def follow_ups(pr, issue):
    """File side bugs once each (a bug the PR body and a review both list, or one with an
    open issue, is not filed again) and the remaining nits as one follow-up issue."""
    done = Path(str(session.resolve().dirs.state), f"follow-ups-pr-{pr}")
    if done.exists():
        return
    done.touch()   # before filing: a half-filed PR is logged, never filed twice
    src = f"PR #{pr}" + (f" (issue #{issue})" if issue else "")
    title = stdout("pr", "view", str(pr), "-R", repo(), "--json", "title", "--jq", ".title") or ""
    body = pr_body(pr) or ""
    comments = view(pr, "comments") or {}
    owner = session.resolve().owner
    own = [c.get("body", "") for c in comments.get("comments", []) if c.get("author", {}).get("login") == owner]
    reviews = [text for text in own if text.startswith(REVIEW_MARKER)]
    adopted = adopted_nits([text for text in own if text.startswith(FIX_MARKER)])
    drop_nits = is_follow_up(issue)   # its reviewers moved nits worth doing into Must fix
    ranges = own_code_ranges(pr)
    numbered, bare = read_filed_bugs(pr)
    recorded = set(numbered)
    open_keys = None

    pr_author = _pr_author(pr)
    followup_authors = []
    other = ""
    noted_sources = [(pr_author, md.section("Follow-ups", body))]
    for review in reviews:
        noted_sources.append((_comment_author(review), "\n".join(review_sections([review], "Follow-ups"))))
    for source_author, section_text in noted_sources:
        for kind, text in md.items(section_text):
            if kind == "bug":
                bug, key, _, clean = _parse_bug(text)
                if _should_not_create(text, bug, recorded=recorded, bare=bare):
                    log(f"PR #{pr}: side bug already filed: {bug}")
                    continue
                if open_keys is None:
                    open_keys = open_bug_keys()
                if _should_not_create(text, bug, recorded=recorded, bare=bare, open_keys=open_keys):
                    log(f"PR #{pr}: side bug already filed: {bug}")
                    continue
                recorded.add(key)
                file_bug(pr, src, bug, clean, author=source_author)
            elif not drop_nits and (clean := nit_to_file(pr, ranges, adopted, text)) is not None:
                other += f"- {clean}\n"
                followup_authors.append(source_author)

    # Each review comment's Nits; a later round lists only what is new.
    nit_reviews = [text for text in own if text.startswith((REVIEW_MARKER, SCREENSHOT_REVIEW_MARKER))]
    nits = ""
    for review in nit_reviews:
        source_author = _comment_author(review)
        lines = ["" if line == "## Nits" else line for line in review_sections([review], "Nits")]
        lines = [line for line in lines if not re.fullmatch(r"\s*none\.?\s*", line, re.I)]
        while lines and not lines[0]:
            lines.pop(0)
        for _, text in md.items("\n".join(lines).rstrip("\n")):
            if (clean := nit_to_file(pr, ranges, adopted, text)) is not None:
                nits += f"- {clean}\n"
                followup_authors.append(source_author)

    if drop_nits:
        if nits or other:
            log(f"PR #{pr}: follow-up issue #{issue}, nits dropped, not filed again")
        return
    if not nits and not other:
        return
    text = ("Non-blocking items " + src + " found in code it left untouched. "
            "None changes behaviour the PR shipped; pick any subset or close this.\n"
            + (f"\n## Review nits\n\n{nits}\n" if nits else "")
            + (f"\n## Noted while implementing or reviewing\n\n{other}" if other else "") + "\n")
    vendor, model = _combined_author(followup_authors)
    if vendor:
        text = prepend_author_marker(text, format_author_marker(vendor, model))
    text = text.encode()[:ISSUE_BODY_MAX].decode(errors="ignore").rstrip("\n")
    created, applied = create_issue(
        repo(), title=f"Follow-ups from #{pr}: {title[:110]}", labels=("follow-up",), body=text,
        allow_unlabelled=True, context=f"PR #{pr}: follow-ups")
    if created.returncode != 0:
        log(f"PR #{pr}: filing the follow-up issue failed{why(created)}")
        return
    url = created.stdout.rstrip("\n")
    if not applied:
        notify(f"PR #{pr}: follow-ups filed without label follow-up — apply follow-up before work starts", url)
    else:
        notify(f"PR #{pr}: follow-ups filed", url)


# --- P-3: owner actions in Linear ------------------------------------------------------

def linear_create(title, description):
    """The new Linear task's URL; None when Linear is not configured, the key is missing or Linear
    fails, with the reason in runner.log (never the key)."""
    linear = session.resolve().config.linear
    if linear is None:
        return None
    try:
        key = credentials.load(linear.env_file, ("LINEAR_API_KEY",)).get("LINEAR_API_KEY")
    except credentials.CredentialError as error:
        log(f"Linear: cannot read the key: {error}")
        return None
    if not key:
        log(f"Linear: cannot read the key: no LINEAR_API_KEY in the environment or {linear.env_file}")
        return None
    payload = {"query": "mutation($i: IssueCreateInput!) { issueCreate(input: $i) { success issue { url } } }",
               "variables": {"i": {"title": title, "description": description, "teamId": linear.team_id,
                                   "projectId": linear.project_id, "labelIds": [linear.label_id],
                                   "assigneeId": linear.assignee_id}}}
    request = urllib.request.Request("https://api.linear.app/graphql", json.dumps(payload).encode(),
                                     {"Authorization": key, "Content-Type": "application/json"})
    def failed(why):
        log(f"Linear: creating {title!r} failed: {' '.join(str(why).split())[:LINEAR_ERROR_MAX]}")

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            answer = json.load(response)
        url = ((answer.get("data") or {}).get("issueCreate") or {}).get("issue") or {}
    except urllib.error.HTTPError as error:
        failed(f"HTTP {error.code} {error.read().decode(errors='replace')}")
        return None
    except (OSError, ValueError, AttributeError) as error:
        failed(f"{type(error).__name__}: {error}")
        return None
    url = url.get("url") if isinstance(url, dict) else None
    if isinstance(url, str) and url:
        return url
    failed(json.dumps(answer.get("errors") or answer))
    return None


OWNER_LIST_TITLE = "Before the next release: owner actions"
OWNER_LIST_LABELS = ("ready-for-human", "owner-action")   # both, so the match survives the label switch (ADR 0053)


def _item_title(text):
    """An owner-action item's title: its first line up to ` — `."""
    return text.split("\n", 1)[0].split(" — ", 1)[0]


def _open_owner_list(pr):
    """(number, body and comment texts) of the open owner-actions list with the highest number;
    (None, None) with the reason in runner.log when the lookup or the read fails; (None, []) when
    no list is open."""
    def unreadable(reason):
        log(f"PR #{pr}: appending owner actions to the open list failed: {reason}")
        return None, None

    listed = gh("issue", "list", "-R", repo(), "--state", "open", "--search", f'"{OWNER_LIST_TITLE}" in:title',
                "--limit", "50", "--json", "number,title,labels")
    if listed.returncode != 0:
        return unreadable(f"listing open lists failed{why(listed)}")
    try:
        rows = json.loads(listed.stdout)
        numbers = [row["number"] for row in rows
                   if row["title"].startswith(OWNER_LIST_TITLE)
                   and any(label["name"] in OWNER_LIST_LABELS for label in row["labels"])]
    except (ValueError, TypeError, KeyError, AttributeError):
        return unreadable("the list of open lists is not readable")
    if not numbers:
        return None, []
    number = max(numbers)
    read = gh("issue", "view", str(number), "-R", repo(), "--json", "body,comments")
    if read.returncode != 0:
        return unreadable(f"reading #{number} failed{why(read)}")
    try:
        data = json.loads(read.stdout)
        return number, [data["body"] or ""] + [comment["body"] or "" for comment in data["comments"]]
    except (ValueError, TypeError, KeyError):
        return unreadable(f"#{number} is not readable")


def _append_owner_actions(pr, src, items, prose):
    """Post ITEMS (or the PROSE section, never dropped) as one comment on the open list, skipping items
    the list already holds. True when posted or nothing was left to post; False, with the reason in
    runner.log, when the caller must file a new list."""
    number, texts = _open_owner_list(pr)
    if number is None:
        return False
    held = {md.bug_key(_item_title(text)) for part in texts for _, text in md.items(part)}
    items = [text for text in items if md.bug_key(_item_title(text)) not in held]
    if not items and not prose:
        log(f"PR #{pr}: owner actions already in #{number}")
        return True
    body = (f"<!-- baton-owner-actions pr={pr} -->\n### From {src}\n\n"
            + (prose or "".join(f"- {text}\n" for text in items)))
    posted = gh("issue", "comment", str(number), "-R", repo(), "--body", body)
    if posted.returncode != 0:
        log(f"PR #{pr}: appending owner actions to the open list failed: commenting on #{number} failed{why(posted)}")
        return False
    notify(f"PR #{pr}: owner actions appended to #{number}", posted.stdout.strip())
    return True


def owner_actions(pr, issue):
    """Each "## Before release" item becomes a Linear task, once per issue: every partial
    slice of an issue repeats the issue's list. Without [linear], or if Linear fails, a
    ready-for-human GitHub issue carries the items, never just the log."""
    use_linear = session.resolve().config.linear is not None
    state = str(session.resolve().dirs.state)
    done = Path(state, f"owner-actions-pr-{pr}")
    if done.exists():
        return
    src = f"PR #{pr}" + (f" (issue #{issue})" if issue else "")
    prurl = f"https://github.com/{repo()}/pull/{pr}"
    filed = Path(state, f"owner-actions-issue-{issue or f'none-{pr}'}")
    actions = md.section("Before release", pr_body(pr) or "")
    if not actions:
        return
    keys = set(filed.read_text().splitlines()) if filed.exists() else set()
    links = failed = ""
    failed_items = []
    entries = md.items(actions)
    for _, text in entries:
        title = _item_title(text)
        key = md.bug_key(title)
        if key in keys:
            continue
        keys.add(key)
        with open(filed, "a") as file:
            file.write(key + "\n")
        url = use_linear and linear_create(title[:120], f"{text}\n\nFrom {src}: {prurl}\n"
                                           "Do this before the next `v*` tag. Filed by the baton runner.")
        if url:
            links += f"- [{title}]({url})\n"
        else:
            failed += f"- {text}\n"
            failed_items.append(text)
    if not entries:
        failed = actions.rstrip("\n")   # prose rather than a list: hand it over whole
    if links:
        if gh("pr", "comment", str(pr), "-R", repo(), "--body",
              f"<!-- baton-owner-actions -->\nBefore the next release (Linear):\n{links}").returncode != 0:
            log(f"PR #{pr}: commenting the Linear links failed")
        notify(f"PR #{pr}: owner actions in Linear", links)
    if failed and not _append_owner_actions(pr, src, failed_items, "" if entries else failed):
        body = (f"{'Filing these in Linear failed' if use_linear else 'Linear is not configured'}, "
                f"so they are here instead (principle P-3).\n\n### From {src}\n\n{failed}")
        created, applied = create_issue(
            repo(), title=OWNER_LIST_TITLE,
            labels=("ready-for-human",), body=body, allow_unlabelled=True, context=f"PR #{pr}: owner actions")
        if created.returncode != 0:
            log(f"PR #{pr}: owner actions lost, Linear and GitHub both failed{why(created)}: {failed}")
        else:
            url = created.stdout.rstrip("\n")
            kind = "owner actions" + (" (Linear failed)" if use_linear else "")
            if not applied:
                notify(f"PR #{pr}: {kind} without label ready-for-human — apply it", url)
            else:
                notify(f"PR #{pr}: {kind}", url)
    done.touch()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr")
    parser.add_argument("issue", nargs="?", default="")
    args = parser.parse_args(argv)
    follow_ups(args.pr, args.issue)
    owner_actions(args.pr, args.issue)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        notifier.log(f"PR #{sys.argv[1] if len(sys.argv) > 1 else '?'}: after-merge failed: {exc}")
        print(f"after_merge: {exc}", file=sys.stderr)
        sys.exit(1)
