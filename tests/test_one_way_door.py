"""One-way doors decided by rules (ADR 0032 Decisions 3 and 4): settings, review classes and the hand-off.

The rule runs in handoff.perform with a scripted advisor and a fake `gh` keyed on the call.
"""
import json
from dataclasses import replace
from subprocess import CompletedProcess

import pytest

from baton import advisor, handoff, pr_commands, retrospective_analyst, session
from baton.config import Advisor
from conftest import deepseek_requests, runner_log
from test_advisor import KEY as ADVISOR_KEY, REAL_CALL, adv  # noqa: F401  (fixture)
from test_advisor_backends import claude_rows, ran
from test_review import advised, loop  # noqa: F401  (fixtures)

REAL_DOOR = handoff.one_way_door   # conftest replaces it with a no-match stub
EXTRA = {"action": "extra_round", "reason": "only tests are missing", "evidence": []}
RETRY = {"action": "retry_step", "reason": "the seed may work again", "evidence": []}
REVIEW = "<!-- baton-review round={round} by=claude -->\n## Must fix\n{items}\n## Nits\nnone"


def review_comment(round, *items):
    numbered = "\n".join(f"{i}. [{kind}] {text}" for i, (kind, text) in enumerate(items, 1))
    return {"user": {"login": "owner"}, "body": REVIEW.format(round=round, items=numbered or "none")}


class World:
    """GitHub as the one-way-door rule reads it, plus what the hand-off wrote."""

    def __init__(self, grant_file):
        self.branches, self.files, self.labels, self.comments, self.prs = {}, {}, {}, {}, {}
        self.fails, self.malformed, self.calls, self.edits, self.posted = set(), set(), [], [], []
        self.grant_file, self.grant_at_edit = grant_file, []

    def run(self, args):
        args = list(args)
        self.calls.append(args)
        ok = lambda out="": CompletedProcess(args, 0, out, "")
        bad = CompletedProcess(args, 1, "", "gh: HTTP 400")
        number = next((a for a in args[2:3]), "")
        if args[:2] == ["pr", "list"]:
            branch = args[args.index("--head") + 1]
            return bad if ("list", branch) in self.fails else ok(
                json.dumps([{"number": n} for n in self.branches.get(branch, [])]))
        if args[0] == "api" and any(a.endswith("/files") for a in args):
            pr = next(a for a in args if a.endswith("/files")).split("/")[-2]
            return bad if ("files", pr) in self.fails else ok("\n".join(self.files.get(pr, [])))
        if args[0] == "api":
            pr = args[1].split("/")[-2]
            if ("comments", pr) in self.fails:
                return bad
            rows = [{"id": i + 1, **row} for i, row in enumerate(self.comments.get(pr, []))]
            return ok("not json" if ("comments", pr) in self.malformed else json.dumps([rows]))
        if args[1] == "view" and args[args.index("--json") + 1] == "labels":
            if (args[0], number) in self.fails:
                return bad
            if (args[0], number) in self.malformed:
                return ok(json.dumps({"labels": "security"}))
            return ok(json.dumps({"labels": [{"name": n} for n in self.labels.get((args[0], number), [])]}))
        if args[:2] == ["pr", "view"]:
            return bad if ("view", number) in self.fails else ok(json.dumps(
                self.prs.get(number, {"headRefName": "agent/issue-5", "body": "", "closingIssuesReferences": []})))
        if args[1] == "comment":
            body = args[args.index("--body") + 1]
            self.posted.append(body)
            self.comments.setdefault(number, []).append({"user": {"login": "owner"}, "body": body})
            return ok()
        if args[1] == "edit":
            self.edits.append(args)
            self.grant_at_edit.append(self.grant_file.exists())
            return ok()
        raise AssertionError(f"unexpected gh call {args}")

    def gh_args(self):
        return [" ".join(call) for call in self.calls]


@pytest.fixture
def world(adv, monkeypatch):  # noqa: F811
    monkeypatch.setattr(handoff, "one_way_door", REAL_DOOR)
    state = World(advisor.grant_path(adv.env, "review_limit", 47))
    monkeypatch.setattr(handoff.pr_helpers, "gh", lambda *args, **kw: state.run(args))
    monkeypatch.setattr(handoff, "label_ready", lambda env, kind, number, remove=(): state.run(
        [("pr" if kind == "pr" else "issue"), "edit", str(number), "--add-label", "ready-for-human"]))
    state.hooks = type("H", (), {"task": lambda self, *a: None})()
    return state


def decisions(adv):
    return [record for record in adv.records() if record["kind"] == "decision"]


def rule_reads(world):
    """The gh calls only the one-way-door rule makes: PR listings, files, labels and PR links. The
    hand-off comment's own `Next:` read (`handoff._owner_action`) is not a rule read."""
    return [call for call in world.gh_args() if (call.startswith(("pr list", "pr view", "issue view"))
            or "/pulls/" in call) and not call.endswith(pr_commands.PR_FIELDS)]


