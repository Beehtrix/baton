"""The spec step at the round limit: the advisor (#17), repeated grants (ADR 0014, #416), and adopted decidable points (ADR 0018).

Split from tests/test_spec.py (#897); the shared fixtures and helpers stay there.
"""

import json
import re
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from baton import merge, session, spec
from baton.common import Deferred
from conftest import sh
from test_spec import (  # noqa: F401  (fixtures)
    sized,
    ACCEPT, CHANGES, N, PENDING, REAL_CI_GREEN, REVISED, VERDICT_BODY, _spec_clock, advice, advised, denied_failure,
    is_update, loop, reviser,
)


@pytest.mark.parametrize("reason, ci_watches, state, update, merge_results", [
    ("spec_adr_ci_before_merge_not_green", [1], "OPEN", False, []),
    ("spec_adr_ci_after_update_not_green", [0, 1], "OPEN", True, []),
    ("spec_adr_merge_failed", [0], "OPEN", False, [1]),
    ("spec_adr_merge_unconfirmed", [0], "OPEN", False, [0]),
    ("spec_adr_state_invalid", [], "UNKNOWN", False, []),
])
def test_pending_adr_acceptance_records_observation_and_runs_the_existing_rule(
        advised, monkeypatch, reason, ci_watches, state, update, merge_results):
    from baton import advisor

    fixture = advised.gh
    fixture.comments = [{"author": {"login": "owner"},
                         "body": f"<!-- baton-spec-accept-pending pr=77 head={'a' * 40} -->\n{VERDICT_BODY}"}]
    fixture.adr_pr, fixture.pr_state = "77", state
    fixture.merge_state = "BEHIND" if update else "CLEAN"
    fixture.update_heads = ["b" * 40] if update else []
    fixture.merge_results = merge_results.copy()
    fixture.keep_open_on_merge = True
    advised.advice = [{"action": "retry_step", "reason": "Recheck the saved acceptance", "evidence": []}]
    boundary = spec.pr_helpers.call

    def github(*args, **kwargs):
        result = boundary(*args, **kwargs)
        if args[:2] == ("pr", "checks"):
            result.returncode = ci_watches.pop(0)
        elif args[:2] == ("pr", "view") and "--json" in args and "statusCheckRollup" in args[args.index("--json") + 1]:
            result.stdout = json.dumps({**json.loads(result.stdout), "statusCheckRollup": [{"state": "PENDING"}]})
        return result

    monkeypatch.setattr(spec.pr_helpers, "call", github)
    monkeypatch.setattr(merge.Merger, "ci_green", REAL_CI_GREEN)
    assert advised.run() is False

    record, terminal = advisor.read_records(session.resolve(advised.env))
    [snapshot] = advised.advice_calls
    assert VERDICT_BODY in snapshot
    assert (record["point"], record["mode"], record["advised"], record["executed"]) == (
        reason, "observe", "retry_step", "handoff")
    assert "retry_step" in record["actions"] and record["failure"] == ""
    assert terminal["decision_id"] == record["decision_id"] and terminal["result"] == "handoff"
    if "_ci_" in reason:
        assert "30 minutes" in snapshot
    assert not ci_watches and advised.runs == []
    assert sum(c[:2] == ["pr", "merge"] for c in fixture.calls) == len(merge_results)
    assert sum(is_update(c) for c in fixture.calls) == int(update)
    assert not fixture.posted("<!-- baton-verdict: accept")
    assert "ready-for-human" in fixture.labels


def test_a_conflicting_adr_pr_is_handed_off_without_a_conflict_fix(loop, monkeypatch):
    # The conflict fix is for implementation PRs only (#364); the ADR PR's is #402.
    handoffs, real = [], spec.owner_handoff.perform

    def perform(env, reason, **kwargs):
        handoffs.append(reason)
        return real(env, reason, **kwargs)
    monkeypatch.setattr(spec.owner_handoff, "perform", perform)
    fixture = loop.gh
    fixture.comments = [{"author": {"login": "owner"},
                         "body": f"<!-- baton-spec-accept-pending pr=77 head={'a' * 40} -->\n{VERDICT_BODY}"}]
    fixture.adr_pr, fixture.pr_state, fixture.merge_state = "77", "OPEN", "DIRTY"
    monkeypatch.setattr(merge.Merger, "ci_green", lambda self, minutes: True)
    accepts = fixture.posted("<!-- baton-spec-accept")   # the saved pending acceptance
    assert loop.run() is False
    assert handoffs == ["spec_adr_merge_failed"] and loop.runs == []
    assert not any(c[:2] == ["pr", "merge"] or is_update(c) for c in fixture.calls)
    assert fixture.posted("<!-- baton-spec-accept") == accepts and not fixture.posted("<!-- baton-verdict: accept")
    assert "ready-for-human" in fixture.labels


