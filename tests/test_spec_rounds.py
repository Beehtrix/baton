"""The spec step: later review rounds.

Split from tests/test_spec.py (#897); the shared fixtures and helpers stay there.
"""

import gzip
import json
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
import time

import pytest

from conftest import runner_log_files
from baton import quota, runner_log as runner_logs, session, spec
from baton.config import load
from baton.common import Deferred
from baton.dispatch import dispatch
from baton.session import resolve as resolve_session
from test_spec import ACCEPT, CHANGES_REPLY, N, loop, refused, runner_log, spec_handoffs  # noqa: F401  (fixtures)


# --- later review rounds ------------------------------------------------------------------

def test_followup_models_apply_from_round_two():
    from baton import dispatch as dispatching
    env = session.create(load(Path(__file__).resolve().parents[1] / "config.example.toml"))
    pick_model = lambda vendor, **rt: dispatching.configure(vendor, "spec_review", env.with_runtime(**rt))[0]
    assert pick_model("claude") == "opus"
    assert pick_model("claude", spec_followup=True) == "sonnet"
    assert pick_model("codex", spec_followup=True) == "gpt-6.2-sol"
    assert dispatching.configure("claude", "review", env.with_runtime(spec_followup=True))[0] == "opus"


def test_a_followup_review_is_cheaper_unless_codex_must_differ_from_its_own_reviser(loop):
    s = spec.Spec(loop.env, spec.telemetry.from_env(loop.env, issue=N), N)
    assert s.followup(1, "claude", "codex") is False
    assert s.followup(2, "claude", "codex") is True
    assert s.followup(2, "codex", "claude") is True
    assert s.followup(2, "codex", "codex") is False   # the same model would fail the different-model rule


def test_a_claude_revision_of_claudes_first_review_uses_the_other_model(loop):
    from baton import dispatch as dispatching
    env = session.create(load(Path(__file__).resolve().parents[1] / "config.example.toml"))
    assert dispatching.configure("claude", "spec", env)[0] == "opus"
    assert dispatching.configure("claude", "spec", env.with_runtime(spec_followup=True))[0] == "sonnet"
    assert dispatching.configure("codex", "spec", env.with_runtime(spec_followup=True))[0] == "gpt-6.2-sol"
    s = spec.Spec(loop.env, spec.telemetry.from_env(loop.env, issue=N), N)
    assert s.reviser_followup(1, "claude", "claude") is True
    assert s.reviser_followup(2, "claude", "claude") is False   # that reviewer already ran the followup model
    assert s.reviser_followup(1, "claude", "codex") is False
    assert s.reviser_followup(1, "codex", "claude") is False
    note = s.mode_note("Revision", "claude", "claude", "sonnet", "opus")
    assert note.startswith("Revision mode: same-vendor-different-model (claude")


def live_spec(loop, monkeypatch, source):
    env = session.resolve(loop.env)
    path = Path(loop.env["CTX"], "routes.toml")
    path.write_text(source)
    env.config = replace(env.config, models=load(path).models)
    monkeypatch.setattr(session, "resolve", resolve_session)
    monkeypatch.setattr(session, "_active", ContextVar("test_session", default=env))
    monkeypatch.setattr(spec.dispatch, "dispatch", dispatch)
    loop.path("spec-owner-body").write_text(loop.gh.body)
    # Mid-loop rounds: the issue is already claimed (no ready-for-human pause).
    loop.gh.labels = {"needs-triage", "agent-wip"}
    s = spec.Spec(env, spec.telemetry.from_env(env, issue=N), N)
    assert s.worktree()
    return s, path