def settings(adv, **values):
    adv.env = replace(adv.env, repo=replace(adv.env.repo, **values))


def stop(adv, world, *, point="review_limit", kind="pr", number=47, actions=("extra_round",), grant_round="2",
         **options):
    return handoff.perform(adv.env, point, kind=kind, number=number, title="t", text="Round limit reached.",
                           hooks=world.hooks, snapshot="snapshot", observed_actions=actions,
                           revalidate=lambda: True, grant_round=grant_round, **options)


def assert_one_way_door(adv, world, result, why, advised="extra_round", commented=True):
    assert result.action == "handoff" and result.handed_off
    [record] = decisions(adv)
    assert record["executed"] == "handoff" and record["advised"] == advised
    assert record["failure"].startswith("one-way door: ") and why in record["failure"]
    assert record["one_way_door"].count(why) == 1 and record["question"] == "Round limit reached."
    assert not world.grant_file.exists() and world.grant_at_edit == [False]
    assert world.edits and "ready-for-human" in world.edits[0]
    if commented:
        [comment] = world.posted
        assert comment.startswith("<!-- baton-handoff reason=review_limit")
        assert f"Round limit reached.\n\nOne-way door: {record['one_way_door']}." in comment
        assert why in comment and "Options: extra_round, handoff." in comment
        assert advised in comment
    assert not [call for call in world.gh_args() if "needs-verify" in call]


@pytest.mark.parametrize("setup, why", [
    ("path", "PR #47 changes migrations/old.sql"),
    ("pr label", "pr #47 is labelled billing"),
    ("linked issue label", "issue #5 is labelled billing"),
    ("security", "PR #47 has an open security review point"),
    ("payments", "PR #47 has an open payments review point"),
    ("data", "PR #47 has an open data review point"),
    ("decision", "PR #47 has an open decision review point"),
])
def test_a_live_stop_with_a_matching_input_hands_off_with_a_refusal_and_no_grant(adv, world, setup, why):
    adv.replies = [EXTRA]
    settings(adv, one_way_door_paths=("migrations/*",), one_way_door_labels=("billing",))
    world.files["47"] = ["db/new.sql", "migrations/old.sql"] if setup == "path" else ["README.md"]
    world.labels[("pr", "47")] = ["billing"] if setup == "pr label" else []
    world.labels[("issue", "5")] = ["billing"] if setup == "linked issue label" else []
    if setup in ("security", "payments", "data", "decision"):
        world.comments["47"] = [review_comment(1, (setup, "open"))]
    assert_one_way_door(adv, world, stop(adv, world), why)
    assert len(adv.calls) == 1


@pytest.mark.parametrize("failure", ["files", "pr labels", "view", "issue labels", "comments", "malformed labels",
                                     "malformed comments"])
def test_an_unreadable_rule_input_makes_the_stop_a_one_way_door(adv, world, failure):
    adv.replies = [EXTRA]
    settings(adv, one_way_door_paths=("migrations/*",), one_way_door_labels=("billing",))
    world.files["47"] = ["README.md"]
    world.fails |= {"files": {("files", "47")}, "pr labels": {("pr", "47")}, "view": {("view", "47")},
                    "issue labels": {("issue", "5")}, "comments": {("comments", "47")}}.get(failure, set())
    world.malformed |= {"malformed labels": {("pr", "47")}, "malformed comments": {("comments", "47")}}.get(failure, set())
    result = stop(adv, world)
    if "comments" in failure:   # the question cannot be posted: the hand-off still reaches the owner
        assert_one_way_door(adv, world, result, "could not", commented=False)
        assert world.posted == []
        assert decisions(adv)[0]["actions"] == ["handoff", "extra_round"]
        assert "could not read the comments, so no hand-off comment was posted" in runner_log(adv.env.dirs.logs)
        return
    assert_one_way_door(adv, world, result, "could not")


def test_readable_inputs_that_do_not_match_keep_the_advisors_action(adv, world):
    adv.replies = [EXTRA]
    settings(adv, owner_review_paths=("guard/*",), one_way_door_paths=("migrations/*",),
             one_way_door_labels=("security",))
    world.files["47"] = ["docs/migrations/x.sql"]   # matches neither glob list; fnmatch is anchored
    world.labels[("pr", "47")] = world.labels[("issue", "5")] = ["security-review", "Security"]
    world.comments["47"] = [review_comment(1, ("security", "fixed since")),
                            review_comment(2, ("behaviour", "a"), ("other", "b"), ("test", "c"))]
    result = stop(adv, world)
    assert result.action == "extra_round" and not result.handed_off
    [record] = decisions(adv)
    assert record["executed"] == "extra_round" and "one_way_door" not in record and not record["failure"]
    assert world.grant_file.exists() and world.posted == [] and world.edits == []


