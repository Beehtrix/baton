"""The spec step: accept and pending-accept posts and their category-1 retries (#151).

Split from tests/test_spec.py (#897); the shared fixtures and helpers stay there.
"""

import json
import re
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from baton import dev, handoff, session, spec, tick
from baton.common import Deferred
from test_spec import (  # noqa: F401  (fixtures)
    ACCEPT, CHANGES, EXCERPT, N, RUNNER_FORMS, post_as, _flaky_calls, _spec_clock, record_bodies, advice, advised, comments_down, defers, denied_failure,
    loop, reviser, spec_handoffs, wall_clock,
)


# --- accept and pending-accept posts: category-1 retries (#151) --------------------------------

def test_a_transient_accept_post_defers_then_recovers_without_a_second_worker(loop, monkeypatch):
    """spec_accept_post_failed: no early replay, one worker, landed after 60s (#151)."""
    clock = _spec_clock(monkeypatch)
    posts, texts = [], []
    loop.script = [{**ACCEPT, "model": "model-r"}]

    _flaky_calls(monkeypatch, clock, posts, ("issue", "comment"), body=lambda text: text.startswith("<!-- baton-verdict: accept"))
    record_bodies(monkeypatch, ("issue", "comment"), texts)
    with pytest.raises(Deferred, match="spec_accept_post_failed"):
        loop.run()
    assert [run["role"] for run in loop.runs] == ["spec_review"]
    assert not loop.gh.posted("<!-- baton-verdict: accept")
    saved = handoff.load_retry(session.resolve(loop.env), N, "spec_accept_post_failed")
    assert saved["attempts"] == 0 and saved["continuation"]["body"].startswith("<!-- baton-verdict: accept")
    clock["now"] = 1_059
    before = len(posts)
    with pytest.raises(Deferred, match="spec_accept_post_failed"):
        loop.run()
    assert len(posts) == before and [run["role"] for run in loop.runs] == ["spec_review"]
    clock["now"] = 1_060
    assert loop.run() is True
    assert [run["role"] for run in loop.runs] == ["spec_review"]
    assert set(posts) == {1_000, 1_060}
    assert len(loop.gh.posted("<!-- baton-verdict: accept by=")) == 1
    verdicts = [text for text in texts if text.startswith("<!-- baton-verdict: accept")]
    assert len(verdicts) >= 2 and len(set(verdicts)) == 1   # the 503 attempt and the replay are the same bytes
    assert re.match(r"<!-- baton-verdict: accept by=\w+ model=model-r -->\n", verdicts[0])
    assert "ready-for-agent" in loop.gh.labels and "needs-triage" not in loop.gh.labels
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_accept_post_failed.json"))


def test_a_transient_pending_accept_post_defers_then_recovers_without_a_second_worker(loop, monkeypatch):
    """spec_pending_accept_post_failed: no early replay, one worker, merge after 60s (#151)."""
    clock = _spec_clock(monkeypatch)
    posts, texts = [], []
    loop.script = [CHANGES, reviser(commit=True), {**ACCEPT, "model": "model-r"}]
    wall_clock(monkeypatch)
    _flaky_calls(monkeypatch, clock, posts, ("issue", "comment"),
                 body=lambda text: "baton-spec-accept-pending" in text)
    record_bodies(monkeypatch, ("issue", "comment"), texts)
    with pytest.raises(Deferred, match="spec_pending_accept_post_failed"):
        loop.run()
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec", "spec_review"]
    assert not loop.gh.posted("<!-- baton-spec-accept-pending")
    assert not any(c[:2] == ["pr", "merge"] for c in loop.gh.calls)
    clock["now"] = 1_059
    before = len(posts)
    with pytest.raises(Deferred, match="spec_pending_accept_post_failed"):
        loop.run()
    assert len(posts) == before
    clock["now"] = 1_060
    assert loop.run() is True
    assert set(posts) == {1_000, 1_060}
    assert len(loop.gh.posted("<!-- baton-spec-accept-pending")) == 1
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec", "spec_review"]   # no review after the deferral
    pendings = [text for text in texts if "baton-spec-accept-pending" in text]
    assert len(pendings) >= 2 and len(set(pendings)) == 1
    [final] = loop.gh.posted("<!-- baton-verdict: accept")
    assert pendings[0].split("\n", 1)[1] == final   # the nested verdict is the published one
    assert re.match(r"<!-- baton-verdict: accept by=\w+ model=model-r -->\n", final)
    assert any(c[:2] == ["pr", "merge"] for c in loop.gh.calls)
    assert "ready-for-agent" in loop.gh.labels
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_pending_accept_post_failed.json"))

def test_tick_exhausts_a_waiting_accept_post_across_both_delays(loop, monkeypatch, spec_handoffs):
    clock = _spec_clock(monkeypatch)
    loop.gh.labels = {"ready-for-agent", "needs-triage"}
    loop.script = [ACCEPT]
    call, writes = spec.pr_helpers.call, []

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and "<!-- baton-verdict: accept" in (
                args[args.index("--body") + 1] if "--body" in args else ""):
            writes.append(clock["now"])
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    expected = []
    for now in (1_000, 1_059, 1_060, 1_359, 1_360, 1_660):
        clock["now"] = now
        tick.Tick(loop.env, argv=(N,) if now == 1_000 else ()).run()
        if now in (1_000, 1_060, 1_360):
            expected.extend([now] * 4)
        assert writes == expected
    spec_handoffs("spec_accept_post_failed")
    assert "ready-for-human" in loop.gh.labels
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_accept_post_failed.json"))


def test_a_pending_accept_post_exhausts_across_both_delays(loop, monkeypatch, spec_handoffs):
    clock = _spec_clock(monkeypatch)
    loop.script = [CHANGES, reviser(commit=True), ACCEPT]
    call, writes = spec.pr_helpers.call, []
    wall_clock(monkeypatch)

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and "baton-spec-accept-pending" in (
                args[args.index("--body") + 1] if "--body" in args else ""):
            writes.append(clock["now"])
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    for now, action in ((1_000, "defer"), (1_059, "defer"), (1_060, "defer"),
                        (1_359, "defer"), (1_360, "handoff")):
        clock["now"] = now
        if action == "defer":
            with pytest.raises(Deferred, match="spec_pending_accept_post_failed"):
                loop.run()
        else:
            assert loop.run() is False
    assert writes == [1_000] * 4 + [1_060] * 4 + [1_360] * 4
    spec_handoffs("spec_pending_accept_post_failed")
    assert [run["role"] for run in loop.runs] == ["spec_review", "spec", "spec_review"]


@pytest.mark.parametrize("form", RUNNER_FORMS)
def test_a_lost_accept_response_is_recognized_without_a_second_write(loop, monkeypatch, form):
    post_as(loop, monkeypatch, form)
    call, writes = spec.pr_helpers.call, []
    loop.script = [ACCEPT]

    def write_then_fail(*args, input=None, limit=None):
        result = call(*args, input=input, limit=limit)
        if args[:2] == ("issue", "comment") and "<!-- baton-verdict: accept" in (
                args[args.index("--body") + 1] if "--body" in args else ""):
            writes.append(args[args.index("--body") + 1])
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return result

    monkeypatch.setattr(spec.pr_helpers, "call", write_then_fail)
    assert loop.run() is True
    assert len(writes) == 1 and loop.gh.posted("<!-- baton-verdict: accept") == writes
    assert "ready-for-agent" in loop.gh.labels and "needs-triage" not in loop.gh.labels
    assert not list(Path(loop.env["STATE"]).glob("handoff-retry-*"))


def test_acceptance_of_an_inherited_sub_issue_adds_no_ready_for_agent(loop, monkeypatch):
    loop.gh.parent = {"number": 7}
    loop.script = [ACCEPT]
    assert loop.run() is True
    assert len(loop.gh.posted("<!-- baton-verdict: accept")) == 1
    assert "needs-triage" not in loop.gh.labels and "ready-for-agent" not in loop.gh.labels
    assert not [c for c in loop.gh.calls if c[:2] == ["issue", "edit"] and "ready-for-agent" in c]


