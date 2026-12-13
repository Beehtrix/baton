"""The fix step compares a red verify with the pinned base on the review loop's fix round (#748, ADR 0041).

The fixtures of tests/test_fix.py stand in for the worktree, GitHub and the agent runs; the verify
script and the baseline hook are fakes that record the base SHA they were given.
"""

from dataclasses import replace
from pathlib import Path

import pytest

from baton import after_merge, baseline, fix, handoff
from baton.config import GitHubApp
from types import SimpleNamespace
from baton.common import Deferred, PushResult, git
from test_fix_retries import _retry_then_block_in_verify
from test_fix import (  # noqa: F401  (fixtures)
    BODY, PR, advised_fix, advance_main, fix_worktree, grok_plan, move_main, run, _flaky_edits,
)

IDENTITY = ("e2e", "chromium", "e2e/a.spec.ts", "adds a card")
OTHER = ("e2e", "chromium", "e2e/b.spec.ts", "removes a card")
ERROR = {"type": "Error", "message": "expected 1 got 2", "site": "e2e/a.spec.ts:10"}
BASE_ONLY = {IDENTITY: (baseline.PREEXISTING, ERROR)}
BASE_AND_OURS = {IDENTITY: (baseline.PREEXISTING, ERROR), OTHER: (baseline.PASSED, None)}
FLAKY = {IDENTITY: (baseline.FLAKY, None)}
RED = "lint broke\nfull log: /tmp/x"
ENTRY = "- [bug] ["
PLANS = {"claude": {"commit": True}, "grok": grok_plan("## Must fix\n1. adopted\n\nRESULT: fixed")}


@pytest.fixture
def hooked(advised_fix, monkeypatch):
    """A repository with a verify hook; verify.sh records the base it was given, the baseline hook too."""
    init = fix.Runner.__init__

    def with_hook(self, *args, **kwargs):
        init(self, *args, **kwargs)
        self.env = replace(self.env, repo=replace(self.env.repo, verify_hook=Path("/hooks/verify")))
        self.compare_base = self.compare_base or with_hook.compare_base

    with_hook.compare_base = False
    monkeypatch.setattr(fix.Runner, "__init__", with_hook)
    advised_fix.compared, advised_fix.script, advised_fix.complete = [], [BASE_ONLY], True

    def compare(wt, sha, results_text, **_):
        advised_fix.compared.append(sha)
        step = advised_fix.script[min(len(advised_fix.compared), len(advised_fix.script)) - 1]
        return baseline.Comparison(sha=sha, outcomes=dict(step), complete=advised_fix.complete)

    monkeypatch.setattr(fix.baseline, "compare", compare)

    def verifies(*results):
        advised_fix.verify_script(*results)
        script = advised_fix.bin / "verify.sh"
        script.write_text(script.read_text().replace(
            "import json, pathlib, sys\n",
            f"import json, pathlib, sys\nopen('{advised_fix.root}/bases.log', 'a').write(sys.argv[2] + '\\n')\n", 1))

    advised_fix.verifies = verifies
    advised_fix.checked_bases = lambda: (advised_fix.root / "bases.log").read_text().split()
    advised_fix.compare_on = lambda: setattr(with_hook, "compare_base", True)
    return advised_fix


@pytest.fixture
def based(hooked):
    hooked.compare_on()
    return hooked


def repair_runs(run):
    return [call for call in run.agent_calls if "verify-fix" in call[2]]


@pytest.mark.parametrize("fixer", ["claude", "grok"])
def test_a_base_only_failure_continues_without_a_repair_and_files_a_bug_entry(based, fixer):
    based.verifies(RED)
    based.agent(PLANS[fixer])
    assert based.fix(fixer)["rc"] == 0
    assert len(based.agent_calls) == 1 and not repair_runs(based) and based.pushed() and not based.labelled()
    assert based.body().count(ENTRY) == 1 and "e2e/a.spec.ts › adds a card" in based.body()
    assert not any("baton-verify-failed" in comment for comment in based.comments())
    assert based.compared == based.checked_bases()   # the hook and the script saw the one pinned SHA