def test_the_advisor_grants_one_more_spec_round_that_ends_in_accept(advised):
    advised.script = [CHANGES, reviser(), CHANGES, reviser(), CHANGES, reviser(), ACCEPT]
    advised.advice = [{"action": "extra_round", "reason": "one wording point left", "evidence": []}]
    assert advised.run() is True
    assert len(advised.gh.posted("<!-- baton-spec-review")) == 3 and advised.gh.posted("<!-- baton-verdict: accept")
    assert len(advised.advice_calls) == 1 and "spec round limit" in advised.advice_calls[0]
    assert "ready-for-human" not in advised.gh.labels


@pytest.mark.parametrize("reason, evidence", [(None, []), ("one wording point left", "§¶")])
def test_malformed_advice_hands_off_at_the_spec_limit(advised, reason, evidence):
    changes = {**CHANGES, "reply": sized("### Points\n1. [decidable] Explain § and ¶.\nSPEC: changes")}
    advised.script = [changes, reviser(), changes, reviser(), changes, reviser(), ACCEPT]
    advised.gh.labels.discard("ready-for-human")
    advised.advice = [{"action": "extra_round", "reason": reason, "evidence": evidence}]

    assert advised.run() is False

    [snapshot] = advised.advice_calls
    assert "§ and ¶" in snapshot and "§¶" not in snapshot
    assert "ready-for-human" in advised.gh.labels
    assert len(advised.runs) == 5


def test_dev_reconciles_an_interrupted_spec_acceptance_after_worktree_removal(advised, monkeypatch):
    from baton import advisor, dev, tick

    advised.script = [CHANGES, reviser(), CHANGES, reviser(), CHANGES, reviser(), ACCEPT]
    advised.advice = [{"action": "extra_round", "reason": "one wording point left", "evidence": []}]

    def interrupted(*args):
        raise InterruptedError("runner stopped before recording acceptance")

    with monkeypatch.context() as stopped:
        stopped.setattr(advisor, "finish_episode", interrupted)
        with pytest.raises(InterruptedError):
            advised.run()
    assert advised.gh.posted("<!-- baton-verdict: accept")
    assert "ready-for-agent" in advised.gh.labels
    assert not Path(advised.env["WT_ROOT"], f"spec-{N}").exists()
    env = session.resolve(advised.env)
    assert advisor.granted(env, "spec_limit", N)

    # Stop at the dev worktree boundary so both starts exercise the same published plan.
    monkeypatch.setattr(dev, "setup_worktree", lambda *args: ("", False))
    assert dev.run(tick.Tick(env), N) == 1
    assert dev.run(tick.Tick(env), N) == 1

    # The accept dev.run finds also gets one intake profile (#238), which stays open.
    decision, outcome, intake = advisor.read_records(env)
    assert outcome["decision_id"] == decision["decision_id"] and outcome["result"] == "accept"
    assert (intake["point"], intake["stage"]) == ("intake", "accept")
    assert not advisor.granted(env, "spec_limit", N)


def test_a_second_spec_limit_asks_once_more_with_handoff_alone(advised):
    advised.script = [CHANGES, reviser(), CHANGES, reviser(), CHANGES, reviser(), CHANGES]
    advised.advice = [{"action": "extra_round", "reason": "fixable", "evidence": []}]
    assert advised.run() is False
    assert len(advised.gh.posted("<!-- baton-spec-review")) == 4 and "ready-for-human" in advised.gh.labels
    assert len(advised.advice_calls) == 2


# --- repeated spec grants (ADR 0014, #416) ------------------------------------------------------

