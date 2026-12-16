"""Shared read-only eligibility for the serve supervisor and the tick (#291, ADR 0012)."""
from conftest import no_issue_parent, open_issue_response
from dataclasses import replace
import json
import subprocess
import time

import pytest
from test_repos import TWO

from baton import checkpoint, config, eligibility, notify
from baton import pr as pr_helpers
from baton.eligibility import Candidate, RepoListing


def labelled_by_owner(event_id, login="alice"):
    return [[{"event": "labeled", "id": event_id, "label": {"name": "ready-for-agent"},
              "actor": {"login": login}}]]


class FakeGH:
    def __init__(self):
        self.calls, self.answers = [], {}

    def __call__(self, *args):
        self.calls.append(list(args))
        head = " ".join(args[:2])
        answer = self.answers.get(head)
        if head not in self.answers:
            if eligibility.parent_request(args):
                return eligibility.NO_PARENT
            if args[:2] == ("issue", "view"):
                return open_issue_response()
        if head not in self.answers and len(args) > 1 and "/sub_issues?" in args[1]:
            return [[]]    # no sub-issues unless a test says otherwise
        if callable(answer):
            answer = answer(args)
        return answer


def issue(number, labels=("ready-for-agent",), milestone="Now", blocked=None, updated="t1"):
    return {
        "number": number,
        "author": {"login": "alice"},
        "labels": [{"name": n} for n in labels],
        "milestone": {"title": milestone} if milestone else None,
        "blockedBy": {"nodes": [{"number": n, "state": s} for n, s in blocked or []], "totalCount": len(blocked or [])},
        "updatedAt": updated,
    }


def test_ready_candidates_order_by_priority_and_skip_blocked_and_non_owner(tmp_path):
    gh = FakeGH()
    gh.answers["issue list"] = [
        issue(1, ("ready-for-agent", "P3")),
        issue(2, ("ready-for-agent", "P0")),
        issue(3, ("ready-for-agent", "P1"), blocked=[(9, "OPEN")]),
        issue(4, ("ready-for-agent", "agent-wip", "P0")),
    ]
    events = {
        1: [[{"event": "labeled", "id": 1, "label": {"name": "ready-for-agent"}, "actor": {"login": "alice"}}]],
        2: [[{"event": "labeled", "id": 2, "label": {"name": "ready-for-agent"}, "actor": {"login": "alice"}}]],
        3: [[{"event": "labeled", "id": 3, "label": {"name": "ready-for-agent"}, "actor": {"login": "alice"}}]],
    }
    gh.answers["api repos/acme/app/issues/1/events?per_page=100"] = events[1]
    gh.answers["api repos/acme/app/issues/2/events?per_page=100"] = events[2]
    gh.answers["api repos/acme/app/issues/3/events?per_page=100"] = events[3]
    logs = []
    ready = eligibility.ready_candidates(gh, "acme/app", owner="alice", log=logs.append)
    assert [(c.number, c.priority) for c in ready] == [(2, 0), (1, 3)]
    assert any("blocked" in line for line in logs)


def test_a_decision_issue_is_never_a_ready_candidate():
    gh = FakeGH()
    gh.answers["issue list"] = [issue(5, ("ready-for-agent", "decision")), issue(6)]
    for n in (5, 6):
        gh.answers[f"api repos/acme/app/issues/{n}/events?per_page=100"] = labelled_by_owner(n)
    assert [c.number for c in eligibility.ready_candidates(gh, "acme/app", owner="alice")] == [6]


def test_a_milestone_has_no_effect_on_the_ready_candidates():
    gh = FakeGH()
    gh.answers["issue list"] = [
        issue(5, ("ready-for-agent", "P2"), milestone="Now"),
        issue(6, ("ready-for-agent", "P2"), milestone=None),
        issue(7, ("ready-for-agent", "P1"), milestone="Later"),
    ]
    for n in (5, 6, 7):
        gh.answers[f"api repos/acme/app/issues/{n}/events?per_page=100"] = labelled_by_owner(n)
    ready = eligibility.ready_candidates(gh, "acme/app", owner="alice")
    assert [(c.number, c.priority) for c in ready] == [(7, 1), (5, 2), (6, 2)]
    listing = next(call for call in gh.calls if call[:2] == ["issue", "list"])
    assert "milestone" not in listing[listing.index("--json") + 1].split(",")