def test_a_path_in_owner_review_paths_alone_is_a_one_way_door(adv, world):
    adv.replies = [EXTRA]
    settings(adv, owner_review_paths=("guard/*",), one_way_door_paths=("migrations/*",))
    world.files["47"] = ["guard/rules.py"]
    assert_one_way_door(adv, world, stop(adv, world), "PR #47 changes guard/rules.py")


def test_an_empty_path_setting_reads_no_files(adv, world):
    adv.replies = [EXTRA]
    settings(adv)
    assert stop(adv, world).action == "extra_round"
    assert not [call for call in world.gh_args() if "/files" in call]


@pytest.mark.parametrize("comments", [
    [{"user": None, "body": "x"}, review_comment(1)],
    [{"user": {"login": "owner"}, "body": None}, review_comment(1)],
    [{"body": "no user"}, review_comment(1)],
])
def test_a_malformed_earlier_comment_is_a_one_way_door(adv, world, comments):
    adv.replies = [EXTRA]
    settings(adv)
    world.comments["47"] = comments
    result = stop(adv, world)
    assert result.action == "handoff" and "could not be read" in decisions(adv)[0]["one_way_door"]


@pytest.mark.parametrize("view", [
    {"headRefName": "agent/issue-5", "closingIssuesReferences": []},
    {"headRefName": "agent/issue-5", "body": "", "closingIssuesReferences": [{"number": 5}]},
    {"headRefName": "agent/issue-5", "body": "", "closingIssuesReferences": [{"number": "5", "repository": {
        "name": "app", "owner": {"login": "owner"}}}]},
    {"headRefName": 3, "body": "", "closingIssuesReferences": []},
])
def test_a_malformed_pr_link_payload_is_a_one_way_door(adv, world, view):
    adv.replies = [EXTRA]
    settings(adv, one_way_door_labels=("billing",))
    world.prs["47"] = view
    result = stop(adv, world)
    assert result.action == "handoff" and "to find its issue" in decisions(adv)[0]["one_way_door"]


def test_a_full_pr_listing_cannot_prove_completeness_and_is_a_one_way_door(adv, world):
    adv.replies = [EXTRA]
    settings(adv, one_way_door_paths=("migrations/*",))
    world.branches = {"agent/issue-5": list(range(100, 200))}
    assert issue_stop(adv, world).action == "handoff"
    assert "could not be listed" in decisions(adv)[0]["one_way_door"]


def test_a_door_comment_survives_a_caller_that_posts_its_own(adv, world):
    adv.replies = [EXTRA]
    settings(adv)
    world.comments["47"] = [review_comment(1, ("security", "open"))]
    own = []
    result = stop(adv, world, before_labels=lambda: own.append("own comment"))
    assert result.handed_off and own == ["own comment"]
    [comment] = world.posted
    assert "One-way door: PR #47 has an open security review point" in comment
    assert "Options: extra_round, handoff." in comment
    assert "chose extra_round: only tests are missing" in comment


def test_a_second_task_proceeds_after_a_live_hand_off(adv, world):
    settings(adv)
    adv.replies = [EXTRA, EXTRA]
    world.comments["47"] = [review_comment(1, ("security", "open"))]
    assert stop(adv, world).handed_off
    other = stop(adv, world, number=48)
    assert other.action == "extra_round" and not other.handed_off and len(adv.calls) == 2


def test_a_replayed_stop_with_its_reservation_and_decision_records_the_refusal(adv, world):
    settings(adv)
    adv.replies = [EXTRA]
    assert stop(adv, world).action == "extra_round"   # round 2 granted and reserved, no door yet
    assert world.grant_file.exists()
    world.comments["47"] = [review_comment(1, ("security", "open"))]
    result = stop(adv, world)   # replayed as the same snapshot: the cap and the duplicate return no longer hide the door
    assert result.action == "handoff" and result.handed_off and len(adv.calls) == 1
    assert "one-way door: PR #47 has an open security review point" in result.decision.failure
    assert result.decision.advised == "extra_round"
    refusal = [r for r in decisions(adv) if r.get("one_way_door")]
    assert len(refusal) == 1 and refusal[0]["executed"] == "handoff" and refusal[0]["advised"] == "extra_round"
    assert not world.grant_file.exists()


def reserved_round_with_a_security_point(adv, world):
    """Round 2 already reserved, an open security point on PR #47 and an advisor that would grant again."""
    settings(adv)
    world.comments["47"] = [review_comment(1, ("security", "open"))]
    world.grant_file.parent.mkdir(parents=True, exist_ok=True)
    world.grant_file.write_text("earlier 2\n")
    adv.replies = [EXTRA]


