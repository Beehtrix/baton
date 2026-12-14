"""The closing check run (#483, ADR 0021): reads, vendor role and tier, detached worktree, verdicts."""
import json
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from test_tick import ctx, env  # noqa: F401  (fixtures)

from baton import closing_check, pr, tick
from baton.common import Deferred
from baton.config import GitHubApp

REAL_GH = pr.gh   # the retry wrapper itself, before a fixture replaces it
SUBS = [{"number": 11, "state": "closed", "state_reason": "completed", "title": "First", "repository_url": None},
        {"number": 12, "state": "closed", "state_reason": "not_planned", "title": "Second", "repository_url": None}]
PARENT = {"title": "Parent", "body": "Do both", "comments": [
    {"author": {"login": "owner"}, "body": "OWNER-WORDS"}, {"author": {"login": "stranger"}, "body": "EXTERNAL-WORDS"}]}


def pr_node(n, title):
    return {"number": n, "title": title, "url": f"https://github.com/owner/app/pull/{n}",
            "repository": {"nameWithOwner": "owner/app"}}


def page(nodes, more=False, grok=None):
    return {"data": {"repository": {"issue": {"closedByPullRequestsReferences": {
        "nodes": nodes, "pageInfo": {"hasNextPage": more, "endCursor": grok}}}}}}


class Router:
    """The `gh` calls of a closing check; every call is kept. A value that is a CompletedProcess is returned as is."""

    def __init__(self):
        self.calls = []
        self.view = PARENT
        self.subs = SUBS
        self.login = {"login": "Baton-Bot"}
        self.comments = []        # the REST comments of the parent; a value that is a CompletedProcess is returned as is
        self.events = [[{"id": 5, "event": "closed", "created_at": "2026-01-01T00:00:00Z"}]]
        self.post_ok, self.post_lands, self.close_ok, self.remove_ok, self.state = True, True, True, True, None
        self.post_stderr = "boom"
        self.poster = "baton-bot"   # the login a posted summary lands under
        self.graphql = {(11, None): page([pr_node(101, "PR one first page")], True, "c1"),
                        (11, "c1"): page([pr_node(102, "PR one second page")]),
                        (12, None): page([])}

    def __call__(self, *args, **kwargs):
        self.calls.append(list(args))
        if args[:2] == ("issue", "view"):
            return self.done(args, self.view)
        if args[0] == "api" and "/sub_issues?" in args[1]:
            return self.done(args, [self.subs] if isinstance(self.subs, list) else self.subs)
        if args[:2] == ("api", "graphql"):
            number = int(next(a for a in args if a.startswith("number=")).removeprefix("number="))
            grok = next((a.removeprefix("endCursor=") for a in args if a.startswith("endCursor=")), None)
            return self.done(args, self.graphql[(number, grok)])
        if args == ("api", "user"):
            return self.done(args, self.login)
        if args[0] == "api" and args[1].endswith("/issues/7/comments"):
            return self.done(args, [self.comments] if isinstance(self.comments, list) else self.comments)
        if args[0] == "api" and args[1].endswith("/issues/7/events"):
            return self.done(args, self.events)
        if args[:2] == ("issue", "comment"):
            if self.post_lands:
                self.comments.append({"user": {"login": self.poster}, "created_at": "2026-01-02T00:00:00Z",
                                      "body": args[args.index("--body") + 1]})
            return self.done(args, "" if self.post_ok else subprocess.CompletedProcess(args, 1, "", self.post_stderr))
        if "PATCH" in args:
            if self.close_ok in (True, "lost"):
                self.state = {"state": "closed", "state_reason": next(x for x in args if x.startswith("state_reason=")).split("=")[1]}
            return self.done(args, failure(args) if self.close_ok in (False, "lost") else "{}")
        if args[0] == "api" and args[1].endswith("/issues/7"):
            return self.done(args, self.state or {"state": "open", "state_reason": None})
        if args[:2] == ("issue", "edit"):
            return self.done(args, "" if self.remove_ok else failure(args))
        raise AssertionError(f"unexpected gh call {args}")

    @staticmethod
    def done(args, value):
        if isinstance(value, subprocess.CompletedProcess):
            return value
        return subprocess.CompletedProcess(args, 0, value if isinstance(value, str) else json.dumps(value), "")

    def writes(self):
        return [c for c in self.calls if tuple(c[:2]) not in (("issue", "view"), ("api", "graphql"), ("api", "user"))
                and not (c[0] == "api" and any(part in c[1] for part in ("/sub_issues?", "/comments", "/events"))
                         and "PATCH" not in c) and c != ["api", "repos/owner/app/issues/7"]]