def exhausted(based, steps, final="pass"):
    """Three red verifies spend the repairs, the advisor grants a retry; STEPS are the comparisons' answers."""
    based.verifies(RED, RED, RED, final)
    based.script[:] = steps
    based.advice[:0] = [{"action": "retry_step", "reason": "flaky local check", "evidence": ["Decision point: fix_verify_failed"]}]
    based.agent({"commit": True}, {"commit": True}, {"commit": True})


def defer_the_retry(monkeypatch):
    """The retry's verify is cut short once by a short block: the next tick resumes it on a new runner."""
    verify, deferred = fix.Runner.verify, []

    def defer_retry(self, *args, **kwargs):
        if kwargs.get("repairs") == 0 and not deferred:
            deferred.append(1)
            raise Deferred("claude", "short block")
        return verify(self, *args, **kwargs)

    monkeypatch.setattr(fix.Runner, "verify", defer_retry)


def test_the_retry_and_the_resumed_verify_check_the_pinned_sha_after_main_moved(based, monkeypatch):
    exhausted(based, [{OTHER: (baseline.PASSED, None)}])
    defer_the_retry(monkeypatch)
    git(based.worktree, "update-ref", "refs/remotes/origin/main", "HEAD")
    pinned = git(based.worktree, "rev-parse", "origin/main")
    assert based.fix()["rc"] == 75
    advance_main(based)
    git(based.worktree, "fetch", "-q", "origin", "main")
    assert git(based.worktree, "rev-parse", "origin/main") != pinned
    assert based.fix()["rc"] == 0 and based.pushed()
    assert set(based.checked_bases()) == {pinned} and set(based.compared) == {pinned}


def test_a_confirmed_entry_survives_a_recovery_and_a_green_resumed_verify_on_a_new_runner(based, monkeypatch):
    exhausted(based, [BASE_AND_OURS])
    defer_the_retry(monkeypatch)
    assert based.fix()["rc"] == 75
    assert ENTRY not in based.body()
    assert based.fix()["rc"] == 0 and based.pushed()
    assert based.body().count(ENTRY) == 1 and "e2e/a.spec.ts › adds a card" in based.body()


def defer_the_first_push(monkeypatch, clock):
    real = fix.push
    monkeypatch.setattr(handoff, "clock", lambda: clock["now"])
    monkeypatch.setattr(fix, "push", lambda *a, **k: PushResult(False, transient=True, detail="connection lost"))
    return lambda: monkeypatch.setattr(fix, "push", real)


def test_a_push_deferred_after_verification_writes_the_saved_entries_once_when_resumed(based, monkeypatch):
    clock = {"now": 1_000}
    based.verifies(RED)
    based.agent({"commit": True})
    restore_push = defer_the_first_push(monkeypatch, clock)
    assert based.fix()["rc"] == 75
    assert not based.pushed() and ENTRY not in based.body()
    restore_push()
    clock["now"] = 1_060
    assert based.fix(feedback="")["rc"] == 0 and based.pushed()
    assert len(based.agent_calls) == 1 and based.body().count(ENTRY) == 1


def test_a_deferred_checks_refresh_keeps_the_entries_when_replayed(based, monkeypatch):
    clock, edits = _flaky_edits(monkeypatch)
    based.verifies(RED)
    based.agent({"commit": True})
    assert based.fix()["rc"] == 75
    assert ENTRY not in based.body()
    saved = handoff.load_retry(fix.session.resolve(), "419", "fix_checks_refresh_failed", str(PR))
    assert saved["continuation"]["intended"].count(ENTRY) == 1
    clock["now"] = 1_060
    assert based.fix()["rc"] == 0
    assert based.body().count(ENTRY) == 1 and len(based.agent_calls) == 1


def test_an_entry_already_in_the_body_is_not_written_again(based):
    based.verifies(RED)
    based.agent({"commit": True})
    based.fake_gh.fail("edit")   # the edit lands, its answer is lost
    assert based.fix()["rc"] == 0
    assert based.body().count(ENTRY) == 1