def test_acceptance_with_an_unreadable_parent_link_never_grants_ready_for_agent(loop, monkeypatch):
    clock = _spec_clock(monkeypatch)
    loop.gh.parent_unreadable = True
    loop.script = [ACCEPT]
    with pytest.raises(Deferred, match="spec_accept_post_failed"):
        loop.run()
    assert len(loop.gh.posted("<!-- baton-verdict: accept")) == 1
    assert "ready-for-agent" not in loop.gh.labels and "ready-for-human" not in loop.gh.labels
    assert not [c for c in loop.gh.calls if c[:2] == ["issue", "edit"] and "ready-for-agent" in c]
    saved = handoff.load_retry(session.resolve(loop.env), N, "spec_accept_post_failed")
    assert saved["confirmed"] is True and saved["attempts"] == 0
    loop.gh.parent_unreadable = False
    clock["now"] = 1_060
    assert loop.run() is True
    assert "ready-for-agent" in loop.gh.labels and "needs-triage" not in loop.gh.labels
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_accept_post_failed.json"))


@pytest.mark.parametrize("parent", [
    {"number": 7, "repository_url": "https://api.github.com/repos/owner/other"},
    {"number": "7"},
])
def test_acceptance_with_a_non_same_repo_parent_answer_defers_without_granting_ready_for_agent(loop, monkeypatch, parent):
    _spec_clock(monkeypatch)
    loop.gh.parent = parent
    loop.script = [ACCEPT]
    with pytest.raises(Deferred, match="spec_accept_post_failed"):
        loop.run()
    assert "ready-for-agent" not in loop.gh.labels and "ready-for-human" not in loop.gh.labels
    assert not [c for c in loop.gh.calls if c[:2] == ["issue", "edit"] and "ready-for-agent" in c]


def test_acceptance_of_a_detached_runner_created_sub_issue_adds_no_ready_for_agent(loop):
    Path(loop.env["STATE"], f"split-child-{N}").write_text("{}")
    loop.script = [ACCEPT]
    assert loop.run() is True
    assert "ready-for-agent" not in loop.gh.labels


def test_a_landed_verdict_retries_the_label_transition_under_the_same_budget(loop, monkeypatch):
    clock = _spec_clock(monkeypatch)
    edits = []
    loop.script = [ACCEPT]

    _flaky_calls(monkeypatch, clock, edits, ("issue", "edit"), "--add-label", "ready-for-agent")
    with pytest.raises(Deferred, match="spec_accept_post_failed"):
        loop.run()
    assert len(loop.gh.posted("<!-- baton-verdict: accept")) == 1
    assert "ready-for-agent" not in loop.gh.labels
    saved = handoff.load_retry(session.resolve(loop.env), N, "spec_accept_post_failed")
    assert saved["confirmed"] is True and saved["attempts"] == 0
    clock["now"] = 1_060
    assert loop.run() is True
    assert 1_000 in edits and 1_060 in edits
    assert "ready-for-agent" in loop.gh.labels and "needs-triage" not in loop.gh.labels
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_accept_post_failed.json"))


def test_a_restart_after_the_verdict_lands_completes_the_label_transition(loop, monkeypatch):
    clock = _spec_clock(monkeypatch)
    call = spec.pr_helpers.call
    loop.script = [ACCEPT]
    interrupted = True

    def interrupt_transition(*args, input=None, limit=None):
        if interrupted and args[:2] == ("issue", "edit") and "ready-for-agent" in args:
            raise InterruptedError("runner stopped before applying acceptance labels")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", interrupt_transition)
    with pytest.raises(InterruptedError):
        loop.run()
    [verdict] = loop.gh.posted("<!-- baton-verdict: accept")
    assert "ready-for-agent" not in loop.gh.labels and "needs-triage" in loop.gh.labels

    interrupted = False
    clock["now"] = 1_060
    monkeypatch.setattr(dev, "setup_worktree", lambda *args: ("", False))
    tick.Tick(loop.env).run()
    assert sum(run["role"] == "spec_review" for run in loop.runs) == 1
    assert loop.gh.posted("<!-- baton-verdict: accept") == [verdict]
    assert "ready-for-agent" in loop.gh.labels and "needs-triage" not in loop.gh.labels
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_accept_post_failed.json"))


@pytest.mark.parametrize("failure", ["edited", "closed", "permanent"])
def test_an_accept_post_stops_on_changed_input_closure_or_permanent_failure(loop, monkeypatch, spec_handoffs,
                                                                           failure):
    clock = _spec_clock(monkeypatch)
    call, writes = spec.pr_helpers.call, []
    loop.script = [ACCEPT]

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and "<!-- baton-verdict: accept" in (
                args[args.index("--body") + 1] if "--body" in args else ""):
            writes.append(clock["now"])
            stderr = "HTTP 401: Bad credentials" if failure == "permanent" else "HTTP 503 unavailable"
            return subprocess.CompletedProcess(args, 1, "", stderr)
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    if failure == "permanent":
        assert loop.run() is False
        assert writes == [1_000]
    else:
        with pytest.raises(Deferred, match="spec_accept_post_failed"):
            loop.run()
        if failure == "closed":
            loop.gh.issue_state = "CLOSED"
        else:
            loop.gh.body = "Owner changed the body while the accept waited."
        clock["now"] = 1_060
        assert loop.run() is False
        assert writes == [1_000] * 4
    spec_handoffs(None if failure == "closed" else "spec_accept_post_failed")
    assert not loop.gh.posted("<!-- baton-verdict: accept")
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_accept_post_failed.json"))


@pytest.mark.parametrize("damage", ["malformed JSON", "invalid binding", "missing retry", "missing waiting"])
def test_a_damaged_accept_post_fails_closed_through_tick(loop, monkeypatch, spec_handoffs, damage):
    clock = _spec_clock(monkeypatch)
    loop.script = [ACCEPT]

    comments_down(monkeypatch, clock)
    with pytest.raises(Deferred, match="spec_accept_post_failed"):
        loop.run()
    reason = "spec_accept_post_failed"
    for path in Path(loop.env["STATE"]).glob(f"handoff-*-*{reason}.json"):
        if damage == "malformed JSON":
            path.write_text("{not-json")
        elif damage == "invalid binding":
            record = json.loads(path.read_text())
            record["continuation"]["comment_ids"] = ["invalid"]
            path.write_text(json.dumps(record))
        elif path.name.startswith("handoff-" + damage.removeprefix("missing ")):
            path.unlink()
    clock["now"] = 1_060
    tick.Tick(loop.env).run()
    spec_handoffs(reason)
    assert [run["role"] for run in loop.runs] == ["spec_review"]
    assert not loop.gh.posted("<!-- baton-verdict: accept")
    assert handoff.load_retry(session.resolve(loop.env), N, reason) is None