def test_same_vendor_denial_retry_publishes_only_the_verified_attempt(loop, monkeypatch):
    from baton import claude_cli

    s, context = live_spec(loop, monkeypatch, session.resolve(loop.env).config.source.read_text())
    for vendor in ("codex", "grok"):
        Path(s.env.config.paths.state, f"{vendor}-cooldown-until").write_text(str(int(time.time()) + 86400))
    attempts = iter([
        ("claude-opus-4-8", CHANGES_REPLY, 0),
        ("claude-opus-4-8", "RESULT: failed Bash is denied", 1),
        ("claude-sonnet-4-6", "SPEC: revised", 0),
    ])

    def cli(args, log, minutes, child, **kwargs):
        model, outcome, rc = next(attempts)
        result = {"type": "result", "result": outcome}
        if rc:
            Path(loop.env["STATE"], "scratch", f"spec-{N}-1.body").write_text("Goal\nUnverified revision\n")
            result["permission_denials"] = [{"tool_name": "Bash", "tool_input": {"command": "wc -l /ctx/issue.md"}}]
        if outcome == "SPEC: revised":
            Path(loop.env["STATE"], "scratch", f"spec-{N}-1.comment").write_text("Verified reply")
        message = {"type": "assistant", "parent_tool_use_id": None, "message": {"model": model}}
        log.write_text("\n".join(map(json.dumps, [message, result])))
        return rc

    monkeypatch.setattr(claude_cli, "run_cli", cli)
    assert s.review_round(1, 6, context, s.issue_payload()) == "changes"
    original_body = loop.gh.body
    assert s.revise_round(1, context, s.issue_payload()) == "revised"
    reply, = loop.gh.posted("<!-- baton-spec-reply")
    assert reply.endswith("Verified reply")
    assert loop.gh.body == original_body
    assert spec.last_model(s.env, N, "reply", 1, "claude") == "claude-sonnet-4-6"


@pytest.mark.parametrize("round,scenario", [
    (1, "distinct"), (2, "distinct"), (1, "shared"), (1, "inherited"),
    (1, "fallback"), (1, "unknown"), (1, "ambiguous"), (1, "short block"), (1, "unknown review"),
    (1, "weekly quota"), (1, "five-hour quota"), (1, "fallback snapshot"),
])
def test_claude_spec_revision_verifies_main_session_models(loop, monkeypatch, spec_handoffs, round, scenario):
    from baton import claude_cli

    source = session.resolve(loop.env).config.source.read_text()
    if scenario == "shared":
        source = source.replace('[models.routes.spec_followup]\nclaude = { model = "claude_fast", effort = "low" }',
                                '[models.routes.spec_followup]\nclaude = { model = "claude_strong" }')
    if scenario == "inherited":
        source = source.replace('[models.routes.spec_followup]\nclaude = { model = "claude_fast", effort = "low" }',
                                '[models.routes.spec_followup]')
    s, path = live_spec(loop, monkeypatch, source)
    env = s.env
    for vendor in ("codex", "grok"):
        Path(env.config.paths.state, f"{vendor}-cooldown-until").write_text(str(int(time.time()) + 86400))
    calls = []
    opus, sonnet = "claude-opus-4-8", "claude-sonnet-4-6"
    review_model = sonnet if round == 2 else opus
    revision_model = opus if round == 2 else sonnet

    def cli(args, log, minutes, child, **kwargs):
        calls.append(args[args.index("--model") + 1])
        assert args[args.index("--fallback-model") + 1] == {"opus": "sonnet", "sonnet": "opus"}[calls[-1]]
        review = len(calls) == 1
        model = review_model if review or scenario == "fallback" else revision_model
        if not review and scenario == "fallback snapshot":
            model = review_model + "-20261101"
        message = {"type": "assistant", "parent_tool_use_id": None, "message": {"model": model}}
        events = [{"type": "system", "subtype": "init", "model": review_model if review else revision_model},
                  {**message, "parent_tool_use_id": "tool", "message": {"model": "claude-haiku-4-5"}}]
        if scenario != ("unknown review" if review else "unknown"):
            events.append(message)
        if not review and scenario == "ambiguous":
            events.append({**message, "message": {"model": review_model}})
        if not review:
            Path(loop.env["STATE"], "scratch", f"spec-{N}-{round}.body").write_text("Goal\nRevised step\n")
            Path(loop.env["STATE"], "scratch", f"spec-{N}-{round}.comment").write_text("done")
        events.append({"type": "result", "result": CHANGES_REPLY if review else "SPEC: revised",
                       "modelUsage": {model: {}, "claude-haiku-4-5": {}}})
        log.write_text("\n".join(map(json.dumps, events)))
        return 0

    monkeypatch.setattr(claude_cli, "run_cli", cli)
    assert s.review_round(round, 6, path, s.issue_payload()) == "changes"
    assert spec.last_model(env, N, "review", round) == ("unknown" if scenario == "unknown review" else review_model)
    if scenario == "short block":
        Path(env.config.paths.state, "codex-cooldown-until").write_text(str(int(time.time()) + 60))
    if scenario in ("weekly quota", "five-hour quota"):
        Path(env.config.paths.state, "codex-cooldown-until").unlink()
        now = int(time.time())
        Path(env.config.paths.state, "quota-codex.json").write_text(json.dumps({
            "observed_at": now,
            "windows": {"seven_day": {"used": 0.99 if scenario == "weekly quota" else 0.1, "resets_at": now + 302400,
                                      "observed_at": now},
                        "five_hour": {"used": 0.99, "resets_at": now + 3600, "observed_at": now}}}))
    if scenario in ("short block", "five-hour quota"):
        with pytest.raises(Deferred, match="waiting for codex"):
            s.revise_round(round, path, s.issue_payload())
        assert calls == ["opus"]
        assert not loop.gh.posted("<!-- baton-spec-reply")
        assert loop.gh.body == "Goal\nOld step\n"
    else:
        assert s.revise_round(round, path, s.issue_payload()) == "revised"
        assert calls == (["sonnet", "opus"] if round == 2 else ["opus", "sonnet"])
        [reply] = loop.gh.posted("<!-- baton-spec-reply")
        degraded = ("fallback", "fallback snapshot", "unknown", "ambiguous", "unknown review")
        assert ("same-model-fresh-context" if scenario in degraded else "same-vendor-different-model") in reply
        assert loop.gh.content == "Goal\nRevised step\n"
    spec_handoffs(None)


