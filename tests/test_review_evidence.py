"""A review handoff shows the failed run's vendor, exit code and (to the owner's Telegram only) log tail (#920)."""

import json
from dataclasses import replace
import urllib.parse
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from baton import advisor, handoff, notify, review, session
from test_review import PR, _watch, advised, loop  # noqa: F401  (fixtures)
from test_review_limit import handoff_bodies
from test_review_handoffs import fail_pre_review_read, only_history, only_view

PRIVATE = "private worker line 7731"
TOKEN = "ghp_" + "a1B2" * 9
RETRY = {"action": "retry_step", "reason": "transient", "evidence": ["Decision point: review_run_failed"]}


def why_of(body):
    return body.split("\n\n")[1]


def attach_log(monkeypatch, path):
    real = review.dispatch.dispatch
    monkeypatch.setattr(review.dispatch, "dispatch", lambda *a, **k: {**real(*a, **k), "log": str(path)})


def write_log(loop, name="run.jsonl"):
    path = Path(loop.env["LOGS"], name)
    state = loop.env["STATE"]
    lines = [f"early line {n}" for n in range(7)] + [PRIVATE, f"token {TOKEN}", f"wrote {state}/x.json", "",
                                                       "Cannot use this model: grok-4.7-medium"]
    path.write_text("\n".join(lines) + "\n")
    return path


def failed(rc, log, detail=PRIVATE):
    return f"RESULT: failed claude failure rc={rc}: {detail} (log {log})"


def test_a_failed_run_hands_off_with_the_runner_evidence_and_the_log_tail_only_in_the_notification(advised, monkeypatch):
    seen = _watch(monkeypatch)
    log = write_log(advised)
    attach_log(monkeypatch, log)
    advised.reviews[:] = [failed(2, log)]
    advised.advice = [{"action": "handoff", "reason": f"the worker said {PRIVATE}",
                       "evidence": ["Decision point: review_run_failed"]}]
    assert advised.run(fixer="grok", reviewer="claude") == 0
    [body] = handoff_bodies(advised)
    why = why_of(body)
    assert "The review run failed." in why and "claude" in why and "2" in why and "chose handoff" in body
    for secret in (PRIVATE, "the worker said", "Cannot use this model", TOKEN, advised.env["STATE"], str(log)):
        assert secret not in body
    [(title, text)] = seen["notices"]
    assert "chose handoff" in text and "the worker said" not in text and "claude" in text
    assert text.count(PRIVATE) == 1 and "Cannot use this model: grok-4.7-medium" in text
    assert TOKEN not in text and "[redacted]" in text and advised.env["STATE"] not in text
    assert "[runner path]/x.json" in text and "early line 0" not in text and "early line 1" in text
    assert str(log) not in text


@pytest.mark.parametrize("outcome, code, log_missing", [
    ("RESULT: failed claude refused", "unavailable", True),
    (None, "1", True),
])
def test_partial_evidence_never_blocks_the_handoff(loop, monkeypatch, outcome, code, log_missing):
    seen = _watch(monkeypatch)
    missing = Path(loop.env["LOGS"], "nowhere.jsonl")
    if outcome is None:
        attach_log(monkeypatch, missing)
        outcome = failed(1, missing)
    loop.reviews[:] = [outcome]
    assert loop.run(fixer="grok", reviewer="claude") == 0
    why = why_of(handoff_bodies(loop)[0])
    assert f"Run exit code: {code}" in why and "Run log: unavailable" in why
    assert seen["notices"][0][1].endswith("unavailable")


def test_an_invalid_pr_payload_is_never_presented_as_a_failed_gh_command(loop, monkeypatch):
    fail_pre_review_read(monkeypatch, lambda r: CompletedProcess(r.args, 0, "{not json", ""))
    loop.reviews[:] = ["pass"]
    assert loop.run() == 0
    why = why_of(handoff_bodies(loop)[0])
    assert "invalid" in why and "gh exited" not in why


STDERR = "first line\n" + "HTTP 503 unavailable " + "xq7 " * 60 + "y" * 2000 + "FINAL-END-OF-STDERR"


def outage(monkeypatch, match, stderr=STDERR):
    clock = {"now": 1_000}
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(review.pr_helpers, "sleep", lambda *_: None)
    monkeypatch.setattr(advisor, "secret_values", lambda env: {"xq7"})
    call = review.pr_helpers.call
    monkeypatch.setattr(review.pr_helpers, "call", lambda *a, **k: (
        CompletedProcess(a, 1, "", stderr) if match(a) else call(*a, **k)))
    return clock


