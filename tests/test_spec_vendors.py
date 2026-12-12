"""The spec step: vendor selection. Same-vendor policy and Stub (#114), the author marker (#274), the saved other-vendor retry, and extra vendors as revisers (#324).

Split from tests/test_spec.py (#897); the shared fixtures and helpers stay there.
"""

import json
from contextvars import ContextVar
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace

import pytest

from baton import handoff, session, spec
from baton.common import Deferred
from baton.session import resolve as resolve_session
from test_spec import (  # noqa: F401  (fixtures)
    ACCEPT, CHANGES, EDITED, HEAD, N, STUB_VERDICT, _spec_clock, advised, loop, reviser, runner_log, spec_handoffs,
    wall_clock,
)


def test_a_stub_accept_verdict_is_read_back_and_moves_the_issue_to_dev(loop):
    loop.gh.comments.append({"author": {"login": "owner"}, "body": STUB_VERDICT})
    assert spec.verdict_plan(loop.env, N) == STUB_VERDICT
    assert spec.role_from(loop.gh.comments, loop.env) == "dev"


def test_a_stub_pending_accept_is_read_back(loop):
    pending = f"<!-- baton-spec-accept-pending pr=77 -->\n{STUB_VERDICT}"
    loop.gh.comments.append({"author": {"login": "owner"}, "body": pending})
    assert spec.pending_accept_in(loop.gh.comments, "owner")["verdict"] == STUB_VERDICT
    assert spec.role_from(loop.gh.comments, loop.env) == "dev"


def test_a_stub_spec_review_posts_its_comment_and_the_verdict(loop, monkeypatch):
    monkeypatch.setattr(spec.Spec, "pick", lambda self, role, candidates, last_vendor, other_model, **_: (
        "stub" if role == "spec_reviewer" else "claude"))
    loop.script = [CHANGES, reviser(), ACCEPT]
    assert loop.run() is True
    [review] = loop.gh.posted("<!-- baton-spec-review round=1 by=stub -->")
    assert "## Spec review (stub), round 1" in review
    [verdict] = loop.gh.posted("<!-- baton-verdict: accept by=stub -->")
    assert "Spec review (stub)" in verdict


def test_a_stub_review_that_edits_the_worktree_fails_and_posts_no_verdict(loop, monkeypatch):
    monkeypatch.setattr(spec.Spec, "pick", lambda self, role, candidates, last_vendor, other_model, **_: "stub")

    loop.script = [EDITED]
    assert loop.run() is False
    assert not loop.gh.posted("<!-- baton-verdict") and loop.runs[0]["vendor"] == "stub"


def test_a_stub_pending_accept_post_retries_with_the_stub_credited(loop, monkeypatch):
    clock = _spec_clock(monkeypatch)
    call = spec.pr_helpers.call
    wall_clock(monkeypatch)
    monkeypatch.setattr(spec.Spec, "pick", lambda self, role, candidates, last_vendor, other_model, **_: (
        "stub" if role == "spec_reviewer" else "claude"))

    def flaky(*args, input=None, limit=None):
        body = args[args.index("--body") + 1] if args[:2] == ("issue", "comment") and "--body" in args else ""
        if "baton-spec-accept-pending" in body and clock["now"] < 1_060:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)
    monkeypatch.setattr(spec.pr_helpers, "call", flaky)
    loop.script = [CHANGES, reviser(commit=True), ACCEPT]
    with pytest.raises(Deferred, match="spec_pending_accept_post_failed"):
        loop.run()
    saved = handoff.load_retry(session.resolve(loop.env), N, "spec_pending_accept_post_failed")
    assert saved["continuation"]["reviewer"] == "stub"
    clock["now"] = 1_060
    assert loop.run() is True
    [verdict] = loop.gh.posted("<!-- baton-verdict: accept by=stub -->")
    assert "Spec review (stub)" in verdict


def test_the_spec_policy_comes_from_the_adapter_constant_not_the_vendor_name(loop, monkeypatch):
    from baton import agents
    s = spec.Spec(loop.env, spec.telemetry.from_env(loop.env, issue=N), N)
    stub = agents.ADAPTERS["stub"]
    assert s.followup(2, "stub", "stub") is True and not s.unverified("stub", "stub", "m", "m")
    monkeypatch.setattr(stub, "SPEC_SAME_VENDOR", "known-distinct-model", raising=False)
    assert s.followup(2, "stub", "stub") is False
    assert s.unverified("stub", "stub", "m", "m") and s.unverified("stub", "stub", "", "m")
    assert not s.unverified("stub", "stub", "n", "m")
    assert "stub/n after stub/m" in s.mode_note("Review", "stub", "stub", "n", "m")
    monkeypatch.setattr(stub, "SPEC_SAME_VENDOR", "alternating-phase", raising=False)
    assert s.reviser_followup(1, "stub", "stub") is True
    assert s.mode_note("Revision", "stub", "stub", "", "").startswith(
        "Revision mode: same-vendor-different-model (stub")
    assert s.unverified("stub", "stub", "same", "same") is True
    assert s.unverified("stub", "stub", "other", "same") is False