@pytest.mark.parametrize("stage", ["claude", "grok", "retried", "resumed"])
def test_a_flaky_comparison_on_the_pr_fix_path_hands_off_once_as_main_broken(based, monkeypatch, stage):
    reasons = []
    perform = handoff.perform
    monkeypatch.setattr(handoff, "perform", lambda env, reason, *a, **k: reasons.append(reason) or perform(env, reason, *a, **k))
    based.advice = [{"action": "handoff", "reason": "main is broken", "evidence": ["Decision point: main_broken"]}]
    retrying = stage in ("retried", "resumed")
    if retrying:
        exhausted(based, [{OTHER: (baseline.PASSED, None)}] * 3 + [FLAKY], final="lint broke\nfull log: /tmp/x")
    else:
        based.verifies(RED)
        based.script[:] = [FLAKY]
        based.agent(PLANS[stage])
    if stage == "resumed":
        defer_the_retry(monkeypatch)
        assert based.fix()["rc"] == 75
    rc = based.fix("grok" if stage == "grok" else "claude")["rc"]
    assert rc == 1 and based.labelled() and based.pushed_new
    assert reasons.count("main_broken") == 1 and reasons[-1] == "main_broken"   # a retry grant before it is the recovery's
    assert retrying or reasons == ["main_broken"]
    snapshot, actions = based.advice_calls[-1]
    assert tuple(actions) == ("handoff",) and "Base comparison at origin/main" in snapshot
    assert len(repair_runs(based)) == (2 if retrying else 0)


def progressed_resume(based, monkeypatch, *results, repair=False):
    """A granted retry commits, the verify after it is cut short; the next tick resumes in finish_progressed."""
    based.verifies(*results)
    _retry_then_block_in_verify(based, monkeypatch)
    if repair:
        based.plans.append({"commit": True})   # the repair of our own failure
    assert based.fix()["rc"] == 75


def test_a_flaky_comparison_on_a_progressed_resume_hands_off_once_as_main_broken(based, monkeypatch):
    reasons = []
    perform = handoff.perform
    monkeypatch.setattr(handoff, "perform", lambda env, reason, *a, **k: reasons.append(reason) or perform(env, reason, *a, **k))
    based.script[:] = [FLAKY]
    progressed_resume(based, monkeypatch, RED, RED, RED, RED)
    based.advice[:] = [{"action": "handoff", "reason": "main is broken", "evidence": ["Decision point: main_broken"]}]
    pushed = based.pushed()
    assert based.fix()["rc"] == 1 and based.labelled()
    assert reasons.count("main_broken") == 1 and "fix_verify_failed" not in reasons
    snapshot, actions = based.advice_calls[-1]
    assert tuple(actions) == ("handoff",) and "Base comparison at origin/main" in snapshot
    assert based.pushed() == pushed


def test_a_green_verify_on_a_progressed_resume_writes_the_follow_up_restored_from_the_budget(based, monkeypatch):
    recover = fix.Runner.recover

    def recover_with_a_confirmed_failure(self, *args, **kwargs):
        self.confirmed = baseline.Comparison(sha=getattr(self, "verified_base", ""), outcomes=dict(BASE_AND_OURS))
        return recover(self, *args, **kwargs)

    monkeypatch.setattr(fix.Runner, "recover", recover_with_a_confirmed_failure)
    progressed_resume(based, monkeypatch, "pass")   # the saved budget carries the entry; no red check or comparison runs after it
    assert ENTRY not in based.body()
    monkeypatch.setattr(fix.Runner, "recover", recover)
    assert based.fix()["rc"] == 0 and based.pushed() and not based.labelled()
    assert based.body().count(ENTRY) == 1 and "e2e/a.spec.ts › adds a card" in based.body()


def test_standalone_verify_and_an_unmarked_fix_make_no_baseline_calls(hooked):
    hooked.verifies(RED)
    hooked.agent({"commit": True}, {"commit": True})
    assert hooked.verify()["rc"] == 1
    hooked.agent({"commit": True}, {"commit": True}, {"commit": True})
    hooked.fix()
    assert hooked.compared == [] and len(hooked.checked_bases()) > 1


# --- a later round files the base failures it adds, once its body is on the PR (#982) ------------

BOT = "baton[bot]"
SAVED = ("419", "fix_checks_refresh_failed", str(PR))


def filed(run):
    """Titles of the issues the runner created, in order."""
    return [c["title"] for c in run.fake_gh.created()]