def deferred_read_after_a_failed_run(advised, monkeypatch, match):
    seen = _watch(monkeypatch)
    log = write_log(advised)
    attach_log(monkeypatch, log)
    clock = outage(monkeypatch, lambda args: bool(advised.agents) and match(args))   # after the first run
    advised.reviews[:] = [failed(2, log)]
    advised.advice = [RETRY]
    assert advised.run(fixer="grok", reviewer="claude") == 75
    clock["now"] = 1_060
    assert advised.run(fixer="grok", reviewer="claude") == 75
    clock["now"] = 1_360
    assert advised.run(fixer="grok", reviewer="claude") == 0
    return seen


def test_a_deferred_pr_read_hands_off_with_the_first_runs_evidence_and_the_gh_failure(advised, monkeypatch):
    seen = deferred_read_after_a_failed_run(advised, monkeypatch, only_view)
    [body] = handoff_bodies(advised)
    why = why_of(body)
    assert len(why) <= handoff.COMMENT_CAP
    assert "claude" in why and "Run exit code: 2" in why and "gh exited 1" in why
    assert why.endswith("FINAL-END-OF-STDERR") and "…" in why
    assert "xq7" not in body and PRIVATE not in body and TOKEN not in body
    [(title, text)] = seen["notices"]
    assert "Run exit code: 2" in text and "gh exited 1" in text and PRIVATE in text and TOKEN not in text


def test_a_failing_history_read_reaches_the_notification_when_no_comment_can_be_posted(advised, monkeypatch):
    seen = deferred_read_after_a_failed_run(advised, monkeypatch, only_history)
    assert not handoff_bodies(advised)
    [(title, text)] = seen["notices"]
    assert "Run exit code: 2" in text and "gh exited 1" in text and "FINAL-END-OF-STDERR" in text


def test_a_failing_feedback_history_read_still_posts_the_comment_when_the_posting_read_succeeds(advised, monkeypatch):
    reading = {"feedback": False}
    real = review.read_feedback_history

    def read_feedback(*args, **kwargs):
        reading["feedback"] = True
        try:
            return real(*args, **kwargs)
        finally:
            reading["feedback"] = False

    monkeypatch.setattr(review, "read_feedback_history", read_feedback)
    # Only the issue-comments read inside read_feedback_history fails; `pr view` and the posting read succeed.
    deferred_read_after_a_failed_run(advised, monkeypatch, lambda args: reading["feedback"] and only_history(args))
    [body] = handoff_bodies(advised)
    why = why_of(body)
    assert "claude" in why and "Run exit code: 2" in why and "gh exited 1" in why
    assert why.endswith("FINAL-END-OF-STDERR")


def test_a_recovery_sentence_stays_the_lead_of_the_handoff_with_the_saved_run_evidence(advised, monkeypatch):
    _watch(monkeypatch)
    log = write_log(advised)
    attach_log(monkeypatch, log)
    advised.reviews[:] = [failed(2, log)]
    sentence = "Saved recovery inputs changed or could not be read."
    monkeypatch.setattr(review.task_recovery, "request", lambda *a, **k: a[9](text=sentence) and None)
    assert advised.run(fixer="grok", reviewer="claude") == 0
    [body] = handoff_bodies(advised)
    why = why_of(body)
    assert sentence in why and "Run exit code: 2" in why and "claude" in why
    assert "The review run failed." not in why and PRIVATE not in body


def failed_run_then(advised, monkeypatch, reason, advice_after):
    """A failed review run, then a retry that dies in the step of REASON; returns the handoff body."""
    _watch(monkeypatch)
    log = write_log(advised)
    attach_log(monkeypatch, log)
    advised.reviews[:] = [failed(2, log)]
    advised.advice = [RETRY, {"action": "handoff", "reason": "x", "evidence": [advice_after]}]
    real_seed, real_context = review.Review.seed, review.Review.review_context_text
    monkeypatch.setattr(review.Review, "seed", lambda self: real_seed(self) if not advised.agents or reason != "seed" else False)
    monkeypatch.setattr(review.Review, "review_context_text",
                        lambda self, data: None if advised.agents and reason == "adr" else real_context(self, data))
    assert advised.run(fixer="grok", reviewer="claude") == 0
    return handoff_bodies(advised)