def test_an_interrupted_refusal_is_replayed_once_the_input_reads_again(adv, world, monkeypatch):
    reserved_round_with_a_security_point(adv, world)
    real_finish = handoff._finish

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(handoff, "_finish", interrupted)
    with pytest.raises(KeyboardInterrupt):
        stop(adv, world, actions=None)
    monkeypatch.setattr(handoff, "_finish", real_finish)
    assert world.grant_file.exists() and len(decisions(adv)) == 1
    world.comments["47"] = []   # the input reads again, and nothing matches any more
    result = stop(adv, world, actions=None)
    assert result.action == "handoff" and result.handed_off and len(adv.calls) == 1
    assert not world.grant_file.exists() and advisor.pending_decisions(adv.env, "pr", 47) == []
    [comment] = world.posted
    assert "One-way door: PR #47 has an open security review point" in comment and "Options: extra_round, handoff." in comment


@pytest.mark.parametrize("login", ["owner", "baton[bot]", "app/baton", "someone"])
def test_a_replayed_refusal_does_not_post_the_handoff_comment_twice(adv, world, monkeypatch, login):  # noqa: F811
    reserved_round_with_a_security_point(adv, world)
    real_label = handoff.label_ready
    calls = []

    def interrupted_label(env, kind, number, remove=()):
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real_label(env, kind, number, remove=remove)

    monkeypatch.setattr(handoff, "label_ready", interrupted_label)
    with pytest.raises(KeyboardInterrupt):
        stop(adv, world, actions=None)
    assert len(world.posted) == 1 and len(decisions(adv)) == 1
    monkeypatch.setattr(handoff, "bot_login_of", lambda env: "baton[bot]")
    world.comments["47"][-1]["user"]["login"] = login
    result = stop(adv, world, actions=None)
    assert result.action == "handoff" and result.handed_off and len(adv.calls) == 1
    assert len(world.posted) == (2 if login == "someone" else 1)
    assert "One-way door: PR #47 has an open security review point" in world.posted[0]
    assert not world.grant_file.exists() and advisor.pending_decisions(adv.env, "pr", 47) == []


def test_a_long_question_and_many_matches_keep_the_options_in_the_comment(adv, world):
    adv.replies = [EXTRA]
    settings(adv, one_way_door_paths=("migrations/*",))
    world.files["47"] = [f"migrations/{n:04d}_{'x' * 30}.sql" for n in range(200)]
    result = handoff.perform(adv.env, "review_limit", kind="pr", number=47, title="t", text="Q" * 5000,
                             hooks=world.hooks, snapshot="snapshot", observed_actions=("extra_round",),
                             revalidate=lambda: True, grant_round="2")
    assert result.handed_off
    [comment] = world.posted
    assert "Options: extra_round, handoff." in comment and "[truncated]" in comment


def test_a_capped_live_stop_records_the_door(adv, world):
    settings(adv)
    adv.replies = [EXTRA, {"action": "handoff", "reason": "the cap is reached", "evidence": []}]
    world.grant_file.parent.mkdir(parents=True, exist_ok=True)
    stop(adv, world, grant_round="1")
    world.grant_file.unlink(missing_ok=True)
    world.comments["47"] = [review_comment(1, ("data", "open"))]
    result = stop(adv, world, grant_round="3")
    assert result.action == "handoff" and result.handed_off
    [refusal] = [r for r in decisions(adv) if "data review point" in r.get("one_way_door", "")]
    assert refusal["advised"] == "handoff" and refusal["reason"] == "the cap is reached"
    assert refusal["actions"] == ["handoff"] and refusal["question"] == "Round limit reached."
    [comment] = world.posted
    assert "Advisor (DeepSeek) chose handoff: the cap is reached" in comment
    assert "One-way door: PR #47 has an open data review point." in comment
    assert "Options: handoff." in comment
    assert result.decision.one_way_door == "PR #47 has an open data review point"


def test_a_capped_observe_stop_still_records_the_hit(adv, world):
    settings(adv)
    adv.replies = [EXTRA]
    stop(adv, world, grant_round="1")   # live: spends the one extra round
    adv.mode = "observe"
    world.comments["47"] = [review_comment(1, ("data", "open"))]
    result = stop(adv, world, grant_round="3")
    assert result.action == "handoff" and "One-way door" not in "".join(world.posted[1:])
    assert [r for r in decisions(adv) if r.get("mode") == "observe" and "data review point" in r.get("one_way_door", "")]


def test_a_screenshot_review_of_the_latest_round_counts_and_an_older_round_does_not(adv, world):
    adv.replies = [EXTRA]
    settings(adv)
    shot = {"user": {"login": "owner"}, "body": "<!-- baton-screenshot-review round=2 by=claude -->\n"
                                                 "## Must fix\n1. [data] the export drops rows"}
    world.comments["47"] = [review_comment(1, ("payments", "old")), review_comment(2), shot]
    assert_one_way_door(adv, world, stop(adv, world), "PR #47 has an open data review point")