def filing_comments(run):
    return [c for c in run.comments() if c.startswith(after_merge.FILED_BUGS_MARKER)]


def saved_continuation():
    return handoff.load_retry(fix.session.resolve(), *SAVED)


class Crash(BaseException):
    """Stands in for a runner killed between the landing and the filing."""


def test_a_fresh_landing_files_the_new_entry_once_and_the_pr_names_its_number(based):
    based.verifies(RED)
    based.agent({"commit": True})
    assert based.fix()["rc"] == 0
    assert len(filed(based)) == 1
    [comment] = filing_comments(based)
    assert "- #900 " in comment and "e2e/a.spec.ts › adds a card" in comment


def test_a_resumed_landing_with_filing_pending_files_the_entry_once(based, monkeypatch):
    based.verifies(RED)
    based.agent({"commit": True})
    real = after_merge.file_pr_bugs

    def crash(*args):
        raise Crash

    monkeypatch.setattr(fix.after_merge, "file_pr_bugs", crash)
    with pytest.raises(Crash):
        based.fix()
    assert ENTRY in based.body() and filed(based) == []
    assert saved_continuation()["phase"] == "landed"
    monkeypatch.setattr(fix.after_merge, "file_pr_bugs", real)
    assert based.fix()["rc"] == 0
    assert len(filed(based)) == 1 and len(filing_comments(based)) == 1
    assert saved_continuation() is None


@pytest.mark.parametrize("shape", ["numbered", "legacy"])
def test_an_entry_already_recorded_is_not_filed_again(based, shape):
    based.verifies(RED)
    based.agent({"commit": True}, {"commit": True})
    assert based.fix()["rc"] == 0 and len(filed(based)) == 1
    record = after_merge.filed_bugs_path(str(PR))
    if shape == "legacy":
        record.write_text("".join(line.split("\t")[0] + "\n" for line in record.read_text().splitlines()))
    based.fake_gh.set(body=BODY)   # the entry leaves the body; the next round adds it back
    assert ENTRY not in based.body()
    assert based.fix()["rc"] == 0 and ENTRY in based.body()
    assert len(filed(based)) == 1


def with_github_app(monkeypatch, app):
    real = after_merge.session

    def resolve(value=None):
        current = real.resolve(value)
        return replace(current, config=replace(current.config, github_app=app))

    monkeypatch.setattr(after_merge, "session", SimpleNamespace(resolve=resolve))


def test_a_number_the_bot_already_posted_is_not_posted_again(based, monkeypatch):
    with_github_app(monkeypatch, GitHubApp(app_id=1, key_file=Path("/k.pem"), bot_login=BOT))
    based.fake_gh.set(comments=[{"user": {"login": BOT}, "body": f"{after_merge.FILED_BUGS_MARKER}\n- #900 earlier"}])
    based.verifies(RED)
    based.agent({"commit": True})
    assert based.fix()["rc"] == 0
    assert len(filed(based)) == 1 and filing_comments(based) == []


@pytest.mark.parametrize("app", [True, False])
def test_an_untrusted_or_authorless_marker_comment_does_not_suppress_posting(based, monkeypatch, app):
    with_github_app(monkeypatch, GitHubApp(app_id=1, key_file=Path("/k.pem"), bot_login=BOT) if app else None)
    marked = f"{after_merge.FILED_BUGS_MARKER}\n- #900 earlier"
    rows = [{"user": {"login": "stranger"}, "body": marked}, {"user": None, "body": marked}]
    if not app:
        rows.append({"user": {"login": BOT}, "body": marked})
    based.fake_gh.set(comments=rows)
    based.verifies(RED)
    based.agent({"commit": True})
    assert based.fix()["rc"] == 0
    assert len(filed(based)) == 1 and len(filing_comments(based)) == 1


def test_a_refused_body_write_makes_no_filing_call(based, monkeypatch):
    calls = []
    monkeypatch.setattr(fix.after_merge, "file_pr_bugs", lambda *a: calls.append(a))
    based.fake_gh.set(body="Closes #419\n\n## What changed\nOld.\n\n## Checks to verify\nnone\n", headRefName="cursor/issue-419")
    based.verifies(RED)
    based.agent({"file": "## Must fix\n1. adopted\n\n## Checks to verify\nRefs #419\n\nRESULT: fixed\n"})
    assert based.fix()["rc"] == 0
    assert "Refs #419" not in based.body() and calls == []