@pytest.mark.parametrize("step, reason", [("seed", "review_author_state_failed"), ("adr", "review_adr_tracking_failed")])
def test_a_retry_that_dies_after_a_failed_run_hands_off_with_the_saved_evidence(advised, monkeypatch, step, reason):
    [body] = failed_run_then(advised, monkeypatch, step, f"Decision point: {reason}")
    why = why_of(body)
    assert reason in body and "claude" in why and "Run exit code: 2" in why
    assert "The review run failed." not in why and PRIVATE not in body


def test_a_saved_grant_that_cannot_be_revalidated_hands_off_with_the_saved_evidence(advised, monkeypatch):
    seen = _watch(monkeypatch)
    log = write_log(advised)
    attach_log(monkeypatch, log)
    advised.reviews[:] = [failed(2, log), "defer"]
    advised.advice = [RETRY]
    with pytest.raises(review.Deferred):   # the tick turns this into exit 75
        advised.run(fixer="grok", reviewer="claude")
    assert Path(advised.env["STATE"], f"review-failure-{PR}.json").exists()
    monkeypatch.setattr(review.task_recovery, "worker_fingerprint", lambda *a, **k: None)
    assert advised.run(fixer="grok", reviewer="claude") == 0
    [body] = handoff_bodies(advised)
    assert "review_run_failed" in body and "Run exit code: 2" in why_of(body) and "claude" in why_of(body)
    assert PRIVATE not in body
    [(title, text)] = seen["notices"]
    assert "Run exit code: 2" in text and text.count(PRIVATE) == 1
    assert not Path(advised.env["STATE"], f"review-failure-{PR}.json").exists()


def test_an_unreadable_retry_record_hands_off_without_an_earlier_reads_evidence(advised, monkeypatch):
    _watch(monkeypatch)
    log = write_log(advised)
    attach_log(monkeypatch, log)
    advised.reviews[:] = [failed(2, log)]
    advised.advice = [RETRY]
    real = review.owner_handoff.load_retry

    def load_retry(env, episode, reason, item=""):
        if advised.agents and reason == "review_comment_missing":   # the advisor's retry, after a good first read
            raise review.owner_handoff.RetryUnreadable("unreadable")
        return real(env, episode, reason, item)

    monkeypatch.setattr(review.owner_handoff, "load_retry", load_retry)
    assert advised.run(fixer="grok", reviewer="claude") == 0
    [body] = handoff_bodies(advised)
    assert "review_pr_read_failed" in body and "invalid" not in body and "gh exited" not in body


def test_a_failure_file_of_another_head_is_ignored(loop, monkeypatch):
    _watch(monkeypatch)
    path = Path(loop.env["STATE"], f"review-failure-{PR}.json")
    record = {"pr": str(PR), "round": "1", "head": "0" * 40, "vendor": "codex", "rc": "9", "log": ""}
    path.write_text(json.dumps(record))
    fail_pre_review_read(monkeypatch, lambda r: CompletedProcess(r.args, 1, "", "HTTP 401 bad credentials"))
    loop.reviews[:] = ["pass"]
    assert loop.run() == 0
    assert "codex" not in handoff_bodies(loop)[0]


# --- the sizes, through the handoff entry ---------------------------------------------------------

class Hooks:
    def task(self, *args):
        pass


