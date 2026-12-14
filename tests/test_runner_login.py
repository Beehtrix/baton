"""The bot login counts as the runner, never as the owner (#886, ADR 0047)."""
from dataclasses import replace
from pathlib import Path

import pytest
from test_eligibility import (
    REPOS, FakeGH as EligibilityGH, PassGH, issue as eligible_issue, labelled_by_owner, two_repos,
)
from test_spec import (  # noqa: F401  (fixtures)
    ACCEPT, CHANGES, EXCERPT, N, PENDING, RUNNER_FORMS, STUB_VERDICT, advice, advised, loop, post_as, reviser,
)
from test_spec_limit import adoptable_loop, adoptions
from test_tick_inherit import inherited_world
from test_tick import ctx, env, issue, issues, label_event, label_history  # noqa: F401  (fixtures)

from baton import dev, eligibility, pick, review, session, spec
from baton.common import PROFILE_MARKER, bot_login_of, runner_authored
from baton.config import GitHubApp

BOT = "baton[bot]"
APP = GitHubApp(app_id=1, key_file=Path("/nonexistent/key.pem"), bot_login=BOT)
BOT_FORMS = ["baton[bot]", "app/baton"]
REVIEW = "<!-- baton-spec-review round=1 by=codex -->\nneeds work"
REPLY = "<!-- baton-spec-reply round=1 by=claude -->\nrevised"


def row(login, body, n=0):
    return {"id": n, "author": {"login": login}, "body": body}


def with_app(spec_loop):
    """A Spec on the loop's fake gh, with the App configured."""
    step = spec.Spec(spec_loop.env, spec.telemetry.from_env(spec_loop.env, issue=N), N)
    step.env = replace(step.env, config=replace(step.env.config, github_app=APP))
    return step


@pytest.mark.parametrize("login, app, expected", [
    ("baton[bot]", APP, True), ("app/baton", APP, True), ("owner", APP, True),
    ("owner", None, True), ("baton[bot]", None, False), ("app/baton", None, False),
    ("stranger", APP, False), ("other[bot]", APP, False), ("app/other", APP, False), ("", APP, False),
    ("baton", APP, False),
])
def test_the_helper_recognizes_the_bot_in_both_forms_and_the_owner(login, app, expected):
    assert runner_authored(login, "owner", app.bot_login if app else "") is expected


def test_no_app_means_no_bot_login(loop):
    assert bot_login_of(session.resolve(loop.env)) == ""


@pytest.mark.parametrize("login", ["owner", *BOT_FORMS])
def test_round_state_reads_a_review_and_a_reply_of_the_runner(login):
    listed = [row(login, REVIEW)]
    assert spec.state_from(listed, "owner", BOT) == ("review", 1)
    assert spec.last_by(listed, "owner", "review", BOT) == "codex"
    assert spec._latest_spec_comment(listed, "owner", bot=BOT)[0] == "review"
    listed.append(row(login, REPLY))
    assert spec.state_from(listed, "owner", BOT) == ("reply", 1)
    assert spec.last_by(listed, "owner", "reply", BOT) == "claude"


@pytest.mark.parametrize("login", BOT_FORMS)
def test_a_bot_comment_is_ignored_without_an_app(login):
    assert spec.state_from([row(login, REVIEW)], "owner") == ("none", 0)


@pytest.mark.parametrize("login", BOT_FORMS)
def test_the_plan_and_the_pending_accept_read_a_bot_verdict(login):
    pending = row(login, f"{PENDING} -->\n{STUB_VERDICT}")
    assert spec.pending_accept_in([pending], "owner", BOT)["verdict"] == STUB_VERDICT
    assert spec.plan_from([pending], "owner", BOT) == ""
    assert spec.pending_accept_in([pending, row(login, STUB_VERDICT)], "owner", BOT) is None
    assert spec.plan_from([pending, row(login, STUB_VERDICT)], "owner", BOT) == STUB_VERDICT
    assert spec.plan_from([row(login, STUB_VERDICT)], "owner") == ""


@pytest.mark.parametrize("login", BOT_FORMS)
def test_a_bot_spec_review_binds_the_step_digest_and_a_plain_bot_comment_does_not(login):
    base = [row("owner", "answer")]
    digest = spec.trusted_comment_digest(base, "owner", BOT)
    assert spec.trusted_comment_digest([*base, row(login, REVIEW)], "owner", BOT) != digest
    assert spec.trusted_comment_digest([*base, row(login, "plain")], "owner", BOT) == digest


@pytest.mark.parametrize("login", ["owner", *BOT_FORMS])
def test_the_profile_comment_changes_neither_the_digest_nor_the_context(login):
    base = [row("owner", "answer")]
    profiled = [*base, row(login, f"{PROFILE_MARKER}round=1 -->\nprofile")]
    assert spec.trusted_comment_digest(profiled, "owner", BOT) == spec.trusted_comment_digest(base, "owner", BOT)
    data = {"title": "t", "body": "b", "comments": profiled}
    assert review.issue_context_from(N, data, "owner", 1000, BOT) == review.issue_context_from(N, {**data, "comments": base}, "owner", 1000, BOT)


