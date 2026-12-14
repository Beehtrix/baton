"""The spec rounds see the issue's ancestors: the owner's plan for the whole feature (#986)."""

from pathlib import Path

import pytest

from baton import spec
from baton.common import Deferred
from test_spec import ACCEPT, CHANGES, N, loop, reviser, advised  # noqa: F401  (fixtures)
from test_spec_limit import ADOPT, GRANT, POINTS, adoptable_loop, adoptions, defer_the_round_three_post  # noqa: F401  (fixtures)


def link(number, login="owner", repo="owner/app"):
    return {"number": number, "user": {"login": login}, "repository_url": f"https://api.github.com/repos/{repo}"}


def ancestor(title, body="Plan\n", state="OPEN", edited=None, comments=()):
    return {"title": title, "body": body, "state": state, "lastEditedAt": edited, "comments": list(comments)}


def comment(body, login="owner"):
    return {"author": {"login": login}, "body": body}


def two_levels(loop, **options):
    loop.gh.parent = link(600)
    loop.gh.parents = {"600": link(700)}
    loop.gh.ancestors = {"600": ancestor("Middle", "Middle body\n"), "700": ancestor("Top", "Top body\n")}
    loop.gh.ancestors.update(options)
    loop.gh.comments = []
    return loop


def contexts(loop, step="review", round=1):
    return [p.read_text() for p in sorted(Path(loop.env["CTX"]).glob(f"issue-{N}-spec-{round}-{step}-*.md"))]


def first_context(loop):
    [text] = contexts(loop)
    return text


def test_both_ancestors_are_in_the_context_nearest_first_with_owner_comments_only(loop):
    two_levels(loop)
    loop.gh.ancestors["600"]["comments"] = [
        comment("owner decision A"), comment("stranger words", "mallory"),
        comment("<!-- baton-spec-review round=1 -->\nreview text"),
        comment("<!-- baton-advisor-answer round=1 questions=ab by=claude -->\nanswer text"),
        comment("<!-- baton-advisor-adoption round=1 by=claude -->\nadoption text")]
    loop.gh.ancestors["700"]["comments"] = [comment("owner decision B")]
    loop.script = [ACCEPT]
    assert loop.run() is True
    text = first_context(loop)
    assert text.index('<parent-issue number="600"') < text.index('<parent-issue number="700"')
    assert text.count("<parent-issue ") == 2
    assert "# Middle" in text and "Middle body" in text and "# Top" in text and "Top body" in text
    assert "owner decision A" in text and "owner decision B" in text
    for left_out in ("stranger words", "review text", "answer text", "adoption text"):
        assert left_out not in text
    assert 'author="owner"' in text


@pytest.mark.parametrize("body, edited, expected", [
    ("Plan\n<!-- baton-spec-body by=claude -->\n", None, "no"),
    ("Plan\n<!-- baton-author: vendor=claude model=m -->\n", None, "no"),
    ("Plan\n", "2026-12-01T10:00:00Z", "no"),
    ("Plan\n", None, "yes"),
])
def test_an_ancestor_body_counts_as_the_owners_only_with_positive_provenance(loop, body, edited, expected):
    two_levels(loop)
    loop.gh.ancestors["600"] = ancestor("Middle", body, edited=edited, comments=[comment("genuine owner comment")])
    loop.script = [ACCEPT]
    assert loop.run() is True
    text = first_context(loop)
    assert f'<parent-issue number="600" author="owner" owner-body="{expected}">' in text
    assert "genuine owner comment" in text


def test_a_body_opened_by_someone_else_is_not_the_owners(loop):
    two_levels(loop)
    loop.gh.parent = link(600, login="mallory")
    loop.script = [ACCEPT]
    assert loop.run() is True
    assert '<parent-issue number="600" author="mallory" owner-body="no">' in first_context(loop)


def test_a_root_issue_gets_the_context_without_parent_blocks(loop):
    loop.gh.comments = []
    loop.script = [ACCEPT]
    assert loop.run() is True
    text = first_context(loop)
    assert "<parent-issue" not in text and "parent issues" not in text