@pytest.mark.parametrize("restart", [False, True])
def test_a_pending_accept_post_that_finds_its_verdict_continues_without_reposting(loop, monkeypatch, restart):
    clock = _spec_clock(monkeypatch)
    call, posts = spec.pr_helpers.call, []
    loop.script = [CHANGES, reviser(commit=True), ACCEPT]
    wall_clock(monkeypatch)

    def flaky(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment"):
            body = args[args.index("--body") + 1] if "--body" in args else ""
            if "baton-spec-accept-pending" in body:
                posts.append(body)
                return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        if (restart and args[:2] == ("pr", "view") and "state,headRefOid,mergedBy,mergeCommit" in args
                and loop.gh.pr_state == "MERGED"):
            raise InterruptedError("runner stopped before saving the verdict transition")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", flaky)
    with pytest.raises(Deferred, match="spec_pending_accept_post_failed"):
        loop.run()
    saved = handoff.load_retry(session.resolve(loop.env), N, "spec_pending_accept_post_failed")
    loop.gh._comment(saved["continuation"]["verdict"])
    clock["now"] = 1_060
    if restart:
        with pytest.raises(InterruptedError):
            loop.run()
        assert "needs-triage" in loop.gh.labels
        assert handoff.load_retry(session.resolve(loop.env), N, "spec_pending_accept_post_failed") is not None
        restart = False
        clock["now"] = 1_360
    assert loop.run() is True
    assert len(posts) == 4
    assert not loop.gh.posted("<!-- baton-spec-accept-pending")
    assert loop.gh.posted("<!-- baton-verdict: accept") == [saved["continuation"]["verdict"]]
    assert sum(c[:2] == ["pr", "merge"] for c in loop.gh.calls) == 1


@pytest.mark.parametrize("form", RUNNER_FORMS)
def test_a_lost_pending_accept_response_merges_and_publishes_once(loop, monkeypatch, form):
    post_as(loop, monkeypatch, form)
    call = spec.pr_helpers.call
    loop.script = [CHANGES, reviser(commit=True), ACCEPT]
    wall_clock(monkeypatch)

    def write_then_fail(*args, input=None, limit=None):
        result = call(*args, input=input, limit=limit)
        if (args[:2] == ("issue", "comment") and "--body" in args
                and args[args.index("--body") + 1].startswith("<!-- baton-spec-accept-pending")):
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return result

    monkeypatch.setattr(spec.pr_helpers, "call", write_then_fail)
    assert loop.run() is True
    assert len(loop.gh.posted("<!-- baton-spec-accept-pending")) == 1
    assert sum(c[:2] == ["pr", "merge"] for c in loop.gh.calls) == 1
    assert len(loop.gh.posted("<!-- baton-verdict: accept")) == 1


@pytest.mark.parametrize("change", ["labels landed", "owner feedback", "verdict deleted"])
def test_accept_label_replay_reconciles_lost_response_or_owner_edit(loop, monkeypatch, spec_handoffs, change):
    call, edits = spec.pr_helpers.call, []
    loop.script = [ACCEPT]
    landed = change == "labels landed"

    def interrupted_edit(*args, input=None, limit=None):
        if args[:2] == ("issue", "edit") and "ready-for-agent" in args:
            edits.append(args)
            if landed:
                call(*args, input=input, limit=limit)
            elif change == "verdict deleted":
                loop.gh.comments.clear()
            else:
                loop.gh._comment("Owner changed the acceptance requirements")
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", interrupted_edit)
    assert loop.run() is landed
    assert len(edits) == 1
    assert len(loop.gh.posted("<!-- baton-verdict: accept")) == int(change != "verdict deleted")
    if landed:
        assert "ready-for-agent" in loop.gh.labels
    else:
        spec_handoffs("spec_accept_post_failed")


def test_accept_checks_for_an_owner_edit_before_applying_labels(loop, monkeypatch, spec_handoffs):
    call = spec.pr_helpers.call
    loop.script = [ACCEPT]

    def edit_after_verdict(*args, input=None, limit=None):
        result = call(*args, input=input, limit=limit)
        if (args[:2] == ("issue", "comment") and "--body" in args
                and args[args.index("--body") + 1].startswith("<!-- baton-verdict: accept")):
            loop.gh._comment("Owner changed the acceptance requirements")
        return result

    monkeypatch.setattr(spec.pr_helpers, "call", edit_after_verdict)
    assert loop.run() is False
    assert "ready-for-agent" not in loop.gh.labels
    spec_handoffs("spec_accept_post_failed")


@pytest.mark.parametrize("confirmed", [False, True])
def test_accept_ticks_gate_and_budget_the_first_remote_read(loop, monkeypatch, spec_handoffs, confirmed):
    clock = _spec_clock(monkeypatch)
    call, reads, writes = spec.pr_helpers.call, [], []
    loop.gh.labels = {"ready-for-agent", "needs-triage"}
    loop.script = [ACCEPT]

    def unavailable(*args, input=None, limit=None):
        if (clock["now"] > 1_000 and (args[:2] == ("api", "graphql")
                                     or args[:2] == ("issue", "view") and "state,labels" in args)):
            reads.append(clock["now"])
            saved = handoff.load_retry(session.resolve(loop.env), N, "spec_accept_post_failed")
            assert saved["attempts"] == {1_060: 1, 1_360: 2}[clock["now"]]
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        if (args[:2] == ("issue", "comment") and "--body" in args
                and args[args.index("--body") + 1].startswith("<!-- baton-verdict: accept")):
            writes.append(clock["now"])
            if not confirmed:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        if args[:2] == ("issue", "edit") and "ready-for-agent" in args:
            writes.append(clock["now"])
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    defers(loop.run, monkeypatch, unavailable, "spec_accept_post_failed")
    initial_writes = writes.copy()
    for now, argv, expected in [
        (1_059, (), []), (1_059, (N,), []), (1_060, (), [1_060]),
        (1_359, (N,), [1_060]), (1_360, (N,), [1_060, 1_360]),
    ]:
        clock["now"] = now
        tick.Tick(loop.env, argv=argv).run()
        assert reads == expected
        assert writes == initial_writes
    spec_handoffs("spec_accept_post_failed")


@pytest.mark.parametrize("change", ["new ADR", "different merged head", "expected merged head", "verdict head changed"])
def test_resumed_accept_checks_saved_adr_identity_and_head(loop, monkeypatch, spec_handoffs, change):
    clock = _spec_clock(monkeypatch)
    call = spec.pr_helpers.call
    loop.script = [ACCEPT] if change == "new ADR" else [CHANGES, reviser(commit=True), ACCEPT]
    wall_clock(monkeypatch)

    pending = change in ("different merged head", "expected merged head")
    marker = "<!-- baton-spec-accept-pending" if pending else "<!-- baton-verdict: accept"

    def unavailable(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and "--body" in args and clock["now"] < 1_060:
            body = args[args.index("--body") + 1]
            if body.startswith(marker):
                return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    reason = "spec_pending_accept_post_failed" if pending else "spec_accept_post_failed"
    with pytest.raises(Deferred, match=reason):
        loop.run()
    if change == "new ADR":
        loop.gh.adr_pr = "77"
    elif pending:
        saved = handoff.load_retry(session.resolve(loop.env), N, reason)["continuation"]
        loop.gh._comment(saved["body"])
        loop.gh.pr_state = "MERGED"
        if change == "different merged head":
            loop.gh.head_oid = "b" * 40
        else:
            loop.ci = False  # An already merged revision needs no CI wait.
    else:
        assert loop.gh.pr_state == "MERGED"
        loop.gh.head_oid = "b" * 40
    clock["now"] = 1_060
    accepted = change == "expected merged head"
    assert loop.run() is accepted
    had_merge = change == "verdict head changed"
    assert sum(c[:2] == ["pr", "merge"] for c in loop.gh.calls) == int(had_merge)
    assert len(loop.gh.posted("<!-- baton-verdict: accept")) == int(accepted)
    if not accepted:
        spec_handoffs(reason, prior_notices=(f"#{N}: ADR PR #77 merged",) if had_merge else ())


@pytest.mark.parametrize("comment", [
    "<!-- baton-spec-review round=2 by=codex -->\nChanges requested",
    "<!-- baton-spec-reply round=1 by=codex -->\nRevised spec",
    "<!-- baton-verdict: revise -->\nNeeds a new round",
])
def test_a_new_trusted_round_blocks_a_saved_accept(loop, monkeypatch, spec_handoffs, comment):
    clock = _defer_accept_verdict(loop, monkeypatch)
    loop.gh._comment(comment)
    clock["now"] = 1_060
    assert loop.run() is False
    assert not loop.gh.posted("<!-- baton-verdict: accept")
    spec_handoffs("spec_accept_post_failed")


def test_an_independently_completed_acceptance_clears_a_saved_accept(loop, monkeypatch, spec_handoffs):
    clock = _defer_accept_verdict(loop, monkeypatch)
    verdict = "<!-- baton-verdict: accept -->\nA separate acceptance"
    loop.gh._comment(verdict)
    loop.gh.labels.discard("needs-triage")
    loop.gh.labels.add("ready-for-agent")
    clock["now"] = 1_060
    assert loop.run() is True
    assert loop.gh.posted("<!-- baton-verdict: accept") == [verdict]
    assert not list(Path(loop.env["STATE"]).glob("handoff-*-*spec_accept_post_failed.json"))
    spec_handoffs()


@pytest.mark.parametrize("login", ["grok", "grok[bot]", "app/grok"])
def test_a_grok_accept_verdict_neither_clears_nor_blocks_a_saved_accept(loop, monkeypatch, login):
    clock = _defer_accept_verdict(loop, monkeypatch)
    loop.gh._comment("<!-- baton-verdict: accept -->\nA separate acceptance", author=login)
    loop.gh.labels.discard("needs-triage")
    loop.gh.labels.add("ready-for-agent")
    clock["now"] = 1_060
    assert loop.run() is True
    posted = loop.gh.posted("<!-- baton-verdict: accept")
    assert len(posted) == 2 and "all good" in posted[1]   # the saved accept is still posted by the runner


def _defer_accept_verdict(loop, monkeypatch):
    clock = _spec_clock(monkeypatch)
    loop.script = [ACCEPT]

    comments_down(monkeypatch, clock)
    with pytest.raises(Deferred, match="spec_accept_post_failed"):
        loop.run()
    return clock


@pytest.mark.parametrize("edit", ["body", "feedback"])
def test_edit_during_adr_merge_blocks_verdict_publication(loop, monkeypatch, spec_handoffs, edit):
    call = spec.pr_helpers.call
    loop.script = [CHANGES, reviser(commit=True), ACCEPT]
    wall_clock(monkeypatch)

    def change_during_merge(*args, input=None, limit=None):
        result = call(*args, input=input, limit=limit)
        if args[:2] == ("pr", "merge"):
            if edit == "body":
                loop.gh.body += "\nAn owner edit during merge"
            else:
                loop.gh._comment("An owner edit during merge")
        return result

    monkeypatch.setattr(spec.pr_helpers, "call", change_during_merge)
    assert loop.run() is False
    assert loop.gh.pr_state == "MERGED"
    assert not loop.gh.posted("<!-- baton-verdict: accept")
    assert "ready-for-agent" not in loop.gh.labels
    spec_handoffs("spec_accept_post_failed", prior_notices=(f"#{N}: ADR PR #77 merged",))


def test_tick_rejects_a_confirmed_phase_on_a_pending_accept(loop, monkeypatch, spec_handoffs):
    clock = _spec_clock(monkeypatch)
    call = spec.pr_helpers.call
    loop.script = [CHANGES, reviser(commit=True), ACCEPT]
    reason = "spec_pending_accept_post_failed"
    notify, messages = spec.notify.notify, []

    def capture(title, body=""):
        messages.append(body)
        notify(title, body)

    monkeypatch.setattr(spec.notify, "notify", capture)

    def unavailable(*args, input=None, limit=None):
        if (args[:2] == ("issue", "comment") and "--body" in args
                and args[args.index("--body") + 1].startswith("<!-- baton-spec-accept-pending")):
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    with pytest.raises(Deferred, match=reason):
        loop.run()
    path = Path(loop.env["STATE"]) / f"handoff-retry-{N}-{reason}.json"
    record = json.loads(path.read_text())
    path.write_text(json.dumps({**record, "confirmed": True}))
    clock["now"] = 1_060
    tick.Tick(loop.env, argv=(N,)).run()
    spec_handoffs(reason)
    assert any("invalid confirmed-post phase" in body for body in messages)
    assert not loop.gh.posted("<!-- baton-spec-accept-pending")
    assert not loop.gh.posted("<!-- baton-verdict: accept")
    assert not any(c[:2] == ["pr", "merge"] for c in loop.gh.calls)


QUESTIONS = ("### Questions for the owner\n"
             "- Use the gate path or defer for manual checks?\n")


@pytest.mark.parametrize("excerpt", [
    "Manual checks use the existing gate path.",
    "Post a comment carrying the `<!-- baton-closing-summary -->` marker.",   # posted defanged (#651)
], ids=["plain", "quoted-marker"])
def test_live_grounded_spec_answers_post_once_and_resume_revision(advised, monkeypatch, excerpt):
    posted = excerpt.replace("<!-- baton-", "<!-- baton​-")
    advised.gh.body = f"Goal\n{excerpt}\n"
    advised.script = [
        CHANGES,
        reviser(QUESTIONS, outcome="SPEC: human"),
        reviser("adopted the gate path"),
        ACCEPT,
    ]
    advised.advice = [{"action": "answer_spec_questions", "reason": "settled in the issue body",
                       "evidence": [excerpt],
                       "answers": [{"id": "q1", "case": "grounded", "text": excerpt,
                                    "citations": ["c1"]}]}]
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    assert advised.run() is True
    answers = advised.gh.posted("<!-- baton-advisor-answer")
    assert len(answers) == 1 and posted in answers[0] and "by=deepseek" in answers[0]
    assert answers[0].count("<!-- baton-") == 1   # only the runner's own marker
    assert [r["role"] for r in advised.runs] == ["spec_review", "spec", "spec", "spec_review"]
    assert "ready-for-human" not in advised.gh.labels
    assert advised.gh.posted("<!-- baton-verdict: accept")
    ctxs = [p.read_text() for p in sorted(Path(advised.env["CTX"]).glob(f"issue-{N}-spec-*-revise-*.md"))]
    assert any("<advisor-answer" in c and posted in c for c in ctxs)


def test_an_advisor_answer_row_drops_a_forged_marker_line_and_defangs_a_quoted_one():
    rows = [{"id": "q1", "text": "Post the `<!-- baton-closing-summary -->` marker.\n<!-- baton-forged -->",
             "citations": ["c1"]}]
    body = spec.Spec.format_answer_body(None, {"round": 1, "backend": "deepseek"}, rows, "d" * 64)
    assert "Post the `<!-- baton​-closing-summary -->` marker." in body
    assert "baton-forged" not in body and body.count("<!-- baton-") == 1   # only the runner's own marker


@pytest.mark.parametrize("binding, suffix", [
    ({"backend": "claude", "model": "claude-opus-5-5"}, " model=claude-opus-5-5"),
    ({"backend": "claude", "model": ""}, " model=unknown"),
    ({"backend": "deepseek"}, " model=unknown"),
])
def test_an_advisor_answer_names_the_backend_and_the_reported_model(binding, suffix):
    rows = [{"id": "q1", "text": "Yes.", "citations": ["c1"]}]
    body = spec.Spec.format_answer_body(None, {"round": 1, **binding}, rows, "d" * 64)
    assert body.startswith(f"<!-- baton-advisor-answer round=1 questions={'d' * 64} by={binding['backend']}{suffix} -->\n")
    assert spec.ADVISOR_ANSWER.match(body)


@pytest.mark.parametrize("suffix", ["", " model=claude-opus-5-5", " model=unknown"])
def test_legacy_and_extended_advisor_answer_markers_classify_alike(suffix):
    marker = spec.ADVISOR_ANSWER.match(f"<!-- baton-advisor-answer round=2 questions={'a' * 64} by=claude{suffix} -->\nx")
    assert marker and marker["r"] == "2" and marker["q"] == "a" * 64


DECISIONS = ("### Decisions for the owner\n"
             "- Should the loop record X? Proposed: yes, as a new ADR.\n")


@pytest.mark.parametrize("reply", [DECISIONS, DECISIONS + "\n" + QUESTIONS], ids=["alone", "with-questions"])
def test_a_decisions_heading_asks_the_advisor_for_the_handoff_only(advised, monkeypatch, reply):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(reply, outcome="SPEC: human")]
    advised.advice = advice(grounded())
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    notes = []
    monkeypatch.setattr(spec.notify, "notify", lambda title, text="": notes.append(text))
    assert advised.run() is False
    assert "ready-for-human" in advised.gh.labels
    [asked] = advised.advice_calls   # the stop's one consultation: a minimal snapshot, handoff alone
    assert asked.startswith("Task: issue #516\nStop reason: spec_questions\n")
    assert not advised.gh.posted("<!-- baton-advisor-answer")
    assert [r["role"] for r in advised.runs] == ["spec_review", "spec"]
    handoff = " ".join(" ".join(notes).split())
    instructions = ("open a decision issue (label `decision`), mark this issue *blocked by* it, and record the "
                    "decision in an ADR whose PR says `Closes #<decision issue>`.")
    resume = "This issue waits on its blockers and resumes by itself after the ADR PRs merge."
    answer_first = "This reply also asks questions: answer them in a reply on this issue first."
    assert instructions in handoff and resume in handoff and "Then remove ready-for-human." in handoff
    assert "Merge the ADR" not in handoff
    assert (answer_first in handoff) == (reply != DECISIONS)
    if reply != DECISIONS:
        assert handoff.index(answer_first) < handoff.index("Then remove ready-for-human.")


def test_a_deferred_adr_push_resumes_revision_after_grounded_answers(advised, monkeypatch):
    from baton import common

    clock = _spec_clock(monkeypatch)
    real_push = common.push

    def flaky(wt, ref, *, upstream=False, signoff=False):
        if clock["now"] < 1_060:
            return common.PushResult(False, transient=True, detail="connection refused")
        return real_push(wt, ref, upstream=upstream, signoff=signoff)

    monkeypatch.setattr(spec, "push", flaky)
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human", commit=True),
                      reviser("adopted the gate path"), ACCEPT]
    advised.advice = advice(grounded())

    with pytest.raises(Deferred, match="spec_adr_push_failed"):
        advised.run()
    assert not advised.gh.posted("<!-- baton-spec-reply")
    assert not advised.gh.posted("<!-- baton-advisor-answer")
    assert [run["role"] for run in advised.runs] == ["spec_review", "spec"]

    clock["now"] = 1_060
    assert advised.run() is True
    answer, = advised.gh.posted("<!-- baton-advisor-answer")
    assert EXCERPT in answer
    revision, review = advised.runs[2:]
    assert (revision["role"], revision["tag"]) == ("spec", f"issue-{N}-spec-reply-1")
    assert (review["role"], review["tag"]) == ("spec_review", f"issue-{N}-spec-2")
    assert revision["vendor"] != review["vendor"]
    assert advised.gh.posted("<!-- baton-verdict: accept")