def test_stub_end_line_model_reads_the_logged_model_field():
    from baton import stub_cli
    assert stub_cli.end_line_model(["revised", "model=stub-model-1"]) == "stub-model-1"
    assert stub_cli.end_line_model(["revised"]) == ""


# --- #274: issue author marker & spec reviewer selection ------------------------------------

def _write_quota(state, vendor, *, five_hour=0.1, seven_day=0.1, now=None):
    now = int(time.time()) if now is None else now
    Path(state, f"quota-{vendor}.json").write_text(json.dumps({
        "observed_at": now,
        "windows": {
            "five_hour": {"used": five_hour, "resets_at": now + 3600, "observed_at": now},
            "seven_day": {"used": seven_day, "resets_at": now + 86400 * 3, "observed_at": now},
        },
    }))


def test_round_1_avoids_author_marker_and_falls_back_on_distinct_model_without_stalling(loop):
    state = loop.env["STATE"]
    loop.env["VENDOR_EXTRA"] = ""
    _write_quota(state, "claude", five_hour=0.1, seven_day=0.1)
    _write_quota(state, "codex", five_hour=0.1, seven_day=0.1)
    loop.gh.body = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->\nGoal\n"
    loop.script = [ACCEPT]
    assert loop.run() is True
    assert loop.runs[0]["vendor"] == "codex"
    assert "claude (claude-opus-5-5)" in loop.runs[0]["prompt"]
    assert "Claude Code" not in loop.runs[0]["prompt"]

    # With codex long-blocked (weekly cap), claude runs on its followup (distinct) model and never stalls
    _write_quota(state, "codex", five_hour=0.1, seven_day=0.99)
    loop.gh.comments.clear()
    loop.runs.clear()
    loop.env["MODEL_CLAUDE_SPEC_REVIEW"] = "opus"
    loop.env["MODEL_CLAUDE_SPEC_REVIEW_FOLLOWUP"] = "sonnet"
    loop.script = [{**ACCEPT, "model": "claude-sonnet-4-6"}]
    assert loop.run() is True
    assert loop.runs[0]["vendor"] == "claude"
    assert loop.runs[0]["followup"] is True
    [verdict] = loop.gh.posted("<!-- baton-verdict: accept by=claude -->")
    assert "Review mode:" in verdict and "author claude" in verdict
    # The marker names the model the producing run reported, not the "sonnet" route it was asked for.
    assert verdict.startswith("<!-- baton-verdict: accept by=claude model=claude-sonnet-4-6 -->\n")


def test_author_marker_waits_for_short_blocked_other_vendor_adr_0002(loop):
    state = loop.env["STATE"]
    loop.env["VENDOR_EXTRA"] = ""
    _write_quota(state, "claude", five_hour=0.1, seven_day=0.1)
    _write_quota(state, "codex", five_hour=0.99, seven_day=0.1)   # short block
    loop.gh.body = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->\nGoal\n"
    loop.script = [ACCEPT]
    with pytest.raises(Deferred) as exc:
        loop.run()
    assert "waiting for codex" in exc.value.reason


def test_author_marker_never_stalls_for_vendor_without_spec_same_vendor_or_unknown_model(loop):
    state = loop.env["STATE"]
    loop.env["VENDOR_POOL"] = "claude codex"
    loop.env["VENDOR_EXTRA"] = "grok"
    _write_quota(state, "claude", five_hour=0.1, seven_day=0.99)   # long block
    _write_quota(state, "codex", five_hour=0.1, seven_day=0.99)    # long block
    _write_quota(state, "grok", five_hour=0.1, seven_day=0.1)
    loop.gh.body = "<!-- baton-author: vendor=grok model=unknown -->\nGoal\n"
    loop.script = [ACCEPT]
    assert loop.run() is True
    assert loop.runs[0]["vendor"] == "grok"
    [verdict] = loop.gh.posted("<!-- baton-verdict: accept by=grok -->")
    assert "Review mode:" in verdict and "author grok" in verdict