@pytest.mark.parametrize("stop", ["closed", "foreign"])
def test_a_closed_or_foreign_ancestor_ends_the_walk_and_keeps_the_nearer_blocks(loop, stop):
    two_levels(loop)
    if stop == "closed":
        loop.gh.ancestors["700"]["state"] = "CLOSED"
    else:
        loop.gh.parents = {"600": link(700, repo="other/lib")}
    loop.script = [ACCEPT]
    assert loop.run() is True
    text = first_context(loop)
    assert '<parent-issue number="600"' in text and "700" not in text and "Top body" not in text
    assert "could not be read" not in text


@pytest.mark.parametrize("failing", ["parent-link", "issue-read"])
def test_a_failure_after_a_hop_drops_every_parent_block_and_the_agent_still_runs(loop, failing):
    two_levels(loop)
    if failing == "parent-link":
        loop.gh.parent_unreadable_for = {"600"}
    else:
        del loop.gh.ancestors["700"]
    loop.script = [ACCEPT]
    assert loop.run() is True
    text = first_context(loop)
    assert "<parent-issue" not in text and "Middle body" not in text
    assert text.count("could not be read") == 1
    assert [r["role"] for r in loop.runs] == ["spec_review"]


def test_the_revise_context_carries_the_ancestors_too(loop):
    two_levels(loop)
    loop.script = [CHANGES, reviser(body="Goal\nNew step\n"), ACCEPT]
    assert loop.run() is True
    assert '<parent-issue number="600"' in contexts(loop, "revise")[0]


# --- the spec limit offers no adoption on evidence that lacks the ancestors (ADR 0018) ---------

def test_adoption_is_not_offered_with_a_parent_block_in_context_but_the_extra_round_is(advised):
    two_levels(advised)
    assert adoptable_loop(advised, GRANT).run() is True
    assert "adopt_review_points" not in advised.advice_calls[0] and "extra_round" in advised.advice_calls[0]
    assert not adoptions(advised)


def test_adoption_is_not_offered_after_a_failed_parent_read(advised):
    two_levels(advised)
    advised.gh.parent_unreadable_for = {"600"}
    assert adoptable_loop(advised, GRANT).run() is True
    assert "adopt_review_points" not in advised.advice_calls[0] and "extra_round" in advised.advice_calls[0]


def test_adoption_is_still_offered_for_a_root_issue(advised):
    advised.gh.comments = []
    assert adoptable_loop(advised).run() is True
    assert "adopt_review_points" in advised.advice_calls[0] and len(adoptions(advised)) == 1


def resumed(advised, monkeypatch, advice):
    """A round-3 review whose post fails once, so the limit is decided on the resume path without context."""
    advised.script = [POINTS, reviser(), POINTS, reviser(), POINTS, reviser(), ACCEPT]
    advised.advice = [advice]
    defer_the_round_three_post(advised, monkeypatch)
    return advised.run()


def test_a_resumed_review_post_offers_adoption_for_a_root_issue(advised, monkeypatch):
    advised.gh.comments = []
    assert resumed(advised, monkeypatch, ADOPT) is True
    assert "adopt_review_points" in advised.advice_calls[0] and len(adoptions(advised)) == 1


@pytest.mark.parametrize("state", ["parent", "closed-parent", "lookup-fails"])
def test_a_resumed_review_post_offers_no_adoption_when_the_issue_has_a_parent_or_the_lookup_fails(
        advised, monkeypatch, state):
    advised.gh.comments = []
    if state == "lookup-fails":
        advised.gh.parent_unreadable = True
    else:
        advised.gh.parent = link(600)
        advised.gh.ancestors = {"600": ancestor("Middle", state="CLOSED" if state == "closed-parent" else "OPEN")}
    try:
        resumed(advised, monkeypatch, GRANT)
    except Deferred:
        assert state == "lookup-fails"   # the accept at the end waits on the unreadable parent link
    assert "adopt_review_points" not in advised.advice_calls[0] and "extra_round" in advised.advice_calls[0]


# --- the prompts --------------------------------------------------------------------------------

def test_both_spec_prompts_carry_the_parent_issue_rules_once(loop):
    loop.gh.comments = []
    loop.script = [CHANGES, reviser(body="Goal\nNew step\n"), ACCEPT]
    assert loop.run() is True
    assert [r["role"] for r in loop.runs[:2]] == ["spec_review", "spec"]
    for run in loop.runs[:2]:
        text = run["prompt"]
        assert text.count("{{>") == 0 and text.count("Parent issues:") == 1
        for rule in ('<parent-issue number="N"', 'owner-body="yes"', "nearest", "self-contained"):
            assert rule in text
