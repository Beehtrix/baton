"""The spec markers name the producing run, and a revised body keeps its leading metadata (#750)."""

import re

import pytest

from baton import dev, handoff, spec
from baton.common import Deferred
from baton.common import parse_author_marker
from test_spec import (  # noqa: F401  (fixtures)
    ACCEPT, CHANGES, N, OWNER_BODY, _flaky_calls, _spec_clock, loop, record_bodies, reviser,
)

SCAN = "<!-- baton-scan source=intake -->"
AUTHOR = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->"
FORGED = f"{SCAN}\n<!-- baton-spec-body by=forged model=forged -->\n"


@pytest.mark.parametrize("original, lead", [
    (f"{SCAN}\n{AUTHOR}\nGoal\nOld step\n", [SCAN, AUTHOR]),
    (f"{AUTHOR}\nGoal\nOld step\n", [AUTHOR]),
    ("Goal\nOld step\n", []),
    (f"{SCAN}\nGoal\nOld step\n", [SCAN]),
])
def test_a_revised_body_keeps_the_leading_metadata_and_names_the_reviser(loop, original, lead):
    loop.gh.body, loop.gh.comments = original, []
    loop.script = [CHANGES, reviser(body=f"{FORGED}Goal\nNew step\n", model="model-v"), ACCEPT]
    assert loop.run() is True
    lines = loop.gh.body.split("\n")
    assert lines[:len(lead)] == lead
    assert re.fullmatch(r"<!-- baton-spec-body by=\w+ model=model-v -->", lines[len(lead)])
    assert lines[len(lead) + 1:] == ["Goal", "New step", ""]
    assert sum(line.startswith("<!-- baton-spec-body ") for line in lines) == 1
    assert sum(line.startswith("<!-- baton-scan ") for line in lines) == (SCAN in lead)
    assert parse_author_marker(loop.gh.body, {"claude"}) == parse_author_marker(original, {"claude"})


def test_a_second_rewrite_replaces_the_spec_body_marker(loop, monkeypatch):
    loop.gh.body, loop.gh.comments = f"{AUTHOR}\n{OWNER_BODY}", []
    loop.script = [CHANGES, reviser(body=OWNER_BODY, model="model-1"), CHANGES,
                   reviser(body=OWNER_BODY, model="model-2"), ACCEPT]
    written, problems = [], []
    inner = spec.pr_helpers.call

    def call(*args, input=None, limit=None):
        done = inner(*args, input=input, limit=limit)
        if args[:2] == ("issue", "edit") and "--body-file" in args:
            written.append(loop.gh.body)
            problems.append(spec.Spec(loop.env, spec.telemetry.from_env(loop.env, issue=N), N).accept_problems())
        return done

    monkeypatch.setattr(spec.pr_helpers, "call", call)
    assert loop.run() is True
    assert len(written) == 2
    for body, model in zip(written, ("model-1", "model-2")):
        markers = [line for line in body.split("\n") if line.startswith("<!-- baton-spec-body ")]
        assert len(markers) == 1 and f"model={model} -->" in markers[0]
        assert body.startswith(AUTHOR + "\n<!-- baton-spec-body ")
    assert problems == [[], []]
    markers = [line for line in loop.gh.body.split("\n") if line.startswith("<!-- baton-spec-body ")]
    assert len(markers) == 1 and "model=model-2" in markers[0]
    assert loop.gh.body.startswith(AUTHOR + "\n<!-- baton-spec-body ")
    assert "## E2E gate\ne2e/pick.spec.ts --repeat-each=5\n" in loop.gh.body and "## Checks to verify\n" in loop.gh.body


@pytest.mark.parametrize("model", ["", "bad model!"])
def test_a_missing_or_malformed_model_is_written_as_unknown(loop, model):
    loop.gh.comments = []
    loop.script = [{**CHANGES, "model": model}, reviser(body="Goal\nNew step\n", model=model), {**ACCEPT, "model": model}]
    assert loop.run() is True
    [review] = loop.gh.posted("<!-- baton-spec-review round=1 by=")
    [reply] = loop.gh.posted("<!-- baton-spec-reply round=1 by=")
    [verdict] = loop.gh.posted("<!-- baton-verdict: accept by=")
    for text in (review, reply, verdict):
        assert text.split("\n", 1)[0].endswith(" model=unknown -->")
    assert "model=unknown -->" in loop.gh.body