def test_an_issue_labelled_needs_verify_is_never_a_ready_candidate():
    gh = FakeGH()
    gh.answers["issue list"] = [issue(8, ("ready-for-agent", "needs-verify")), issue(9)]
    for n in (8, 9):
        gh.answers[f"api repos/acme/app/issues/{n}/events?per_page=100"] = labelled_by_owner(n)
    ready = eligibility.ready_candidates(gh, "acme/app", owner="alice")
    assert [c.number for c in ready] == [9]


def test_owner_ready_is_cached_per_repository_issue_and_updated_at():
    gh = FakeGH()
    pages = [[{"event": "labeled", "id": 1, "label": {"name": "ready-for-agent"}, "actor": {"login": "alice"}}]]
    gh.answers["api repos/acme/app/issues/7/events?per_page=100"] = pages
    cache = {}
    assert eligibility.owner_ready(gh, "acme/app", 7, "alice", cache=cache, updated_at="t1")
    assert eligibility.owner_ready(gh, "acme/app", 7, "alice", cache=cache, updated_at="t1")
    assert len([c for c in gh.calls if c[0] == "api"]) == 1
    assert eligibility.owner_ready(gh, "acme/app", 7, "alice", cache=cache, updated_at="t2")
    assert len([c for c in gh.calls if c[0] == "api"]) == 2