@pytest.mark.parametrize("login", BOT_FORMS)
def test_the_agent_context_carries_runner_markers_of_the_bot_and_no_plain_bot_comment(login):
    data = {"title": "t", "body": "b", "comments": [
        row(login, REVIEW), row(login, "plain bot words"),
        row(login, "<!-- baton-advisor-answer round=1 questions=abc by=claude -->\nanswer")]}
    text = review.issue_context_from(N, data, "owner", 1000, BOT)
    assert "needs work" in text and "plain bot words" not in text and "<advisor-answer" in text
    assert "needs work" not in review.issue_context_from(N, data, "owner", 1000)
    assert review.marked_comment(data["comments"], "owner", "baton-spec-review", 1, BOT).endswith("needs work")
    assert review.marked_comment(data["comments"], "owner", "baton-spec-review", 1) == ""


@pytest.mark.parametrize("login", ["owner", *BOT_FORMS])
def test_the_latest_spec_comment_and_the_answer_bodies_see_the_runner(loop, login):
    step = with_app(loop)
    data = {"comments": [{"id": 1, "author": {"login": login}, "body": REPLY}]}
    assert step.latest_spec_comment(data)["body"] == REPLY
    intent = {"question_id": 0, "questions": "abc"}
    answer = "<!-- baton-advisor-answer round=1 questions=abc by=claude -->\nanswer"
    data = {"comments": [{"id": 1, "author": {"login": login}, "body": answer}]}
    assert list(step.posted_answer_bodies(data, intent)) == [answer]
    assert step.runner_row(data["comments"][0])


def test_a_plain_bot_comment_is_no_owner_input(loop):
    step = with_app(loop)
    comments = [{"id": 1, "author": {"login": "app/baton"}, "body": "do it differently"}]
    assert step.owner_feedback_digest(comments) == step.owner_feedback_digest([])
    assert step.questions_citation_entries("", comments, "", "") == step.questions_citation_entries("", [], "", "")


@pytest.mark.parametrize("login", ["owner", *BOT_FORMS])
def test_a_posted_review_comment_of_the_runner_is_recognized_on_read_back(loop, login):
    step = with_app(loop)
    loop.gh.comments = [{"id": 1, "author": {"login": login}, "user": {"login": login}, "body": REVIEW}]
    binding = {"comment_ids": [], "author": "owner", "body": REVIEW, "issue": N}
    data, _ = spec.read_issue(step.env, N, once=True)
    new = [r for r in data["comments"] if r["id"] not in binding["comment_ids"]]
    assert [r["id"] for r in new] == [1]
    assert all(step.runner_row(r, binding["author"]) for r in new)


@pytest.mark.parametrize("login", ["owner", *BOT_FORMS])
def test_a_landed_accept_verdict_completes_for_the_runner(loop, login):
    step = with_app(loop)
    loop.gh.comments = [{"id": 1, "author": {"login": login}, "user": {"login": login}, "body": STUB_VERDICT}]
    loop.gh.labels = {"ready-for-agent"}
    binding = {"author": "owner", "body": STUB_VERDICT, "verdict": STUB_VERDICT, "pr": "", "comment_ids": [],
               "issue_body": step.body_key(loop.gh.body), "feedback": step.owner_feedback_digest([]), "adr_head": ""}
    data, _ = spec.read_issue(step.env, N, once=True)
    assert step.accepted_since_binding({"ready-for-agent"}, data, binding)
    assert step.check_accept_post(binding, pending=False) == "completed"


@pytest.mark.parametrize("by, admitted", [("alice", True), (BOT, False)])
def test_a_ready_label_applied_by_the_bot_admits_nothing(by, admitted):
    gh = EligibilityGH()
    gh.answers["issue list"] = [eligible_issue(1, ("ready-for-agent",))]
    gh.answers["api repos/acme/app/issues/1/events?per_page=100"] = labelled_by_owner(1, by)
    ready = eligibility.ready_candidates(gh, "acme/app", owner="alice")
    assert bool(ready) is admitted


@pytest.mark.parametrize("author, attached_by", [("app/baton", "owner"), ("owner", BOT)])
def test_a_child_written_or_attached_by_the_bot_does_not_inherit(ctx, monkeypatch, author, attached_by):
    inherited_world(ctx, monkeypatch, author=author, attached_by=attached_by)
    assert not ctx.make().assigned_ready("11")


class ActorGH(PassGH):
    """PassGH whose ready-for-agent label events all carry ACTOR (None keeps each repository's owner)."""
    def __init__(self, actor=None):
        super().__init__()
        self.actor = actor

    def __call__(self, *args):
        found = super().__call__(*args)
        if self.actor and args[0] == "api" and "/events" in args[1]:
            return labelled_by_owner(1, self.actor)
        return found