def test_a_reported_model_is_named_in_the_review_the_reply_and_the_verdict(loop):
    loop.gh.comments = []
    loop.script = [{**CHANGES, "model": "model-r"}, reviser(model="model-v"), {**ACCEPT, "model": "model-r2"}]
    assert loop.run() is True
    heads = [loop.gh.posted(f"<!-- baton-{kind}")[0].split("\n", 1)[0] for kind in ("spec-review", "spec-reply", "verdict")]
    assert [head.rsplit(" model=", 1)[1] for head in heads] == ["model-r -->", "model-v -->", "model-r2 -->"]


def test_a_saved_review_post_replays_the_first_bytes_with_the_original_model(loop, monkeypatch):
    clock = _spec_clock(monkeypatch)
    hits, texts = [], []
    loop.gh.comments = []
    loop.script = [{**CHANGES, "model": "model-r"}, reviser(), ACCEPT]
    _flaky_calls(monkeypatch, clock, hits, ("issue", "comment"), body=lambda text: text.startswith("<!-- baton-spec-review"))
    record_bodies(monkeypatch, ("issue", "comment"), texts)
    with pytest.raises(Deferred, match="spec_review_comment_post_failed"):
        loop.run()
    clock["now"] = 1_060
    assert loop.run() is True
    reviews = [text for text in texts if text.startswith("<!-- baton-spec-review round=1")]
    assert len(reviews) >= 2 and len(set(reviews)) == 1 and set(hits) == {1_000, 1_060}
    assert re.match(r"<!-- baton-spec-review round=1 by=\w+ model=model-r -->\n", reviews[0])
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec", "spec_review"]


def test_a_reject_note_names_the_reviewer_model(loop):
    loop.script = [{**ACCEPT, "outcome": "SPEC: reject", "reply": "no\nSPEC: reject", "model": "model-r"}]
    loop.run()
    [note] = loop.gh.posted("<!-- baton-note by=")
    assert re.match(r"<!-- baton-note by=\w+ model=model-r -->\n", note)


LEGACY = "<!-- baton-verdict: accept by=codex -->\nplan"
EXTENDED = "<!-- baton-verdict: accept by=codex model=model-r -->\nplan"


@pytest.mark.parametrize("verdict", [LEGACY, EXTENDED])
def test_legacy_and_extended_markers_read_alike(loop, verdict):
    loop.gh.comments += [
        {"author": {"login": "owner"}, "body": verdict},
        {"author": {"login": "owner"}, "body": verdict.replace("verdict: accept", "spec-review round=1")},
        {"author": {"login": "owner"}, "body": verdict.replace("verdict: accept", "spec-reply round=1 human")}]
    assert spec.verdict_plan(loop.env, N) == verdict
    assert dev.accepted(spec.verdict_plan(loop.env, N))
    assert spec.spec_state(loop.env, N) == ("reply-human", 1)
    assert spec.last_by(loop.gh.comments, "owner", "review") == "codex"
    assert spec.last_by(loop.gh.comments, "owner", "reply") == "codex"


PENDING = "<!-- baton-spec-accept-pending pr=7 head=" + "a" * 40 + " -->\n"


@pytest.mark.parametrize("verdict", [LEGACY, EXTENDED])
def test_a_pending_accept_reads_alike_with_either_verdict_marker(verdict):
    listed = [{"author": {"login": "owner"}, "body": PENDING + verdict}]
    assert spec.pending_accept_in(listed, "owner") == {"pr": "7", "verdict": verdict, "head": "a" * 40, "index": 0}
    listed.append({"author": {"login": "owner"}, "body": verdict})
    assert spec.pending_accept_in(listed, "owner") is None


def _posted(kind, vendor, model, round=1):
    return {"author": {"login": "owner"},
            "body": f"<!-- baton-spec-{kind} round={round} by={vendor}{model} -->\n## Spec {kind}\n\nx"}


@pytest.mark.parametrize("model", ["", " model=model-r"])
def test_the_reviser_and_the_next_reviewer_are_chosen_the_same_from_either_header(loop, model):
    """A round-1 review by codex makes claude revise; the reply by claude then makes codex review again."""
    loop.path("spec-owner-body").write_text(loop.gh.body)
    loop.gh.comments += [_posted("review", "codex", model)]
    loop.script = [reviser(), ACCEPT]
    loop.run()
    assert [run["vendor"] for run in loop.runs] == ["claude", "codex"]
