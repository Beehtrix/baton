"""Open issues that implement an ADR the reviewed issue or PR cites reach the reviewer (#917): the spec
round's and the code review's context files, the failures that stop a round, and the rule in each prompt."""
import json
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

from baton import prompts, session
from baton.common import Deferred, cited_adr_keys
from test_review import BIN, PR, loop as review_loop, review  # noqa: F401  (fixture)
from test_spec import ACCEPT, N, _spec_clock, loop as spec_loop  # noqa: F401  (fixture)

RULE = "**Tracked ADR gap:**"
BLOCK = "<adr-tracking-issues>"


def issue(number, title="x", body=""):
    return {"number": number, "title": title, "body": body}


# --- one citation pattern -------------------------------------------------------------------

@pytest.mark.parametrize("text", ["ADR 0038", "ADR-38", "adr38", "see docs/adr/0038-x.md"])
def test_every_spelling_of_an_adr_citation_names_the_same_adr(text):
    assert cited_adr_keys([text]) == {"38"}


def test_a_text_without_a_citation_names_no_adr():
    assert cited_adr_keys(["ADRs are short", None, ""]) == set()


# --- the spec round ---------------------------------------------------------------------------

def spec_context(loop):
    loop.script = [ACCEPT]
    assert loop.run() is True
    return next(Path(loop.env["CTX"]).glob(f"issue-{N}-spec-1-review-*.md")).read_text()


def test_the_spec_context_lists_the_open_issues_citing_an_adr_the_issue_cites(spec_loop):
    spec_loop.gh.body = "Goal\nfollows ADR 0038\n"
    spec_loop.gh.open_issues = [
        issue(5, "Retry record (ADR-38)"), issue(6, "Queue", "per docs/adr/0038-x.md"),
        issue(int(N), "Itself", "ADR 0038"), issue(7, "Other ADR", "ADR 0039"), issue(8, "No ADR")]
    text = spec_context(spec_loop)
    assert f"{BLOCK}\n" in text
    assert [line for line in text.splitlines() if line.startswith("- #")] == ["- #5 Retry record (ADR-38)", "- #6 Queue"]


def test_the_spec_context_has_no_block_without_a_cited_adr_or_a_matching_issue(spec_loop):
    spec_loop.gh.open_issues = [issue(5, "ADR 0038")]
    assert BLOCK not in spec_context(spec_loop)   # the issue cites no ADR: no list is read
    assert not spec_loop.gh.ran("issue", "list")


def test_the_spec_context_has_no_block_when_no_other_open_issue_cites_it(spec_loop):
    spec_loop.gh.body = "ADR 0038"
    spec_loop.gh.open_issues = [issue(5, "ADR 0039"), issue(int(N), "ADR 0038")]
    assert BLOCK not in spec_context(spec_loop)


def test_a_failed_open_issue_list_hands_the_spec_round_off_with_no_reviewer(spec_loop, monkeypatch):
    _spec_clock(monkeypatch)
    spec_loop.gh.body = "ADR 0038"
    spec_loop.gh.fails.add("issue list")
    with pytest.raises(Deferred, match="spec_adr_tracking_read_failed"):   # a 503 is transient: retried
        spec_loop.run()
    assert spec_loop.runs == [] and not list(Path(spec_loop.env["CTX"]).glob("issue-*-spec-*.md"))


# --- the code review ----------------------------------------------------------------------------

def review_context(loop, pr_body, issue_body, open_issues):
    loop.gh.set(body=pr_body, open_issues=open_issues,
                issues={"297": {"title": "Issue", "body": issue_body, "comments": []}})
    loop.reviews[:] = ["pass"]
    hooks = review.telemetry.from_env(loop.env, issue="297", pr=PR)
    runner = review.Review(loop.env, hooks, PR, str(loop.wt), "297")
    return runner, runner.run_review(1, "", "claude")


def written_context(loop):
    return [path.read_text() for path in Path(loop.env["CTX"]).glob(f"pr-{PR}-review-*.md")]


@pytest.mark.parametrize("pr_body,issue_body,tracker", [
    ("Closes #297\nper ADR-129", "no adr here", issue(11, "Impl", "implements ADR-129")),
    ("Closes #297", "per ADR 0129", issue(12, "Decision 3 (ADR-129)", ""))],
    ids=["adr on the pr only", "adr on the issue only"])
def test_the_review_context_lists_issues_for_an_adr_cited_on_the_pr_or_the_linked_issue(
        review_loop, pr_body, issue_body, tracker):
    _, outcome = review_context(review_loop, pr_body, issue_body, [tracker, issue(13, "Unrelated", "ADR 0001")])
    assert outcome == "REVIEW: pass"
    [text] = written_context(review_loop)
    assert f"- #{tracker['number']} {tracker['title']}\n" in text and "#13" not in text
    assert text.index("</issue>") < text.index(BLOCK)   # after the issue and PR text the context keeps


def test_the_review_context_has_no_block_when_nothing_cites_an_adr(review_loop):
    review_context(review_loop, "Closes #297", "plain", [issue(11, "ADR-129")])
    [text] = written_context(review_loop)
    listed = [call for call in review_loop.gh.calls() if call[:2] == ["issue", "list"]]
    assert BLOCK not in text and not listed


@pytest.mark.parametrize("failing", ["issue-list", "issue-body"])
def test_a_failed_issue_list_or_linked_issue_read_fails_the_round_before_a_reviewer_runs(review_loop, failing):
    review_loop.gh.fail(failing)
    runner, outcome = review_context(review_loop, "Closes #297\nADR-129", "ADR 0129", [issue(11, "ADR-129")])
    assert outcome == "RESULT: failed listing open issues for ADR tracking"
    assert runner.fail_reason == "review_adr_tracking_failed"
    assert review_loop.agents == [] and written_context(review_loop) == []


def test_a_full_first_page_of_open_issues_is_read_again_through_the_rest_list_without_pull_requests():
    rest = [{**issue(1, "ADR 0038"), "pull_request": {}}, issue(2, "ADR 0038"), issue(3, "ADR 0038")]
    calls = []

    def gh(*args, **kwargs):
        calls.append(args)
        out = [issue(n) for n in range(100)] if args[0] == "issue" else [rest]
        return subprocess.CompletedProcess(args, 0, json.dumps(out), "")

    with patch.object(review.pr_helpers, "gh", gh):
        block, transient = review.adr_tracking_issues({"GH_REPO": "o/a"}, ["ADR 0038"], "3")
    assert (block, transient) == ("<adr-tracking-issues>\nOpen issues that implement a decision of an ADR cited "
                                  "here:\n- #2 ADR 0038\n</adr-tracking-issues>\n", False)
    assert calls[1][:2] == ("api", "repos/o/a/issues?state=open&per_page=100")


# --- the rule in every template that renders the follow-up rules ----------------------------------

TEMPLATES = ["spec-review-prompt.md", "review-prompt.md", "codex-review-prompt.md", "grok-review-prompt.md",
             "agy-review-prompt.md", "stub-review-prompt.md"]


@pytest.mark.parametrize("name", TEMPLATES)
def test_each_review_template_renders_the_adr_rule_once(name, review_loop):
    text = prompts.render(BIN / name, [], env=session.resolve(review_loop.env))
    assert text.count(RULE) == 1 and "tracked by #N" in text


def test_the_rule_text_lives_in_one_file():
    holders = [p for p in BIN.rglob("*.md") if "tracked by #N" in p.read_text()]
    assert [p.name for p in holders] == ["adr-tracked.md"]