def test_the_model_of_a_round_comes_from_its_retry_not_from_a_failed_first_run(loop):
    """#323: agy ends a denied run rc=0; the review that counted ran as -retry1 on Claude."""
    runner_log(loop, [
        f"start issue-{N}-spec-1 (agy spec_review, gemini-4-argon-high) in /wt (log /l)",
        f"end issue-{N}-spec-1 rc=0 RESULT: failed Agy actions denied by the allowlist (1) model=gemini-4-argon-high",
        f"start issue-{N}-spec-1-retry1 (claude spec_review, fable) in /wt (log /l)",
        f"end issue-{N}-spec-1-retry1 rc=0 claude_model=claude-fable-5-2 SPEC: changes",
        f"start issue-{N}-spec-1-retry2 (claude spec_review, opus) in /wt (log /l)",
        f"end issue-{N}-spec-1-retry2 rc=0 claude_model=claude-opus-5-5 RESULT: failed denied",
        f"start issue-{N}-spec-reply-1-retry2-rerun (claude spec, sonnet) in /wt (log /l)",
        f"end issue-{N}-spec-reply-1-retry2-rerun rc=0 claude_model=claude-sonnet-5-5 SPEC: revised",
        f"end issue-{N}-spec-10 rc=0 claude_model=round-ten SPEC: changes",
        f"end issue-{N}-spec-reply-10 rc=0 claude_model=reply-ten SPEC: revised",
        f"end issue-{N}-spec-1-retry1-other rc=0 claude_model=not-this-round SPEC: changes",
    ])
    assert spec.last_model(loop.env, N, "review", 1, "claude") == "claude-fable-5-2"
    assert spec.last_model(loop.env, N, "review", 1) == "claude-fable-5-2"
    assert spec.last_model(loop.env, N, "reply", 1, "claude") == "claude-sonnet-5-5"


