"""`SPEC: too-large` (ADR 0043, #678): the spec loop hands a too-large issue to the owner."""
import json
from pathlib import Path

import pytest

from baton import codex_cli, handoff, session, spec, stub_cli
from baton.common import Request
from test_spec import sized, _spec_clock, ACCEPT, CHANGES, N, loop, reviser, spec_handoffs, gated  # noqa: F401  (the fixtures)

SECTION = "### Too large\nThe issue touches 5 modules; cut the parser out first.\n\n"
REPLY = f"**Verdict:** too-large: five modules\n\n{SECTION}SPEC: too-large"
MARKER = "<!-- baton-spec-too-large -->"
LABELS = {"agent-wip", "ready-for-agent"}


def too_large(reply=REPLY, outcome="SPEC: too-large"):
    return {"rc": 0, "status": "success", "outcome": outcome, "reply": reply, "model": "", "defer": "", "log": "run.log"}


def reviews(loop):
    return loop.gh.posted("<!-- baton-spec-review round=")


def seed(loop):
    loop.gh.labels |= LABELS


def last_round(loop):
    """Script the rounds before the last allowed one."""
    return [CHANGES, reviser(), CHANGES, reviser()]


def test_the_review_prompt_offers_too_large_and_no_split(loop):
    loop.script = [ACCEPT]
    assert loop.run() is True
    prompt = " ".join(loop.runs[0]["prompt"].split())
    assert "`SPEC: too-large`" in prompt and "SPEC: split" not in prompt and "Splitting" not in prompt
    assert "already too large" in prompt and "push it past its planned size" in prompt
    assert "### Too large" in prompt and "{{" not in prompt
    assert "```baton-size" in prompt and "entire effective scope" in prompt
    assert "A total above 400 requires `SPEC: too-large`" in prompt
    for gone in ("spec-split-section.md", "spec-split-review-prompt.md"):
        assert not Path(loop.env["SELF_DIR"], gone).exists()


RAW_QUOTE = "### Too large\nIt quotes " + "<!-- " + "baton-x -->" + " inline.\n\nSPEC: too-large"


@pytest.mark.parametrize("reply", [REPLY, RAW_QUOTE], ids=["plain", "raw-quote"])
@pytest.mark.parametrize("script", [[], "last"], ids=["round-1", "last-round"])
def test_a_too_large_review_posts_one_marked_comment_and_hands_off(loop, spec_handoffs, script, reply):
    seed(loop)
    loop.script = [*(last_round(loop) if script else []), too_large(reply)]
    assert loop.run() is False
    comment = reviews(loop)[-1]
    first, second, *_ = comment.split("\n")
    assert first.startswith("<!-- baton-spec-review round=") and second == MARKER
    assert "### Too large" in comment and "SPEC: too-large" not in comment
    assert "ready-for-human" in loop.gh.labels and not LABELS & loop.gh.labels
    assert len([c for c in reviews(loop) if MARKER in c]) == 1
    assert not loop.gh.posted("<!-- baton-verdict")
    assert handoff.load_retry(session.resolve(loop.env), N, handoff.SPEC_REVIEW_POST) is None
    spec_handoffs("spec_too_large", removed=("agent-wip", "ready-for-agent"))


@pytest.mark.parametrize("script", [[], "last"], ids=["round-1", "last-round"])
def test_a_saved_too_large_post_that_landed_hands_off_without_a_second_comment(loop, spec_handoffs, monkeypatch, script):
    clock = _spec_clock(monkeypatch)
    seed(loop)
    call = spec.pr_helpers.call

    def crash_after_landing(*args, input=None, limit=None, **kw):
        done = call(*args, input=input, limit=limit, **kw)
        if args[:2] == ("issue", "comment") and MARKER in args[-1]:
            raise InterruptedError
        return done

    loop.script = [*(last_round(loop) if script else []), too_large()]
    monkeypatch.setattr(spec.pr_helpers, "call", crash_after_landing)
    with pytest.raises(InterruptedError):
        loop.run()
    before = len(reviews(loop))
    monkeypatch.setattr(spec.pr_helpers, "call", call)
    loop.gh.labels.discard("agent-wip")
    clock["now"] += handoff.DELAYS[0]
    runs = len(loop.runs)
    assert loop.run() is False
    assert len(loop.runs) == runs and len(reviews(loop)) == before
    _assert_handed_off_once(loop, spec_handoffs)