def _three_idle_vendors(loop):
    """Pool claude and codex, extra grok, all with plenty of quota."""
    state = loop.env["STATE"]
    loop.env["VENDOR_POOL"] = "claude codex"
    loop.env["VENDOR_EXTRA"] = "grok"
    for v in ("claude", "codex", "grok"):
        _write_quota(state, v, five_hour=0.1, seven_day=0.1)


def _claude_authored_owner_body(loop):
    marker = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->"
    loop.gh.body = f"{marker}\nGoal\n"
    loop.path("spec-owner-body").write_text(f"{marker}\nGoal\n")


def test_owner_edit_in_later_round_and_between_review_and_revision_avoids_author(loop):
    _three_idle_vendors(loop)
    # Round 1 already reviewed by claude, revised by codex; then owner session rewrote body with vendor=claude.
    loop.gh.body = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->\nRewritten goal\n"
    loop.gh.last_edited_at = "2026-11-26T10:05:00Z"
    loop.gh.comments = [
        {"author": {"login": "owner"}, "body": "<!-- baton-spec-review round=1 by=claude -->\nfix", "createdAt": "2026-11-26T10:00:00Z"},
        {"author": {"login": "owner"}, "body": "<!-- baton-spec-reply round=1 by=codex -->\ndone", "createdAt": "2026-11-26T10:02:00Z"},
    ]
    loop.script = [ACCEPT]
    assert loop.run() is True
    # Must avoid both claude (author marker) and codex (last_vendor) -> picks grok!
    assert loop.runs[0]["vendor"] == "grok"

    # Now test edit between review and revision -> reply gets baton-spec-author-edit -> round 2 avoids both
    loop.runs.clear()
    loop.gh.body = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->\nEdited before revision\n"
    loop.gh.last_edited_at = "2026-11-26T11:05:00Z"
    loop.gh.comments = [
        {"author": {"login": "owner"}, "body": "<!-- baton-spec-review round=1 by=claude -->\nfix", "createdAt": "2026-11-26T11:00:00Z"},
    ]
    loop.script = [reviser(comment="fixed", body="Updated body\n"), ACCEPT]
    assert loop.run() is True
    replies = loop.gh.posted("<!-- baton-spec-reply round=1")
    assert len(replies) == 1
    assert replies[0].splitlines()[1] == "<!-- baton-spec-author-edit -->"
    # Round 2 review must avoid both codex (reviser) and claude (author) -> grok
    assert loop.runs[1]["vendor"] == "grok"
    # And the reviser's edit preserved the original author marker!
    assert loop.gh.body.startswith("<!-- baton-author: vendor=claude model=claude-opus-5-5 -->\n")


def test_unchanged_body_keeps_last_vendor_only_rule(loop):
    state = loop.env["STATE"]
    _write_quota(state, "claude", five_hour=0.1, seven_day=0.1)
    _write_quota(state, "codex", five_hour=0.1, seven_day=0.1)
    loop.gh.body = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->\nGoal\n"
    loop.gh.last_edited_at = "2026-11-26T10:01:00Z"   # before reply
    loop.gh.comments = [
        {"author": {"login": "owner"}, "body": "<!-- baton-spec-review round=1 by=claude -->\nfix", "createdAt": "2026-11-26T10:00:00Z"},
        {"author": {"login": "owner"}, "body": "<!-- baton-spec-reply round=1 by=codex -->\ndone", "createdAt": "2026-11-26T10:02:00Z"},
    ]
    loop.script = [ACCEPT]
    assert loop.run() is True
    # Only last_vendor (codex) is avoided; claude is NOT avoided because no owner edit happened since reply.
    assert loop.runs[0]["vendor"] == "claude"


def test_stale_marker_after_owner_edit_avoids_both_and_says_unknown(loop):
    _three_idle_vendors(loop)
    _claude_authored_owner_body(loop)
    loop.gh.last_edited_at = "2026-11-26T10:05:00Z"
    loop.gh.comments = [
        {"author": {"login": "owner"}, "body": "<!-- baton-spec-review round=1 by=codex -->\nfix", "createdAt": "2026-11-26T10:00:00Z"},
        {"author": {"login": "owner"}, "body": "<!-- baton-spec-reply round=1 by=codex -->\ndone", "createdAt": "2026-11-26T10:02:00Z"},
    ]
    loop.script = [ACCEPT]
    assert loop.run() is True
    assert loop.runs[0]["vendor"] == "grok"
    assert "unknown" in loop.runs[0]["prompt"].lower()