def daily_log(loop, day, lines, packed=False):
    """Lines of one local day in runner-DAY.log, or gzipped to runner-DAY.log.gz."""
    text = "".join(f"{line}\n" for line in lines).encode()
    path = Path(loop.env["LOGS"], f"runner-{day}.log" + (".gz" if packed else ""))
    path.write_bytes(gzip.compress(text) if packed else text)


def test_the_model_comes_from_the_latest_run_across_the_legacy_and_daily_logs(loop):
    """#599: a start in one day ends in the next, a gzip day is read, and a legacy end later than a
    daily end wins by its timestamp, not by which file it is in."""
    pre = "[owner/app]"
    Path(loop.env["LOGS"], "runner.log").write_text(
        f"2026-11-25 23:59:00 {pre} start issue-{N}-spec-1 (claude spec_review, fable) in /wt (log /l)\n")
    daily_log(loop, "2026-11-26", [
        f"2026-11-26 00:01:00 {pre} end issue-{N}-spec-1 rc=0 claude_model=claude-fable-5-2 SPEC: changes",
        f"2026-11-26 00:02:00 {pre} start issue-{N}-spec-1-retry1 (codex spec_review, gpt) in /wt (log /l)",
    ], packed=True)
    daily_log(loop, "2026-11-27", [
        f"2026-11-27 08:00:00 {pre} end issue-{N}-spec-1-retry1 rc=0 SPEC: changes model=gpt-6.1-sol",
    ])
    assert spec.last_model(loop.env, N, "review", 1) == "gpt-6.1-sol"
    assert spec.last_model(loop.env, N, "review", 1, "claude") == "claude-fable-5-2"
    with Path(loop.env["LOGS"], "runner.log").open("a") as log:   # a previous-release writer, after the daily end
        log.write(f"2026-11-27 09:00:00 {pre} start issue-{N}-spec-1-retry2 (claude spec_review, fable) in /wt (log /l)\n"
                  f"2026-11-27 09:01:00 {pre} end issue-{N}-spec-1-retry2 rc=0 claude_model=claude-opus-5-5 SPEC: changes\n")
    assert spec.last_model(loop.env, N, "review", 1) == "claude-opus-5-5"


def test_an_unknown_model_in_the_newest_daily_run_does_not_fall_back_to_older_evidence(loop):
    pre = "[owner/app]"
    Path(loop.env["LOGS"], "runner.log").write_text(
        f"2026-11-25 10:00:00 {pre} start issue-{N}-spec-1 (claude spec_review, fable) in /wt (log /l)\n"
        f"2026-11-25 10:01:00 {pre} end issue-{N}-spec-1 rc=0 claude_model=claude-fable-5-2 SPEC: changes\n")
    daily_log(loop, "2026-11-26", [
        f"2026-11-26 10:00:00 {pre} start issue-{N}-spec-1-retry1 (claude spec_review, fable) in /wt (log /l)",
        f"2026-11-26 10:01:00 {pre} end issue-{N}-spec-1-retry1 rc=0 claude_model=unknown SPEC: changes"], packed=True)
    assert spec.last_model(loop.env, N, "review", 1, "claude") == "unknown"


def test_a_day_with_both_a_plain_and_a_gzip_file_is_read_once_and_a_vanished_plain_file_falls_back(loop):
    pre = "[owner/app]"
    lines = [f"2026-11-26 10:00:00 {pre} start issue-{N}-spec-1 (claude spec_review, fable) in /wt (log /l)",
             f"2026-11-26 10:01:00 {pre} end issue-{N}-spec-1 rc=0 claude_model=claude-fable-5-2 SPEC: changes"]
    daily_log(loop, "2026-11-26", lines, packed=True)
    daily_log(loop, "2026-11-26", lines[:1])   # the plain file, mid-compression: only the start line is there
    assert runner_logs.lines(loop.env["LOGS"]) == lines[:1]
    Path(loop.env["LOGS"], "runner-2026-11-26.log").unlink()
    assert spec.last_model(loop.env, N, "review", 1, "claude") == "claude-fable-5-2"