GRANT = {"action": "extra_round", "reason": "fixable", "evidence": []}
DEFERRED_REVIEW = {**CHANGES, "rc": 75, "defer": "usage limit"}


@pytest.fixture
def allowed(advised, monkeypatch):
    from baton import advisor
    from baton.config import Advisor

    def allow(rounds, **options):
        monkeypatch.setattr(advisor, "settings", lambda env: Advisor(
            env_file=None, backend_order=("deepseek",), mode="live", max_extra_rounds=rounds, **options))
    advised.allow, advised.notes = allow, []
    monkeypatch.setattr(spec.owner_handoff.notify, "notify", lambda title, text="": advised.notes.append(text))
    return advised


def rounds(count):
    """COUNT spec reviews asking for changes, with a revision between each two."""
    return [CHANGES] + [step for _ in range(count - 1) for step in (reviser(), CHANGES)]


def reviews(loop):
    return len(loop.gh.posted("<!-- baton-spec-review"))


def test_each_recurring_spec_limit_asks_again_until_the_cap(allowed):
    allowed.allow(3)
    allowed.script, allowed.advice = rounds(6), [GRANT] * 3
    assert allowed.run() is False
    assert len(allowed.advice_calls) == 4 and reviews(allowed) == 6 and "ready-for-human" in allowed.gh.labels
    assert "Extra rounds at this limit: 1 granted, 2 remaining." in allowed.advice_calls[1]
    assert any("Advisor (DeepSeek): no decision" in n for n in allowed.notes)   # the cap: handoff alone


@pytest.mark.parametrize("granted", [1, 2])
def test_a_restart_after_spec_grants_does_not_add_them_to_a_new_ceiling(allowed, granted):
    allowed.allow(granted)
    allowed.script = rounds(2 + granted) + [reviser(), DEFERRED_REVIEW]
    allowed.advice = [GRANT] * granted
    with pytest.raises(spec.Deferred):
        allowed.run()
    assert reviews(allowed) == 2 + granted and len(allowed.advice_calls) == granted
    allowed.script = [CHANGES]
    assert allowed.run() is False
    # The deferred round runs again and is the last one: the cap hands off after it.
    assert reviews(allowed) == 3 + granted and "ready-for-human" in allowed.gh.labels
    assert len(allowed.advice_calls) == granted + 1   # the cap consults once more, with handoff alone
    assert any("Advisor (DeepSeek): no decision" in n for n in allowed.notes)


def test_an_oversized_early_spec_review_cannot_push_the_latest_points_out(allowed):
    allowed.allow(3, snapshot_chars=4000)
    first = {**CHANGES, "reply": sized("### Points\n1. [decidable] first\n" + "x" * 30000 + "\nSPEC: changes")}
    previous = {**CHANGES, "reply": sized("### Points\n1. [decidable] PREVIOUS-POINT\nSPEC: changes")}
    current = {**CHANGES, "reply": sized("### Points\n1. [decidable] CURRENT-POINT\nSPEC: changes")}
    allowed.script = [first, reviser(), CHANGES, reviser(), previous, reviser(), current]
    allowed.advice = [GRANT, {"action": "handoff", "reason": "needs the owner", "evidence": []}]
    assert allowed.run() is False
    sent = allowed.advice_calls[1][:4000]
    assert sent.index('<round-review round="4">') < sent.index("CURRENT-POINT") < sent.index(
        '<round-review round="3">') < sent.index("PREVIOUS-POINT") < sent.index('<round-review round="2">')
    assert sent.index('<round-review round="2">') < sent.index('<round-review round="1">')




# --- the advisor adopts decidable points at the spec limit (ADR 0018, #446) ----------------------

POINTS = {**CHANGES, "reply": sized("### Points\n1. [decidable] fix the step wording\nSPEC: changes")}
ADOPT = {"action": "adopt_review_points", "reason": "wording only", "evidence": []}


def adoptions(loop):
    return loop.gh.posted("<!-- baton-advisor-adoption")


def adoptable_loop(loop, advice=ADOPT, points=POINTS):
    loop.script = [points, reviser(), points, reviser(), points, reviser(), ACCEPT]
    loop.advice = [advice]
    return loop