def failure(args=()):
    return subprocess.CompletedProcess(args, 1, "", "boom")


@pytest.fixture
def check(ctx, monkeypatch):
    """A tick for parent 7 with a fake gh, a recorded dispatch, git and handoff; `run()` runs the check."""
    gh = Router()
    monkeypatch.setattr(closing_check.pr_helpers, "gh", gh)
    state = type("State", (), {})()
    state.gh, state.dispatched, state.git, state.handoffs = gh, [], [], []
    state.out = {"rc": 0, "status": "success", "outcome": "SPEC: handoff", "reply": "Because.", "model": "", "defer": "",
                 "log": "", "interrupted": False, "denial_retried": False, "discarded": False, "no_verdict": False}

    def dispatched(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None, **kw):
        state.dispatched.append({"vendor": vendor, "role": role, "prompt": prompt, "cwd": cwd, "settings": settings,
                                 "tier": env.runtime.tiers.get("spec_review"), "issue": env.runtime.issue})
        return state.out
    monkeypatch.setattr(closing_check.dispatch, "dispatch", dispatched)
    monkeypatch.setattr(closing_check.git_retry, "run",
                        lambda cmd, **kw: state.git.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(closing_check.owner_handoff, "perform",
                        lambda env, reason, **kw: state.handoffs.append((reason, kw)))
    monkeypatch.setattr(tick.Tick, "pick_vendor", lambda self, role, *a, **k: state.roles.append(role) or "codex")
    state.roles = []
    state.tick = ctx.make()
    state.run = lambda: closing_check.run(state.tick, "7")
    return state


def test_the_closing_check_runs_as_the_spec_reviewer_at_the_light_tier_in_a_detached_worktree(check):
    assert check.run() == 80
    [run] = check.dispatched
    assert (run["vendor"], run["role"], run["tier"], run["issue"]) == ("codex", "spec_review", "light", "7")
    assert run["settings"].endswith("review-settings.json") and check.roles == ["spec_reviewer"]
    add, remove = check.git
    assert add[-3:] == ["--detach", run["cwd"], "origin/main"] and "-b" not in add and "branch" not in add
    assert remove[-3:] == ["remove", "--force", run["cwd"]]   # removed after the run


def test_the_worktree_is_removed_when_the_run_raises(check, monkeypatch):
    monkeypatch.setattr(closing_check.dispatch, "dispatch", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        check.run()
    assert check.git[-1][-3:-1] == ["remove", "--force"]


def test_the_prompt_holds_the_trusted_context_and_every_page_of_closing_prs(check):
    check.run()
    prompt = check.dispatched[0]["prompt"]
    assert "OWNER-WORDS" in prompt and "EXTERNAL-WORDS" not in prompt
    assert "PR one first page" in prompt and "PR one second page" in prompt   # a two-page result, whole
    assert "state_reason=completed" in prompt and "state_reason=not_planned" in prompt
    assert "Only a `state_reason` of `completed` counts" in prompt and "SPEC: close not_planned" in prompt
    assert "RESULT:" not in prompt   # the only terminal lines offered are the SPEC verdicts


def test_an_empty_parent_body_is_read_normally(check):
    check.gh.view = {**PARENT, "body": ""}
    assert check.run() == 80 and len(check.dispatched) == 1


@pytest.mark.parametrize("what, change", [
    ("parent read fails", lambda gh: setattr(gh, "view", failure())),
    ("parent not json", lambda gh: setattr(gh, "view", "{")),
    ("parent not an object", lambda gh: setattr(gh, "view", "[]")),
    ("comments not a list", lambda gh: setattr(gh, "view", {"title": "t", "body": "b", "comments": {}})),
    ("no title or body", lambda gh: setattr(gh, "view", {"comments": []})),
    ("a null comment", lambda gh: setattr(gh, "view", {"title": "t", "body": "b", "comments": [None]})),
    ("a comment without a string body", lambda gh: setattr(gh, "view", {"title": "t", "body": "b", "comments": [{"body": 3}]})),
    ("a comment author without a login string", lambda gh: setattr(
        gh, "view", {"title": "t", "body": "b", "comments": [{"body": "x", "author": {"login": 3}}]})),
    ("sub-issue read fails", lambda gh: setattr(gh, "subs", failure())),
    ("first closing-PR page fails", lambda gh: gh.graphql.update({(11, None): failure()})),
    ("a later closing-PR page fails", lambda gh: gh.graphql.update({(11, "c1"): failure()})),
    ("a GraphQL errors entry", lambda gh: gh.graphql.update({(12, None): {**page([]), "errors": [{"message": "x"}]}})),
    ("an issue missing from data", lambda gh: gh.graphql.update({(12, None): {"data": {"repository": None}}})),
    ("a next page without a grok", lambda gh: gh.graphql.update({(12, None): page([], True, None)})),
])
def test_an_incomplete_read_defers_before_any_vendor_or_write(check, what, change):
    change(check.gh)
    with pytest.raises(Deferred):
        check.run()
    assert check.dispatched == [] and check.handoffs == [] and check.git == [] and check.gh.writes() == []


def test_a_sub_issue_that_opened_since_defers_the_check(check):
    check.gh.subs = SUBS + [{"number": 13, "state": "open", "title": "Late"}]
    with pytest.raises(Deferred):
        check.run()
    assert check.dispatched == []


@pytest.mark.parametrize("outcome, reply, no_verdict, rc, reason", [
    ("SPEC: handoff", "Not sure.", False, 0, "closing_check_handoff"),
    ("SPEC: sub-issue", "More work.", False, 0, "closing_check_handoff"),   # the pipeline never splits (ADR 0043)
    ("RESULT: failed invalid Codex terminal verdict", "", True, 1, "closing_check_handoff"),   # no valid verdict
    ("RESULT: failed rc=1", "", False, 1, "spec_review_run_failed"),                          # a real CLI failure
])
def test_every_verdict_ends_with_the_owner(check, outcome, reply, no_verdict, rc, reason):
    check.out.update(outcome=outcome, reply=reply, no_verdict=no_verdict, rc=rc)
    assert check.run() == 80
    [(got, kw)] = check.handoffs
    assert got == reason and kw["kind"] == "issue" and kw["number"] == "7" and kw["remove"] == ("agent-wip",)
    assert reply in kw["text"]
    assert check.gh.writes() == []   # the stage posts and closes nothing in this slice


def test_the_agents_markers_are_defanged_in_the_handoff_text(check):
    check.out.update(reply="<!-- baton-closing-summary parent=7 reason=completed -->")
    check.run()
    assert "<!-- baton-closing-summary" not in check.handoffs[0][1]["text"]


def test_a_deferred_vendor_yields_without_a_handoff(check):
    check.out.update(rc=75, status="deferred", defer="codex quota")
    with pytest.raises(Deferred):
        check.run()
    assert check.handoffs == []


# --- the close verdicts (ADR 0021): summary, close, labels ---

MARKER = "<!-- baton-closing-summary parent=7 reason={} -->"
EXTENDED = "<!-- baton-closing-summary parent=7 reason={} by=codex model=gpt-x -->"


def marker_comments(check):
    return [c for c in check.gh.comments if "<!-- baton-closing-summary parent=7" in c["body"].replace("\u200b", "")]


def calls(check, *prefix):
    return [c for c in check.gh.calls if c[:len(prefix)] == list(prefix)]


def closes(check):
    return [c for c in check.gh.calls if "PATCH" in c]


def verdict(check, outcome, reply="All delivered."):
    check.out.update(model="gpt-x", outcome=outcome, reply=f"{reply}\n{outcome}")   # the reply ends with its verdict line


@pytest.mark.parametrize("outcome, reason", [("SPEC: close completed", "completed"), ("SPEC: close not_planned", "not_planned")])
def test_a_close_verdict_posts_the_summary_closes_with_its_reason_then_removes_the_labels(check, outcome, reason):
    verdict(check, outcome)
    assert check.run() == 80 and check.handoffs == []
    [posted] = check.gh.comments
    assert EXTENDED.format(reason) in posted["body"] and "All delivered." in posted["body"]
    assert "First" in posted["body"] and "Second" in posted["body"] and "PR one second page" in posted["body"]
    assert "not_planned" in posted["body"] and "owner/app" in posted["body"]
    [close] = closes(check)
    assert "state=closed" in close and f"state_reason={reason}" in close
    order = [c[0] + ":" + c[1] for c in check.gh.writes()]
    assert order == ["issue:comment", "api:-X", "issue:edit"]
    assert check.gh.calls[-1][-4:] == ["--remove-label", "ready-for-agent", "--remove-label", "agent-wip"]


def test_an_unreadable_comment_lookup_defers_with_no_post_and_no_close(check):
    verdict(check, "SPEC: close completed")
    check.gh.comments = failure()
    with pytest.raises(Deferred):
        check.run()
    assert check.gh.writes() == [] and check.handoffs == []


@pytest.mark.parametrize("what, change", [("login", lambda gh: setattr(gh, "login", failure())),
                                          ("events", lambda gh: setattr(gh, "events", failure()))])
def test_an_unreadable_login_or_events_read_defers(check, what, change):
    verdict(check, "SPEC: close completed")
    change(check.gh)
    with pytest.raises(Deferred):
        check.run()
    assert check.gh.writes() == []


def test_a_lost_post_response_whose_comment_landed_closes_in_the_same_tick_with_one_summary(check):
    verdict(check, "SPEC: close completed")
    check.gh.post_ok = False
    assert check.run() == 80
    assert len(marker_comments(check)) == 1 and len(closes(check)) == 1


def test_a_post_the_read_back_does_not_find_defers_and_the_next_tick_posts_no_second_summary(check):
    verdict(check, "SPEC: close completed")
    check.gh.post_ok = check.gh.post_lands = False
    with pytest.raises(Deferred):
        check.run()
    assert closes(check) == [] and check.handoffs == []
    check.gh.comments.append({"user": {"login": "baton-bot"}, "created_at": "2026-01-02T00:00:00Z",
                              "body": MARKER.format("completed")})   # it became visible
    check.gh.post_ok = check.gh.post_lands = True
    posts = len(calls(check, "issue", "comment"))
    assert check.run() == 80
    assert len(calls(check, "issue", "comment")) == posts and len(closes(check)) == 1


def test_a_failed_close_keeps_the_marker_and_ready_for_agent_and_the_next_tick_retries_it(check):
    verdict(check, "SPEC: close not_planned")
    check.gh.close_ok = False
    assert check.run() == 80
    assert len(marker_comments(check)) == 1
    assert calls(check, "issue", "edit")[0][-2:] == ["--remove-label", "agent-wip"]
    assert "ready-for-agent" not in calls(check, "issue", "edit")[0]
    check.gh.close_ok = True
    assert check.run() == 80
    assert len(marker_comments(check)) == 1 and "state_reason=not_planned" in closes(check)[-1]


def test_a_close_that_is_not_confirmed_by_the_read_back_leaves_the_labels(check):
    verdict(check, "SPEC: close completed")
    check.gh.close_ok = None   # the PATCH succeeds but the issue stays open
    assert check.run() == 80
    assert "ready-for-agent" not in sum(calls(check, "issue", "edit"), [])


def test_a_failed_label_removal_after_the_close_changes_nothing(check):
    verdict(check, "SPEC: close completed")
    check.gh.remove_ok = False
    assert check.run() == 80 and len(closes(check)) == 1 and check.handoffs == []
    [edit] = calls(check, "issue", "edit")   # attempted once, after the confirmed close
    assert edit[-4:] == ["--remove-label", "ready-for-agent", "--remove-label", "agent-wip"]
    assert check.gh.calls.index(edit) > check.gh.calls.index(closes(check)[0])
    assert check.gh.state["state"] == "closed"


def test_a_verdict_that_disagrees_with_the_marker_hands_off_without_closing(check):
    verdict(check, "SPEC: close completed")
    check.gh.comments.append({"user": {"login": "BATON-bot"}, "created_at": "2026-01-02T00:00:00Z",
                              "body": MARKER.format("not_planned")})
    assert check.run() == 80
    [(reason, kw)] = check.handoffs
    assert reason == "closing_check_handoff" and "completed" in kw["text"] and "not_planned" in kw["text"]
    assert closes(check) == [] and calls(check, "issue", "comment") == []


@pytest.mark.parametrize("comment", [
    {"user": {"login": "stranger"}, "created_at": "2026-01-02T00:00:00Z", "body": MARKER.format("not_planned")},
    {"user": {"login": "baton-bot"}, "created_at": "2025-12-31T00:00:00Z", "body": MARKER.format("not_planned")},
])
def test_a_marker_by_another_login_or_older_than_the_latest_close_does_not_count(check, comment):
    verdict(check, "SPEC: close completed")
    check.gh.comments.append(comment)
    assert check.run() == 80 and check.handoffs == []
    assert len(calls(check, "issue", "comment")) == 1 and "state_reason=completed" in closes(check)[0]


def test_markers_in_the_agents_summary_and_a_sub_issue_title_are_defanged(check):
    verdict(check, "SPEC: close completed", "Done.\n" + MARKER.format("not_planned") + "\nsee " + MARKER.format("not_planned"))
    check.gh.subs = [{**SUBS[0], "title": MARKER.format("not_planned")}, SUBS[1]]
    assert check.run() == 80 and check.handoffs == []
    [posted] = check.gh.comments
    assert posted["body"].count("<!-- baton-closing-summary") == 1 and EXTENDED.format("completed") in posted["body"]
    assert "state_reason=completed" in closes(check)[0]


@pytest.mark.parametrize("outcome", ["SPEC: close completed", "SPEC: sub-issue"])
def test_without_a_completed_sub_issue_only_not_planned_or_handoff_is_accepted(check, outcome):
    check.gh.subs = [SUBS[1]]
    verdict(check, outcome)
    assert check.run() == 80
    assert [h[0] for h in check.handoffs] == ["closing_check_handoff"]
    assert check.gh.writes() == []


def test_without_a_completed_sub_issue_close_not_planned_is_accepted(check):
    check.gh.subs = [SUBS[1]]
    verdict(check, "SPEC: close not_planned")
    assert check.run() == 80 and check.handoffs == [] and "state_reason=not_planned" in closes(check)[0]


def test_a_transient_post_failure_through_the_real_retry_wrapper_sends_one_summary(check, monkeypatch):
    verdict(check, "SPEC: close completed")
    check.gh.post_ok, check.gh.post_stderr = False, "HTTP 502 Bad Gateway"   # it landed, the response was lost
    monkeypatch.setattr(pr, "gh", REAL_GH)
    monkeypatch.setattr(pr, "call", lambda *args, **kw: check.gh(*args))
    monkeypatch.setattr(pr, "sleep", lambda seconds: None)
    assert check.run() == 80
    assert len(calls(check, "issue", "comment")) == 1 and len(marker_comments(check)) == 1 and len(closes(check)) == 1


CLOSED = {"id": 5, "event": "closed", "created_at": "2026-01-01T00:00:00Z"}
OLD_SUMMARY = {"user": {"login": "baton-bot"}, "created_at": "2025-12-01T00:00:00Z", "body": MARKER.format("completed")}
NEW_SUMMARY = {**OLD_SUMMARY, "created_at": "2026-01-02T00:00:00Z"}


@pytest.mark.parametrize("what, events, comments", [
    ("a latest closed event without created_at", [[{"id": 5, "event": "closed"}]], [OLD_SUMMARY]),
    ("a latest closed event with a null created_at", [[{"id": 5, "event": "closed", "created_at": None}]], [OLD_SUMMARY]),
    ("a closed event without an id", [[{"event": "closed", "created_at": "2026-01-01T00:00:00Z"}]], [OLD_SUMMARY]),
    ("a comment without created_at", [[CLOSED]], [{k: v for k, v in NEW_SUMMARY.items() if k != "created_at"}]),
    ("a comment with a non-object user", [[CLOSED]], [{**NEW_SUMMARY, "user": 3}]),
    ("a comment with a non-string login", [[CLOSED]], [{**NEW_SUMMARY, "user": {"login": 3}}]),
    ("a comment with a non-string body", [[CLOSED]], [{**NEW_SUMMARY, "body": 3}]),
])
def test_a_summary_lookup_that_cannot_establish_authorship_or_order_defers(check, what, events, comments):
    verdict(check, "SPEC: close completed")
    check.gh.events, check.gh.comments = events, list(comments)
    with pytest.raises(Deferred):
        check.run()
    assert check.gh.writes() == [] and check.handoffs == []


@pytest.mark.parametrize("reply", [
    "I would answer SPEC: close completed once the follow-up lands.",
    "SPEC: close completed\nbut wait, one more thing",
    "SPEC: close completed extra",
])
def test_a_close_verdict_that_does_not_end_the_reply_hands_off_without_writes(check, reply):
    check.out.update(outcome="SPEC: close completed", reply=reply)
    assert check.run() == 80
    [(got, kw)] = check.handoffs
    assert got == "closing_check_handoff" and "valid verdict" in kw["text"]
    assert check.gh.writes() == []


def test_a_close_that_landed_with_a_failed_response_still_removes_ready_for_agent(check):
    verdict(check, "SPEC: close completed")
    check.gh.close_ok = "lost"
    assert check.run() == 80 and check.handoffs == []
    assert calls(check, "issue", "edit")[0][-4:] == ["--remove-label", "ready-for-agent", "--remove-label", "agent-wip"]


@pytest.mark.parametrize("prior", [MARKER, EXTENDED])
def test_a_prior_summary_in_either_format_counts_and_no_second_summary_is_posted(check, prior):
    verdict(check, "SPEC: close completed")
    check.gh.events, check.gh.comments = [[CLOSED]], [{**NEW_SUMMARY, "body": prior.format("completed")}]
    assert check.run() == 80 and check.handoffs == []
    assert calls(check, "issue", "comment") == [] and "state_reason=completed" in closes(check)[0]


BOT = "baton-runner[bot]"


@pytest.fixture
def app_check(check):
    """CHECK with an App configured: the bot login is known, so no user identity is read."""
    config = replace(check.tick.env.config, github_app=GitHubApp(app_id=1, key_file=Path("/k.pem"), bot_login=BOT))
    check.tick.env = replace(check.tick.env, config=config)
    check.gh.login = failure()   # an installation token has no user
    return check


@pytest.mark.parametrize("author", [BOT, "app/baton-runner", "owner", "Owner", "Baton-Runner[bot]"])
def test_with_an_app_a_prior_bot_or_owner_summary_counts_and_no_user_is_read(app_check, author):
    verdict(app_check, "SPEC: close completed")
    app_check.gh.events = [[CLOSED]]
    app_check.gh.comments = [{**NEW_SUMMARY, "user": {"login": author}, "body": MARKER.format("completed")}]
    assert app_check.run() == 80 and app_check.handoffs == []
    assert calls(app_check, "issue", "comment") == [] and "state_reason=completed" in closes(app_check)[0]
    assert ("api", "user") not in [tuple(c) for c in app_check.gh.calls]


def test_with_an_app_a_summary_by_another_login_does_not_count(app_check):
    verdict(app_check, "SPEC: close completed")
    app_check.gh.comments = [{**NEW_SUMMARY, "user": {"login": "stranger"}, "body": MARKER.format("not_planned")}]
    app_check.gh.poster = BOT
    assert app_check.run() == 80
    assert len(calls(app_check, "issue", "comment")) == 1 and ("api", "user") not in [tuple(c) for c in app_check.gh.calls]


def test_without_an_app_the_legacy_login_is_read_from_gh_api_user(check):
    verdict(check, "SPEC: close completed")
    assert check.run() == 80 and ["api", "user"] in check.gh.calls


def test_a_summary_with_a_malformed_model_names_unknown(check):
    verdict(check, "SPEC: close completed")
    check.out["model"] = "bad model"
    assert check.run() == 80
    assert "reason=completed by=codex model=unknown -->" in marker_comments(check)[0]["body"]


def test_pipes_in_titles_cannot_split_the_summary_table(check):
    verdict(check, "SPEC: close completed")
    check.gh.subs = [{**SUBS[0], "title": "A | B \\| C"}, SUBS[1]]
    check.gh.graphql[(11, None)] = page([pr_node(101, "p|q")])
    check.gh.graphql[(11, "c1")] = page([])
    assert check.run() == 80
    [posted] = check.gh.comments
    rows = [line for line in posted["body"].split("\n") if line.startswith("| owner/app#")]
    assert len(rows) == 2
    for row in rows:
        assert len(re.split(r"(?<!\\)\|", row)) == 6   # an empty edge, four cells, an empty edge
    assert "p\\|q" in rows[0] and "https://github.com/owner/app/pull/101" in rows[0]