def test_eligible_candidates_respect_the_cap_but_not_for_p0(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    gh = FakeGH()
    gh.answers["issue list"] = lambda args: (
        [issue(10, ("ready-for-agent", "P1")), issue(11, ("ready-for-agent", "P0"))]
        if "ready-for-agent" in args else [{"number": 5}])
    gh.answers["pr list"] = [{"number": 50, "headRefName": "agent/issue-5", "labels": []}]
    for n in (10, 11):
        gh.answers[f"api repos/acme/app/issues/{n}/events?per_page=100"] = [[
            {"event": "labeled", "id": n, "label": {"name": "ready-for-agent"}, "actor": {"login": "alice"}}]]
    result = eligibility.eligible_candidates(gh, "acme/app", state, owner="alice", cap=1)
    candidates, _ = result
    assert [(c.number, c.priority) for c in candidates] == [(11, 0)]


def test_an_issue_labelled_only_pr_ready_for_human_is_as_eligible_as_without_it(tmp_path):
    """The mirror label is display only (#971): it is no hold label and nothing reads it."""
    assert "pr-ready-for-human" not in eligibility.HOLD_LABELS
    state = tmp_path / "state"
    state.mkdir()
    gh = FakeGH()
    gh.answers["issue list"] = lambda args: (
        [issue(7, ("ready-for-agent", "pr-ready-for-human"))] if "ready-for-agent" in args else [])
    gh.answers["pr list"] = []
    gh.answers["api repos/acme/app/issues/7/events?per_page=100"] = [[
        {"event": "labeled", "id": 1, "label": {"name": "ready-for-agent"}, "actor": {"login": "alice"}}]]
    candidates, _ = eligibility.eligible_candidates(gh, "acme/app", state, owner="alice", cap=3)
    assert [c.number for c in candidates] == [7]


def test_eligible_candidates_skip_open_agent_prs_and_pending_specs(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "handoff-waiting-8-spec_comments_read_failed.json").write_text("{}")
    gh = FakeGH()
    gh.answers["issue list"] = lambda args: (
        [issue(7, ("ready-for-agent", "P1")), issue(8, ("ready-for-agent", "P1"))]
        if "ready-for-agent" in args else [])
    gh.answers["pr list"] = [{"number": 70, "headRefName": "agent/issue-7", "labels": []}]
    for n in (7, 8):
        gh.answers[f"api repos/acme/app/issues/{n}/events?per_page=100"] = [[
            {"event": "labeled", "id": n, "label": {"name": "ready-for-agent"}, "actor": {"login": "alice"}}]]
    candidates, prs = eligibility.eligible_candidates(
        gh, "acme/app", state, owner="alice", cap=3)
    assert candidates == []
    assert prs == gh.answers["pr list"]   # the listing reads its in-flight work from these


@pytest.mark.parametrize("label, branch, expected", [
    ("agent-review", "feature/x", True),
    ("agent-fix", "agent/issue-4", True),
    ("agent-fix", "feature/x", False),
])
def test_list_repository_detects_in_flight_from_github_labels(tmp_path, label, branch, expected):
    gh = FakeGH()
    gh.answers["issue list"] = []
    gh.answers["pr list"] = [{"number": 1, "headRefName": branch, "labels": [{"name": label}]}]
    listing = eligibility.list_repository(gh, "acme/app", tmp_path, owner="alice", cap=1)
    assert listing.in_flight is expected and not listing.failed


def test_list_repository_detects_in_flight_from_local_state_alone(tmp_path):
    (tmp_path / "pr-opening-3.json").write_text("{}")
    gh = FakeGH()
    gh.answers["issue list"] = []
    gh.answers["pr list"] = []
    listing = eligibility.list_repository(gh, "acme/app", tmp_path, owner="alice", cap=1)
    assert listing.in_flight and not listing.failed


def test_a_set_aside_opening_record_is_not_in_flight(tmp_path):
    (tmp_path / "pr-opening-3.json.stuck-20261203T000000Z").write_text("{}")
    gh = FakeGH()
    gh.answers["issue list"] = []
    gh.answers["pr list"] = []
    listing = eligibility.list_repository(gh, "acme/app", tmp_path, owner="alice", cap=1)
    assert not listing.in_flight and not listing.failed


def test_list_repository_marks_a_failed_listing(tmp_path):
    gh = FakeGH()
    gh.answers["issue list"] = None
    listing = eligibility.list_repository(gh, "acme/app", tmp_path, owner="alice", cap=1)
    assert listing.failed and listing.candidates == []


def flight_gh(prs, open_issues):
    """A listing with nothing ready: PRS {number: (branch, *labels)}, OPEN_ISSUES {number: labels}."""
    gh = FakeGH()
    gh.answers["pr list"] = [
        {"number": n, "headRefName": branch, "labels": [{"name": x} for x in labels], "body": "Fixes #5"}
        for n, (branch, *labels) in prs.items()]
    gh.answers["issue list"] = lambda args: (
        [] if "--label" in args else
        [{"number": n, "labels": [{"name": x} for x in labels]} for n, labels in open_issues.items()])
    return gh


def label_calls(gh):
    return [c for c in gh.calls if c[:2] == ["issue", "list"] and "--label" not in c]


def test_each_in_flight_kind_gets_its_linked_issue_and_rank(tmp_path):
    for name in ("handoff-waiting-3-spec_comments_read_failed.json",
                 "handoff-retry-4-spec_comments_read_failed.json",     # its issue is closed
                 "pr-opening-20.json",
                 "handoff-retry-21-review_comment_post_failed.json",
                 "fix-push-waiting-22",
                 "handoff-waiting-23-fix_push_failed.json"):
        (tmp_path / name).write_text("{}")
    for pr, values in {11: {}, 12: {}, 15: {"ISSUE": "5"}, 17: {}, 19: {"post_waiting": "1"}}.items():
        checkpoint.write(tmp_path / f"review-pending-{pr}", {"pr": str(pr), **values})
    gh = flight_gh(
        {11: ("agent/issue-5",), 12: ("cursor/issue-6",), 13: ("agent/issue-7", "agent-fix"),
         14: ("agent/issue-8", "agent-review"), 15: ("feature/x",), 16: ("feature/y", "agent-review"),
         18: ("agent/issue-99", "agent-review"), 19: ("agent/issue-5",), 22: ("agent/issue-5",)},
        {3: ["P1"], 5: ["P3"], 6: [], 7: ["p0"], 8: ["P2", "P3"]})
    listing = eligibility.list_repository(gh, "acme/app", tmp_path, owner="alice", cap=1)
    never = eligibility.NEVER
    assert not listing.failed and listing.in_flight
    assert {(i.kind, i.number): (i.issue, i.rank) for i in listing.items} == {
        ("spec", "3"): ("3", 1), ("spec", "4"): ("", never),
        ("pr", "11"): ("5", 3), ("pr", "12"): ("6", 4),
        ("pr", "13"): ("7", 0), ("pr", "14"): ("8", 2),
        ("pr", "15"): ("", never), ("pr", "16"): ("", never),
        ("pr", "17"): ("", never), ("pr", "18"): ("", never), ("pr", "19"): ("", never),
        ("opening", "20"): ("", never), ("pr", "21"): ("", never),
        ("pr", "22"): ("", never), ("pr", "23"): ("", never)}
    assert listing.rank == never and len(label_calls(gh)) == 1


def test_a_repository_competes_at_the_best_rank_of_its_items(tmp_path):
    gh = flight_gh({13: ("agent/issue-7", "agent-fix"), 14: ("agent/issue-8", "agent-review")},
                   {7: ["P3"], 8: ["P1"]})
    listing = eligibility.list_repository(gh, "acme/app", tmp_path, owner="alice", cap=1)
    assert (listing.rank, listing.waiting) == (1, "8")


def test_without_a_preemptible_item_the_labels_are_not_listed(tmp_path):
    gh = flight_gh({16: ("feature/y", "agent-review")}, {})
    listing = eligibility.list_repository(gh, "acme/app", tmp_path, owner="alice", cap=1)
    assert listing.rank == eligibility.NEVER and label_calls(gh) == []


def test_list_repository_ignores_an_unpublished_review_checkpoint(tmp_path):
    temporary = tmp_path / "review-pending-11.1234.tmp"
    checkpoint.write(temporary, {"pr": "11"})
    gh = flight_gh({11: ("agent/issue-5",)}, {5: ["P2"]})

    listing = eligibility.list_repository(gh, "acme/app", tmp_path, owner="alice", cap=1)

    assert not listing.failed and not listing.in_flight
    assert listing.items == []
    assert label_calls(gh) == []

    temporary.rename(tmp_path / "review-pending-11")
    listing = eligibility.list_repository(gh, "acme/app", tmp_path, owner="alice", cap=1)

    assert not listing.failed and listing.in_flight
    assert [(item.kind, item.number, item.issue, item.rank) for item in listing.items] == [("pr", "11", "5", 2)]
    assert len(label_calls(gh)) == 1


def test_a_failed_labels_call_is_a_failed_listing(tmp_path):
    gh = flight_gh({13: ("agent/issue-7", "agent-fix")}, {})
    gh.answers["issue list"] = lambda args: [] if "--label" in args else None
    listing = eligibility.list_repository(gh, "acme/app", tmp_path, owner="alice", cap=1)
    assert listing.failed


def test_an_unreadable_owner_check_is_not_cached():
    gh = FakeGH()
    cache = {}
    assert not eligibility.owner_ready(gh, "acme/app", 7, "alice", cache=cache, updated_at="t1")
    gh.answers["api repos/acme/app/issues/7/events?per_page=100"] = labelled_by_owner(7)
    assert eligibility.owner_ready(gh, "acme/app", 7, "alice", cache=cache, updated_at="t1")


def test_the_listing_reads_every_page_of_prs_and_wip_issues_past_100(tmp_path):
    gh = FakeGH()
    gh.answers["issue list"] = lambda args: (
        [issue(7, ("ready-for-agent", "P1")), issue(500, ("ready-for-agent", "P1"))]
        if "ready-for-agent" in args else [{"number": n} for n in range(1000, 1100)])
    first = [{"number": n, "headRefName": f"feature/{n}", "labels": []} for n in range(100)]
    gh.answers["pr list"] = first
    for n in (7, 500):
        gh.answers[f"api repos/acme/app/issues/{n}/events?per_page=100"] = labelled_by_owner(n)
    gh.answers["api repos/acme/app/pulls?state=open&per_page=100"] = [
        [{"number": p["number"], "head": {"ref": p["headRefName"]}, "labels": []} for p in first],
        [{"number": 101, "head": {"ref": "agent/issue-7"}, "labels": [{"name": "agent-review"}]},
         {"number": 102, "head": {"ref": "agent/issue-600"}, "labels": []}]]
    gh.answers["api repos/acme/app/issues?state=open&labels=agent-wip&per_page=100"] = [
        [{"number": n} for n in range(1000, 1100)], [{"number": 600}]]
    gh.answers["api repos/acme/app/issues?state=open&per_page=100"] = [
        [{"number": n, "labels": []} for n in range(1000, 1100)],
        [{"number": 7, "labels": [{"name": "P2"}]}, {"number": 101, "labels": [], "pull_request": {}}]]
    listing = eligibility.list_repository(gh, "acme/app", tmp_path, owner="alice", cap=1)
    assert (listing.rank, listing.waiting) == (2, "7")   # #7 is labelled on page 2 of the issues
    # #7 has a PR on page 2; #600 (page 2 of both) holds the only slot, so #500 is capped.
    assert listing.in_flight and listing.candidates == [] and not listing.failed


# --- one listing pass: bounded, stoppable, read-only ------------------------------------------------
REPOS = ["acme/app", "acme/shop"]


def two_repos(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(TWO.replace("~/", f"{tmp_path}/home/"))
    return config.load(path)


class PassGH:
    """A whole listing for any repository; every call takes SECONDS of the fake clock."""
    def __init__(self, seconds=0):
        self.t, self.seconds, self.calls = 0.0, seconds, []

    def __call__(self, *args):
        self.calls.append(args)
        self.t += self.seconds
        if eligibility.parent_request(args):
            return eligibility.NO_PARENT
        if args[0] == "api" and "labels=needs-verify" in args[1]:
            return [[]]
        if args[0] == "api" and "/sub_issues?" in args[1]:
            return [[]]
        if args[0] == "api":
            return labelled_by_owner(1, "acme-owner" if "acme/app" in args[1] else "alice")
        if args[:2] == ("issue", "list") and "ready-for-agent" in args:
            return [issue(1, ("ready-for-agent", "claude-found"))]
        return []


def test_list_due_lists_every_repository_without_a_write(tmp_path):
    gh = PassGH()
    found = eligibility.list_due(two_repos(tmp_path), REPOS, gh_json=gh, clock=lambda: gh.t)
    assert [[c.number for c in found[name].candidates] for name in REPOS] == [[1], [1]]
    for call in gh.calls:
        assert call[:2] in (("issue", "list"), ("pr", "list")) or call[0] == "api"
        assert not {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"} & set(call)


def test_list_due_fails_the_repositories_not_listed_within_the_pass_budget(tmp_path):
    gh = PassGH(seconds=10)   # six calls per repository: 60 s for the first one
    found = eligibility.list_due(two_repos(tmp_path), REPOS, gh_json=gh, clock=lambda: gh.t)
    assert not found["acme/app"].failed and found["acme/shop"].failed
    assert len(gh.calls) == 6


def test_list_due_stops_between_calls(tmp_path):
    gh, lines = PassGH(), []
    found = eligibility.list_due(two_repos(tmp_path), REPOS, gh_json=gh, clock=lambda: gh.t,
                                 stop=lambda: len(gh.calls) >= 1, log=lines.append)
    assert len(gh.calls) == 1
    assert all(found[name].failed for name in REPOS)
    assert lines[-1:] == ["acme/app: listing failed (stopped)"]


def stub_gh(monkeypatch, call, now, sleep=lambda seconds: None):
    """list_due over the real gh path: pr.call stubbed, wall clock NOW[0], notifications silenced."""
    monkeypatch.setattr(pr_helpers, "call", call)
    monkeypatch.setattr(pr_helpers, "sleep", sleep)
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(notify, "log", lambda *args, **kwargs: None)


@pytest.mark.parametrize("budget, bound", [(60, 20), (5, 5)])
def test_a_listing_call_and_its_retries_end_within_the_call_and_pass_bounds(tmp_path, monkeypatch, budget, bound):
    now, limits = [1000.0], []

    def call(*args, input=None, limit=None, kill=False):
        limits.append(limit)
        now[0] += limit   # GitHub hangs until the call is killed
        return subprocess.CompletedProcess(["gh", *args], 1, "", "HTTP 502")

    stub_gh(monkeypatch, call, now, lambda seconds: now.__setitem__(0, now[0] + seconds))
    eligibility.list_due(two_repos(tmp_path), REPOS[:1], clock=lambda: now[0], budget=budget)
    assert limits == [bound]
    assert now[0] - 1000 == bound


def test_a_parent_read_uses_the_current_app_and_the_listing_call_bound(tmp_path, monkeypatch):
    app = object()
    loaded = replace(two_repos(tmp_path), github_app=app)
    reads = []

    def gh(*args, **kwargs):
        if args[0] == "api" and args[1].endswith("/parent"):
            reads.append((kwargs.get("app"), kwargs.get("limit"), kwargs["until"]))
            return no_issue_parent(args)
        if args[0] == "api" and "/events?" in args[1]:
            return done(args, out=json.dumps(labelled_by_owner(1, "acme-owner")))
        if args[0] == "api":
            return done(args, out="[[]]")
        if args[:2] == ("issue", "list") and "ready-for-agent" in args:
            return done(args, out=json.dumps([issue(1)]))
        return done(args)

    monkeypatch.setattr(pr_helpers, "gh", gh)
    monkeypatch.setattr(time, "time", lambda: 1000.0)
    found = eligibility.list_due(loaded, REPOS[:1], clock=lambda: 0, call_limit=5)
    assert [candidate.number for candidate in found[REPOS[0]].candidates] == [1]
    assert reads == [(app, 5, 1005.0)]


# --- the reason of a failed listing in runner.log (#1027) -------------------------------------------
def listing_lines(tmp_path, monkeypatch, call, repos=REPOS, *, advance=0, budget=60, gh_json=None):
    """list_due over the real gh path with pr.call stubbed (each call takes ADVANCE s of list_due's clock);
    returns (found, the lines logged)."""
    now, lines, mono = [1000.0], [], [0.0]

    def stub(*args, input=None, limit=None, kill=False):
        mono[0] += advance
        return call(args)

    stub_gh(monkeypatch, stub, now)
    found = eligibility.list_due(two_repos(tmp_path), repos, clock=lambda: mono[0], budget=budget,
                                 log=lines.append, gh_json=gh_json)
    return found, lines


def failures(lines):
    return [line for line in lines if ": listing failed" in line]


def done(args, code=0, out="[]", err=""):
    return subprocess.CompletedProcess(["gh", *args], code, out, err)


def test_a_failed_gh_call_is_named_in_the_listing_failed_line(tmp_path, monkeypatch):
    found, lines = listing_lines(tmp_path, monkeypatch, lambda args: done(
        args, 1, "", "HTTP 403: API rate limit exceeded"), REPOS[:1])
    assert found["acme/app"].failed
    assert failures(lines) == ["acme/app: listing failed (gh: HTTP 403: API rate limit exceeded)"]


def test_a_token_in_the_gh_stderr_is_redacted_from_the_listing_failed_line(tmp_path, monkeypatch):
    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    _, lines = listing_lines(tmp_path, monkeypatch, lambda args: done(
        args, 1, "", f"HTTP 401: bad credentials {token}"), REPOS[:1])
    assert len(failures(lines)) == 1 and failures(lines)[0].startswith("acme/app: listing failed (gh: HTTP 401")
    assert token not in failures(lines)[0]


def test_a_pass_budget_cut_before_list_repository_is_logged(tmp_path):
    gh, lines = PassGH(seconds=10), []
    found = eligibility.list_due(two_repos(tmp_path), REPOS, gh_json=gh, clock=lambda: gh.t, log=lines.append)
    assert found["acme/shop"].failed
    assert failures(lines) == ["acme/shop: listing failed (pass budget reached)"]


def test_a_pass_budget_cut_inside_bounded_is_logged(tmp_path):
    class Late(PassGH):
        def __call__(self, *args):
            self.t = 10_000.0   # the first call reaches the deadline; the next one is cut off
            return super().__call__(*args)

    gh, lines = Late(), []
    found = eligibility.list_due(two_repos(tmp_path), REPOS[:1], gh_json=gh, clock=lambda: gh.t, log=lines.append)
    assert found["acme/app"].failed
    assert failures(lines) == ["acme/app: listing failed (pass budget reached)"]


def test_an_exception_is_logged_by_type_without_its_message(tmp_path):
    def gh(*args):
        raise KeyError("secret-message")

    lines = []
    found = eligibility.list_due(two_repos(tmp_path), REPOS[:1], gh_json=gh, log=lines.append)
    assert found["acme/app"].failed
    assert failures(lines) == ["acme/app: listing failed (exception KeyError)"]


def test_a_zero_exit_gh_call_with_an_unreadable_body_is_logged(tmp_path, monkeypatch):
    found, lines = listing_lines(tmp_path, monkeypatch, lambda args: done(args, 0, "<html>not json"), REPOS[:1])
    assert found["acme/app"].failed
    assert failures(lines) == ["acme/app: listing failed (unreadable response)"]


def test_a_later_unreadable_response_does_not_hide_the_last_failed_gh_result(tmp_path, monkeypatch):
    def call(args):
        if args[0] == "api":
            return done(args, 1, "", "HTTP 403: Resource not accessible")
        if args[:2] == ("pr", "list"):
            return done(args, 0, "<html>not json")
        if args[:2] == ("issue", "list") and "ready-for-agent" in args:
            return done(args, 0, json.dumps([issue(1, ("ready-for-agent", "claude-found"))]))
        return done(args)

    found, lines = listing_lines(tmp_path, monkeypatch, call, REPOS[:1])
    assert found["acme/app"].failed
    assert failures(lines) == ["acme/app: listing failed (gh: HTTP 403: Resource not accessible)"]


def test_a_repository_cut_off_by_the_budget_does_not_log_the_previous_repositorys_stderr(tmp_path, monkeypatch):
    found, lines = listing_lines(tmp_path, monkeypatch, lambda args: done(
        args, 1, "", "HTTP 403: API rate limit exceeded"), advance=100)
    assert all(found[name].failed for name in REPOS)
    assert failures(lines) == ["acme/app: listing failed (gh: HTTP 403: API rate limit exceeded)",
                               "acme/shop: listing failed (pass budget reached)"]


def test_rank_orders_in_flight_hour_idle_candidates_then_plain():
    due = ["a", "b", "c", "d"]
    order = ["a", "b", "c", "d"]
    listings = {
        "a": RepoListing("a", candidates=[Candidate(1, 3)]),
        "b": RepoListing("b", in_flight=True),
        "c": RepoListing("c", candidates=[Candidate(9, 0)]),
        "d": RepoListing("d", failed=True),
    }
    # Hour-idle: a has had no child for an hour; b is in-flight so group 1.
    got = eligibility.rank(due, listings, order=order, last_child={"b": 0, "c": 3500}, born=0, now=3600,
                           suppress=())
    assert got[0] == ("b", None, True)            # in-flight
    assert got[1] == ("a", None, True)            # hour-idle (outranked P3 does not start)
    assert got[2] == ("c", "9", False)            # P0 candidate
    assert got[3] == ("d", None, False)           # failed listing → plain


def test_rank_skips_a_suppressed_assignment():
    due = ["a", "b"]
    listings = {
        "a": RepoListing("a", candidates=[Candidate(1, 0)]),
        "b": RepoListing("b", candidates=[Candidate(2, 1)]),
    }
    got = eligibility.rank(due, listings, order=due, last_child={}, born=0, now=0,
                           suppress={("a", "issue", "1")})
    assert got[0] == ("b", "2", False)


def test_a_suppressed_no_new_issue_turn_does_not_suppress_the_plain_turn():
    listings = {name: RepoListing(name, in_flight=True) for name in ("a", "b")}
    got = eligibility.rank(["a", "b"], listings, order=["a", "b"], last_child={}, born=0, now=0,
                           suppress={("a", "no-new", ""), ("b", "no-new", "")})
    assert got == [("a", None, False), ("b", None, False)]


def test_rank_breaks_equal_priority_ties_by_weight():
    listings = {
        "a": RepoListing("a", candidates=[Candidate(1, 1)]),
        "b": RepoListing("b", candidates=[Candidate(2, 1)]),
    }
    got = eligibility.rank(["a", "b"], listings, order=["a", "b"], last_child={}, born=0, now=0,
                           weight=lambda name: {"a": 1, "b": 5}[name])
    assert got[0] == ("b", "2", False)
    assert got[1] == ("a", "1", False)


def test_rank_equal_weight_keeps_rotation():
    listings = {
        "a": RepoListing("a", candidates=[Candidate(3, 1)]),
        "b": RepoListing("b", candidates=[Candidate(1, 1)]),
    }
    got = eligibility.rank(["a", "b"], listings, order=["a", "b"], last_child={}, born=0, now=0)
    assert got[0] == ("a", "3", False)
    assert got[1] == ("b", "1", False)


def test_rank_priority_beats_weight():
    listings = {
        "a": RepoListing("a", candidates=[Candidate(1, 1)]),
        "b": RepoListing("b", candidates=[Candidate(2, 2)]),
    }
    got = eligibility.rank(["a", "b"], listings, order=["a", "b"], last_child={}, born=0, now=0,
                           weight=lambda name: {"a": 1, "b": 5}[name])
    assert got[0] == ("a", "1", False)
    assert got[1] == ("b", "2", False)


# --- the needs-verify queue pauses pickup (ADR 0032, decision 7) ---------------------------------------
def queue_issue(number, created="2026-12-01T09:00:00Z", **extra):
    return {"number": number, "title": f"Verify #{number}", "html_url": f"https://github.com/acme/app/issues/{number}",
            "created_at": created, **extra}


class QueueGH(FakeGH):
    """One repository with a ready P0 and a ready P2 issue, and a needs-verify queue of PAGES."""
    def __init__(self, pages, in_review=False):
        super().__init__()
        self.pages = pages
        self.answers["issue list"] = lambda args: (
            [issue(10, ("ready-for-agent", "P2")), issue(11, ("ready-for-agent", "P0"))]
            if "ready-for-agent" in args else [])
        self.answers["pr list"] = [{"number": 50, "headRefName": "agent/issue-5", "labels": [{"name": "agent-review"}]}] \
            if in_review else []
        for n in (10, 11):
            self.answers[f"api repos/acme/app/issues/{n}/events?per_page=100"] = [[
                {"event": "labeled", "id": n, "label": {"name": "ready-for-agent"}, "actor": {"login": "alice"}}]]

    def __call__(self, *args):
        if args[0] == "api" and "labels=needs-verify" in args[1]:
            self.calls.append(list(args))
            return self.pages
        return super().__call__(*args)


def queue_of(count):
    return [[queue_issue(n) for n in range(100, 100 + count)]]


@pytest.mark.parametrize("pages, offered", [
    (queue_of(3), [11, 10]),                      # one below the limit of 4: eligible again
    (queue_of(4), []),                            # at the limit: every priority waits, P0 included
    (queue_of(5), []),
    ([[queue_issue(1)] * 2, [queue_issue(2)] * 2], []),   # the count spans pages
    (None, []),                                   # unreadable
    ([[queue_issue(1)], "garbage"], []),          # malformed later page
    ([[queue_issue(1), {"number": 2}]], []),      # malformed item
    ([[queue_issue(n, pull_request={}) for n in range(100, 110)]], [11, 10]),   # PRs are no issues
])
def test_the_needs_verify_limit_decides_the_candidates(tmp_path, pages, offered):
    state = tmp_path / "state"
    state.mkdir()
    listing = eligibility.list_repository(QueueGH(pages), "acme/app", state, owner="alice", cap=5, verify_limit=4)
    assert [c.number for c in listing.candidates] == offered
    assert not listing.failed


def test_a_blocked_queue_still_reports_in_flight_work(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "pr-opening-7.json").write_text("{}")
    for pages in (queue_of(4), None):
        listing = eligibility.list_repository(QueueGH(pages), "acme/app", state, owner="alice", cap=5, verify_limit=4)
        assert listing.candidates == [] and listing.in_flight and not listing.failed
        assert [(i.kind, i.number) for i in listing.items] == [("opening", "7")]


def test_list_due_applies_each_repositorys_own_limit(tmp_path):
    cfg = two_repos(tmp_path)
    cfg = replace(cfg, repos=(replace(cfg.repos[0], needs_verify_limit=2), replace(cfg.repos[1], needs_verify_limit=5)))

    class Both(PassGH):
        def __call__(self, *args):
            if args[0] == "api" and "labels=needs-verify" in args[1]:
                return queue_of(3)
            return super().__call__(*args)

    gh = Both()
    found = eligibility.list_due(cfg, REPOS, gh_json=gh, clock=lambda: gh.t)
    assert [[c.number for c in found[name].candidates] for name in REPOS] == [[], [1]]


def test_the_queue_read_orders_oldest_first_and_skips_pull_requests():
    pages = [[queue_issue(7, "2026-12-02T00:00:00Z"), queue_issue(9, "2026-12-01T00:00:00Z", pull_request={})],
             [queue_issue(3, "2026-12-02T00:00:00Z"), queue_issue(5, "2026-11-30T00:00:00Z")]]
    rows = eligibility.list_verify_queue(lambda *args: pages, "acme/app")
    assert [r.number for r in rows] == [5, 3, 7]


@pytest.mark.parametrize("created", ["2026-12-01", "2026-12-01T09:00:00", "20261201", "", None])
def test_a_timestamp_without_an_explicit_offset_makes_the_queue_unreadable(created):
    assert eligibility.list_verify_queue(lambda *args: [[queue_issue(1, created)]], "acme/app") is None


def test_a_queue_read_that_uses_the_pass_budget_does_not_fail_the_in_flight_ranking(tmp_path):
    """The labels that rank an in-flight PR are read before the queue, so a queue call that ends at the
    pass deadline leaves the listing whole, with no candidate offered."""
    class SlowQueue(PassGH):
        def __call__(self, *args):
            if args[:2] == ("pr", "list"):
                self.calls.append(args)
                return [{"number": 50, "headRefName": "agent/issue-5", "labels": [{"name": "agent-review"}]}]
            if args[0] == "api" and "labels=needs-verify" in args[1]:
                self.t = 10_000.0
                return None   # the queue call reaches the deadline and is unavailable
            return super().__call__(*args)

    gh = SlowQueue()
    found = eligibility.list_due(two_repos(tmp_path), ["acme/app"], gh_json=gh, clock=lambda: gh.t)
    listing = found["acme/app"]
    assert not listing.failed and listing.in_flight and [i.number for i in listing.items] == ["50"]
    assert listing.candidates == []