def test_a_claude_adoption_names_the_winning_attempts_reported_model(advised, monkeypatch):
    from baton import advisor
    from baton.config import Advisor

    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("claude",), mode="live"))
    monkeypatch.setattr(advisor, "claude_unavailable", lambda env: "")
    monkeypatch.setattr(advisor, "call_claude", lambda *a, **k: (ADOPT, {"actual_model": "claude-opus-5-5"}))
    assert adoptable_loop(advised, advice=ADOPT).run() is True
    [comment] = adoptions(advised)
    assert comment.startswith("<!-- baton-advisor-adoption round=3 by=claude model=claude-opus-5-5 -->\n")


def test_the_advisor_adopts_decidable_points_and_one_revision_and_review_follow(advised):
    from baton import advisor
    assert adoptable_loop(advised).run() is True
    [comment] = adoptions(advised)
    assert comment.startswith("<!-- baton-advisor-adoption round=3 by=deepseek model=unknown -->\n")
    assert "fix the step wording" in comment and "wording only" in comment
    assert [r["role"] for r in advised.runs] == ["spec_review", "spec"] * 3 + ["spec_review"]
    assert "all decidable" in advised.advice_calls[0] and "adopt_review_points" in advised.advice_calls[0]
    ctxs = [p.read_text() for p in sorted(Path(advised.env["CTX"]).glob(f"issue-{N}-spec-3-revise-*.md"))]
    assert any('<advisor-adoption author="DeepSeek">' in c and "fix the step wording" in c for c in ctxs)
    assert not any(re.search(r"<issue-comment[^>]*>\n<!-- baton-advisor-adoption", c) for c in ctxs)
    env = session.resolve(advised.env)
    [record] = [r for r in advisor.read_records(env) if r.get("point") == "spec_limit"][:1]
    assert record["executed"] == "adopt_review_points" and record["adopted"] == ["p1"]
    assert record["reason"] == "wording only" and record["evidence"] == []


def test_adoption_is_not_offered_when_a_point_is_for_the_owner(advised):
    owner = {**CHANGES, "reply": sized("### Points\n1. [decidable] fix\n2. [owner] pick a price\nSPEC: changes")}
    advised.advice = [GRANT]
    advised.script = [owner, reviser(), owner, reviser(), owner, reviser(), ACCEPT]
    assert advised.run() is True
    assert "adopt_review_points" not in advised.advice_calls[0] and not adoptions(advised)


def test_adoption_is_not_offered_for_an_unparseable_points_block(advised):
    unparseable = {**CHANGES, "reply": sized("### Points\n1. [decidable] fix the step\nprose that is not a point\nSPEC: changes")}
    assert adoptable_loop(advised, GRANT, unparseable).run() is True
    assert "adopt_review_points" not in advised.advice_calls[0] and not adoptions(advised)


def test_adoption_is_not_offered_when_the_owner_body_is_cut(advised):
    advised.gh.body = "Goal\n" + "x" * 30000 + "\n"
    assert adoptable_loop(advised, GRANT).run() is True
    assert "adopt_review_points" not in advised.advice_calls[0] and not adoptions(advised)


def test_adoption_is_not_offered_when_the_binding_reply_was_cut_at_the_cap(advised, monkeypatch):
    monkeypatch.setattr(spec, "REPLY_CAP", 200)
    long = {**POINTS, "reply": sized("### Points\n1. [decidable] " + "y" * 400 + "\nSPEC: changes")}
    assert adoptable_loop(advised, GRANT, long).run() is True
    assert "adopt_review_points" not in advised.advice_calls[0] and not adoptions(advised)


def test_a_current_review_longer_than_a_quarter_of_the_snapshot_is_still_adopted_in_full(allowed):
    allowed.allow(3, snapshot_chars=24000)
    long = {**POINTS, "reply": sized("### Points\n1. [decidable] LONG-START " + "y" * 7000 + " LONG-END\nSPEC: changes")}
    allowed.script = [POINTS, reviser(), POINTS, reviser(), long, reviser(), ACCEPT]
    allowed.advice = [ADOPT]
    assert allowed.run() is True
    [snapshot] = allowed.advice_calls
    assert "adopt_review_points" in snapshot and "LONG-END" in snapshot and "[excerpt truncated]" not in snapshot
    assert len(adoptions(allowed)) == 1