def test_a_deferred_adr_open_resumes_revision_after_grounded_answers(advised, monkeypatch):
    clock = _spec_clock(monkeypatch)
    call = spec.pr_helpers.call

    def flaky(*args, input=None, limit=None):
        if args[:2] == ("pr", "create") and clock["now"] < 1_060:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", flaky)
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human", commit=True),
                      reviser("adopted the gate path"), ACCEPT]
    advised.advice = advice(grounded())

    with pytest.raises(Deferred, match="spec_adr_open_failed"):
        advised.run()
    assert not advised.gh.posted("<!-- baton-spec-reply")
    assert not advised.gh.posted("<!-- baton-advisor-answer")
    assert [run["role"] for run in advised.runs] == ["spec_review", "spec"]

    clock["now"] = 1_060
    assert advised.run() is True
    answer, = advised.gh.posted("<!-- baton-advisor-answer")
    assert EXCERPT in answer
    revision, review = advised.runs[2:]
    assert (revision["role"], revision["tag"]) == ("spec", f"issue-{N}-spec-reply-1")
    assert (review["role"], review["tag"]) == ("spec_review", f"issue-{N}-spec-2")
    assert advised.gh.posted("<!-- baton-verdict: accept")


def test_observe_and_mixed_answer_sets_hand_off_without_an_answer_comment(advised, monkeypatch):
    from baton.config import Advisor
    excerpt = "Manual checks use the existing gate path."
    advised.gh.body = f"Goal\n{excerpt}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human")]
    # Observe: record the recommendation, execute the handoff rule, post nothing.
    monkeypatch.setattr(spec.advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode="observe"))
    advised.advice = [{"action": "answer_spec_questions", "reason": "settled",
                       "evidence": [excerpt],
                       "answers": [{"id": "q1", "case": "grounded", "text": excerpt,
                                    "citations": ["c1"]}]}]
    assert advised.run() is False
    assert not advised.gh.posted("<!-- baton-advisor-answer")
    assert "ready-for-human" in advised.gh.labels
    assert advised.advice_calls and "spec_questions" in advised.advice_calls[0]