@pytest.mark.parametrize("edit_before_first_revision", [False, True])
def test_revision_after_an_owner_answer_ignores_the_revisers_own_body_edit(loop, edit_before_first_revision):
    _three_idle_vendors(loop)
    _claude_authored_owner_body(loop)
    loop.gh.comments = [{"author": {"login": "owner"}, "createdAt": "2026-11-26T10:00:00Z",
                         "body": "<!-- baton-spec-review round=1 by=claude -->\nfix"}]
    if edit_before_first_revision:
        loop.gh.last_edited_at = "2026-11-26T10:01:00Z"

    def asking(vendor, output, cwd):
        loop.gh.last_edited_at = "2026-11-26T10:02:00Z"   # the reviser's own body edit
        return reviser("which one?", body="Revised goal\n", outcome="SPEC: human")(vendor, output, cwd)

    loop.script = [asking]
    assert loop.run() is False
    [asked] = [c for c in loop.gh.comments if c["body"].startswith("<!-- baton-spec-reply round=1 human")]
    asked["createdAt"] = "2026-11-26T10:03:00Z"
    loop.gh.comments.append({"author": {"login": "owner"}, "body": "the first one",
                             "createdAt": "2026-11-26T10:04:00Z"})
    loop.gh.labels.discard("ready-for-human")
    loop.runs.clear()
    loop.script = [reviser("ok"), ACCEPT]
    assert loop.run() is True

    final = loop.gh.posted("<!-- baton-spec-reply round=1 by=")[-1]
    assert ("<!-- baton-spec-author-edit -->" in final) is edit_before_first_revision
    revision, review = loop.runs
    assert review["vendor"] != revision["vendor"]
    if edit_before_first_revision:
        # A real edit is kept: the next review also avoids the drafting agent.
        assert review["vendor"] != "claude" and "drafting agent is unknown" in revision["prompt"]
    else:
        # Only the last reviser is avoided, so the first eligible vendor, claude, reviews.
        assert review["vendor"] == "claude" and "claude (claude-opus-5-5)" in revision["prompt"]


def test_reviser_cannot_drop_or_forge_author_marker_and_malformed_marker_is_unknown(loop):
    state = loop.env["STATE"]
    _write_quota(state, "claude", five_hour=0.1, seven_day=0.1)
    _write_quota(state, "codex", five_hour=0.1, seven_day=0.1)
    loop.gh.body = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->\nGoal\n## Checks to verify\n- check a\n## E2E gate\nnone\n"
    loop.script = [
        CHANGES,
        reviser(comment="updated", body="<!-- baton-author: vendor=codex model=forged -->\nNew goal\n## Checks to verify\n- check a\n## E2E gate\nnone\n"),
        ACCEPT,
    ]
    assert loop.run() is True
    assert loop.gh.body.startswith("<!-- baton-author: vendor=claude model=claude-opus-5-5 -->\n")
    assert "vendor=codex" not in loop.gh.body
    # Reviser prompt names drafting vendor and model and does not assume Claude Code
    assert "claude (claude-opus-5-5)" in loop.runs[1]["prompt"]
    assert "Claude Code" not in loop.runs[1]["prompt"]

    # Malformed marker (two lines) -> treated as unknown, never fails
    loop.runs.clear()
    loop.gh.comments.clear()
    loop.gh.body = (
        "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->\n"
        "<!-- baton-author: vendor=codex model=gpt-5 -->\n"
        "Goal\n"
    )
    loop.script = [ACCEPT]
    assert loop.run() is True
    assert "unknown" in loop.runs[0]["prompt"].lower()


def test_accept_problems_ignores_author_marker_after_checks_and_e2e_gate(loop):
    marker = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->"
    body = f"Goal\n\n## Checks to verify\n- check a\n{marker}\n\n## E2E gate\nnone\n{marker}\n"
    loop.gh.body = body
    s = spec.Spec(loop.env, spec.telemetry.from_env(loop.env, issue=N), N)
    s.keep_owner_body(body)
    assert s.accept_problems() == []


def test_retried_spec_review_applies_author_preference(loop, monkeypatch):
    from baton import advisor
    _three_idle_vendors(loop)
    loop.gh.body = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->\nGoal\n"
    monkeypatch.setattr(advisor, "enabled", lambda env: True)
    monkeypatch.setattr(advisor, "settings", lambda env: SimpleNamespace(mode="live"))
    monkeypatch.setattr(spec.recovery, "decision_id", lambda env, reason, item: "dec-1")
    monkeypatch.setattr(
        spec.owner_handoff, "perform",
        lambda *a, **kw: SimpleNamespace(action="retry_step_other_vendor", handed_off=False, decision=None),
    )
    # First run (codex) fails; retry_step_other_vendor must prefer grok over claude (author)!
    loop.script = [
        {"rc": 1, "status": "error", "outcome": "RESULT: failed crash", "reply": "", "model": "", "defer": ""},
        ACCEPT,
    ]
    assert loop.run() is True
    assert [r["vendor"] for r in loop.runs] == ["codex", "grok"]