def test_a_review_point_of_a_stranger_or_an_empty_read_contributes_nothing(adv, world):
    adv.replies = [EXTRA]
    settings(adv)
    world.comments["47"] = [{**review_comment(1, ("security", "x")), "user": {"login": "someone"}}]
    assert stop(adv, world).action == "extra_round"


def issue_stop(adv, world, **options):
    return stop(adv, world, point="spec_limit", kind="issue", number=5, **options)


def test_an_issue_stop_checks_every_open_pr_on_the_issue_branches(adv, world):
    adv.replies = [EXTRA]
    settings(adv, one_way_door_paths=("migrations/*",))
    world.branches = {"agent/issue-5": [11], "cursor/issue-5": [], "docs/spec-issue-5": [12, 13]}
    world.files = {"11": ["README.md"], "12": ["README.md"], "13": ["x/y.py", "migrations/z.sql"]}
    result = issue_stop(adv, world)
    assert result.action == "handoff" and result.handed_off
    assert "PR #13 changes migrations/z.sql" in decisions(adv)[0]["one_way_door"]
    assert [call for call in world.gh_args() if call.startswith("api") and "/pulls/" in call and "/files" in call] \
        == [f"api --paginate repos/owner/app/pulls/{n}/files --jq .[] | .filename, (.previous_filename // empty)"
            for n in ("11", "12", "13")]


def test_an_issue_stop_without_an_open_pr_matches_no_path(adv, world):
    adv.replies = [EXTRA]
    settings(adv, one_way_door_paths=("*",))
    assert issue_stop(adv, world).action == "extra_round"


def test_an_unreadable_pr_listing_makes_an_issue_stop_a_one_way_door(adv, world):
    adv.replies = [EXTRA]
    settings(adv, one_way_door_paths=("migrations/*",))
    world.fails.add(("list", "cursor/issue-5"))
    assert issue_stop(adv, world).action == "handoff"
    assert "could not be listed" in decisions(adv)[0]["one_way_door"]


def test_an_issue_stop_matches_the_issue_label_only(adv, world):
    adv.replies = [EXTRA]
    settings(adv, one_way_door_labels=("billing",))
    world.labels[("issue", "5")] = ["billing"]
    assert issue_stop(adv, world).action == "handoff"
    assert "issue #5 is labelled billing" in decisions(adv)[0]["one_way_door"]


def test_a_reserved_round_is_not_resumed_and_its_reservation_is_retired(adv, world):
    reserved_round_with_a_security_point(adv, world)
    result = stop(adv, world)
    assert result.action == "handoff" and result.handed_off and not world.grant_file.exists()
    [record] = decisions(adv)
    assert record["executed"] == "handoff" and "one-way door: " in record["failure"]
    assert record["one_way_door"] and world.grant_at_edit == [True]   # the old reservation goes in the hand-off cleanup
    assert advisor.pending_decisions(adv.env, "pr", 47) == []


def test_observe_records_the_hit_and_keeps_the_existing_outcome(adv, world):
    adv.mode = "observe"
    adv.replies = [EXTRA]
    settings(adv)
    world.comments["47"] = [review_comment(1, ("security", "open"))]
    result = stop(adv, world)
    [record] = decisions(adv)
    assert "security review point" in record["one_way_door"] and record["executed"] == "handoff"
    assert result.action == "handoff" and "One-way door" not in "".join(world.posted)
    assert not world.grant_file.exists()


def test_off_skips_the_rule_and_the_advisor(adv, world):
    adv.mode = "off"
    settings(adv, one_way_door_paths=("*",), one_way_door_labels=("x",))
    result = stop(adv, world)
    assert result.action == "handoff" and adv.calls == []
    assert rule_reads(world) == []


def test_a_disabled_advisor_skips_the_rule(adv, world):
    settings(adv, advisor=False, one_way_door_paths=("*",))
    assert stop(adv, world).action == "handoff" and adv.calls == [] and "One-way door" not in "".join(world.posted)
    assert rule_reads(world) == []


def fallback_then_replay(adv, world):
    """Run the fallback call, check it posts nothing, and return the later replay call's result."""
    first = handoff.perform(adv.env, "review_author_state_failed", kind="pr", number=47, title="t",
                            text="RESULT: failed recording PR authors", hooks=world.hooks, snapshot="s",
                            observed_actions=("retry_step",), fallback=True)
    assert first.action == "handoff" and not first.handed_off
    assert world.posted == [] and world.edits == []
    second = handoff.perform(adv.env, "review_author_state_failed", kind="pr", number=47, title="t",
                             text="RESULT: failed recording PR authors", hooks=world.hooks)
    assert second.action == "handoff"
    return second