def test_a_lost_advisor_answer_post_is_reconciled_without_duplication(advised, monkeypatch):
    excerpt = "Manual checks use the existing gate path."
    advised.gh.body = f"Goal\n{excerpt}\n"
    advised.script = [
        CHANGES,
        reviser(QUESTIONS, outcome="SPEC: human"),
        reviser("adopted the gate path"),
        ACCEPT,
    ]
    advised.advice = [{"action": "answer_spec_questions", "reason": "settled",
                       "evidence": [excerpt],
                       "answers": [{"id": "q1", "case": "grounded", "text": excerpt,
                                    "citations": ["c1"]}]}]
    call = spec.pr_helpers.call

    def flaky(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and "baton-advisor-answer" in args[-1]:
            # Land the comment then report failure (lost success response).
            call(*args, input=input, limit=limit)
            return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", flaky)
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    assert advised.run() is True
    assert len(advised.gh.posted("<!-- baton-advisor-answer")) == 1
    assert advised.gh.posted("<!-- baton-verdict: accept")


def test_a_genuine_owner_reply_supersedes_saved_advisor_answers(advised, monkeypatch):
    excerpt = "Manual checks use the existing gate path."
    advised.gh.body = f"Goal\n{excerpt}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human")]
    advised.advice = [{"action": "answer_spec_questions", "reason": "settled",
                       "evidence": [excerpt],
                       "answers": [{"id": "q1", "case": "grounded", "text": excerpt,
                                    "citations": ["c1"]}]}]
    original = spec.Spec.publish_advisor_answers

    def owner_answers_first(self, binding, answers):
        # Owner replies after the questions comment and before the advisor posts.
        advised.gh.comments.append({"author": {"login": "owner"}, "body": "defer them"})
        return original(self, binding, answers)

    monkeypatch.setattr(spec.Spec, "publish_advisor_answers", owner_answers_first)
    assert advised.run() is False
    assert not advised.gh.posted("<!-- baton-advisor-answer")
    assert "ready-for-human" in advised.gh.labels


def test_a_conflicting_owner_instruction_hands_off_without_an_answer(advised):
    """Issue-body grounding that disagrees with the latest owner comment hands off (#125)."""
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.gh._comment("Manual checks defer until the owner clears them.")
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human")]
    advised.advice = advice(grounded(cite=("c1", "c2")))
    assert advised.run() is False
    assert not advised.gh.posted("<!-- baton-advisor-answer")
    assert "ready-for-human" in advised.gh.labels
    assert advised.advice_calls  # the advisor was consulted; validation refused the set


@pytest.mark.parametrize("comment", [
    "Unrelated: no longer deferred.",
    "Manual checks defer until the owner clears them.",
])
def test_an_omitted_later_owner_comment_blocks_a_body_answer(advised, monkeypatch, comment):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.gh._comment(comment)
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), reviser("adopted"), ACCEPT]
    advised.advice = advice(grounded())
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    assert advised.run() is False
    assert not advised.gh.posted("<!-- baton-advisor-answer")
    assert "ready-for-human" in advised.gh.labels and advised.advice_calls


def test_a_considered_later_owner_comment_lets_a_body_answer_post(advised, monkeypatch):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.gh._comment("Unrelated: no longer deferred.")
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), reviser("adopted"), ACCEPT]
    advised.advice = advice({**grounded(), "considered": ["c2"]})
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    advised.run()
    assert len(advised.gh.posted("<!-- baton-advisor-answer")) == 1


def test_answers_grounded_in_different_owner_comments_post_together(advised, monkeypatch):
    advised.gh.body = "Goal"
    advised.gh._comment(EXCERPT)
    advised.gh._comment("Keep the old flag.")
    advised.script = [CHANGES, reviser(TWO_QUESTIONS, outcome="SPEC: human"), reviser("adopted"), ACCEPT]
    advised.advice = advice(
        {**grounded(cite="c2"), "considered": ["c3"]},
        grounded("Keep the old flag.", "c3", "q2"),
    )
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    assert advised.run() is True
    [posted] = advised.gh.posted("<!-- baton-advisor-answer")
    assert f"### q1\n{EXCERPT}\n\nCitations: c2" in posted
    assert "### q2\nKeep the old flag.\n\nCitations: c3" in posted