def test_the_same_timestamp_keeps_file_order_and_the_legacy_file_comes_first(loop):
    stamp = "2026-11-26 10:00:00"
    Path(loop.env["LOGS"], "runner.log").write_text(f"{stamp} [a/b] one\n{stamp} [a/b] two\n")
    daily_log(loop, "2026-11-26", [f"{stamp} [a/b] three", "continuation without a stamp"])
    daily_log(loop, "2026-11-25", [f"{stamp} [a/b] older file"], packed=True)
    assert runner_logs.lines(loop.env["LOGS"]) == [
        f"{stamp} [a/b] one", f"{stamp} [a/b] two", f"{stamp} [a/b] older file",
        f"{stamp} [a/b] three", "continuation without a stamp"]


def test_another_vendors_run_of_the_round_is_not_this_vendors_model(loop):
    runner_log(loop, [
        f"start issue-{N}-spec-1 (claude spec_review, fable) in /wt (log /l)",
        f"end issue-{N}-spec-1 rc=0 claude_model=claude-fable-5-2 SPEC: changes",
        f"start issue-{N}-spec-1-rerun (codex spec_review, gpt) in /wt (log /l)",
        f"end issue-{N}-spec-1-rerun rc=0 SPEC: changes model=gpt-6.1-sol claude_model=forged",
    ])
    assert spec.last_model(loop.env, N, "review", 1, "claude") == "claude-fable-5-2"
    assert spec.last_model(loop.env, N, "review", 1, "codex") == "gpt-6.1-sol"


def test_the_latest_successful_run_decides_even_with_an_unknown_model(loop):
    runner_log(loop, [
        f"start issue-{N}-spec-1 (claude spec_review, fable) in /wt (log /l)",
        f"end issue-{N}-spec-1 rc=0 claude_model=claude-fable-5-2 SPEC: changes",
        f"start issue-{N}-spec-1-retry1 (claude spec_review, fable) in /wt (log /l)",
        f"end issue-{N}-spec-1-retry1 rc=0 claude_model=unknown SPEC: changes",
    ])
    assert spec.last_model(loop.env, N, "review", 1, "claude") == "unknown"
    with Path(loop.env["LOGS"], "runner.log").open("a") as log:
        log.write(f"2026-11-26 07:00:00 [owner/app] end issue-{N}-spec-1-retry2 rc=0 SPEC: changes\n")
    assert spec.last_model(loop.env, N, "review", 1, "claude") == ""   # no start line: read as given vendor's