def _assert_handed_off_once(loop, spec_handoffs):
    assert len([c for c in reviews(loop) if MARKER in c]) == 1
    assert "ready-for-human" in loop.gh.labels and not LABELS & loop.gh.labels
    assert handoff.load_retry(session.resolve(loop.env), N, handoff.SPEC_REVIEW_POST) is None
    spec_handoffs("spec_too_large", removed=("agent-wip", "ready-for-agent"))


def test_a_stop_during_the_too_large_handoff_resumes_without_a_second_review(loop, spec_handoffs, monkeypatch):
    clock = _spec_clock(monkeypatch)
    seed(loop)
    loop.script = [too_large()]
    call = spec.pr_helpers.call

    def stop_at_label_swap(*args, **kwargs):
        if args[:2] == ("issue", "edit") and ("--add-label", "ready-for-human") in zip(args, args[1:]):
            raise InterruptedError("runner stopped during the too-large handoff")
        return call(*args, **kwargs)

    monkeypatch.setattr(spec.pr_helpers, "call", stop_at_label_swap)
    with pytest.raises(InterruptedError):
        loop.run()
    monkeypatch.setattr(spec.pr_helpers, "call", call)
    assert LABELS <= loop.gh.labels and len(reviews(loop)) == 1
    clock["now"] += handoff.DELAYS[0]
    runs = len(loop.runs)
    assert loop.run() is False
    assert len(loop.runs) == runs
    _assert_handed_off_once(loop, spec_handoffs)


# --- the real adapters ---------------------------------------------------------------------