def test_adoption_is_not_offered_when_the_baseline_does_not_fit(allowed):
    allowed.allow(3, snapshot_chars=6000)
    allowed.gh.body = "Goal\n" + "w" * 2800 + "\n"   # the issue and the owner's copy together exceed it
    assert adoptable_loop(allowed, GRANT).run() is True
    assert "adopt_review_points" not in allowed.advice_calls[0] and not adoptions(allowed)


def test_adoption_is_not_offered_when_the_diff_excerpt_would_not_fit(advised, monkeypatch):
    from dataclasses import replace
    from baton import advisor
    from baton.config import Advisor
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(
        env_file=None, backend_order=("deepseek",), mode="live", snapshot_chars=6000))
    real = spec.git
    monkeypatch.setattr(spec, "git", lambda wt, *a, **k: "d" * 4000 if a[:1] == ("diff",) and "--stat" not in a
                        else real(wt, *a, **k))
    advised.gh.body = "Goal\n" + "w" * 1300 + "\n"
    base = session.resolve(advised.env)
    off = replace(base, repo=replace(base.repo, advisor_diff_excerpts=False))
    adoptable_loop(advised)
    assert spec.run(SimpleNamespace(issue=N), off)["rc"] == 0
    assert "adopt_review_points" in advised.advice_calls[0] and len(adoptions(advised)) == 1   # fits without it
    advised.advice_calls.clear()
    advised.gh.comments.clear() if hasattr(advised.gh, "comments") else None
    on = replace(base, repo=replace(base.repo, advisor_diff_excerpts=True))
    adoptable_loop(advised, GRANT)
    spec.run(SimpleNamespace(issue=N), on)
    assert "adopt_review_points" not in advised.advice_calls[0]


def test_the_owner_body_is_in_the_snapshot(advised):
    assert adoptable_loop(advised).run() is True
    assert "<owner-body>\nGoal\nOld step\n" in advised.advice_calls[0]
    assert len(adoptions(advised)) == 1


def test_adoption_is_not_offered_without_the_owner_body_file(advised, monkeypatch):
    advised.env["MAX_SPEC_GROWTH"] = "0"  # Isolate the advisor snapshot from the growth guard.
    monkeypatch.setattr(spec.Spec, "keep_owner_body", lambda self, body: None)
    assert adoptable_loop(advised, GRANT).run() is True
    assert "adopt_review_points" not in advised.advice_calls[0] and not adoptions(advised)


def test_only_older_rounds_are_dropped_to_fit_the_snapshot(allowed):
    allowed.allow(3, snapshot_chars=9200)
    first = {**POINTS, "reply": sized("### Points\n1. [decidable] FIRST-ROUND " + "z" * 1400 + "\nSPEC: changes")}
    allowed.script = [first, reviser(), POINTS, reviser(), POINTS, reviser(), ACCEPT]
    allowed.advice = [ADOPT]
    allowed.gh.body = "Goal\n" + "w" * 2800 + "\n"
    assert allowed.run() is True
    [snapshot] = allowed.advice_calls
    assert len(snapshot) <= 9200 and "adopt_review_points" in snapshot
    assert "Goal\n" + "w" * 2800 in snapshot and '<round-review round="3">' in snapshot
    assert ('<round-review round="1">' not in snapshot) and len(adoptions(allowed)) == 1


def commit_adr(loop, name, status, text="Gates are checked once.\n"):
    root = Path(loop.repo, "docs", "adr")
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(f"---\nstatus: {status}\n---\n\n{text}")
    sh(loop.repo, "git", "add", "-A")
    sh(loop.repo, "git", "commit", "-q", "-m", f"docs(adr): {name}")
    sh(loop.repo, "git", "push", "-q", "origin", "main")