@pytest.mark.parametrize("change", ["owner reply", "issue closed", "ADR head", "new ADR"])
def test_changed_inputs_during_advisor_publication_prevent_revision(advised, monkeypatch, change):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human", commit=change == "ADR head"),
                      reviser("adopted"), ACCEPT]
    advised.advice = advice(grounded())
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    call = spec.pr_helpers.call

    def publish(*args, **kwargs):
        result = call(*args, **kwargs)
        if args[:2] == ("issue", "comment") and args[-1].startswith("<!-- baton-advisor-answer"):
            if change == "owner reply":
                advised.gh._comment("Use a different gate.")
            elif change == "issue closed":
                advised.gh.issue_state = "CLOSED"
            elif change == "ADR head":
                advised.gh.head_oid = "c" * 40
            else:
                advised.gh.adr_pr = "78"
        return result

    monkeypatch.setattr(spec.pr_helpers, "call", publish)
    assert advised.run() is False
    assert len(advised.gh.posted("<!-- baton-advisor-answer")) == 1
    assert len(advised.runs) == 2
    assert not list(Path(advised.env["STATE"]).glob("advisor-answer-*"))


@pytest.mark.parametrize("change", ["newer questions", "identical replacement", "stranger copy"])
def test_restart_refuses_an_answer_for_superseded_questions(advised, monkeypatch, change):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), reviser("adopted"), ACCEPT]
    advised.advice = advice(grounded())
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    call = spec.pr_helpers.call

    def interrupt(*args, **kwargs):
        if args[:2] == ("issue", "comment") and args[-1].startswith("<!-- baton-advisor-answer"):
            raise InterruptedError("stopped before publishing the saved answer")
        return call(*args, **kwargs)

    monkeypatch.setattr(spec.pr_helpers, "call", interrupt)
    with pytest.raises(InterruptedError):
        advised.run()
    original = advised.gh.comments[-1]
    if change == "newer questions":
        advised.gh._comment(original["body"] + "\nAnother question?")
    elif change == "identical replacement":
        advised.gh._comment(original["body"])
    else:
        advised.gh.comments.remove(original)
        advised.gh._comment(original["body"], author="stranger")
    monkeypatch.setattr(spec.pr_helpers, "call", call)
    assert advised.run() is False
    assert not advised.gh.posted("<!-- baton-advisor-answer")
    assert len(advised.runs) == 2
    assert "ready-for-human" in advised.gh.labels


def test_tick_resumes_a_confirmed_advisor_answer_after_an_interruption(advised, monkeypatch):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), reviser("adopted"), ACCEPT]
    advised.advice = advice(grounded())
    call = spec.pr_helpers.call
    started = []
    monkeypatch.setattr(dev, "setup_worktree",
                        lambda t, wt, branch, issue: (started.append(issue) or "", False))

    def stop_before_revision(*args, **kwargs):
        if args[:2] == ("api", "graphql") and advised.gh.posted("<!-- baton-advisor-answer"):
            raise InterruptedError("stopped after publication was confirmed")
        return call(*args, **kwargs)

    monkeypatch.setattr(spec.pr_helpers, "call", stop_before_revision)
    with pytest.raises(InterruptedError):
        advised.run()
    monkeypatch.setattr(spec.pr_helpers, "call", call)
    tick.Tick(advised.env).run()

    assert started == [N]
    assert [run["role"] for run in advised.runs] == ["spec_review", "spec", "spec", "spec_review"]
    assert len(advised.gh.posted("<!-- baton-advisor-answer")) == 1
    contexts = [p.read_text() for p in Path(advised.env["CTX"]).glob(f"issue-{N}-spec-1-revise-*.md")]
    assert any('<advisor-answer author="DeepSeek">' in text for text in contexts)


def test_lost_post_does_not_reconcile_an_answer_from_before_the_bound_question(advised, monkeypatch):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), reviser("adopted"), ACCEPT]
    advised.advice = advice(grounded())
    call = spec.pr_helpers.call
    writes = []

    def publish(*args, **kwargs):
        if args[:2] == ("issue", "comment") and args[-1].startswith("<!-- baton-advisor-answer"):
            writes.append(args[-1])
            if len(writes) == 1:
                # An identical answer belonged to an earlier question version. This post did not land.
                advised.gh._comment(args[-1])
                advised.gh.comments.insert(0, advised.gh.comments.pop())
                return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
        return call(*args, **kwargs)

    monkeypatch.setattr(spec.pr_helpers, "call", publish)
    assert advised.run() is True
    assert len(writes) == 2
    assert advised.gh.posted("<!-- baton-verdict: accept")


@pytest.mark.parametrize("config_changed", [False, True])
def test_restart_reconciles_a_saved_advisor_answer_intent(advised, monkeypatch, config_changed):
    from dataclasses import replace

    excerpt = "Manual checks use the existing gate path."
    advised.gh.body = f"Goal\n{excerpt}\n"
    advised.script = [
        CHANGES,
        reviser(QUESTIONS, outcome="SPEC: human"),
        reviser("adopted the gate path"),
        CHANGES if config_changed else ACCEPT,
    ]
    advised.advice = [{"action": "answer_spec_questions", "reason": "settled",
                       "evidence": [excerpt],
                       "answers": [{"id": "q1", "case": "grounded", "text": excerpt,
                                    "citations": ["c1"]}]}]
    call = spec.pr_helpers.call

    def stop_after_post(*args, **kwargs):
        result = call(*args, **kwargs)
        if args[:2] == ("issue", "comment") and args[-1].startswith("<!-- baton-advisor-answer"):
            raise InterruptedError("stopped after the advisor answer posted")
        return result

    monkeypatch.setattr(spec.pr_helpers, "call", stop_after_post)
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))

    def run(limit):
        base = session.resolve(advised.env)
        config = replace(base.config, scheduling=replace(base.config.scheduling, max_spec_rounds=limit))
        return spec.run(SimpleNamespace(issue=N), replace(base, config=config))["rc"]

    with pytest.raises(InterruptedError):
        run(2)
    assert len(advised.gh.posted("<!-- baton-advisor-answer")) == 1
    monkeypatch.setattr(spec.pr_helpers, "call", call)
    assert run(4 if config_changed else 2) == int(config_changed)
    assert len(advised.gh.posted("<!-- baton-advisor-answer")) == 1
    assert len(advised.runs) == 4
    if config_changed:
        assert "ready-for-human" in advised.gh.labels
        assert len(advised.advice_calls) == 2   # the answer, then the stop with handoff alone
    else:
        assert advised.gh.posted("<!-- baton-verdict: accept")


def test_a_short_block_on_the_answered_revision_keeps_the_saved_round_limit(advised, monkeypatch):
    from dataclasses import replace

    advised.gh.body = f"Goal\n{EXCERPT}\n"
    deferral = {"rc": 75, "status": "quota", "outcome": "", "reply": None, "model": "", "defer": "quota"}
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), deferral,
                      reviser("adopted"), CHANGES]
    advised.advice = advice(grounded())
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))

    def run(limit):
        base = session.resolve(advised.env)
        config = replace(base.config, scheduling=replace(base.config.scheduling, max_spec_rounds=limit))
        return spec.run(SimpleNamespace(issue=N), replace(base, config=config))["rc"]

    assert run(2) == 75
    assert len(advised.gh.posted("<!-- baton-advisor-answer")) == 1
    assert run(4) == 1
    assert len(advised.gh.posted("<!-- baton-advisor-answer")) == 1
    assert [r["role"] for r in advised.runs].count("spec_review") == 2
    assert "ready-for-human" in advised.gh.labels