@pytest.mark.parametrize("actor, listed", [(None, [[1], [1]]), (BOT, [[], []]), ("app/baton", [[], []])])
def test_a_listing_pass_admits_only_the_owners_ready_label(tmp_path, actor, listed):
    gh = ActorGH(actor)
    found = eligibility.list_due(two_repos(tmp_path), REPOS, gh_json=gh, clock=lambda: gh.t)
    assert [[c.number for c in found[name].candidates] for name in REPOS] == listed


@pytest.mark.parametrize("parent_by, picked", [("owner", [11]), (BOT, []), ("app/baton", [])])
def test_the_tick_picks_an_inherited_child_only_for_the_owners_parent_label(ctx, monkeypatch, parent_by, picked):
    inherited_world(ctx, monkeypatch, parent_by=parent_by)
    assert ctx.make().candidates() == picked


@pytest.mark.parametrize("author, attached_by, picked", [
    ("owner", "owner", [11]), ("app/baton", "owner", []), ("owner", BOT, []), ("owner", "app/baton", [])])
def test_the_tick_inherits_a_child_only_when_the_owner_wrote_and_attached_it(ctx, monkeypatch, author, attached_by, picked):
    inherited_world(ctx, monkeypatch, author=author, attached_by=attached_by)
    t = ctx.make()
    assert t.candidates() == picked
    assert t.child_authorized("11") is bool(picked)


# --- the live loop, driven end to end on fake GitHub, for the runner posting as each login form ---

QUESTIONS = "### Questions for the owner\n- Use the gate path or defer for manual checks?\n"


def test_a_bot_review_reaches_the_reviser_context_and_the_reviser_follows_its_vendor(loop, monkeypatch):
    post_as(loop, monkeypatch, "app/baton")
    loop.gh._comment("plain bot words")
    loop.script = [CHANGES, reviser(), ACCEPT]
    real, excluded = pick.choose, {}

    def choose(env, role, *args, **kwargs):
        excluded.setdefault(role, kwargs.get("exclude"))
        return real(env, role, *args, **kwargs)
    monkeypatch.setattr(pick, "choose", choose)
    assert loop.run() is True
    reviewer, revision, _ = loop.runs
    assert excluded["reviser"] == reviewer["vendor"]   # the picker was told to avoid the reviewer
    context, = Path(loop.env["CTX"]).glob(f"issue-{N}-spec-1-revise-*.md")
    text = context.read_text()
    assert "fix the step" in text and "plain bot words" not in text   # the review is read, plain bot text is not
    assert revision["vendor"] != reviewer["vendor"]   # the reviser avoids the reviewer: last_by saw the bot review


def test_a_bot_advisor_adoption_and_earlier_reviews_reach_the_advisor_and_the_reviser(advised, monkeypatch):
    post_as(advised, monkeypatch, "app/baton")
    assert adoptable_loop(advised).run() is True
    [comment] = adoptions(advised)
    assert comment.startswith("<!-- baton-advisor-adoption round=3")
    assert '<round-review round="1">' in advised.advice_calls[0]   # earlier bot reviews found by marked_comment
    ctxs = [p.read_text() for p in sorted(Path(advised.env["CTX"]).glob(f"issue-{N}-spec-3-revise-*.md"))]
    assert any('<advisor-adoption author="DeepSeek">' in c for c in ctxs)


@pytest.mark.parametrize("form", RUNNER_FORMS)
def test_a_question_of_the_runner_is_bound_to_its_comment_and_answered(advised, monkeypatch, form):
    post_as(advised, monkeypatch, form)
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), reviser("adopted the gate path"), ACCEPT]
    advised.advice = advice({"id": "q1", "case": "grounded", "text": EXCERPT, "citations": ["c1"]})
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    assert advised.run() is True
    [answer] = advised.gh.posted("<!-- baton-advisor-answer")
    assert EXCERPT in answer
    assert [r["role"] for r in advised.runs] == ["spec_review", "spec", "spec", "spec_review"]
    assert "ready-for-human" not in advised.gh.labels
    ctxs = [p.read_text() for p in sorted(Path(advised.env["CTX"]).glob(f"issue-{N}-spec-*-revise-*.md"))]
    assert any("<advisor-answer" in c and EXCERPT in c for c in ctxs)


@pytest.mark.parametrize("login", ["owner", *BOT_FORMS])
@pytest.mark.parametrize("kind, body", [("review", REVIEW), ("reply", REPLY)])
def test_both_round_state_readers_see_a_review_and_a_reply_of_the_runner(loop, login, kind, body):
    step = with_app(loop)
    data = {"comments": [{"id": 1, "author": {"login": login}, "body": body}]}
    assert step.latest_spec_comment(data)["body"] == body
    assert spec._latest_spec_comment(data["comments"], "owner", bot=BOT)[0] == kind