@pytest.mark.parametrize("local, by_path, offered", [(True, False, True), (True, True, True), (False, False, False)])
def test_a_cited_accepted_adr_is_read_in_full_or_adoption_is_not_offered(advised, local, by_path, offered):
    from dataclasses import replace
    long = "Gates are checked once. " * 400 + "LAST-SENTENCE\n"
    commit_adr(advised, "0008-gates.md", "accepted", long)
    advised.gh.body = "Goal\nSee " + ("docs/adr/0008-gates.md" if by_path else "ADR 0008") + ".\n"
    base = session.resolve(advised.env)
    env = replace(base, repo=replace(base.repo, advisor_local_documents=local))
    adoptable_loop(advised, ADOPT if offered else GRANT)
    assert spec.run(SimpleNamespace(issue=N), env)["rc"] == 0
    [snapshot] = advised.advice_calls
    assert ("adopt_review_points" in snapshot) is offered
    assert ("LAST-SENTENCE" in snapshot and "[excerpt truncated]" not in snapshot) is offered
    assert len(adoptions(advised)) == int(offered)


def test_a_cited_proposed_adr_is_not_required(advised):
    from dataclasses import replace
    commit_adr(advised, "0008-gates.md", "proposed")
    advised.gh.body = "Goal\nSee ADR 0008.\n"
    base = session.resolve(advised.env)
    env = replace(base, repo=replace(base.repo, advisor_local_documents=False))
    adoptable_loop(advised)
    assert spec.run(SimpleNamespace(issue=N), env)["rc"] == 0
    assert "adopt_review_points" in advised.advice_calls[0] and len(adoptions(advised)) == 1


def test_the_decision_record_keeps_the_baseline_snapshot_only(advised):
    from dataclasses import replace
    from baton import advisor
    commit_adr(advised, "0008-gates.md", "accepted", "ADR-FULL-TEXT\n")
    advised.gh.body = "Goal\nSee ADR 0008.\n"
    base = session.resolve(advised.env)
    env = replace(base, repo=replace(base.repo, advisor_local_documents=True))
    adoptable_loop(advised)
    assert spec.run(SimpleNamespace(issue=N), env)["rc"] == 0
    assert "ADR-FULL-TEXT" in advised.advice_calls[0]
    text = Path(advisor.records_path(env)).read_text()
    assert "ADR-FULL-TEXT" not in text and "Local documents" not in text


def test_a_stale_snapshot_hands_off_without_a_grant_or_a_comment(advised, monkeypatch):
    from baton import advisor
    gh = advised.gh
    adoptable_loop(advised)

    def call(cfg, key, snapshot, actions, **_):
        advised.advice_calls.append(snapshot)
        gh.body += "Owner edited the issue meanwhile.\n"   # the owner moves while the advisor thinks
        return advised.advice.pop(0), {}

    monkeypatch.setattr(advisor, "call_deepseek", call)
    assert advised.run() is False
    assert not adoptions(advised) and "ready-for-human" in gh.labels
    assert advisor.spent_grants(session.resolve(advised.env), "spec_limit", N) == 0
    assert len(advised.runs) == 5


def test_a_label_added_while_the_advisor_thinks_hands_off_without_a_grant_or_a_comment(advised, monkeypatch):
    from baton import advisor
    adoptable_loop(advised)

    def call(cfg, key, snapshot, actions, **_):
        advised.advice_calls.append(snapshot)
        advised.gh.labels.add("ready-for-human")
        return advised.advice.pop(0), {}

    monkeypatch.setattr(advisor, "call_deepseek", call)
    assert advised.run() is False
    assert not adoptions(advised)
    assert advisor.spent_grants(session.resolve(advised.env), "spec_limit", N) == 0


def test_a_moved_origin_main_while_the_advisor_thinks_hands_off_without_a_grant_or_a_comment(advised, monkeypatch):
    from baton import advisor
    adoptable_loop(advised)
    moved = []
    real = spec.Spec.document_revision
    monkeypatch.setattr(spec.Spec, "document_revision", lambda self: "moved" if moved else real(self))

    def call(cfg, key, snapshot, actions, **_):
        advised.advice_calls.append(snapshot)
        moved.append(1)
        return advised.advice.pop(0), {}

    monkeypatch.setattr(advisor, "call_deepseek", call)
    assert advised.run() is False
    assert not adoptions(advised) and "ready-for-human" in advised.gh.labels
    assert advisor.spent_grants(session.resolve(advised.env), "spec_limit", N) == 0


