"""The daily Telegram digest (ADR 0031, #523): driven through tick.housekeeping and tick.Tick.cleanup,
with the Telegram requests captured the way tests/test_notify.py does and the slot file read directly.
Real Sessions over a two-repository config; `gh` is a per-repository fake."""
import calendar
import json
import os
import shutil
import subprocess
import time
import urllib.parse

import pytest

from conftest import INTAKE, runner_log, write_decision

from baton import advisor, digest, initialization, needs_verify, notify, pr as pr_helpers, session, tick
from test_notify import PNG, Telegram
from test_repos import TWO, load

APP, SHOP = "acme/app", "acme/shop"
DAY = 86400


def at(day, hm):
    """Epoch of 2026-12-DAY at HM, host local time (the tests run in UTC)."""
    hour, minute = map(int, hm.split(":"))
    return calendar.timegm((2026, 12, day, hour, minute, 0))


def stamp(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


class World:
    """What `gh` answers, per repository: merged and closed PRs, issues, and the failures asked for."""

    def __init__(self):
        self.prs = {APP: [], SHOP: []}
        self.issues = {APP: [], SHOP: []}
        self.fail_issues = False
        self.fail_queue = False
        self.unindexed = set()
        self.events = {}   # (repo, issue number) -> the issue's timeline events, or None when unreadable

    def pr(self, repo, number, title, merged, body="", branch="agent/issue-5", state="MERGED"):
        self.prs[repo].append({"number": number, "title": title, "url": f"https://github.com/{repo}/pull/{number}",
                               "mergedAt": stamp(merged) if merged else None, "state": state,
                               "body": body, "headRefName": branch})

    def issue(self, repo, number, label, created, state="OPEN"):
        self.issues[repo].append({"number": number, "title": f"{label} {number}", "labels": [{"name": label}],
                                  "url": f"https://github.com/{repo}/issues/{number}",
                                  "createdAt": stamp(created), "state": state})

    def gh(self, *args, **kwargs):
        out = ""
        if args[0] == "api":   # the pulls API: current, newest update first, paged
            path, _, query = args[1].partition("?")
            q = urllib.parse.parse_qs(query)
            if "/issues/" in path and path.endswith("/events"):
                repo, _, number = path.removeprefix("repos/").removesuffix("/events").partition("/issues/")
                events = self.events.get((repo, int(number)))
                if events is None:
                    return subprocess.CompletedProcess(args, 1, "", "boom")
                return subprocess.CompletedProcess(args, 0, json.dumps([events]), "")
            if path.endswith("/issues"):   # the open needs-verify queue, as `--paginate --slurp` returns it
                if self.fail_queue:
                    return subprocess.CompletedProcess(args, 1, "", "boom")
                found = sorted((i for i in self.issues[path.removeprefix("repos/").removesuffix("/issues")]
                                if q["labels"][0] in [l["name"] for l in i["labels"]] and i["state"] == "OPEN"),
                               key=lambda i: i["createdAt"], reverse=True)   # newest first, as GitHub lists
                rows = [{"number": i["number"], "title": i["title"], "html_url": i["url"], "created_at": i["createdAt"]}
                        for i in found]
                pages = [rows[n:n + 100] for n in range(0, len(rows), 100)] or [[]]
                return subprocess.CompletedProcess(args, 0, json.dumps(pages), "")
            repo = path.removeprefix("repos/").removesuffix("/pulls")
            per, page = int(q["per_page"][0]), int(q["page"][0])
            closed = sorted(self.prs[repo], key=lambda p: p["mergedAt"] or "", reverse=True)
            out = json.dumps([{"number": p["number"], "title": p["title"], "html_url": p["url"],
                               "merged_at": p["mergedAt"], "updated_at": p["mergedAt"] or "1970-01-01T00:00:00Z",
                               "body": p["body"], "head": {"ref": p["headRefName"]}}
                              for p in closed[(page - 1) * per:page * per] if p["state"] in ("MERGED", "CLOSED")])
            return subprocess.CompletedProcess(args, 0, out, "")
        repo = args[args.index("-R") + 1]
        if args[:2] == ("pr", "list"):
            # the search index lags: a PR in self.unindexed is missing whenever --search is used
            out = json.dumps([p for p in self.prs[repo] if p["state"] == "MERGED"
                              and not ("--search" in args and p["number"] in self.unindexed)])
        elif args[:2] == ("issue", "list"):
            if self.fail_issues:
                return subprocess.CompletedProcess(args, 1, "", "boom")
            label = args[args.index("--label") + 1]
            wanted = args[args.index("--state") + 1]
            found = [i for i in self.issues[repo] if label in [l["name"] for l in i["labels"]]
                     and wanted in ("all", i["state"].lower())]
            found.sort(key=lambda i: i["createdAt"], reverse=True)   # newest created first, capped like gh
            out = json.dumps(found[:int(args[args.index("--limit") + 1])])
        elif args[:2] == ("pr", "view"):
            found = [p for p in self.prs[repo] if str(p["number"]) == args[2]]
            if "--jq" in args:
                field = args[args.index("--jq") + 1].lstrip(".")
                out = (found[0][field] or "") if found else ""
            else:
                out = json.dumps({"state": found[0]["state"], "mergedAt": found[0]["mergedAt"] or ""}) if found else ""
        return subprocess.CompletedProcess(args, 0, out, "")


class Host:
    pass


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    home = tmp_path / "home"
    (home / ".config/baton").mkdir(parents=True)
    token = home / ".config/baton/telegram.env"
    token.write_text("TELEGRAM_BOT_TOKEN=test-secret\nTELEGRAM_CHAT_ID=42\n")
    token.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    h = Host()
    h.text = TWO + '[telegram]\nenv_file = "~/.config/baton/telegram.env"\ndigest_at = "09:00"\n'
    h.tmp, h.world, h.telegram, h.now = tmp_path, World(), Telegram(), at(4, "10:00")
    monkeypatch.setattr(notify.urllib.request, "urlopen", h.telegram.urlopen)
    monkeypatch.setattr(notify.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(pr_helpers, "gh", h.world.gh)

    def build(text=None):
        h.config = load(tmp_path, text or h.text)
        initialization.prepare(h.config)
        monkeypatch.setenv("LOGS", str(h.config.paths.logs))
        h.sessions = [session.create(h.config, {"HOME": str(home), "PATH": "/usr/bin:/bin"}, repo)
                      for repo in h.config.repos]
        return h
    h.build = build
    h.ticks = lambda: [tick.Tick(s, (), clock=lambda: h.now) for s in h.sessions]
    h.housekeeping = lambda: tick.housekeeping(h.ticks()[0])
    h.slot = h.build().config.paths.state / "digest-slot"
    h.spool = lambda s: s.dirs.state / "digest-shots"
    def request(i):
        if h.telegram.method(i) == "sendMessage":
            return {k: v[0] for k, v in urllib.parse.parse_qs(h.telegram.requests[i][1].decode()).items()}
        return h.telegram.form(i)
    h.sent = lambda: [(h.telegram.method(i), request(i)) for i in range(len(h.telegram.requests))]
    h.texts = lambda: [f["text"] for m, f in h.sent() if m == "sendMessage"]
    h.albums = lambda: [f for m, f in h.sent() if m != "sendMessage"]
    return h


def shots(session_, pr, count=2, directory="ctx"):
    folder = (session_.dirs.ctx if directory == "ctx" else session_.dirs.state / "digest-shots") / f"pr-{pr}"
    folder = session_.dirs.ctx / f"pr-{pr}-shots" if directory == "ctx" else folder
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (folder / f"{i + 1:02d}-view.png").write_bytes(PNG)
    return folder


def cleanup(h, which):
    """What a tick's cleanup does to the finished PRs of repository WHICH (0 app, 1 shop)."""
    t = h.ticks()[which]
    t.pending_specs = lambda: {}
    t.fix_push_episodes = lambda: {}
    session.bind(t.env)
    t.cleanup()


def slot_value(h):
    return int(h.slot.read_text())


def album_names(form):
    return [m["media"] for m in json.loads(form["media"])]


# --- the window and what it lists -------------------------------------------------------------------

def test_two_repositories_list_their_merged_prs_with_relation_and_albums(host):
    w, (app, shop) = host.world, host.build().sessions
    w.pr(APP, 7, "Add thing", at(3, "20:00"), body="Closes #5\n")
    w.pr(APP, 8, "Tweak thing", at(4, "02:00"), body="Refs #6\n", branch="feature/x")
    w.pr(APP, 9, "Abandoned", None, state="CLOSED")
    w.pr(SHOP, 7, "Shop thing", at(4, "01:00"), body="Refs #2\n", branch="feature/y")
    shots(app, 7)
    shots(app, 9)
    shots(shop, 7, count=3)
    shots(app, 8)
    cleanup(host, 0)   # PR 7 and 8 spooled, ctx emptied; PR 9 is closed: deleted, never spooled
    shots(shop, 7, count=3)
    host.housekeeping()   # PR 7 of shop is still only in ctx
    text = "\n".join(host.texts())
    for needle in ("https://github.com/acme/app/pull/7", "Add thing", "https://github.com/acme/app/pull/8",
                   "Shop thing", "https://github.com/acme/shop/pull/7"):
        assert needle in text
    assert "closes #5" in text and "#6" in text and "Abandoned" not in text
    assert not (app.dirs.ctx / "pr-7-shots").exists()
    assert sorted(len(album_names(a)) for a in host.albums()) == [2, 2, 3]
    assert not (host.spool(app) / "pr-9").exists()
    assert not list(host.spool(app).glob("pr-*")) and not list(host.spool(shop).glob("pr-*"))
    assert "baton [" not in text and "acme" in text
    assert slot_value(host) == at(4, "09:00")


def test_the_process_time_zone_is_back_in_step_with_TZ_after_a_host_test():
    """Must stay right after a `host` test and run under a TZ other than UTC to mean anything."""
    before = (time.timezone, time.altzone, time.tzname)
    time.tzset()
    assert (time.timezone, time.altzone, time.tzname) == before


def test_a_pr_past_the_photo_limit_shows_its_url_and_the_omitted_count(host):
    app = host.build().sessions[0]
    host.world.pr(APP, 7, "Many", at(4, "02:00"))
    shots(app, 7, count=23)
    host.housekeeping()
    assert [len(album_names(a)) for a in host.albums()] == [10, 10]
    text = "\n".join(host.texts())
    assert "3 more" in text and "https://github.com/acme/app/pull/7" in text


def test_a_pr_without_screenshots_is_still_listed(host):
    host.build()
    host.world.pr(APP, 7, "No shots", at(4, "02:00"))
    host.housekeeping()
    assert "No shots" in "\n".join(host.texts()) and not host.albums()


def test_a_pr_merged_after_the_slot_is_listed_in_the_next_digest_and_its_spool_survives(host):
    app = host.build().sessions[0]
    host.world.pr(APP, 7, "Early", at(4, "08:00"))
    host.world.pr(APP, 8, "Late", at(4, "09:30"))
    shots(app, 7)
    shots(app, 8)
    host.housekeeping()
    first = "\n".join(host.texts())
    assert "Early" in first and "Late" not in first
    assert not (host.spool(app) / "pr-7").exists()
    cleanup(host, 0)   # the claimed window's PR 7 is not spooled again; PR 8 (after the slot) is
    assert not (host.spool(app) / "pr-7").exists() and (host.spool(app) / "pr-8").is_dir()
    host.now = at(5, "09:05")
    host.telegram.requests.clear()
    host.housekeeping()
    second = "\n".join(host.texts())
    assert "Late" in second and "Early" not in second and len(host.albums()) == 1
    assert slot_value(host) == at(5, "09:00")


def test_the_window_of_a_first_send_starts_at_the_previous_days_digest_time(host):
    host.build()
    host.world.pr(APP, 7, "Old", at(3, "08:59"))
    host.world.pr(APP, 8, "Edge", at(3, "09:00"))
    host.housekeeping()
    text = "\n".join(host.texts())
    assert "Edge" in text and "Old" not in text


def test_one_digest_covers_a_gap_of_several_days(host):
    host.build()
    host.slot.parent.mkdir(parents=True, exist_ok=True)
    host.slot.write_text(f"{at(1, '09:00')}\n")
    host.world.pr(APP, 7, "Monday", at(2, "12:00"))
    host.housekeeping()
    assert "Monday" in "\n".join(host.texts()) and slot_value(host) == at(4, "09:00")


def test_a_relation_error_still_lists_the_pr_and_claims_the_slot(host):
    host.build()
    host.world.pr(APP, 7, "Conflicting", at(4, "02:00"),
                  body="<!-- baton-task issue=5 completion=partial -->\n<!-- baton-task issue=6 completion=complete -->",
                  branch="feature/x")
    host.housekeeping()
    text = "\n".join(host.texts())
    assert "Conflicting" in text and "https://github.com/acme/app/pull/7" in text
    assert "#5" not in text and "#6" not in text
    assert slot_value(host) == at(4, "09:00")


def test_new_needs_verify_and_follow_up_issues_and_the_open_count_with_the_oldest_age(host):
    host.build()
    host.world.pr(APP, 7, "Something", at(4, "02:00"))
    host.world.issue(APP, 31, "needs-verify", at(3, "15:00"))
    host.world.issue(APP, 32, "needs-verify", at(4, "09:30"))        # after the slot: next window
    host.world.issue(APP, 30, "needs-verify", at(1, "09:00"))        # old, still open
    host.world.issue(APP, 29, "needs-verify", at(1, "08:00"), state="CLOSED")
    host.world.issue(APP, 41, "follow-up", at(4, "05:00"))
    host.housekeeping()
    text = "\n".join(host.texts())
    assert "needs-verify 31" in text and "needs-verify 30" not in text and "needs-verify 32" not in text
    assert "follow-up 41" in text
    assert "open needs-verify: 3" in text and "oldest 3d" in text   # opened Dec 1 09:00, now Dec 4 10:00


def test_an_empty_window_sends_nothing_by_default_but_still_claims(host):
    host.build()
    host.housekeeping()
    assert host.telegram.requests == [] and slot_value(host) == at(4, "09:00")


def test_an_empty_window_sends_one_line_with_the_open_counts_when_asked(host):
    host.build(host.text + 'digest_when_empty = "line"\n')
    host.world.issue(APP, 30, "needs-verify", at(1, "09:00"))
    host.housekeeping()
    assert len(host.telegram.requests) == 1
    text = host.texts()[0]
    assert "\n" not in text.strip() and "acme/app" in text and "1" in text and "3d" in text


# --- delivery ----------------------------------------------------------------------------------------

def test_a_slot_is_sent_once_even_across_a_restart(host):
    host.build()
    host.world.pr(APP, 7, "Once", at(4, "02:00"))
    host.housekeeping()
    count = len(host.telegram.requests)
    assert count
    host.now = at(4, "11:00")
    host.housekeeping()
    host.build()
    host.housekeeping()
    assert len(host.telegram.requests) == count


def test_nothing_is_sent_before_the_digest_time_or_without_digest_at(host):
    host.build()
    host.world.pr(APP, 7, "Early bird", at(3, "20:00"))
    host.now = at(4, "08:59")
    host.housekeeping()
    assert host.telegram.requests == [] and not host.slot.exists()
    host.now = at(4, "10:00")
    host.build(host.text.replace('digest_at = "09:00"\n', ""))
    host.housekeeping()
    assert host.telegram.requests == [] and not host.slot.exists()


def test_a_failed_send_is_not_retried_and_leaves_no_spool_behind(host):
    app = host.build().sessions[0]
    host.world.pr(APP, 7, "Doomed", at(4, "02:00"))
    shots(app, 7)
    host.telegram.fail = [OSError("down")] * 20   # a transport failure: telegram() answers False
    host.housekeeping()
    tries = len(host.telegram.requests)
    assert tries and {host.telegram.method(i) for i in range(tries)} == {"sendMessage"}   # no album follows
    assert "digest: sendMessage failed" in runner_log(host.config.paths.logs)
    assert slot_value(host) == at(4, "09:00") and not list(host.spool(app).glob("pr-*"))
    host.telegram.fail = []
    host.housekeeping()
    assert len(host.telegram.requests) == tries


def test_a_tick_that_stops_before_the_claim_leaves_the_slot_for_the_next_tick(host):
    app = host.build().sessions[0]
    host.world.pr(APP, 7, "Patient", at(4, "02:00"))
    host.world.fail_issues = True
    host.housekeeping()
    assert not host.slot.exists() and host.telegram.requests == []
    host.world.fail_issues = False
    host.housekeeping()
    assert "Patient" in "\n".join(host.texts()) and slot_value(host) == at(4, "09:00")


# --- the screenshot spool ------------------------------------------------------------------------------

@pytest.mark.parametrize("before", ["digest time", "a tick that raised before the claim"])
def test_shots_deleted_before_the_first_claim_still_reach_the_first_digest(host, before, monkeypatch):
    app = host.build().sessions[0]
    host.world.pr(APP, 7, "Spooled", at(4, "02:00"))
    shots(app, 7)
    if before == "digest time":
        host.now = at(4, "08:00")
        host.housekeeping()
    else:
        host.world.fail_issues = True
        host.housekeeping()
        host.world.fail_issues = False
    assert not host.slot.exists()
    cleanup(host, 0)
    assert not (app.dirs.ctx / "pr-7-shots").exists() and (host.spool(app) / "pr-7").is_dir()
    host.now = at(4, "10:00")
    host.housekeeping()
    assert [len(album_names(a)) for a in host.albums()] == [2]


def test_nothing_is_spooled_without_digest_at(host):
    app = host.build(host.text.replace('digest_at = "09:00"\n', "")).sessions[0]
    host.world.pr(APP, 7, "Plain", at(4, "02:00"))
    shots(app, 7)
    cleanup(host, 0)
    assert not (app.dirs.ctx / "pr-7-shots").exists() and not host.spool(app).exists()


def test_a_prs_merged_before_the_claimed_slot_is_not_spooled_by_cleanup(host):
    app = host.build().sessions[0]
    host.slot.parent.mkdir(parents=True, exist_ok=True)
    host.slot.write_text(f"{at(4, '09:00')}\n")
    host.world.pr(APP, 7, "Claimed", at(4, "08:00"))
    shots(app, 7)
    cleanup(host, 0)
    assert not (app.dirs.ctx / "pr-7-shots").exists() and not (host.spool(app) / "pr-7").exists()


def test_the_same_pr_number_in_two_repositories_keeps_separate_copies(host):
    app, shop = host.build().sessions
    host.world.pr(APP, 7, "App seven", at(4, "02:00"))
    host.world.pr(SHOP, 7, "Shop seven", at(4, "03:00"))
    shots(app, 7, count=2)
    shots(shop, 7, count=3)
    cleanup(host, 0)
    cleanup(host, 1)
    assert len(list((host.spool(app) / "pr-7").glob("*.png"))) == 2
    assert len(list((host.spool(shop) / "pr-7").glob("*.png"))) == 3
    host.housekeeping()
    assert sorted(len(album_names(a)) for a in host.albums()) == [2, 3]


def test_the_spool_is_untouched_when_the_digest_is_not_configured(host):
    host.build(TWO)   # no [telegram]
    host.world.pr(APP, 7, "Quiet", at(4, "02:00"))
    host.housekeeping()
    assert host.telegram.requests == []


# --- advisor decisions and their overturn count (ADR 0032 decision 5, #925) --------------------------

def decision(host, number, ts, repo=APP, executed="retry_step", item="7", **fields):
    write_decision(host.sessions[0], f"d{number}", executed, ts=ts, repo=repo, item=item, **fields)


def filed(host, pr, issue, decisions, at_=None, repo=0, events=None):
    """A needs-verify record with an issue and DECISIONS advisor entries, and the issue's timeline."""
    scope = host.sessions[repo]
    needs_verify.write(needs_verify.path(scope.dirs.state, pr), {
        "pr": str(pr), "title": "t", "url": "u", "issue": "", "checks": [], "findings": [], "shots": [],
        "needs_verify_issue": issue, "filed_at": at_ or host.now - DAY,
        "advisor": [{"decision_id": f"f{pr}-{n}"} for n in range(decisions)]})
    host.world.events[(scope.repo.gh_repo, issue)] = events if events is not None else []


def label_event(number, event, login, label="advisor-overturned"):
    return {"id": number, "event": event, "label": {"name": label}, "actor": {"login": login}}


def overturn_line(host):
    [line] = [l for l in "\n".join(host.texts()).splitlines() if l.startswith("advisor decisions, 30 days")]
    return line


def test_the_digest_lists_the_days_choice_decisions_per_decision(host):
    host.build()
    decision(host, 1, at(4, "02:00"), reason="r" * 200)
    decision(host, 2, at(4, "03:00"), executed="handoff")
    decision(host, 3, at(2, "03:00"))                          # before the window
    decision(host, 4, at(4, "03:00"), repo=SHOP, item="9")
    decision(host, 5, at(4, "03:00"), executed="standard_tier", **INTAKE)   # observe-only intake: no stop
    host.housekeeping()
    text = "\n".join(t for t in host.texts() if "== acme/app" in t)   # not the advisor's own digest message
    assert "advisor decisions (1):" in text and "why d5" not in text
    assert "dev_verify_failed https://github.com/acme/app/pull/7 retry_step: " + "r" * 160 in text
    assert "r" * 161 not in text and "why d2" not in text and "why d3" not in text
    assert "https://github.com/acme/shop/pull/9" in text


def test_the_30_day_counts_are_per_decision_and_follow_the_owners_latest_label_event(host):
    host.build()
    owner = host.config.repos[0].owner
    host.world.pr(APP, 7, "x", at(4, "02:00"))
    filed(host, 10, 501, 2, events=[label_event(1, "labeled", owner)])                   # overturned: 2
    filed(host, 11, 502, 1, events=[label_event(2, "labeled", "stranger")])              # not the owner's label
    filed(host, 12, 503, 1, events=[label_event(3, "labeled", owner), label_event(4, "unlabeled", owner)])
    filed(host, 13, 504, 3, at_=host.now - 31 * DAY, events=[label_event(5, "labeled", owner)])   # too old
    host.housekeeping()
    assert "decided 4, overturned 2" in overturn_line(host)


@pytest.mark.parametrize("events", [None, [{"event": "labeled", "id": 1, "label": "advisor-overturned"}],
                                    [{"event": "labeled", "id": 1, "label": {"name": "advisor-overturned"},
                                      "actor": {"login": 42}}]])
def test_an_unreadable_timeline_shows_unknown_never_zero(host, events):
    host.build()
    host.world.pr(APP, 7, "x", at(4, "02:00"))
    filed(host, 10, 501, 2)
    host.world.events[(APP, 501)] = events
    host.housekeeping()
    line = overturn_line(host)
    assert "decided 2" in line and "overturned: unknown (1 issues unreadable)" in line


def test_the_advisor_digest_state_is_a_different_file(host):
    host.build()
    host.housekeeping()
    stamp_file = host.config.paths.state / "advisor" / "digest-last"
    assert slot_value(host) == at(4, "09:00")
    assert stamp_file.is_file() and stamp_file != host.slot and stamp_file.read_text().strip() != host.slot.read_text().strip()


def test_a_pr_the_search_index_has_not_caught_up_with_is_still_listed(host):
    host.build()
    host.world.pr(APP, 7, "Fresh merge", at(4, "08:59"))
    host.world.unindexed = {7}
    host.housekeeping()
    assert "Fresh merge" in "\n".join(host.texts())


def test_the_oldest_open_needs_verify_is_found_behind_newer_closed_ones(host, monkeypatch):
    host.build()
    monkeypatch.setattr(digest, "LIMIT", 3)
    host.world.issue(APP, 30, "needs-verify", at(1, "09:00"))
    for n in range(31, 36):
        host.world.issue(APP, n, "needs-verify", at(2, "09:00") + n, state="CLOSED")
    host.world.issue(APP, 36, "needs-verify", at(3, "12:00"))
    host.world.issue(APP, 41, "follow-up", at(4, "05:00"))
    host.housekeeping()
    assert "open needs-verify: 2, oldest 3d" in "\n".join(host.texts())


def test_a_merge_time_that_cannot_be_read_keeps_the_ctx_shots(host):
    app = host.build().sessions[0]
    host.world.pr(APP, 7, "Unreadable", None)
    host.world.prs[APP][0]["state"] = "MERGED"   # merged, but mergedAt came back empty
    shots(app, 7)
    cleanup(host, 0)
    assert (app.dirs.ctx / "pr-7-shots").is_dir()


def test_the_open_count_and_oldest_age_read_every_page_past_the_old_cap(host):
    host.build()
    host.world.issue(APP, 1, "needs-verify", at(1, "09:00"))   # the oldest sits on the last page
    for n in range(2, 603):   # past the 500-issue cap
        host.world.issue(APP, n, "needs-verify", at(3, "09:00") + n)
    host.world.issue(APP, 300, "needs-verify", at(3, "10:00"), state="CLOSED")
    host.world.issue(APP, 301, "follow-up", at(4, "05:00"))
    host.housekeeping()
    assert "open needs-verify: 602, oldest 3d" in "\n".join(host.texts())


def test_an_unreadable_open_queue_fails_the_digest_read(host):
    host.build()
    host.world.fail_queue = True
    host.world.issue(APP, 31, "needs-verify", at(3, "15:00"))
    host.housekeeping()
    assert host.texts() == []
