"""ADR 0044 in the spec prompts (#694): later rounds review the changes, rare cases become follow-ups,
and a revision stays within the planned size."""
from pathlib import Path
from types import SimpleNamespace

from baton import dev, spec
from test_spec import sized, ACCEPT, CHANGES, N, loop, reviser  # noqa: F401  (the fixtures)

FOLLOW_UP = "- [bug] two ticks race on the record — baton/tiers.py:40, the second write wins"
DIFF_ONLY = "Then review only the text the reviser changed"


def flat(run):
    return " ".join(run["prompt"].split())


def review(outcome, points="none"):
    reply = f"**Verdict:** {outcome}\n\n### Points\n{points}\n\n### Follow-ups\n{FOLLOW_UP}\n\nSPEC: {outcome}"
    return {"rc": 0, "status": "success", "outcome": f"SPEC: {outcome}", "reply": sized(reply), "model": "", "defer": ""}


def test_round_one_gets_the_threshold_and_a_follow_up_review_also_reviews_only_the_diff(loop):
    loop.script = [CHANGES, reviser(), CHANGES, reviser(), ACCEPT]
    assert loop.run() is True
    reviews = [run for run in loop.runs if run["role"] == "spec_review"]
    first, last = flat(reviews[0]), flat(reviews[-1])
    for prompt in (first, last):
        assert "a point names a failure normal operation can hit" in prompt
        assert "### Follow-ups - [bug] <one-line title> — <file:line, what is wrong>" in prompt
    assert DIFF_ONLY not in first
    assert DIFF_ONLY in last and "review the full issue body as it stands" in last


def test_an_accept_with_a_follow_up_keeps_it_in_the_verdict_and_the_dev_plan(loop, tmp_path, monkeypatch):
    body = loop.gh.body
    loop.script = [review("accept")]
    assert loop.run() is True
    assert loop.gh.body == body
    assert any(FOLLOW_UP in comment for comment in loop.gh.posted("<!-- baton-verdict: accept"))
    plan = spec.verdict_plan(loop.env, N)
    assert FOLLOW_UP in plan
    monkeypatch.setattr(dev.pr_helpers, "issue_history", lambda repo, issue: [])
    context = dev.context_file(SimpleNamespace(ctx=tmp_path, gh_repo="owner/app"), N, "b", plan, {"body": body})
    inside = context.read_text().split("<plan>", 1)[1].split("</plan>", 1)[0]
    assert FOLLOW_UP in inside


def test_a_changes_review_with_a_follow_up_goes_to_revision_and_only_points_count(loop):
    loop.script = [review("changes", "1. [decidable] fix the step"), reviser(), ACCEPT]
    assert loop.run() is True
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec", "spec_review"]
    assert any(FOLLOW_UP in c for c in loop.gh.posted("<!-- baton-spec-review round=1"))
    assert spec.has_points(review("changes", "1. [decidable] fix the step")["reply"])
    assert not spec.has_points(review("changes")["reply"])


def test_the_reviser_and_dev_prompts_carry_the_follow_up_and_too_large_rules(loop):
    loop.script = [CHANGES, reviser(), ACCEPT]
    assert loop.run() is True
    reviser_prompt = flat(loop.runs[1])
    assert "copy every `[bug]` line under the latest review's `### Follow-ups`" in reviser_prompt
    assert "`N. too-large — <the smallest fix and the threshold it passes>`" in reviser_prompt
    assert "every point adopted, declined or answered `too-large`" in reviser_prompt
    assert "a point the reviser answered `too-large` is still blocking" in flat(loop.runs[2])
    dev_prompt = " ".join((Path(dev.__file__).resolve().parents[1] / "bin" / "dev-prompt.md").read_text().split())
    assert "under the `### Follow-ups` of the accepting review in `<plan>`" in dev_prompt