def test_a_fallback_stop_hands_off_once_and_the_second_call_repeats_the_decision(adv, world):
    adv.replies = [RETRY]
    settings(adv)
    world.comments["47"] = [review_comment(1, ("data", "open"))]
    second = fallback_then_replay(adv, world)
    assert second.handed_off and len(adv.calls) == 1
    [comment] = world.posted
    assert "Options: retry_step, handoff." in comment
    assert "chose retry_step: the seed may work again" in comment
    assert "One-way door: PR #47 has an open data review point" in comment
    assert world.edits and "ready-for-human" in world.edits[0]
    assert advisor.pending_decisions(adv.env, "pr", 47) == []


def test_a_live_advisor_action_still_comes_back_to_a_caller_without_a_match(adv, world):
    adv.replies = [RETRY]
    settings(adv, one_way_door_paths=("migrations/*",))
    world.files["47"] = ["README.md"]
    result = handoff.perform(adv.env, "review_author_state_failed", kind="pr", number=47, title="t",
                             text="RESULT: failed recording PR authors", hooks=world.hooks, snapshot="s",
                             observed_actions=("retry_step",), fallback=True, revalidate=lambda: True)
    assert result.action == "retry_step" and world.posted == []


# --- the author-state fallback through review.run ----------------------------------------------------

def seed_fails(monkeypatch, loop, label="billing"):
    """The author-state step fails; the one-way-door rule reads the fake GitHub: the PR carries LABEL and the
    repository lists "billing" ("" leaves the PR unlabelled)."""
    from baton import review
    real_seed, calls = review.Review.seed, []
    monkeypatch.setattr(review.Review, "seed", lambda self: real_seed(self) if calls else calls.append(1) and False)
    loop.gh.set(labels=[{"name": label}] if label else [], closingIssuesReferences=[])
    monkeypatch.setattr(handoff, "one_way_door", lambda env, kind, number: REAL_DOOR(
        replace(env, repo=replace(env.repo, one_way_door_labels=("billing",))), kind, number))


def advisor_mode(monkeypatch, mode):
    from baton.config import Advisor
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(env_file=None, backend_order=("deepseek",), mode=mode))


def handoff_comments(loop):
    return [c["body"] for c in loop.gh.pr.get("comments", []) if c["body"].startswith("<!-- baton-handoff")]


def test_a_live_one_way_door_at_author_state_ends_the_review_in_one_handoff(advised, monkeypatch):
    seed_fails(monkeypatch, advised)
    advised.advice = [{"action": "retry_step", "reason": "transient seed failure", "evidence": []}]
    advised.reviews[:] = ["pass"]
    assert advised.run(fixer="grok", reviewer="claude") == 0
    assert len(advised.advice_calls) == 1
    [comment] = handoff_comments(advised)
    assert "reason=review_author_state_failed" in comment and "Options: retry_step, handoff." in comment
    assert "retry_step" in comment and "One-way door: pr #987654 is labelled billing" in comment
    assert advised.labelled("ready-for-human") and advised.merged == []
    assert not [a for a in advised.agents if a["role"] == "review"]


def test_an_observed_one_way_door_keeps_the_existing_continuation(advised, monkeypatch):
    seed_fails(monkeypatch, advised)
    advisor_mode(monkeypatch, "observe")
    advised.advice = [{"action": "retry_step", "reason": "transient seed failure", "evidence": []}]
    advised.reviews[:] = ["pass"]
    advised.run(fixer="grok", reviewer="claude")
    assert [a for a in advised.agents if a["role"] == "review"]   # the review went on to its worker
    records = [r for r in advisor.read_records(session.resolve(advised.env)) if r["kind"] == "decision"]
    assert records and all("is labelled billing" in r["one_way_door"] and r["mode"] == "observe" for r in records)
    assert not [c for c in handoff_comments(advised) if "One-way door" in c]


def test_an_off_advisor_reads_no_rule_input_and_asks_nothing_at_author_state(advised, monkeypatch):
    reads = []
    seed_fails(monkeypatch, advised)
    monkeypatch.setattr(handoff, "one_way_door", lambda *args: reads.append(args) or "never")
    advisor_mode(monkeypatch, "off")
    advised.reviews[:] = ["pass"]
    advised.run(fixer="grok", reviewer="claude")
    assert [a for a in advised.agents if a["role"] == "review"]
    assert reads == [] and advised.advice_calls == []
    assert not [c for c in handoff_comments(advised) if "One-way door" in c]


def test_an_unmatched_stop_at_author_state_still_returns_the_advisors_action(advised, monkeypatch):
    seed_fails(monkeypatch, advised, label="")
    advised.advice = [{"action": "retry_step", "reason": "transient seed failure", "evidence": []}]
    advised.reviews[:] = ["pass"]
    advised.run(fixer="grok", reviewer="claude")
    assert len(advised.advice_calls) == 1
    assert [a for a in advised.agents if a["role"] == "review"]
    assert not [c for c in handoff_comments(advised) if "One-way door" in c]