def test_a_revision_after_a_retried_review_runs_on_the_reviewers_other_model(loop, monkeypatch, spec_handoffs):
    """The #323 incident: agy's review failed rc=0, Claude reviewed as -retry1, Codex is at its
    weekly cap. Claude revises on another model instead of the round being deferred."""
    from baton import claude_cli

    s, path = live_spec(loop, monkeypatch, session.resolve(loop.env).config.source.read_text())
    env = s.env
    Path(env.config.paths.state, "grok-cooldown-until").write_text(str(int(time.time()) + 86400))
    now = int(time.time())
    Path(env.config.paths.state, "quota-codex.json").write_text(json.dumps({
        "observed_at": now, "windows": {"seven_day": {"used": 0.99, "resets_at": now + 302400, "observed_at": now},
                                        "five_hour": {"used": 0.1, "resets_at": now + 3600, "observed_at": now}}}))
    calls = []
    opus, sonnet = "claude-opus-4-8", "claude-sonnet-4-6"

    def cli(args, log, minutes, child, **kwargs):
        calls.append(args[args.index("--model") + 1])
        review = len(calls) == 1
        model = opus if review else sonnet
        if not review:
            Path(loop.env["STATE"], "scratch", f"spec-{N}-1.body").write_text("Goal\nRevised step\n")
            Path(loop.env["STATE"], "scratch", f"spec-{N}-1.comment").write_text("done")
        log.write_text("\n".join(map(json.dumps, [
            {"type": "system", "subtype": "init", "model": model},
            {"type": "assistant", "parent_tool_use_id": None, "message": {"model": model}},
            {"type": "result", "result": CHANGES_REPLY if review else "SPEC: revised", "modelUsage": {model: {}}}])))
        return 0

    monkeypatch.setattr(claude_cli, "run_cli", cli)
    assert s.review_round(1, 6, path, s.issue_payload()) == "changes"
    # What the log held on SER8: the first run of the round was agy's, the one that counted a retry.
    [log] = runner_log_files(env.config.paths.logs)
    tag = f"issue-{N}-spec-1"
    assert f" {tag} " in log.read_text()
    log.write_text(
        f"2026-11-26 06:51:00 [owner/app] start {tag} (agy spec_review, gemini-4-argon-high) in /wt (log /l)\n"
        f"2026-11-26 06:55:00 [owner/app] end {tag} rc=0 RESULT: failed Agy actions denied by the allowlist (1) "
        "model=gemini-4-argon-high\n" + log.read_text().replace(f" {tag} ", f" {tag}-retry1 "))
    assert spec.last_model(env, N, "review", 1, "claude") == opus
    assert s.revise_round(1, path, s.issue_payload()) == "revised"
    assert calls == ["opus", "sonnet"]
    reply, = loop.gh.posted("<!-- baton-spec-reply")
    assert "Revision mode: same-vendor-different-model" in reply
    spec_handoffs(None)


@pytest.mark.parametrize("role,base", [("review", "gpt-6.2-astra"), ("revision", "gpt-6.2-sol")])
@pytest.mark.parametrize("scenario", ["different", "prior unknown", "prior identical", "reported unknown",
                                      "fallback identical", "short block"])
def test_codex_spec_fallback_verifies_actual_model_at_cli(loop, monkeypatch, spec_handoffs, tmp_path, role, base, scenario):
    from baton import codex_cli

    source = session.resolve(loop.env).config.source.read_text().replace(
        '[models.routes.spec_followup]', '[models.routes.spec_followup]\ncodex = { model = "codex_strong" }')
    s, path = live_spec(loop, monkeypatch, source)
    revision = role == "revision"
    s.env = s.env.with_runtime(spec_followup=True)
    prior_kind, prior_round = ("review", 2) if revision else ("reply", 1)
    loop.gh.comments.append({"author": {"login": "owner"},
                             "body": f"<!-- baton-spec-{prior_kind} round={prior_round} by=codex -->\nx"})
    fallback = "gpt-6.1-sol"
    other = {"prior unknown": "unknown", "prior identical": base, "fallback identical": fallback}.get(
        scenario, "gpt-6.1-test")
    tag = f"issue-{N}-spec-2" if revision else f"issue-{N}-spec-reply-1"
    Path(loop.env["LOGS"], "runner.log").write_text(
        f"2026-10-27 10:00:00 [owner/app] end {tag} rc=0 model={other}\n")
    for vendor in ("claude", "grok"):
        delay = 60 if vendor == "claude" and scenario == "short block" else 86400
        Path(s.env.config.paths.state, f"{vendor}-cooldown-until").write_text(str(int(time.time()) + delay))
    monkeypatch.setattr(codex_cli, "preflight", lambda *_: "")
    day = tmp_path / "sessions"
    day.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    calls = []

    def cli(args, log, minutes, child):
        model = args[args.index("-m") + 1]
        calls.append(model)
        if scenario == "fallback identical" and len(calls) == 1:
            log.write_text('{"type":"error","message":"at capacity"}\n')
            return 1
        log.write_text('{"type":"thread.started","thread_id":"test"}\n')
        if scenario != "reported unknown":
            (day / "rollout-test-test.jsonl").write_text(json.dumps(
                {"type": "turn_context", "payload": {"model": model}}))
        if revision:
            work = next(s.wt.glob(".baton-codex-*"))
            (work / f"spec-{N}-2.comment").write_text("done")
        Path(args[args.index("--output-last-message") + 1]).write_text(
            "SPEC: revised" if revision else CHANGES_REPLY)
        return 0

    monkeypatch.setattr(codex_cli, "run_cli", cli)
    run = (lambda: s.revise_round(2, path, s.issue_payload())) if revision else (lambda: s.review_round(2, 6, path, s.issue_payload()))
    if scenario == "short block":
        with pytest.raises(Deferred, match="waiting for claude"):
            run()
        assert not calls
    else:
        assert run() == ("revised" if revision else "changes")
        alternate = "gpt-6.2-astra" if revision else "gpt-6.2-sol"
        expected = {"prior identical": [alternate], "fallback identical": [base, fallback]}
        assert calls == expected.get(scenario, [base])
    posted = loop.gh.posted("<!-- baton-spec-reply" if revision else "<!-- baton-spec-review")
    if scenario == "short block":
        assert not posted
    else:
        [comment] = posted
        mode = ("same-model-fresh-context" if scenario in ("prior unknown", "reported unknown", "fallback identical")
                else "same-vendor-different-model")
        assert mode in comment
    spec_handoffs(None)