def test_a_failed_filing_is_logged_and_the_continuation_still_settles(based, monkeypatch):
    def boom(*args):
        raise RuntimeError("gh down")

    monkeypatch.setattr(fix.after_merge, "file_pr_bugs", boom)
    based.verifies(RED)
    based.agent({"commit": True})
    assert based.fix()["rc"] == 0
    assert any(f"PR #{PR}: filing side bugs failed: gh down" in line for line in based.runner_log())
    assert saved_continuation() is None


# --- a main_broken stop names the base-failure issues it filed (#983) ---------------------------

BOTH = {IDENTITY: (baseline.PREEXISTING, ERROR), OTHER: (baseline.PREEXISTING, ERROR)}
A_TITLE, B_TITLE = "e2e/a.spec.ts › adds a card", "e2e/b.spec.ts › removes a card"


def stopped_texts(based, monkeypatch):
    """The text of each handoff the runner performs, by reason."""
    texts = {}
    perform = handoff.perform

    def record(env, reason, *args, **kwargs):
        texts[reason] = kwargs["text"]
        return perform(env, reason, *args, **kwargs)

    monkeypatch.setattr(handoff, "perform", record)
    based.advice = [{"action": "handoff", "reason": "main is broken", "evidence": ["Decision point: main_broken"]}]
    return texts


def broken_stop(based, monkeypatch, steps, complete=False):
    based.complete = complete
    based.verifies(RED)
    based.script[:] = steps
    based.agent({"commit": True})
    texts = stopped_texts(based, monkeypatch)
    assert based.fix()["rc"] == 1 and based.labelled()
    return texts


def test_an_incomplete_check_stop_files_the_confirmed_key_and_names_its_number(based, monkeypatch):
    texts = broken_stop(based, monkeypatch, [BASE_ONLY])
    assert list(texts) == ["main_broken"]
    assert "Base comparison at origin/main" in texts["main_broken"]
    assert f"- {A_TITLE}" in texts["main_broken"] and "#900" in texts["main_broken"]
    assert len(filed(based)) == 1 and ENTRY not in based.body()


def test_two_confirmed_keys_are_both_named(based, monkeypatch):
    texts = broken_stop(based, monkeypatch, [BOTH])["main_broken"]
    assert len(filed(based)) == 2 and "#900" in texts and "#901" in texts and "no confirmed issue number" not in texts


@pytest.mark.parametrize("second", ["none", "raises"])
def test_a_failed_second_filing_names_the_first_and_states_the_second_without_a_number(based, monkeypatch, second):
    real, calls, logged = after_merge.file_bug, [], []

    def second_fails(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return real(*args, **kwargs)
        if second == "raises":
            raise RuntimeError("gh down")
        return None

    monkeypatch.setattr(after_merge, "file_bug", second_fails)
    if second == "raises":
        monkeypatch.setattr(after_merge, "log", logged.append)
    text = broken_stop(based, monkeypatch, [BOTH])["main_broken"]
    assert f"{A_TITLE} [chromium] (e2e) fails on main: #900" in text
    assert f"{B_TITLE} [chromium] (e2e) fails on main: no confirmed issue number" in text
    if second == "raises":
        assert any("filing the base failures failed: gh down" in line for line in logged)


def test_every_failed_filing_keeps_the_evidence_and_states_no_confirmed_number(based, monkeypatch):
    based.fake_gh.fail("issue-create")
    text = broken_stop(based, monkeypatch, [BOTH])["main_broken"]
    assert "Base comparison at origin/main" in text and "#900" not in text
    assert text.count("no confirmed issue number") == 2 and filed(based) == []


def test_a_flaky_only_stop_files_nothing_and_says_there_is_no_confirmed_number(based, monkeypatch):
    text = broken_stop(based, monkeypatch, [FLAKY], complete=True)["main_broken"]
    assert "No base-failure issue was filed: no confirmed issue number." in text and filed(based) == []