# --- advisor-marked one-way doors (ADR 0032 Decision 4, #922) ----------------------------------------

def stub_backend(adv, monkeypatch, backend, replies):
    """Stub BACKEND below call_deepseek / call_claude so replies go through real parsing."""
    monkeypatch.setattr(advisor, "call_deepseek", REAL_CALL)
    monkeypatch.setattr(advisor, "settings", lambda env: Advisor(
        env_file=adv.env_file, backend_order=(backend,), mode=adv.mode))
    if backend == "deepseek":
        return deepseek_requests(monkeypatch, replies)
    sent, queue = [], list(replies)

    def process(command, prompt, workspace, env, seconds, max_bytes):
        sent.append(command[command.index("--system-prompt") + 1])
        return ran(claude_rows(queue.pop(0)))
    monkeypatch.setattr(retrospective_analyst, "bounded_process", process)
    return sent


@pytest.mark.parametrize("backend", ["claude", "deepseek"])
def test_advisor_only_mark_refuses_recovery_with_no_grant_or_reservation(adv, world, monkeypatch, backend):
    settings(adv)
    mark = "drops the user_sessions table"
    sent = stub_backend(adv, monkeypatch, backend, [{**EXTRA, "one_way_door": True, "one_way_door_reason": mark}])
    revalidated = []
    result = handoff.perform(adv.env, "review_limit", kind="pr", number=47, title="t", text="Round limit reached.",
                             hooks=world.hooks, snapshot="snapshot", observed_actions=("extra_round",),
                             revalidate=lambda: revalidated.append(True) or True, grant_round="2")
    assert len(sent) == 1 and revalidated == []
    assert_one_way_door(adv, world, result, mark)
    [record] = decisions(adv)
    assert record["advisor_door"] == mark
    assert result.decision.one_way_door == mark
    assert advisor.reservations(adv.env, "review_limit", 47) == {}


def test_advisor_only_mark_with_handoff_action_uses_one_way_door_comment(adv, world, monkeypatch):
    settings(adv)
    mark = "changes an accepted ADR's decision"
    stub_backend(adv, monkeypatch, "deepseek", [
        {"action": "handoff", "reason": "owner must approve the ADR change", "evidence": [],
         "one_way_door": True, "one_way_door_reason": mark},
    ])
    result = stop(adv, world)
    assert result.action == "handoff" and result.handed_off
    [record] = decisions(adv)
    assert record["advised"] == "handoff" and record["executed"] == "handoff"
    assert record["failure"] == f"one-way door: {mark}"
    assert result.decision.failure == f"one-way door: {mark}"
    assert record["one_way_door"] == mark and record["advisor_door"] == mark
    assert record["question"] == "Round limit reached."
    assert result.decision.one_way_door == mark
    assert not world.grant_file.exists() and world.grant_at_edit == [False]
    assert world.edits and "ready-for-human" in world.edits[0]
    [comment] = world.posted
    assert f"Round limit reached.\n\nOne-way door: {mark}.\nOptions: extra_round, handoff." in comment


@pytest.mark.parametrize("extra_fields", [
    {},
    {"one_way_door_reason": "   \n\t  "},
    {"one_way_door_reason": 123},
])
def test_advisor_mark_reason_falls_back_when_empty_or_non_string(adv, world, monkeypatch, extra_fields):
    settings(adv)
    stub_backend(adv, monkeypatch, "deepseek", [{**EXTRA, "one_way_door": True, **extra_fields}])
    result = stop(adv, world)
    assert_one_way_door(adv, world, result, "advisor marked a one-way door")
    assert decisions(adv)[0]["advisor_door"] == "advisor marked a one-way door"


def test_advisor_mark_reason_is_redacted_and_bounded(adv, world, monkeypatch):
    settings(adv)
    raw = f"migrates data using {ADVISOR_KEY} " + ("x" * 500)
    stub_backend(adv, monkeypatch, "deepseek", [{**EXTRA, "one_way_door": True, "one_way_door_reason": raw}])
    result = stop(adv, world)
    assert result.action == "handoff" and result.handed_off
    [record] = decisions(adv)
    door = record["one_way_door"]
    assert ADVISOR_KEY not in door and "[redacted]" in door
    assert len(door) <= 200 and record["advisor_door"] == door
    assert ADVISOR_KEY not in world.posted[0]


@pytest.mark.parametrize("mark_fields, expected_advisor_door", [
    ({"one_way_door": False}, None),
    ({}, None),
    ({"one_way_door": True, "one_way_door_reason": "also touches production"}, "also touches production"),
])
def test_rule_match_cannot_be_cleared_and_keeps_rule_reason_alongside_advisor_mark(
        adv, world, monkeypatch, mark_fields, expected_advisor_door):
    settings(adv)
    world.comments["47"] = [review_comment(1, ("security", "open"))]
    stub_backend(adv, monkeypatch, "deepseek", [{**EXTRA, **mark_fields}])
    rule_why = "PR #47 has an open security review point"
    result = stop(adv, world)
    assert_one_way_door(adv, world, result, rule_why)
    [record] = decisions(adv)
    assert record["one_way_door"] == rule_why
    assert record.get("advisor_door") == expected_advisor_door
    assert result.decision.one_way_door == rule_why