# --- the saved other-vendor retry keeps the same-vendor last resort (#329) ----------------------

MAIN_MODELS = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5"}
FAILED = {**CHANGES, "rc": 1, "status": "failure", "outcome": "RESULT: failed Agy actions denied by the allowlist (1)"}


class SavedRetry:
    """Spec steps through the real pick and recovery; only the worker run, the advisor, vendor
    availability and GitHub are faked."""

    def __init__(self, loop, *, review_by="codex", reply_by="claude", reply_model="sonnet", review_model=""):
        self.loop = loop
        loop.gh.labels = {"needs-triage", "agent-wip"}
        loop.gh.comments = [{"author": {"login": "owner"}, "body": f"<!-- baton-spec-{kind} round=1 by={by} -->\nx"}
                            for kind, by in (("review", review_by), ("reply", reply_by)) if by]
        lines = []
        if reply_model:
            lines.append(f"end issue-{N}-spec-reply-1 rc=0 claude_model={MAIN_MODELS[reply_model]} SPEC: revised")
        if review_model:
            lines.append(f"end issue-{N}-spec-1 rc=0 claude_model={MAIN_MODELS[review_model]} SPEC: changes")
        runner_log(loop, lines)
        self.context = Path(loop.env["CTX"], "issue.md")
        self.context.write_text("issue")
        assert self.spec().worktree()

    def spec(self):
        env = session.resolve(self.loop.env)
        return spec.Spec(env, spec.telemetry.from_env(env, issue=N), N)

    def review(self):
        s = self.spec()
        return s.review_round(2, 6, self.context, s.issue_payload())

    def block(self, *vendors, seconds=86400):
        for vendor in vendors:
            Path(self.loop.env["STATE"], f"{vendor}-cooldown-until").write_text(str(int(time.time()) + seconds))

    def free(self, *vendors):
        for vendor in vendors:
            Path(self.loop.env["STATE"], f"{vendor}-cooldown-until").unlink()

    def model(self, route="spec_review"):
        """The model alias the last dispatch asked for."""
        run = self.loop.runs[-1]
        models = session.resolve(self.loop.env).config.models
        return models.route(route, run["vendor"], followup=run["followup"]).model

    def worker(self, step=CHANGES, *, route="spec_review", before=None):
        """A scripted run: BEFORE changes availability while it runs; a Claude run reports its model."""
        def run(vendor, output, cwd):
            if before:
                before()
            done = step(vendor, output, cwd) if callable(step) else step
            return {**done, "model": MAIN_MODELS[self.model(route)] if vendor == "claude" else ""}
        return run

    def ran(self):
        return [run["vendor"] for run in self.loop.runs]

    def saved(self):
        return json.loads(Path(self.loop.env["STATE"], f"recovery-{N}-{N}.json").read_text())


def other_vendor(reason="spec_review_run_failed"):
    return {"action": "retry_step_other_vendor", "reason": "try another vendor",
            "evidence": [f"Decision point: {reason}"]}


def assert_same_vendor_review(retry):
    assert retry.model() == "opus"   # not the revision's Sonnet
    posted, = retry.loop.gh.posted("<!-- baton-spec-review round=2 by=claude -->")
    assert "Review mode: same-vendor-different-model (claude after claude)." in posted


def test_the_granted_other_vendor_review_runs_on_the_last_resort_in_the_same_tick(advised, spec_handoffs):
    retry = SavedRetry(advised)
    retry.block("codex")
    advised.script = [retry.worker(FAILED), retry.worker()]
    advised.advice = [other_vendor()]
    assert retry.review() == "changes"
    assert retry.ran() == ["grok", "claude"]
    assert_same_vendor_review(retry)
    spec_handoffs(None)


def deferred_retry(advised, retry):
    """The first reviewer (the extra vendor) fails, the grant is saved and the pick defers,
    Claude being blocked for a moment too."""
    retry.block("codex")
    advised.script = [retry.worker(FAILED, before=lambda: retry.block("claude", seconds=60))]
    advised.advice = [other_vendor()]
    with pytest.raises(Deferred):
        retry.review()
    assert retry.ran() == ["grok"]
    record = retry.saved()
    assert (record["action"], record["failed_vendor"], record["exclusions"], record["role"], record["reason"],
            record["fingerprint"]["round"], record["state"]) == (
        "retry_step_other_vendor", "grok", ["claude"], "spec_reviewer", "spec_review_run_failed", "2", "granted")
    assert "selected_vendor" not in record
    retry.free("claude")