@pytest.fixture
def sizing(tmp_path, monkeypatch):
    for name in ("state", "ctx", "logs"):
        (tmp_path / name).mkdir()
    env = session.resolve({"STATE": str(tmp_path / "state"), "LOGS": str(tmp_path / "logs"),
                           "CTX": str(tmp_path / "ctx"), "GH_REPO": "owner/app", "OWNER": "owner"})
    out = SimpleNamespace(env=env, comments=[], sent=[])
    monkeypatch.setattr(handoff, "post_body", lambda env, number, body, **k: out.comments.append(body) or True)
    monkeypatch.setattr(handoff, "_owner_action", lambda *a: "act")
    monkeypatch.setattr(handoff, "label_ready", lambda *a, **k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(notify, "label", lambda env=None: "[owner/app]")
    monkeypatch.setattr(notify, "log", lambda *a, **k: None)
    monkeypatch.setattr(notify, "configured", lambda **k: True)
    monkeypatch.setattr(notify, "telegram", lambda method, build, *a, **k: out.sent.append(
        urllib.parse.parse_qs(build("1", [])[0].decode())["text"][0]) or True)
    return out


def units(text):
    return len(text.encode("utf-16-le")) // 2


def hand_off(sizing, monkeypatch, evidence, facts="", reason="R" * 3000):
    decision = advisor.Decision("handoff", reason, advised="handoff", called=True, facts=facts)
    monkeypatch.setattr(handoff.advisor, "saved_attempt", lambda *a, **k: decision)
    sizing.comments.clear()
    sizing.sent.clear()
    handoff.perform(sizing.env, "review_run_failed", kind="pr", number="1", title="PR #1 review failed (claude)",
                    text="unused", hooks=Hooks(), evidence=evidence)
    return sizing.sent[0]


def facts_for_space(sizing, monkeypatch, evidence, space):
    """The facts length that leaves SPACE units after the body and the tail's separator."""
    base = units(hand_off(sizing, monkeypatch, replace(evidence, tail=""), facts="F"))
    return "F" * (1 + 4096 - 1 - space - base)


def test_the_comment_why_text_fits_its_cap_keeps_both_exit_codes_and_the_end_of_the_stderr(sizing, monkeypatch):
    monkeypatch.setattr(advisor, "secret_values", lambda env: {"xq7"})
    lead = "The review run failed. Reviewer: claude. Run exit code: 2. gh exited 1:"
    hand_off(sizing, monkeypatch, handoff.Evidence(lead, "xq7 " * 300 + "z" * 3000 + "THE-END"))
    why = why_of(sizing.comments[0])
    assert len(why) <= handoff.COMMENT_CAP and "Run exit code: 2" in why and "gh exited 1" in why
    assert why.endswith("THE-END") and "…" in why and "xq7" not in why
    assert "R" * 50 not in sizing.comments[0] and "chose handoff" in sizing.comments[0]


def test_the_log_tail_goes_last_whole_when_it_fits_and_cut_from_its_front_otherwise(sizing, monkeypatch):
    tail = "\n".join(f"line {n} " + "t" * 300 for n in range(9)) + "\nfinal line"
    evidence = handoff.Evidence("lead", "", tail)
    long_facts = facts_for_space(sizing, monkeypatch, evidence, 900)
    text = hand_off(sizing, monkeypatch, evidence, facts=long_facts)        # (a) the last lines exceed the room
    cut = text.rsplit("\n…", 1)[1]
    assert units(text) <= 4096 and len(cut) < 2000 and text.endswith("\nfinal line") and "line 0" not in text
    short = handoff.Evidence("lead", "", "one\ntwo")
    assert hand_off(sizing, monkeypatch, short).endswith("\none\ntwo")      # fits whole: unchanged


def test_the_log_tail_is_capped_at_2000_units_even_when_the_room_allows_more(sizing, monkeypatch):   # (a)
    tail = "\n".join(f"line {n} " + "t" * 300 for n in range(9)) + "\nfinal line"
    text = hand_off(sizing, monkeypatch, handoff.Evidence("lead", "", tail), reason="short")
    sent = "…" + text.rsplit("\n…", 1)[1]
    assert units(tail) > 2000
    assert units(sent) <= 2000 and sent.startswith("…") and sent.endswith("\nfinal line") and "line 0" not in sent


def test_a_final_log_line_longer_than_the_room_keeps_its_last_characters(sizing, monkeypatch):   # (b)
    evidence = handoff.Evidence("lead", "", "short\n" + "a" * 6000 + "LAST")
    text = hand_off(sizing, monkeypatch, evidence, facts=facts_for_space(sizing, monkeypatch, evidence, 900))
    assert units(text) == 4096 and text.endswith("aLAST") and "\n…aa" in text and "short" not in text


def test_a_tiny_room_gets_a_tail_suffix_and_a_tinier_one_gets_nothing(sizing, monkeypatch):   # (c), (d)
    evidence = handoff.Evidence("lead", "", "first\nsecond line END")
    text = hand_off(sizing, monkeypatch, evidence, facts=facts_for_space(sizing, monkeypatch, evidence, 10))
    assert units(text) == 4096 and text.endswith("\n…" + "second line END"[-9:])
    assert "omitted" not in text
    text = hand_off(sizing, monkeypatch, evidence, facts=facts_for_space(sizing, monkeypatch, evidence, 1))
    assert units(text) <= 4096 and "…" not in text and "omitted" not in text and "END" not in text