def test_observe_mode_records_advisor_mark_without_changing_outcome(adv, world, monkeypatch):
    adv.mode = "observe"
    settings(adv)
    mark = "starts new spending"
    stub_backend(adv, monkeypatch, "deepseek", [{**EXTRA, "one_way_door": True, "one_way_door_reason": mark}])
    result = stop(adv, world)
    assert result.action == "handoff" and result.handed_off
    assert result.decision.one_way_door == ""
    [record] = decisions(adv)
    assert record["executed"] == "handoff" and record["advisor_door"] == mark
    assert "one_way_door" not in record and "question" not in record
    assert "One-way door" not in "".join(world.posted)
    assert not world.grant_file.exists()


@pytest.mark.parametrize("backend", ["claude", "deepseek"])
@pytest.mark.parametrize("bad_mark", ["true", 1, None])
def test_malformed_advisor_mark_is_ignored_without_failing_the_stop(adv, world, monkeypatch, backend, bad_mark):
    settings(adv)
    stub_backend(adv, monkeypatch, backend, [{**EXTRA, "one_way_door": bad_mark, "one_way_door_reason": "ignored"}])
    result = stop(adv, world)
    assert result.action == "extra_round" and not result.handed_off
    assert result.decision.one_way_door == ""
    [record] = decisions(adv)
    assert record["executed"] == "extra_round" and not record["failure"]
    assert "one_way_door" not in record and "advisor_door" not in record and "question" not in record
    assert world.grant_file.exists() and world.posted == [] and world.edits == []


def test_advisor_only_mark_from_fallback_replays_without_calling_backend_again(adv, world, monkeypatch):
    settings(adv)
    mark = "touches a production release"
    sent = stub_backend(adv, monkeypatch, "deepseek", [{**RETRY, "one_way_door": True, "one_way_door_reason": mark}])
    second = fallback_then_replay(adv, world)
    assert second.handed_off and len(sent) == 1
    [comment] = world.posted
    assert "Options: retry_step, handoff." in comment
    assert "chose retry_step: the seed may work again" in comment
    assert f"One-way door: {mark}." in comment
    assert world.edits and "ready-for-human" in world.edits[0]
    assert advisor.pending_decisions(adv.env, "pr", 47) == []


@pytest.mark.parametrize("backend", ["claude", "deepseek"])
@pytest.mark.parametrize("variant, point, kind, actions, expected_version", [
    ("granting", "review_limit", "pr", ("extra_round",), "10"),
    ("typed", "review_author_state_failed", "pr", ("retry_step",), "6"),
    ("questions", "spec_questions", "issue", ("answer_spec_questions",), "8"),
])
def test_both_adapters_send_expanded_one_way_door_partial_and_bumped_versions(
        adv, world, monkeypatch, backend, variant, point, kind, actions, expected_version):
    settings(adv)
    reply = {"action": "handoff", "reason": "owner should decide", "evidence": []}
    sent = stub_backend(adv, monkeypatch, backend, [reply])
    handoff.perform(adv.env, point, kind=kind, number=47, title="t", text="Stopped.",
                    hooks=world.hooks, snapshot="snapshot", observed_actions=actions)
    assert len(sent) == 1
    system = sent[0]["messages"][0]["content"] if backend == "deepseek" else sent[0]
    assert "{{>" not in system
    for phrase in (
        "one_way_door",
        "one_way_door_reason",
        "delete or migrate user data",
        "touch production or a release",
        "change an accepted ADR's decision",
        "start new spending",
    ):
        assert phrase in system
    [record] = decisions(adv)
    assert record["prompt_version"] == expected_version


def test_reply_task_ignores_advisor_one_way_door_mark(adv, monkeypatch):
    stub_backend(adv, monkeypatch, "deepseek", [
        {"action": "record_profile", "reason": "profiled", "evidence": [], "profile": {"tier": "small"},
         "one_way_door": True, "one_way_door_reason": "should be ignored"},
    ])
    task = advisor.ReplyTask("record_profile", "PROFILE THIS", "intake-1", lambda raw, values: raw)
    decision = advisor.advise(adv.env, "intake", 12, "a snapshot", ("record_profile",), task_kind="issue",
                              rule="standard_tier", mode="live", task=task)
    assert decision.action == "record_profile" and decision.one_way_door == "" and not decision.failure
    assert decision.profile == {"tier": "small"}
    [record] = decisions(adv)
    assert "advisor_door" not in record and "one_way_door" not in record
