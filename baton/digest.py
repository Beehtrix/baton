"""The daily Telegram digest of merged PRs, needs-verify and follow-up issues (ADR 0031, #523).

One digest per host, from tick.housekeeping, covering every configured repository. A slot is a
calendar day's `[telegram].digest_at`; the claimed slot is written to runner state before the send
(at-most-once: a Telegram delivery cannot be read back, so a replay could only guess). The window is
[previous slot, claimed slot). The shots of a merged PR are copied into the repository's state
directory (digest-shots/pr-N/) before the places that delete them from ctx do so, and the copies of
the claimed window are removed in the same locked step as the claim.
"""

from dataclasses import dataclass, field, replace
from datetime import datetime
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import time
import urllib.parse

from . import (advisor, config as runner_config, eligibility, needs_verify, notify, pr as pr_helpers, pr_contract,
               session, statefile)

SLOT_FILE = "digest-slot"
SPOOL = "digest-shots"
OMITTED = "omitted"
MESSAGE_MAX = 4000   # Telegram's limit is 4096 characters
LIMIT = 500          # issues read per repository and kind
PAGE = 100           # pulls per API page
MAX_PAGES = 10
REASON_MAX = 160     # characters of an advisor decision's reason in the digest
ADVISOR_WINDOW = 30 * 86400   # the span of the decided and overturned counts


@dataclass
class Shot:
    """A spooled screenshot held in memory, so the spool can be emptied before the send."""
    name: str
    data: bytes

    def read_bytes(self):
        return self.data


def enabled(env):
    telegram = env.config.telegram
    return telegram is not None and bool(telegram.digest_at)


def _instant(day, at):
    """Epoch of AT (HH:MM) on the local calendar day of the struct_time DAY; day 0 is the day before."""
    hour, minute = map(int, at.split(":"))
    return int(time.mktime((day.tm_year, day.tm_mon, day.tm_mday, hour, minute, 0, 0, 0, -1)))


def _today(now, at):
    return _instant(time.localtime(now), at)


def _previous_day(now, at):
    day = time.localtime(now)
    return int(time.mktime((day.tm_year, day.tm_mon, day.tm_mday - 1, *map(int, at.split(":")), 0, 0, 0, -1)))


def stored_slot(env):
    try:
        return int((Path(str(env.config.paths.state)) / SLOT_FILE).read_text().strip())
    except (OSError, ValueError):
        return None


def window_start(env, now):
    """The stored slot, or the previous calendar day's digest_at when none is stored."""
    stored = stored_slot(env)
    return stored if stored is not None else _previous_day(now, env.config.telegram.digest_at)


def epoch(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _spool_dir(env, pr):
    return Path(str(env.dirs.state)) / SPOOL / f"pr-{pr}"


def _copy(env, pr):
    """Copy the shots notify.shots would send into the repository's spool; the omitted count beside them."""
    target = _spool_dir(env, pr)
    if target.exists():
        return
    files = notify.shots(pr, str(env.dirs.ctx), limit=10 ** 6)
    if not files:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / f".pr-{pr}.{secrets.token_hex(4)}.tmp"
    temporary.mkdir()
    try:
        for path in files[:notify.SHOTS_MAX]:
            shutil.copyfile(path, temporary / path.name)
        if len(files) > notify.SHOTS_MAX:
            (temporary / OMITTED).write_text(f"{len(files) - notify.SHOTS_MAX}\n")
        temporary.rename(target)
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def spool(env, pr, merged_at, now=None):
    """Before the ctx shots of the merged PR are deleted: keep them for the digest when the PR's
    merge falls in a window not yet claimed. Never raises into the caller; False when the copy failed."""
    try:
        env = session.resolve(env)
        if not enabled(env):
            return True
        now = time.time() if now is None else now
        with statefile.locked(env.config.paths.state):
            if merged_at >= window_start(env, now):
                _copy(env, pr)
        return True
    except Exception as error:   # a spool failure never stops a merge or a cleanup
        notify.append(env.config.paths.logs, f"digest spool failed for PR #{pr}: {type(error).__name__}")
        return False


def _gh(env, repo, *args):
    result = pr_helpers.gh(*args, "-R", repo.gh_repo)
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])} failed for {repo.gh_repo}")
    return json.loads(result.stdout or "[]")