def test_a_saved_other_vendor_review_resumes_on_the_last_resort(advised, spec_handoffs):
    retry = SavedRetry(advised)
    deferred_retry(advised, retry)
    advised.script = [retry.worker()]
    assert retry.review() == "changes"
    assert retry.ran() == ["grok", "claude"] and len(advised.advice_calls) == 1
    assert_same_vendor_review(retry)
    spec_handoffs(None)


def test_a_resumed_last_resort_review_takes_the_followup_route(advised, spec_handoffs):
    retry = SavedRetry(advised, reply_model="opus")   # revised on the base `spec` route
    deferred_retry(advised, retry)
    advised.script = [retry.worker()]
    assert retry.review() == "changes"
    assert retry.ran() == ["grok", "claude"] and retry.model() == "sonnet"
    assert advised.gh.posted("<!-- baton-spec-review round=2 by=claude -->")
    spec_handoffs(None)


def test_a_last_resort_review_interrupted_by_a_short_block_resumes_on_it(advised, spec_handoffs):
    retry = SavedRetry(advised)
    retry.block("codex")
    advised.script = [retry.worker(FAILED), {"rc": 75, "defer": "quota", "outcome": "", "reply": "", "model": ""}]
    advised.advice = [other_vendor()]
    with pytest.raises(Deferred):
        retry.review()
    assert retry.saved()["selected_vendor"] == "claude"
    advised.script = [retry.worker()]
    assert retry.review() == "changes"
    assert retry.ran() == ["grok", "claude", "claude"]
    assert_same_vendor_review(retry)
    spec_handoffs(None)


def test_a_saved_retry_with_an_unknown_revision_model_is_deferred(advised, spec_handoffs):
    retry = SavedRetry(advised, reply_model="")
    retry.block("codex")
    advised.script = [retry.worker(FAILED)]
    advised.advice = [other_vendor()]
    with pytest.raises(Deferred, match="no vendor can run now"):
        retry.review()
    assert retry.ran() == ["grok"] and not advised.gh.posted("<!-- baton-spec-review round=2")
    spec_handoffs(None)


def test_a_saved_retry_prefers_a_free_independent_vendor(advised, spec_handoffs):
    retry = SavedRetry(advised)
    retry.block("codex")
    advised.script = [retry.worker(FAILED, before=lambda: retry.free("codex")), retry.worker()]
    advised.advice = [other_vendor()]
    assert retry.review() == "changes"
    assert retry.ran() == ["grok", "codex"]
    posted, = advised.gh.posted("<!-- baton-spec-review round=2 by=codex -->")
    assert "same-vendor" not in posted
    spec_handoffs(None)


def test_a_saved_retry_waits_for_a_short_blocked_vendor(advised, spec_handoffs):
    retry = SavedRetry(advised)
    retry.block("codex", seconds=60)
    advised.script = [retry.worker(FAILED)]
    advised.advice = [other_vendor()]
    with pytest.raises(Deferred, match="waiting for codex .* instead of same-vendor claude"):
        retry.review()
    assert retry.ran() == ["grok"]
    spec_handoffs(None)


def test_a_saved_retry_never_picks_the_failed_vendor_also_when_excluded(advised, spec_handoffs):
    retry = SavedRetry(advised)
    retry.block("codex", "grok")
    advised.script = [retry.worker(FAILED)]   # Claude, already the last resort
    advised.advice = [other_vendor()]
    with pytest.raises(Deferred, match="no vendor can run now"):
        retry.review()
    record = retry.saved()
    assert record["failed_vendor"] == "claude" and record["exclusions"] == ["claude"]
    with pytest.raises(Deferred, match="no vendor can run now"):
        retry.review()
    assert retry.ran() == ["claude"]
    spec_handoffs(None)


def test_a_saved_retry_with_no_independent_vendor_left_hands_off(advised, spec_handoffs):
    retry = SavedRetry(advised)
    deferred_retry(advised, retry)
    advised.env["VENDOR_POOL"] = "claude"   # Codex has left the config; Grok is the failed vendor
    advised.advice = [{"action": "handoff", "reason": "needs the owner", "evidence": []}]
    assert retry.review() == "stop"
    assert retry.ran() == ["grok"]
    spec_handoffs("spec_review_run_failed")