def test_a_transient_failure_posts_one_adoption_comment_even_after_an_earlier_round_adopted(advised, monkeypatch):
    call = spec.pr_helpers.call
    earlier = ("<!-- baton-advisor-adoption round=2 by=deepseek -->\n## Advisor adoption (DeepSeek), round 2\n\n"
               "1. [decidable] fix the step wording\n\nReason: wording only")
    advised.gh._comment(earlier)
    adoptable_loop(advised)
    failed = []

    def unavailable(*args, input=None, limit=None, **kw):
        body = args[args.index("--body") + 1] if "--body" in args else ""
        if args[:2] == ("issue", "comment") and "baton-advisor-adoption round=3" in body and not failed:
            failed.append(1)
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit, **kw)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    assert advised.run() is True
    assert failed and len([c for c in adoptions(advised) if "round=3" in c]) == 1


def test_adoption_spends_the_one_grant_and_the_cap_asks_with_handoff_alone(allowed):
    allowed.allow(1)
    allowed.script = [POINTS, reviser(), POINTS, reviser(), POINTS, reviser(), POINTS]
    allowed.advice = [ADOPT]
    assert allowed.run() is False
    assert len(allowed.advice_calls) == 2 and len(adoptions(allowed)) == 1 and reviews(allowed) == 4
    assert "ready-for-human" in allowed.gh.labels
    assert any("Advisor (DeepSeek): no decision" in n for n in allowed.notes)


def test_a_failed_adoption_post_does_not_stop_the_round(advised):
    advised.gh.fail_body_substr = "baton-advisor-adoption"
    assert adoptable_loop(advised).run() is True
    assert not adoptions(advised) and len(advised.runs) == 7
    assert advised.gh.posted("<!-- baton-verdict: accept")


def defer_the_round_three_post(advised, monkeypatch):
    """Run until the round-3 review post fails (the run defers); the next run resumes it after 1_060."""
    clock = _spec_clock(monkeypatch)
    call = spec.pr_helpers.call

    def unavailable(*args, input=None, limit=None, **kw):
        body = args[args.index("--body") + 1] if "--body" in args else ""
        if args[:2] == ("issue", "comment") and "baton-spec-review round=3" in body and clock["now"] < 1_060:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit, **kw)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    with pytest.raises(Deferred):
        advised.run()
    clock["now"] = 1_060


def test_the_adoption_comment_reaches_the_revision_on_a_resumed_post(advised, monkeypatch):
    advised.gh.comments = []
    adoptable_loop(advised)
    advised.script = [POINTS, reviser(), POINTS, reviser(), POINTS, reviser(), ACCEPT]
    defer_the_round_three_post(advised, monkeypatch)
    assert advised.run() is True
    assert len(adoptions(advised)) == 1
    ctxs = [p.read_text() for p in sorted(Path(advised.env["CTX"]).glob(f"issue-{N}-spec-*revise*.md"))]
    assert any("<advisor-adoption" in c for c in ctxs)


def test_an_adoption_comment_is_never_an_owner_comment(advised):
    from baton import review
    assert adoptable_loop(advised).run() is True
    [comment] = adoptions(advised)
    context = review.issue_context_from(N, {"title": "T", "body": "b", "comments": [
        {"author": {"login": "owner"}, "body": comment}]}, "owner", 20000)
    assert "<advisor-adoption" in context and "<issue-comment" not in context


def test_a_failed_extra_review_does_not_extend_the_next_spec_episode(advised):
    failed = {**CHANGES, "rc": 1, "status": "failure", "outcome": "RESULT: failed reviewer crashed"}
    advised.script = [CHANGES, reviser(), CHANGES, reviser(), CHANGES, reviser(), failed]
    advised.advice = [{"action": "extra_round", "reason": "fixable", "evidence": []}]
    assert advised.run() is False
    assert "ready-for-human" in advised.gh.labels and len(advised.advice_calls) == 2

    advised.gh.labels.remove("ready-for-human")
    advised.script = [CHANGES, reviser(), CHANGES, reviser(), CHANGES]
    advised.advice = [{"action": "handoff", "reason": "needs the owner", "evidence": []}]
    assert advised.run() is False
    assert len(advised.advice_calls) == 3
    assert len(advised.runs) == 10 and "ready-for-human" in advised.gh.labels


