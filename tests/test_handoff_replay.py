"""A hand-off is consulted once for its stop, and what it kept after a failed label write is replayed
faithfully, once, and only while the advisor is on (#923, ADR 0032)."""
from unittest.mock import MagicMock

import pytest

from baton import handoff
from baton.config import Advisor
from test_advisor import EXTRA, adv  # noqa: F401  (fixture)
from baton import advisor
from test_handoff import _hooks, env  # noqa: F401  (fixture)

REAL_POST_REASON, REAL_DOOR = handoff._post_reason, handoff.one_way_door
HANDOFF_REPLY = {"action": "handoff", "reason": "nothing left to try", "evidence": []}


def door_setup(monkeypatch, *, label_rc=0, mode="live", landed=None, real_advise=False):
    """A one-way-door hand-off at dev_blocked whose posts and label write are recorded."""
    order, hooks = [], _hooks()[0]
    if landed is None:
        monkeypatch.setattr(handoff, "_post_reason", lambda env_, reason, entry, **k: order.append(("post", k["why"])))
        monkeypatch.setattr(handoff, "post_body", lambda *a, **k: order.append(("record", a[2])) or True)
    else:   # the real _post_reason (the fixture stubs it): a comment that did not land is kept for the label retry
        monkeypatch.setattr(handoff, "_post_reason", REAL_POST_REASON)
        monkeypatch.setattr(handoff, "post_body", lambda e, n, body, **k: order.append(("post", body)) or landed["ok"])
        monkeypatch.setattr(handoff, "_owner_action", lambda *a: "ask")
    rcs = {"rc": label_rc}
    monkeypatch.setattr(handoff, "label_ready",
                        lambda *a, **k: order.append(("label",)) or MagicMock(returncode=rcs["rc"]))
    monkeypatch.setattr(handoff.notify, "notify", lambda *a, **k: None)
    calls = []
    if real_advise:   # only the provider is replaced: it records the actions it is offered
        monkeypatch.setattr(handoff, "one_way_door", REAL_DOOR)   # conftest stubs it
        monkeypatch.setenv(handoff.advisor.KEY, "sk-" + "p" * 24)
        monkeypatch.setattr(handoff.advisor, "call_deepseek", lambda cfg, key, snapshot, actions, **k: calls.append(
            tuple(actions)) or ({"action": "handoff", "reason": "ask the owner", "evidence": []}, {}))
    else:
        monkeypatch.setattr(handoff, "one_way_door", lambda *a: "PR #1 changes secrets.env")
        monkeypatch.setattr(handoff.advisor, "advise", lambda *a, **k: calls.append(a[2]) or handoff.advisor.Decision(
            "handoff", reason="ask the owner", advised="handoff", called=True, backend="deepseek",
            one_way_door=k["one_way"]))
    live = Advisor(env_file=None, backend_order=("deepseek",), mode=mode)
    monkeypatch.setattr(handoff.advisor, "settings", lambda e: live)
    monkeypatch.setattr(handoff.advisor, "enabled", lambda e: True)
    return order, calls, rcs, hooks


def stop(env, hooks, **extra):
    return handoff.perform(env, "dev_blocked", kind="pr", number="5", title="t", text="Which way?", hooks=hooks, **extra)


def test_a_label_write_retry_publishes_the_door_question_and_options(env, monkeypatch):
    order, calls, rcs, hooks = door_setup(monkeypatch, label_rc=1)
    stop(env, hooks)
    rcs["rc"] = 0
    order.clear()
    stop(env, hooks)
    assert len(calls) == 1
    [posted] = [step[1] for step in order if step[0] == "post"]
    assert "Which way?" in posted and "One-way door: PR #1 changes secrets.env." in posted and "Options: handoff." in posted
    assert [step[0] for step in order] == ["post", "label"]


def test_a_ready_label_retried_by_a_later_tick_drops_the_kept_record(env, monkeypatch):
    order, calls, rcs, hooks = door_setup(monkeypatch, label_rc=1)
    stop(env, hooks)
    assert handoff.advisor.published(env, "dev_blocked", "5")
    rcs["rc"] = 0
    handoff.retry_ready_labels(env)
    assert handoff.advisor.published(env, "dev_blocked", "5") is None
    stop(env, hooks)   # requeued and stopped the same way: a new consultation, not the old record
    assert len(calls) == 2