def test_a_saved_other_vendor_revision_runs_on_the_last_resort(advised, spec_handoffs):
    retry = SavedRetry(advised, review_by="claude", reply_by="", reply_model="", review_model="opus")
    retry.block("claude", "codex")
    s = retry.spec()
    inputs = s.issue_payload()
    advised.advice = [other_vendor("spec_revision_run_failed")]
    # The failed reviser is not in this pool: save its grant through the runner's own writer.
    with pytest.raises(Deferred):
        s.recover_worker("agy spec run failed", "spec_revision_run_failed", "agy", "RESULT: failed",
                         role="reviser", round_s="1", issue_body=inputs["body"], listed=inputs["comments"],
                         last_vendor="claude", other_model=MAIN_MODELS["opus"],
                         budget={"denied_spent": False, "denied_command": ""})
    assert retry.saved()["exclusions"] == ["claude"] and not advised.runs
    retry.free("claude")
    advised.script = [retry.worker(reviser(body="Goal\nRevised step\n"), route="spec")]
    s = retry.spec()
    assert s.revise_round(1, retry.context, s.issue_payload()) == "revised"
    assert retry.ran() == ["claude"] and retry.model("spec") == "sonnet"   # not the review's Opus
    reply, = advised.gh.posted("<!-- baton-spec-reply round=1 by=claude -->")
    assert "Revision mode: same-vendor-different-model (claude after claude)." in reply
    spec_handoffs(None)


# --- extra vendors may revise (#324) ------------------------------------------------------------

def install_agy_reviser(loop, monkeypatch, *, spec_alias="agy_dev"):
    """Load a config where agy (extra) holds reviser; keep the loop's paths and clone."""
    from dataclasses import replace
    from baton.config import load
    from conftest import full_text
    from test_agy import with_agy_reviser

    env = session.resolve(loop.env)
    path = Path(loop.env["CTX"], "agy-reviser.toml")
    path.write_text(with_agy_reviser(full_text(), spec_alias=spec_alias))
    loaded = load(path, home=Path(str(env.home)))
    cfg = replace(env.config, vendors=loaded.vendors, models=loaded.models,
                  quota=replace(env.config.quota, vendor_pool=loaded.quota.vendor_pool,
                                vendor_extra=loaded.quota.vendor_extra, caps=loaded.quota.caps,
                                five_hour_maxes=loaded.quota.five_hour_maxes),
                  source=path)
    sess = replace(env, config=cfg)
    monkeypatch.setattr(session, "resolve", resolve_session)
    monkeypatch.setattr(session, "_active", ContextVar("test_session", default=sess))
    loop.gh.labels = {"needs-triage", "agent-wip"}
    return sess


def test_claude_reviewed_revision_goes_to_agy_when_pool_is_blocked(loop, monkeypatch):
    sess = install_agy_reviser(loop, monkeypatch)
    for vendor in ("claude", "codex"):
        Path(sess.config.paths.state, f"{vendor}-cooldown-until").write_text(str(int(time.time()) + 86400))
    loop.gh.comments = [{"author": {"login": "owner"},
                         "body": "<!-- baton-spec-review round=1 by=claude -->\nx"}]
    context = Path(loop.env["CTX"], "issue.md")
    context.write_text("issue")
    loop.script = [reviser(body="Goal\nNew step\n", commit=True, model="gemini-4-neon-medium")]
    s = spec.Spec(sess, spec.telemetry.from_env(sess, issue=N), N)
    assert s.worktree()
    base = spec.git(s.wt, "rev-parse", "HEAD")
    assert s.revise_round(1, context, s.issue_payload()) == "revised"
    assert [r["vendor"] for r in loop.runs if r["role"] == "spec"] == ["agy"]
    prompt = loop.runs[0]["prompt"]
    assert "Shell commands are limited to an exact allowlist" in prompt
    assert "`git`" in prompt and "file tools" in prompt
    reply, = loop.gh.posted("<!-- baton-spec-reply round=1 by=agy -->")
    assert "same-vendor" not in reply
    assert spec.git(s.wt, "diff", "--name-only", f"{base}..HEAD") == "adr.md"
    assert loop.gh.adr_pr == "77" and "ADR revisions: #77" in reply