def test_a_denied_rerun_does_not_dispatch_when_the_answer_intent_cannot_be_saved(advised, monkeypatch, tmp_path):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    intent = advised.path("advisor-answer").with_suffix(".json")
    denied = denied_failure(tmp_path)
    replace = Path.replace

    def reject_intent_save(path, target):
        if target == intent:
            raise PermissionError("cannot save the answer intent")
        return replace(path, target)

    def lose_intent(*args):
        intent.unlink()
        monkeypatch.setattr(Path, "replace", reject_intent_save)
        return denied

    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), lose_intent]
    advised.advice = advice(grounded())

    assert advised.run() is False
    assert [run["role"] for run in advised.runs] == ["spec_review", "spec", "spec"]
    assert "ready-for-human" in advised.gh.labels


def test_a_deferred_denied_rerun_keeps_the_saved_round_limit_and_retry(advised, monkeypatch, tmp_path):
    from dataclasses import replace

    advised.gh.body = f"Goal\n{EXCERPT}\n"
    deferral = {"rc": 75, "status": "quota", "outcome": "", "reply": None, "model": "", "defer": "quota"}
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), denied_failure(tmp_path), deferral,
                      reviser("adopted"), CHANGES]
    advised.advice = advice(grounded())
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))

    def run(limit):
        base = session.resolve(advised.env)
        config = replace(base.config, scheduling=replace(base.config.scheduling, max_spec_rounds=limit))
        return spec.run(SimpleNamespace(issue=N), replace(base, config=config))["rc"]

    assert run(2) == 75
    assert run(4) == 1
    assert [r["role"] for r in advised.runs] == ["spec_review", "spec", "spec", "spec", "spec", "spec_review"]
    assert len(advised.gh.posted("<!-- baton-advisor-answer")) == 1
    assert "ready-for-human" in advised.gh.labels


@pytest.mark.parametrize("intent_corrupted", [False, True])
def test_a_resumed_worker_after_a_deferred_denied_rerun_keeps_the_command_and_is_not_rerun(
        advised, monkeypatch, tmp_path, intent_corrupted):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    deferral = {"rc": 75, "status": "quota", "outcome": "", "reply": None, "model": "", "defer": "quota"}
    intent = advised.path("advisor-answer").with_suffix(".json")
    denied_again = denied_failure(tmp_path, "again")

    def resumed_worker(*args):
        saved = json.loads(intent.read_text())
        assert saved["denied_spent"] is True
        assert saved["denied_command"] == "wc -l /ctx/issue.md"
        assert saved["max_rounds"] == 3
        return denied_again

    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), denied_failure(tmp_path), deferral,
                      resumed_worker]
    advised.advice = advice(grounded())
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))

    def run():
        return spec.run(SimpleNamespace(issue=N), session.resolve(advised.env))["rc"]

    assert run() == 75
    if intent_corrupted:
        call = spec.pr_helpers.call

        def corrupt_after_load(*args, **kwargs):
            if args[:2] == ("api", "graphql"):
                intent.write_text("invalid JSON")
                monkeypatch.setattr(spec.pr_helpers, "call", call)
            return call(*args, **kwargs)

        monkeypatch.setattr(spec.pr_helpers, "call", corrupt_after_load)
    run()
    resumed = advised.runs[-1]
    assert "`wc -l /ctx/issue.md`" in resumed["prompt"]
    assert [r["role"] for r in advised.runs] == ["spec_review", "spec", "spec", "spec", "spec"]


def test_a_resumed_denied_rerun_repeats_the_discarded_note_with_the_attempt_spent(advised, monkeypatch, tmp_path):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    deferral = {"rc": 75, "status": "quota", "outcome": "", "reply": None, "model": "", "defer": "quota"}
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), denied_failure(tmp_path, discarded=True),
                      deferral, denied_failure(tmp_path, "again")]
    advised.advice = advice(grounded())
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    for _ in range(2):
        spec.run(SimpleNamespace(issue=N), session.resolve(advised.env))
    assert [r["role"] for r in advised.runs] == ["spec_review", "spec", "spec", "spec", "spec"]
    resumed = advised.runs[-1]
    assert resumed["attempt_spent"] is True and "changes were discarded" in resumed["prompt"]


def test_a_resumed_denied_rerun_is_a_new_step_under_maintenance(advised, monkeypatch, tmp_path):
    """#337: only the rerun right after the denied run finishes a step; a later tick's resume starts one."""
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    deferral = {"rc": 75, "status": "quota", "outcome": "", "reply": None, "model": "", "defer": "quota"}
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), denied_failure(tmp_path), deferral,
                      deferral]
    advised.advice = advice(grounded())
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    inner, continued = spec.dispatch.dispatch, []

    def record(*args, continues_step=False, **kwargs):
        continued.append(continues_step)
        return inner(*args, **kwargs)

    monkeypatch.setattr(spec.dispatch, "dispatch", record)
    for _ in range(2):
        assert spec.run(SimpleNamespace(issue=N), session.resolve(advised.env))["rc"] == 75
    assert advised.runs[-1]["tag"].endswith("-rerun")
    assert continued == [False, False, False, True, False]


def grounded(text=EXCERPT, cite="c1", qid="q1"):
    return {"id": qid, "case": "grounded", "text": text,
            "citations": [cite] if isinstance(cite, str) else list(cite)}


TWO_QUESTIONS = QUESTIONS + "- Keep the old flag?\n"


def test_claude_answers_name_claude_in_the_marker_heading_and_reader(advised, monkeypatch):
    from baton import advisor, retrospective_analyst
    from baton.config import Advisor

    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, mode="live"))
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), reviser("adopted"), ACCEPT]
    [reply] = advice(grounded())
    row = {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(reply),
           "modelUsage": {"claude-opus-5-5": {}}}
    monkeypatch.setattr(retrospective_analyst, "bounded_process",
                        lambda *a, **k: ("success", json.dumps(row).encode(), 0, {}))
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    assert advised.run() is True
    [answer] = advised.gh.posted("<!-- baton-advisor-answer")
    assert " by=claude model=claude-opus-5-5 -->\n## Advisor answers (Claude), round " in answer
    assert advised.advice_calls == []
    contexts = [p.read_text() for p in Path(advised.env["CTX"]).glob(f"issue-{N}-spec-*-revise-*.md")]
    assert any('<advisor-answer author="Claude">' in text for text in contexts)


@pytest.mark.parametrize("backend", ["claude", "deepseek"])
def test_a_saved_answer_intent_reads_back_either_marker(backend):
    # `deepseek` is also what an intent saved before the upgrade posted.
    body = f"<!-- baton-advisor-answer round=1 questions=abc123 by={backend} -->\nanswer"
    data = {"comments": [{"id": "q", "author": {"login": "owner"}, "body": "questions"},
                         {"id": "a", "author": {"login": "owner"}, "body": body}]}
    owner = SimpleNamespace(env=SimpleNamespace(owner="owner", config=SimpleNamespace(github_app=None)))
    assert list(spec.Spec.posted_answer_bodies(owner, data, {"question_id": "q", "questions": "abc123"})) == [body]


def test_a_live_mixed_answer_set_hands_off_without_an_answer_comment(advised, monkeypatch):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(TWO_QUESTIONS, outcome="SPEC: human")]
    advised.advice = advice(grounded(), {"id": "q2", "case": "reversible_default",
                                         "text": "Keep it for now.", "citations": []})
    assert advised.run() is False
    assert not advised.gh.posted("<!-- baton-advisor-answer")
    assert "ready-for-human" in advised.gh.labels and advised.advice_calls


def test_stale_evidence_during_the_advisor_call_hands_off_without_an_answer(advised, monkeypatch):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human")]
    answers = advice(grounded())

    def provider(cfg, key, snapshot, actions, **_):
        advised.advice_calls.append(snapshot)
        advised.gh.body += "edited meanwhile\n"
        return answers.pop(0), {}

    monkeypatch.setattr(spec.advisor, "call_deepseek", provider)
    assert advised.run() is False
    assert not advised.gh.posted("<!-- baton-advisor-answer") and "ready-for-human" in advised.gh.labels