def test_an_advised_spec_handoff_keeps_todays_handoff(advised):
    advised.script = [CHANGES, reviser(), CHANGES, reviser(), CHANGES]
    advised.advice = [{"action": "handoff", "reason": "needs a product decision", "evidence": []}]
    assert advised.run() is False
    assert len(advised.runs) == 5 and "ready-for-human" in advised.gh.labels


def test_spec_review_run_failed_live_retry_step_same_vendor_once(advised):
    failed = {**CHANGES, "rc": 1, "status": "failure", "outcome": "RESULT: failed reviewer crashed"}
    advised.script = [failed, ACCEPT]
    advised.advice = [{"action": "retry_step", "reason": "transient",
                       "evidence": ["Decision point: spec_review_run_failed"]}]
    assert advised.run() is True
    reviewers = [r for r in advised.runs if r["role"] == "spec_review"]
    assert len(reviewers) == 2 and reviewers[0]["vendor"] == reviewers[1]["vendor"]
    assert len(advised.advice_calls) == 1


def test_round_two_retry_cannot_switch_to_the_latest_reviser(advised):
    failed = {**CHANGES, "rc": 1, "status": "failure", "outcome": "RESULT: failed reviewer crashed"}
    advised.script = [CHANGES, reviser(), failed, ACCEPT]
    advised.advice = [{"action": "retry_step_other_vendor", "reason": "try the reviser",
                       "evidence": ["Decision point: spec_review_run_failed"]}]
    assert advised.run() is True
    assert [run["vendor"] for run in advised.runs[1:]] == ["codex", "claude", "grok"]


def test_spec_retry_rejects_an_owner_edit_during_advice(advised, monkeypatch):
    from baton import advisor

    failed = {**CHANGES, "rc": 1, "status": "failure", "outcome": "RESULT: failed reviewer crashed"}
    advised.script = [failed, ACCEPT]
    advised.advice = [{"action": "retry_step", "reason": "transient",
                       "evidence": ["Decision point: spec_review_run_failed"]}]
    call = advisor.call_deepseek

    def edited(*args, **kwargs):
        advised.gh.body += "\nOwner changed the requested outcome."
        return call(*args, **kwargs)

    monkeypatch.setattr(advisor, "call_deepseek", edited)
    assert advised.run() is False
    assert len(advised.runs) == 1
    assert "ready-for-human" in advised.gh.labels


def test_alternate_reviser_renders_its_prompt_and_clears_failed_artifacts(advised):
    advised.gh.comments = [{"author": {"login": "owner"},
                            "body": "<!-- baton-spec-review round=1 by=grok -->\nChange the goal"}]
    advised.script = [reviser(comment="stale reply", body="stale body", outcome="RESULT: failed"),
                      dict(REVISED)]
    advised.advice = [{"action": "retry_step_other_vendor", "reason": "try a different reviser",
                       "evidence": ["Decision point: spec_revision_run_failed"]}]
    assert advised.run() is False
    first, second = advised.runs
    assert {first["vendor"], second["vendor"]} == {"claude", "codex"}
    assert first["prompt"].splitlines()[0] != second["prompt"].splitlines()[0]
    # The shared template: each dispatch carries its own vendor's file-writing and shell lines (#426).
    own = {"claude": (".body` with the Write tool (only when it changes)", "A command refused for its form"),
           "codex": (".body` (only when it changes)", "5. Shell commands: keep them simple, one command per call.\n")}
    for run, other in ((first, second), (second, first)):
        for line in own[run["vendor"]]:
            assert line in run["prompt"] and line not in other["prompt"], (run["vendor"], line)
    assert advised.gh.body == "Goal\nOld step\n"
    assert not advised.gh.posted("<!-- baton-spec-reply")


def test_spec_revision_denied_spent_across_recovery(advised, tmp_path, monkeypatch):
    denied = denied_failure(tmp_path)
    advised.script = [CHANGES, denied, denied, denied]
    advised.advice = [
        {"action": "retry_step", "reason": "one more", "evidence": ["Decision point: spec_revision_run_failed"]},
    ]
    assert advised.run() is False
    assert len([r for r in advised.runs if r["tag"].endswith("-rerun")]) == 1
    assert len(advised.advice_calls) == 2   # the retry, then the spent stop with handoff alone