def test_agy_revises_its_own_review_only_with_a_distinct_spec_model(loop, monkeypatch):
    sess = install_agy_reviser(loop, monkeypatch, spec_alias="agy_dev")
    for vendor in ("claude", "codex"):
        Path(sess.config.paths.state, f"{vendor}-cooldown-until").write_text(str(int(time.time()) + 86400))
    loop.gh.comments = [{"author": {"login": "owner"},
                         "body": "<!-- baton-spec-review round=1 by=agy -->\nx"}]
    Path(loop.env["LOGS"], "runner.log").write_text(
        f"2026-10-27 10:00:00 [owner/app] end issue-{N}-spec-1 rc=0 SPEC: changes model=gemini-3.8-flash-high\n")
    context = Path(loop.env["CTX"], "issue.md")
    context.write_text("issue")
    loop.script = [reviser(body="Goal\nNew step\n", model="gemini-4-neon-medium")]
    s = spec.Spec(sess, spec.telemetry.from_env(sess, issue=N), N)
    assert s.worktree()
    assert s.revise_round(1, context, s.issue_payload()) == "revised"
    assert [r["vendor"] for r in loop.runs] == ["agy"]
    reply, = loop.gh.posted("<!-- baton-spec-reply round=1 by=agy -->")
    assert "same-vendor-different-model (agy/gemini-4-neon-medium after agy/gemini-3.8-flash-high)" in reply


def test_agy_is_not_chosen_to_revise_its_own_review_on_an_equal_model(loop, monkeypatch):
    sess = install_agy_reviser(loop, monkeypatch, spec_alias="agy_review")
    for vendor in ("claude", "codex"):
        Path(sess.config.paths.state, f"{vendor}-cooldown-until").write_text(str(int(time.time()) + 86400))
    loop.gh.comments = [{"author": {"login": "owner"},
                         "body": "<!-- baton-spec-review round=1 by=agy -->\nx"}]
    Path(loop.env["LOGS"], "runner.log").write_text(
        f"2026-10-27 10:00:00 [owner/app] end issue-{N}-spec-1 rc=0 SPEC: changes model=gemini-3.8-flash-high\n")
    context = Path(loop.env["CTX"], "issue.md")
    context.write_text("issue")
    s = spec.Spec(sess, spec.telemetry.from_env(sess, issue=N), N)
    assert s.worktree()
    with pytest.raises(Deferred):
        s.revise_round(1, context, s.issue_payload())
    assert not loop.runs


def test_agy_is_not_chosen_to_revise_its_own_review_with_an_unknown_model(loop, monkeypatch):
    sess = install_agy_reviser(loop, monkeypatch, spec_alias="agy_dev")
    for vendor in ("claude", "codex"):
        Path(sess.config.paths.state, f"{vendor}-cooldown-until").write_text(str(int(time.time()) + 86400))
    loop.gh.comments = [{"author": {"login": "owner"},
                         "body": "<!-- baton-spec-review round=1 by=agy -->\nx"}]
    # No runner.log model evidence: other_model is empty / unknown.
    context = Path(loop.env["CTX"], "issue.md")
    context.write_text("issue")
    s = spec.Spec(sess, spec.telemetry.from_env(sess, issue=N), N)
    assert s.worktree()
    with pytest.raises(Deferred):
        s.revise_round(1, context, s.issue_payload())
    assert not loop.runs


def test_an_extra_vendor_without_reviser_is_never_picked_to_revise(loop, monkeypatch):
    sess = install_agy_reviser(loop, monkeypatch)
    # Drop reviser from agy; grok already lacks it. Only pool vendors remain eligible.
    from dataclasses import replace
    vendors = tuple(replace(v, roles=tuple(r for r in v.roles if r != "reviser")) if v.id == "agy" else v
                    for v in sess.config.vendors)
    sess = replace(sess, config=replace(sess.config, vendors=vendors))
    monkeypatch.setattr(session, "_active", ContextVar("test_session", default=sess))
    for vendor in ("claude", "codex"):
        Path(sess.config.paths.state, f"{vendor}-cooldown-until").write_text(str(int(time.time()) + 86400))
    loop.gh.comments = [{"author": {"login": "owner"},
                         "body": "<!-- baton-spec-review round=1 by=claude -->\nx"}]
    context = Path(loop.env["CTX"], "issue.md")
    context.write_text("issue")
    s = spec.Spec(sess, spec.telemetry.from_env(sess, issue=N), N)
    assert s.worktree()
    with pytest.raises(Deferred):
        s.revise_round(1, context, s.issue_payload())
    assert not loop.runs


def test_revision_retry_offers_agy(loop, monkeypatch):
    from baton import recovery
    sess = install_agy_reviser(loop, monkeypatch)
    for vendor in ("claude", "codex"):
        Path(sess.config.paths.state, f"{vendor}-cooldown-until").write_text(str(int(time.time()) + 86400))
    s = spec.Spec(sess, spec.telemetry.from_env(sess, issue=N), N)
    picker = s.retry_picker("reviser", "gemini-3.8-flash-high", False)
    assert "agy" in picker["candidates"]
    offered = recovery.retry_candidates(sess, "reviser", picker["candidates"], mode="contrib",
                                        issue=N, exclusions=["claude"])
    assert "agy" in offered and "claude" not in offered