def test_an_adr_head_that_moves_during_the_advisor_call_hands_off(advised, monkeypatch):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human", commit=True)]
    answers = advice(grounded())

    def provider(cfg, key, snapshot, actions, **_):
        advised.advice_calls.append(snapshot)
        advised.gh.head_oid = "c" * 40
        return answers.pop(0), {}

    monkeypatch.setattr(spec.advisor, "call_deepseek", provider)
    assert advised.run() is False
    assert advised.advice_calls and not advised.gh.posted("<!-- baton-advisor-answer")
    assert "ready-for-human" in advised.gh.labels


def test_an_exhausted_round_budget_asks_the_advisor_for_the_handoff_only(advised, monkeypatch):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human")]
    advised.advice = advice(grounded())
    real = spec.Spec.comment_post_binding

    def at_budget(self, *args, **kwargs):
        binding = real(self, *args, **kwargs)
        return {**binding, "max_rounds": binding["round"]} if kwargs.get("next_step") == "human" else binding

    monkeypatch.setattr(spec.Spec, "comment_post_binding", at_budget)
    assert advised.run() is False
    assert len(advised.advice_calls) == 1 and not advised.gh.posted("<!-- baton-advisor-answer")
    assert "ready-for-human" in advised.gh.labels


def test_a_saved_answer_is_not_posted_after_the_owner_replied_before_the_restart(advised, monkeypatch):
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human")]
    advised.advice = advice(grounded())
    original = spec.Spec.complete_answer_post

    def crash(self, intent, binding=None):
        raise InterruptedError("stopped after the intent was saved")

    monkeypatch.setattr(spec.Spec, "complete_answer_post", crash)
    with pytest.raises(InterruptedError):
        advised.run()
    assert list(Path(advised.env["STATE"]).glob("advisor-answer-*"))
    advised.gh.comments.append({"author": {"login": "owner"}, "body": "defer them"})
    monkeypatch.setattr(spec.Spec, "complete_answer_post", original)
    assert advised.run() is False
    assert not advised.gh.posted("<!-- baton-advisor-answer")
    assert not list(Path(advised.env["STATE"]).glob("advisor-answer-*"))
    assert "ready-for-human" in advised.gh.labels


def test_a_resumed_reply_post_with_live_answers_runs_the_revision(advised, monkeypatch):
    clock = _spec_clock(monkeypatch)
    advised.gh.body = f"Goal\n{EXCERPT}\n"
    advised.script = [CHANGES, reviser(QUESTIONS, outcome="SPEC: human"), reviser("adopted"), ACCEPT]
    advised.advice = advice(grounded())
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    call = spec.pr_helpers.call
    down = {"on": True}

    def unavailable(*args, input=None, limit=None):
        if (down["on"] and args[:2] == ("issue", "comment") and "--body" in args
                and args[args.index("--body") + 1].startswith("<!-- baton-spec-reply")):
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    monkeypatch.setattr(spec.pr_helpers, "call", unavailable)
    with pytest.raises(Deferred):
        advised.run()
    down["on"] = False
    clock["now"] = 1_600
    assert advised.run() is True
    assert len(advised.gh.posted("<!-- baton-advisor-answer")) == 1
    assert advised.gh.posted("<!-- baton-verdict: accept") and "ready-for-human" not in advised.gh.labels


@pytest.mark.parametrize("variant", ["committed", "dirty worktree", "raw limit", "normalized limit"])
def test_only_the_referenced_documents_are_sent_when_local_documents_are_enabled(advised, monkeypatch, variant):
    from dataclasses import replace
    doc = "Manual checks use the gate path."
    advised.gh.body = "Goal\nSee ADR 0008 for the manual checks.\n"
    contents = {
        "committed": doc + "\n",
        "dirty worktree": doc + "\n",
        "raw limit": doc + " " * 2000 + "Only after the cut.\n",
        "normalized limit": doc + "word " * 310 + "\n",
    }[variant]
    base = session.resolve(advised.env)
    assert base.dirs is not None and base.repo is not None
    document = Path(base.dirs.worktrees, f"spec-{N}", "docs", "adr", "0008-gates.md")

    def with_docs(vendor, output, cwd):
        root = Path(cwd, "docs", "adr")
        root.mkdir(parents=True, exist_ok=True)
        (root / "0001-first.md").write_text("Unrelated first record.\n")
        document.write_text(contents)
        return reviser(QUESTIONS, outcome="SPEC: human", commit=True)(vendor, output, cwd)

    def adopt(vendor, output, cwd):
        document.write_text(contents)
        return reviser("adopted")(vendor, output, cwd)

    if variant == "dirty worktree":
        call = spec.pr_helpers.call

        def dirty_after_reply(*args, **kwargs):
            result = call(*args, **kwargs)
            if args[:2] == ("issue", "comment") and args[-1].startswith("<!-- baton-spec-reply round=1 human "):
                document.write_text("Uncommitted different instructions.\n")
            return result

        monkeypatch.setattr(spec.pr_helpers, "call", dirty_after_reply)

    advised.script = [CHANGES, with_docs, adopt, ACCEPT]
    advised.advice = [{**advice(grounded(doc, "c2"))[0], "evidence": [doc]}]
    monkeypatch.setattr(dev, "setup_worktree", lambda *a, **k: ("", False))
    enabled = replace(base, repo=replace(base.repo, advisor_local_documents=True))
    truncated = variant in ("raw limit", "normalized limit")
    assert spec.run(SimpleNamespace(issue=N), enabled)["rc"] == int(truncated)
    [snapshot] = advised.advice_calls
    assert "document docs/adr/0008-gates.md" in snapshot and "Unrelated first record" not in snapshot
    assert "Diff excerpt:" not in snapshot and "CI log excerpt:" not in snapshot
    assert "Uncommitted different instructions" not in snapshot
    assert ("[excerpt truncated]" in snapshot) is truncated
    assert len(advised.gh.posted("<!-- baton-advisor-answer")) == int(not truncated)
    if truncated:
        assert len(advised.runs) == 2 and "ready-for-human" in advised.gh.labels


def test_claude_after_claude_takes_the_route_whose_model_differs(tmp_path, monkeypatch):
    """Owner rule (2026-11-24): a same-vendor Claude spec round swaps Opus and Sonnet instead of stalling."""
    from types import SimpleNamespace
    routes = {("spec_review", False): "opus", ("spec_review", True): "sonnet",
              ("spec", False): "opus", ("spec", True): "sonnet"}
    models = SimpleNamespace(route=lambda role, vendor, followup=False, tier="standard":
                             SimpleNamespace(model=routes[(role, followup)]))
    fake = SimpleNamespace(env=SimpleNamespace(config=SimpleNamespace(models=models),
                                               runtime=SimpleNamespace(tiers={"spec_review": "standard",
                                                                              "spec": "standard"})), issue=N)
    pick_route = lambda *args: spec.Spec.alternating_followup(fake, "claude", *args)
    assert pick_route("spec_review", True, "claude-sonnet-5-5") is False   # Sonnet wrote it: review on Opus
    assert pick_route("spec_review", False, "claude-sonnet-5-5") is False
    assert pick_route("spec", False, "claude-opus-5-5") is True             # Opus reviewed: revise on Sonnet
    assert pick_route("spec", True, "claude-opus-5-5") is True


def test_alternating_followup_compares_the_tier_route_with_the_follow_up_route():
    """#237: a Sonnet tier route counts as Sonnet, whatever the standard route runs."""
    from types import SimpleNamespace

    def route(role, vendor, followup=False, tier="standard"):
        return SimpleNamespace(model="sonnet" if followup else {"light": "sonnet", "standard": "opus"}[tier])

    def pick_route(tier, other_model):
        fake = SimpleNamespace(env=SimpleNamespace(config=SimpleNamespace(models=SimpleNamespace(route=route)),
                                                   runtime=SimpleNamespace(tiers={"spec_review": tier})), issue=N)
        return spec.Spec.alternating_followup(fake, "claude", "spec_review", False, other_model)

    assert pick_route("standard", "claude-sonnet-5-5") is False   # Opus differs: the preferred route
    assert pick_route("light", "claude-sonnet-5-5") is False      # both candidates are Sonnet
    assert pick_route("light", "claude-opus-5-5") is False
    assert pick_route("standard", "claude-opus-5-5") is True