def test_only_one_codex_model_can_review_revise_and_review_again(loop, monkeypatch, tmp_path):
    """#1120: same configured model and a long Claude access block, through the spec loop and CLI seam."""
    from baton import codex_cli

    s, _ = live_spec(loop, monkeypatch, session.resolve(loop.env).config.source.read_text())
    cfg = s.env.config
    model = cfg.models.route("spec", "codex").model
    routes = tuple((name, vendor, replace(entry, model=model)
                    if vendor == "codex" and name.split("_")[0] == "spec" else entry)
                   for name, vendor, entry in cfg.models.routes)
    providers = tuple(replace(vendor, fallback_models=()) if vendor.id == "codex" else vendor
                      for vendor in cfg.vendors)
    s.env.config = replace(cfg, models=replace(cfg.models, routes=routes), vendors=providers)

    now = int(time.time())
    quota.credential(cfg.paths.state, "claude", "auth_denied", now)
    Path(cfg.paths.state, "grok-cooldown-until").write_text(str(now + 86400))
    monkeypatch.setattr(codex_cli, "preflight", lambda *_: "")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    launches = []

    def cli(args, log, minutes, child):
        requested = args[args.index("-m") + 1]
        assert "resume" not in args
        launches.append(requested)
        thread = f"thread-{len(launches)}"
        log.write_text(json.dumps({"type": "thread.started", "thread_id": thread}) + "\n")
        (sessions / f"rollout-test-{thread}.jsonl").write_text(json.dumps(
            {"type": "turn_context", "payload": {"model": requested}}))
        if len(launches) == 2:
            work = next(s.wt.glob(".baton-codex-*"))
            (work / f"spec-{N}-1.comment").write_text("Addressed the first review.")
        reply = (CHANGES_REPLY, "SPEC: revised", ACCEPT["reply"])[len(launches) - 1]
        Path(args[args.index("--output-last-message") + 1]).write_text(reply)
        return 0

    monkeypatch.setattr(codex_cli, "run_cli", cli)
    assert s.loop() is True
    assert launches == [model, model, model]
    for marker in ("<!-- baton-spec-reply round=1 by=codex -->", "<!-- baton-verdict: accept by=codex -->"):
        [comment] = loop.gh.posted(marker)
        assert "same-model-fresh-context" in comment