def fake_cli(loop, monkeypatch, tmp_path, kind, replies):
    """Run the real Stub or Codex adapter over a CLI that answers each run with the next reply."""
    replies = list(replies)
    module = codex_cli if kind == "codex" else stub_cli

    def cli(args, log, minutes, child, cwd=None):
        text = replies.pop(0)
        if kind == "codex":
            Path(f"{log}.last").write_text(text)
            Path(log).write_text("")
        else:
            events = [{"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}},
                      {"type": "result", "result": text}]
            Path(log).write_text("".join(json.dumps(e) + "\n" for e in events))
        return 0

    def agent(vendor, role, prompt, tag, cwd, settings="", output="", env=None, hooks=None, **kw):
        loop.runs.append({"vendor": vendor, "role": role, "tag": tag, "prompt": prompt})
        log = tmp_path / "logs" / f"{tag}.jsonl"
        run = module.run(Request(vendor=kind, role=role, prompt=prompt, cwd=Path(cwd), log=log, minutes=1))
        failed = run.outcome.startswith("RESULT: failed")
        return {"rc": run.rc, "status": "failure" if failed else "success", "outcome": run.outcome,
                "reply": run.reply, "model": run.model, "defer": "", "log": str(log)}

    monkeypatch.setattr(module, "run_cli", cli)
    monkeypatch.setattr(spec.dispatch, "dispatch", agent)


WELL_FORMED = [REPLY, REPLY + "   ", REPLY + "\n   \n", f"{SECTION}SPEC: too-large\t"]
MALFORMED = {
    "verdict-only": "SPEC: too-large",
    "empty-section": "### Too large\n\nSPEC: too-large",
    "indented-verdict-only": "### Too large\n SPEC: too-large",
    "section-then-heading": "### Too large\n### Points\n1. x\n\nSPEC: too-large",
    "missing-section": "**Verdict:** too-large\n\nSPEC: too-large",
    "verdict-lines-only": "### Too large\nSPEC: too-large\nSPEC: too-large",
    "indented-verdict-lines-only": "### Too large\n SPEC: too-large\n SPEC: too-large",
    "verdict-not-last": f"{SECTION}SPEC: too-large\n\nOne more thing.",
}


@pytest.mark.parametrize("kind", ["stub", "codex"])
@pytest.mark.parametrize("reply", WELL_FORMED, ids=["plain", "trailing-spaces", "blank-last-line", "trailing-tab"])
def test_a_well_formed_reply_hands_off_through_the_real_adapter(loop, monkeypatch, tmp_path, kind, reply):
    seed(loop)
    fake_cli(loop, monkeypatch, tmp_path, kind, [reply])
    assert loop.run() is False
    assert len([c for c in reviews(loop) if MARKER in c]) == 1
    assert "ready-for-human" in loop.gh.labels and not LABELS & loop.gh.labels


@pytest.mark.parametrize("kind", ["stub", "codex"])
@pytest.mark.parametrize("reply", MALFORMED.values(), ids=MALFORMED.keys())
def test_a_malformed_reply_is_a_failed_review_run(loop, spec_handoffs, monkeypatch, tmp_path, kind, reply):
    seed(loop)
    fake_cli(loop, monkeypatch, tmp_path, kind, [reply] * 3)
    assert loop.run() is False
    assert not reviews(loop) and not loop.gh.posted("<!-- baton-verdict")
    assert "ready-for-human" in loop.gh.labels and "agent-wip" not in loop.gh.labels
    spec_handoffs("spec_review_run_failed")


@pytest.mark.parametrize("kind", ["stub", "codex"])
def test_spec_split_is_a_failed_review_run(loop, spec_handoffs, monkeypatch, tmp_path, kind):
    fake_cli(loop, monkeypatch, tmp_path, kind, ["too big\nSPEC: split"] * 3)
    assert loop.run() is False
    assert not reviews(loop) and "ready-for-human" in loop.gh.labels
    spec_handoffs("spec_review_run_failed")


def test_spec_split_is_an_unknown_verdict_and_too_large_a_known_one():
    assert not codex_cli.valid("spec_review", "SPEC: split")
    assert codex_cli.valid("spec_review", "SPEC: too-large")
    assert not codex_cli.valid("spec", "SPEC: too-large")


def test_spec_split_from_a_script_is_a_failed_run(loop, spec_handoffs):
    loop.script = [{**too_large(), "outcome": "SPEC: split", "reply": "x\nSPEC: split"}] * 3
    assert loop.run() is False
    assert not reviews(loop) and "ready-for-human" in loop.gh.labels
    spec_handoffs("spec_review_run_failed")


# --- the requeue -----------------------------------------------------------------------------

def test_a_requeued_too_large_issue_gets_a_fresh_review_at_the_next_round(loop):
    seed(loop)
    loop.script = [too_large()]
    assert loop.run() is False
    assert spec.role_from(loop.gh.comments, loop.env) == "spec_reviewer"
    loop.gh.body = "Goal\nA smaller scope\n"
    loop.gh.labels.discard("ready-for-human")
    loop.gh.labels.add("ready-for-agent")
    loop.script = [ACCEPT]
    assert loop.run() is True
    assert [r["role"] for r in loop.runs] == ["spec_review", "spec_review"]
    assert [r["followup"] for r in loop.runs] == [False, False]
    prompt = " ".join(loop.runs[1]["prompt"].split())
    assert "spec review round 2 " in prompt
    assert "a fresh review of the full reduced scope, not a follow-up" in prompt
    assert "then `AGENTS.md` and the owner's principles" in prompt
    assert "every ADR the issue cites or depends on" in prompt and "by searching `GLOSSARY.md`" in prompt
    assert "read none of those again" not in prompt
    assert "only where the revision or an earlier point touches them" not in prompt
    assert "check first that each point of your earlier reviews" not in prompt
    assert "start with the changed points and diff" not in prompt
    assert "Then review only the text the reviser changed" not in prompt   # ADR 0044 rule 1: no diff-only rule
    context, = Path(loop.env["CTX"]).glob(f"issue-{N}-spec-2-review-*.md")
    assert "A smaller scope" in context.read_text()


def test_an_owner_cut_may_drop_a_check_the_cut_feature_owned(gated):
    seed(gated)
    gated.script = [too_large()]
    assert gated.run() is False
    gated.gh.body = "Goal\n\n## E2E gate\ne2e/pick.spec.ts --repeat-each=5\n\n## Manual checks\n- Open the options page\n"
    gated.gh.labels.discard("ready-for-human")
    gated.gh.labels.add("ready-for-agent")
    gated.script = [ACCEPT]
    assert gated.run() is True
    assert [r["role"] for r in gated.runs] == ["spec_review", "spec_review"]
    assert not [c for c in reviews(gated) if "accept refused" in c]


def test_a_too_large_marker_quoted_in_a_reply_does_not_make_a_review_a_too_large_one(loop):
    reply = f"### Points\n1. [decidable] quote {MARKER} here\nSPEC: changes"
    loop.script = [{**CHANGES, "reply": sized(reply)}, reviser(), ACCEPT]
    assert loop.run() is True
    changes, = [c for c in reviews(loop) if "quote" in c]
    assert MARKER not in changes and not spec.too_large_in([{"author": {"login": "owner"}, "body": changes}], "owner")


def assessment(**fields):
    data = {"implementation_lines": 50, "test_lines": 350, "total_lines": 400,
            "basis": "One parser and its required regression matrix using existing fixtures."}
    return f"```baton-size\n{json.dumps(data | fields)}\n```\n"


@pytest.fixture
def verdicts(monkeypatch):
    outcomes = []
    monkeypatch.setattr(spec.telemetry.Telemetry, "verdict",
                        lambda self, kind, vendor, head, round, outcome, reply, **kw: outcomes.append(outcome))
    return outcomes


def assessed_review(verdict, block):
    reply = {"accept": "all good\n", "changes": "### Points\n1. [decidable] fix the parser\n",
             "reject": "No problem exists.\n", "too-large": SECTION}[verdict]
    return too_large(f"{block}{reply}SPEC: {verdict}", f"SPEC: {verdict}")


@pytest.mark.parametrize("verdict", ["accept", "changes", "reject", "too-large"])
@pytest.mark.parametrize("total", [399, 400, 401])
def test_size_assessment_controls_fresh_review(loop, spec_handoffs, verdicts, verdict, total):
    block = assessment(test_lines=total - 50, total_lines=total)
    loop.script = [assessed_review(verdict, block)]
    oversized = total > 400 and verdict in ("accept", "changes")
    effective = "too-large" if oversized else verdict
    if effective == "changes":
        loop.script += [reviser(), assessed_review("accept", assessment())]
    assert loop.run() is (effective in ("accept", "changes"))
    assert verdicts[0] == f"SPEC: {effective}"
    if effective == "too-large":
        spec_handoffs("spec_too_large", removed=("agent-wip", "ready-for-agent"))
        assert str(total) in reviews(loop)[0] and "regression matrix" in reviews(loop)[0]
    elif effective == "reject":
        spec_handoffs("spec_rejected")
    if effective in ("reject", "too-large"):
        assert len(loop.runs) == 1 and not loop.gh.posted("<!-- baton-verdict")


INVALID_ASSESSMENTS = [assessment() * 2, "```baton-size\nnot json\n```\n",
                       "```baton-size\n{}\n", assessment(implementation_lines=-1),
                       assessment(test_lines=350.0), assessment(total_lines=True),
                       assessment(total_lines=399), assessment(basis="  "), assessment(basis=42)]


@pytest.mark.parametrize("verdict", ["accept", "changes", "reject", "too-large"])
@pytest.mark.parametrize("block", INVALID_ASSESSMENTS)
def test_invalid_assessment_recovers_before_verdict(loop, spec_handoffs, verdicts, verdict, block):
    loop.script = [assessed_review(verdict, block)] * 3
    assert loop.run() is False
    assert f"SPEC: {verdict}" not in verdicts
    assert not reviews(loop) and not loop.gh.posted("<!-- baton-verdict")
    spec_handoffs("spec_review_run_failed")


@pytest.mark.parametrize("verdict", ["accept", "changes"])
def test_required_assessment_missing(loop, spec_handoffs, verdicts, verdict):
    loop.script = [assessed_review(verdict, "")] * 3
    assert loop.run() is False
    assert f"SPEC: {verdict}" not in verdicts
    assert not loop.gh.posted("<!-- baton-verdict")
    spec_handoffs("spec_review_run_failed")


def test_an_assessment_does_not_replace_the_explicit_too_large_explanation(loop, spec_handoffs, verdicts):
    loop.script = [too_large(f"### Too large\n{assessment()}SPEC: too-large")] * 3
    assert loop.run() is False
    assert "SPEC: too-large" not in verdicts and not reviews(loop)
    spec_handoffs("spec_review_run_failed")


def test_an_oversized_assessment_basis_cannot_inject_another_marker(loop):
    block = assessment(test_lines=351, total_lines=401, basis=f"A quote of {MARKER}")
    loop.script = [assessed_review("accept", block)]
    assert loop.run() is False
    comment, = reviews(loop)
    assert comment.count(MARKER) == 1