def test_turning_the_advisor_off_between_attempts_publishes_no_kept_record(env, monkeypatch):
    order, calls, rcs, hooks = door_setup(monkeypatch, label_rc=1)
    stop(env, hooks)
    rcs["rc"] = 0
    off = Advisor(env_file=None, backend_order=("deepseek",), mode="off")
    monkeypatch.setattr(handoff.advisor, "settings", lambda e: off)
    result = stop(env, hooks)
    assert result.handed_off and result.decision is None and len(calls) == 1
    # the label landed with the advisor off, so the kept decision is gone for a fresh stop once it is back on
    live = Advisor(env_file=None, backend_order=("deepseek",), mode="live")
    monkeypatch.setattr(handoff.advisor, "settings", lambda e: live)
    stop(env, hooks)   # the advisor is back on for a fresh stop: a new consultation, not the old record
    assert len(calls) == 2


def test_a_label_retry_posts_the_door_comment_the_first_attempt_could_not_before_the_label(env, monkeypatch):
    landed = {"ok": False}
    order, calls, rcs, hooks = door_setup(monkeypatch, label_rc=1, landed=landed)
    stop(env, hooks)
    assert [step[0] for step in order] == ["post", "label"]   # both writes failed
    order.clear()
    rcs["rc"] = 0
    handoff.retry_ready_labels(env)   # the comment still does not land: the label waits for it
    assert [step[0] for step in order] == ["post"] and handoff.ready_pending_path(env, "5").exists()
    order.clear()
    landed["ok"] = True
    handoff.retry_ready_labels(env)
    assert [step[0] for step in order] == ["post", "label"]
    assert "Which way?" in order[0][1] and "Options: handoff." in order[0][1]
    assert len(calls) == 1 and not handoff.ready_pending_path(env, "5").exists()


@pytest.mark.parametrize("reason", ["review_comment_missing", "dev_blocked"])   # a category 1 stop and a direct one
def test_a_standalone_hand_off_asks_the_provider_for_the_hand_off_alone_and_keeps_its_record(env, monkeypatch, reason):
    """Only the provider is replaced: detection and advise run, so the offered actions and the kept record are real."""
    order, calls, rcs, hooks = door_setup(monkeypatch, label_rc=1, real_advise=True)
    monkeypatch.setattr(handoff, "_door_scope", lambda *a: ["5"])
    monkeypatch.setattr(handoff, "_door_points", lambda *a: ["security"])   # an open security review point
    handoff.perform(env, reason, kind="pr", number="5", title="t", text="Which way?", hooks=hooks)
    assert calls == [("handoff",)]
    decision, kept_door = handoff.advisor.published(env, reason, "5")
    assert decision.called and decision.action == "handoff" and kept_door == ("PR #5 has an open security review point", ("handoff",))


def test_an_exhausted_category_1_fallback_is_not_consulted(env, monkeypatch):
    order, calls, rcs, hooks = door_setup(monkeypatch)
    result = handoff.perform(env, "review_comment_missing", kind="pr", number="5", title="t", text="x", hooks=hooks,
                             fallback=True)
    assert result.action == handoff.HANDOFF and not result.handed_off and calls == []


def test_a_door_with_a_caller_explanation_posts_it_first_then_the_question_then_labels(env, monkeypatch):
    order, calls, rcs, hooks = door_setup(monkeypatch)
    stop(env, hooks, before_labels=lambda: order.append(("caller comment",)))
    assert [step[0] for step in order] == ["caller comment", "post", "label"]
    assert "Options: handoff." in order[1][1]


def test_a_spent_recovery_consults_once_more_with_handoff_alone(adv):
    adv.replies = [EXTRA, HANDOFF_REPLY]
    advisor.advise(adv.env, "review_limit", 12, "s", ("extra_round",), revalidate=lambda: True)
    again = advisor.advise(adv.env, "review_limit", 12, "s2", ("extra_round",), spent_handoff=True)
    assert again.called and again.action == "handoff" and again.reason == "nothing left to try"
    assert adv.calls[-1]["actions"] == ("handoff",) and len(adv.calls) == 2


def test_a_spent_recovery_at_a_one_way_door_is_consulted_and_refuses(adv):
    adv.replies = [EXTRA, HANDOFF_REPLY]
    advisor.advise(adv.env, "review_limit", 12, "s", ("extra_round",), revalidate=lambda: True)
    again = advisor.advise(adv.env, "review_limit", 12, "s2", ("extra_round",), spent_handoff=True,
                           one_way="PR #1 changes x")
    assert again.called and again.action == "handoff" and "one-way door" in again.failure
    assert adv.calls[-1]["actions"] == ("handoff",)