def _age(seconds):
    days = int(seconds // 86400)
    return f"{days}d" if days else f"{int(seconds // 3600)}h"


def _day_decisions(records, repo, start, end):
    """The advisor's choice decisions on REPO whose ts is in [START, END)."""
    return [r for r in records if needs_verify.is_choice(r) and r.get("repo") == repo.gh_repo
            and isinstance(r.get("ts"), (int, float)) and start <= r["ts"] < end]


def _owner_overturned(repo, issue):
    """Whether the owner's latest advisor-overturned label event on ISSUE is `labeled` (the rule of
    eligibility.owner_ready, on the owner's events only); None when the timeline cannot be read."""
    pages = eligibility.default_gh_json("api", f"repos/{repo.gh_repo}/issues/{issue}/events?per_page=100",
                                        "--paginate", "--slurp", quiet=True)
    readable, latest = eligibility.latest_label_event(pages, needs_verify.OVERTURNED_LABEL, repo.owner)
    return bool(latest and latest["event"] == "labeled") if readable else None


def _overturn_line(scope, repo, now):
    """The 30-day advisor counts per decision (ADR 0032, decision 5) from the needs-verify records filed in
    the last 30 days; "" without any. An unreadable timeline gives `unknown`, never 0."""
    decided = overturned = unreadable = 0
    for target in sorted(Path(str(scope.dirs.state)).glob("needs-verify-pr-*.json")):
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        count, filed = len(data.get("advisor") or ()), data.get("filed_at")
        if not count or not data.get("needs_verify_issue") or not isinstance(filed, (int, float)) or now - filed > ADVISOR_WINDOW:
            continue
        decided += count
        state = _owner_overturned(repo, data["needs_verify_issue"])
        if state is None:
            unreadable += 1
        elif state:
            overturned += count
    if not decided:
        return ""
    shown = f"unknown ({unreadable} issues unreadable)" if unreadable else str(overturned)
    return f"advisor decisions, 30 days: decided {decided}, overturned{':' if unreadable else ''} {shown}"


@dataclass
class Section:
    repo: str
    merged: list      # (pr dict, relation text or "", spooled count omitted)
    verify: list      # issues opened in the window
    follow_ups: list
    open_count: int
    oldest: float | None
    decisions: list = field(default_factory=list)   # the advisor's choice decisions of the window
    overturn: str = ""


def _read(env, repo, start, end, now):
    """One repository's part of the digest: raises when GitHub cannot be read."""
    merged = _merged(repo, start, end)
    fields = "number,title,url,createdAt,state"
    issues = {label: _gh(env, repo, "issue", "list", "--state", "all", "--label", label, "--limit", str(LIMIT),
                         "--json", fields) for label in ("needs-verify", "follow-up")}
    opened = lambda label: [i for i in issues[label] if start <= epoch(i["createdAt"]) < end]
    # the open count and the oldest age come from the complete read of the open issues (ADR 0032), the
    # one the verify-queue command and the pickup limit use: closed ones must not crowd them out
    queue = eligibility.list_verify_queue(eligibility.default_gh_json, repo.gh_repo)
    if queue is None:
        raise RuntimeError(f"open needs-verify issues of {repo.gh_repo} could not be read")
    return merged, opened("needs-verify"), opened("follow-up"), len(queue), (now - queue[0].created if queue else None)


def _merged(repo, start, end):
    """PRs merged in [start, end), from the pulls API ordered by update time (the search index lags a fresh merge).
    A merged PR's updated_at is not before its merged_at, so a page whose last PR was updated before START is the end."""
    found = []
    for page in range(1, MAX_PAGES + 1):
        result = pr_helpers.gh("api", f"repos/{repo.gh_repo}/pulls?state=closed&sort=updated&direction=desc"
                                      f"&per_page={PAGE}&page={page}")
        if result.returncode != 0:
            raise RuntimeError(f"gh api pulls failed for {repo.gh_repo}")
        items = json.loads(result.stdout or "[]")
        for p in items:
            if p.get("merged_at") and start <= epoch(p["merged_at"]) < end:
                found.append({"number": p["number"], "title": p["title"], "url": p["html_url"],
                              "mergedAt": p["merged_at"], "body": p.get("body") or "",
                              "headRefName": (p.get("head") or {}).get("ref", "")})
        if len(items) < PAGE or (items and epoch(items[-1]["updated_at"]) < start):
            return found
    raise RuntimeError(f"gh api pulls for {repo.gh_repo}: {MAX_PAGES} pages never reached the window start")


def relation_line(pr):
    """What the PR closed or advanced; "" when it names no issue or its markers disagree."""
    try:
        issue, completion = pr_contract.relation(pr)
    except ValueError as error:
        notify.log(f"digest: PR #{pr['number']}: {error}")
        return ""
    if not issue:
        return ""
    return f"closes #{issue}" if completion == "complete" else f"advances #{issue} (partial)"


def _blocks(sections, spooled):
    """The digest as blocks that are never cut: a heading per repository, one block per PR or issue list."""
    blocks = []
    for s in sections:
        blocks.append(f"== {s.repo}")
        for p in s.merged:
            line = f"PR #{p['number']} {p['title']}\n{p['url']}"
            if relation := relation_line(p):
                line += f"\n{relation}"
            omitted = spooled.get((s.repo, p["number"]), (None, 0))[1]
            if omitted:
                line += f"\n{omitted} more screenshots not sent: see {p['url']}"
            blocks.append(line)
        for title, issues in (("needs-verify opened", s.verify), ("follow-ups filed", s.follow_ups)):
            if issues:
                blocks.append(title + ":\n" + "\n".join(f"#{i['number']} {i['title']} {i['url']}" for i in issues))
        if s.decisions:
            blocks.append(f"advisor decisions ({len(s.decisions)}):\n" + "\n".join(
                f"{r.get('point')} {needs_verify.decision_record(r)['url']} {r['executed']}: "
                + " ".join(str(r.get("reason") or "")[:REASON_MAX].split()) for r in s.decisions))
        if s.overturn:
            blocks.append(s.overturn)
        blocks.append(_open_line(s))
    return blocks


def _open_line(s):
    return f"open needs-verify: {s.open_count}" + (f", oldest {_age(s.oldest)}" if s.oldest is not None else "")


def messages(host, blocks):
    """Blocks packed into messages under MESSAGE_MAX; a block longer than that is split, never cut."""
    out, current = [], f"baton digest on {host}"
    for block in blocks:
        for i in range(0, len(block), MESSAGE_MAX - 100):
            piece = block[i:i + MESSAGE_MAX - 100]
            if len(current) + len(piece) + 2 > MESSAGE_MAX:
                out.append(current)
                current = piece
            else:
                current += "\n\n" + piece
    out.append(current)
    return out


def _send_text(text):
    form = lambda chat, extra: (urllib.parse.urlencode({
        "chat_id": chat, "text": text, "disable_web_page_preview": "true", **dict(extra)}).encode(),
        "application/x-www-form-urlencoded")
    return notify.telegram("sendMessage", form, 15, False)


def run(env, now=None):
    """Send today's digest when its slot is due and unclaimed; returns the texts sent."""
    env = session.resolve(env)
    if not enabled(env):
        return []
    now = int(time.time() if now is None else now)
    at = env.config.telegram.digest_at
    slot = _today(now, at)
    if now < slot or (stored_slot(env) or 0) >= slot:
        return []
    before = stored_slot(env)
    start = window_start(env, now)
    sections, merged_numbers = [], {}
    records = advisor.read_records(env)
    for repo in env.config.repos:
        scope = replace(env, repo=repo, dirs=runner_config.repo_dirs(env.config.paths, repo))
        merged, verify, follow_ups, open_count, oldest = _read(scope, repo, start, slot, now)
        for p in merged:   # a PR the owner merged never reached the merge-time spool
            _copy(scope, p["number"])
        merged_numbers[repo.gh_repo] = (scope, [p["number"] for p in merged])
        sections.append(Section(repo.gh_repo, merged, verify, follow_ups, open_count, oldest,
                                _day_decisions(records, repo, start, slot), _overturn_line(scope, repo, now)))
    spooled = {}
    with statefile.locked(env.config.paths.state):
        if stored_slot(env) != before:
            return []   # another tick claimed it between the read and now
        statefile.replace(Path(str(env.config.paths.state)) / SLOT_FILE, f"{slot}\n")
        for name, (scope, numbers) in merged_numbers.items():
            for n in numbers:
                folder = _spool_dir(scope, n)
                if not folder.is_dir():
                    continue
                files = [Shot(p.name, p.read_bytes()) for p in sorted(folder.glob("*.png"))]
                note = folder / OMITTED
                omitted = int(note.read_text()) if note.is_file() else 0
                spooled[(name, n)] = (files, omitted)
                shutil.rmtree(folder, ignore_errors=True)
    empty = not any(s.merged or s.verify or s.follow_ups or s.decisions for s in sections)
    host = socket.gethostname()
    if empty:
        if env.config.telegram.digest_when_empty != "line":
            return []
        line = f"baton digest on {host}: nothing new. " + "; ".join(f"{s.repo}: {_open_line(s)}" for s in sections)
        texts = [line]
    else:
        texts = messages(host, _blocks(sections, spooled))
    for text in texts:
        if not _send_text(text):
            notify.log("digest: sendMessage failed")
            return texts   # the slot stays claimed: a failed send is not retried
    for s in sections:
        for p in s.merged:
            files = spooled.get((s.repo, p["number"]), ([], 0))[0]
            if files:
                notify.send_album(files, f"{s.repo} PR #{p['number']}: {p['title']}\n{p['url']}\n{files[0].name}",
                                  f"digest PR #{p['number']} of {s.repo}: album")
    return texts
