"""Route tiers (#237, ADR 0009): the tier record, and every route lookup that judges a step."""
from conftest import runner_log
import json
from pathlib import Path

import pytest

from baton import config, dispatch, pick, recovery, session, tiers, vendors
from baton.common import Deferred, Exhausted
from conftest import FULL, without_tier_tables

# A light review on the model that wrote the PR (claude_fast); standard review stays claude_strong.
LIGHT_REVIEW = '\n[models.routes.review_light]\nclaude = { model = "claude_fast" }\n'


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("state", "logs"):
        (tmp_path / name).mkdir()
    legacy = {"STATE": str(tmp_path / "state"), "LOGS": str(tmp_path / "logs"), "GH_REPO": "owner/app"}
    for name, value in legacy.items():
        monkeypatch.setenv(name, value)
    return live(session.resolve(legacy))


def live(env, mode="live"):
    from dataclasses import replace
    env.config = replace(env.config, models=replace(env.config.models, tier_mode=mode))
    return env


def with_routes(env, tmp_path, monkeypatch, tables):
    """`env` with `tables` among its routes, also as the ambient session (as session.scoped makes it)."""
    from dataclasses import replace
    path = tmp_path / "tiered.toml"
    path.write_text(without_tier_tables(FULL.read_text()) + tables)
    env.config = replace(env.config, models=replace(config.load(path, home=tmp_path / "home").models,
                                                    tier_mode=env.config.models.tier_mode))
    resolve = session.resolve
    monkeypatch.setattr(session, "resolve", lambda value=None: resolve(env if value is None else value))
    return env


def log(env):
    return runner_log(env.dirs.logs)


# --- the record ------------------------------------------------------------------------------

def test_a_written_tier_is_read_back_per_role(env):
    tiers.write(env, "142", {"dev": "light", "review": "heavy"})
    assert tiers.read(env, "142", "dev") == tiers.Choice("profile", "", "", "light")   # a legacy scalar: no advised value
    assert tiers.read(env, "142", "review").tier == "heavy"
    assert tiers.read(env, "142", "fix") == tiers.NONE   # a missing role
    assert tiers.read(env, "143", "dev") == tiers.NONE   # a missing record
    assert log(env) == ""


@pytest.mark.parametrize("content", ["{", "[]", json.dumps({"dev": "huge"}), json.dumps({"dev": ["light"]}),
                                     json.dumps({"dev": {"tier": "light"}})])
def test_a_broken_record_reads_none_and_is_logged(env, content):
    tiers.write(env, "142", {"dev": "light"})
    tiers.path(env, "142").write_text(content)
    assert tiers.read(env, "142", "dev") == tiers.NONE
    assert "tier record" in log(env)


@pytest.mark.parametrize("mode, tier", [("live", "light"), ("observe", "standard")])
def test_a_profile_record_keeps_its_advised_and_floored_values_in_either_mode(env, mode, tier):
    tiers.write(env, "142", {"dev": {"advised": "light", "tier": "light"}, "fix": {"advised": "light", "tier": "standard"}})
    env = live(env, mode)
    assert tiers.choice(env, "dev", "142") == tiers.Choice("profile", "light", "light", tier)
    assert tiers.choice(env, "fix", "142").floored == "standard"
    assert tiers.choice(env, "fix", "142").advised == "light"


@pytest.mark.parametrize("mode", ["live", "observe"])
def test_an_untiered_route_and_a_missing_episode_choose_none(env, mode):
    env = live(env, mode)
    tiers.write(env, "142", {"review": {"advised": "light", "tier": "light"}})
    assert tiers.choice(env, "review", "142").source == "profile"   # review is no longer held (#746)
    assert tiers.choice(env, "screenshot_review", "142") == tiers.NONE
    assert tiers.choice(env, "dev", "") == tiers.NONE


@pytest.mark.parametrize("mode", ["live", "observe"])
def test_a_bare_tier_in_the_runtime_is_a_code_override(env, mode):
    tiers.write(env, "142", {"spec_review": {"advised": "heavy", "tier": "heavy"}})
    env = live(env, mode).with_runtime(tiers={"spec_review": "light"})
    assert tiers.choice(env, "spec_review", "142") == tiers.Choice("override", "", "", "light")


def test_a_step_keeps_the_tier_it_read(env):
    tiers.write(env, "142", {"dev": "light"})
    step = tiers.carry(env, "dev", "142")
    tiers.write(env, "142", {"dev": "heavy"})
    assert tiers.step(step, "dev", "142") == "light"
    assert tiers.step(tiers.carry(step, "dev", "142"), "dev", "142") == "light"
    assert tiers.step(env, "dev", "142") == "heavy"


def test_observe_runs_standard_whatever_the_record_says_but_a_code_set_tier_applies(env):
    tiers.write(env, "142", {"dev": {"advised": "heavy", "tier": "heavy"}})   # a record of an earlier live period
    assert tiers.step(env, "dev", "142") == "heavy"
    observed = live(env, "observe")
    assert tiers.step(observed, "dev", "142") == "standard"
    assert tiers.step(tiers.carry(observed, "dev", "142"), "dev", "142") == "standard"
    override = observed.with_runtime(tiers={"spec_review": "light"})
    assert tiers.step(override, "spec_review", "142") == "light"


def test_the_episode_is_the_issue_or_the_pr_without_one(env):
    tiers.write(env, "7", {"spec": "light", "review": "light"})
    assert tiers.step(env, "spec", "", "7") == "light"
    assert tiers.step(env, "spec", "142", "7") == "standard"
    assert tiers.step(env, "review", "", "7") == "light"   # the PR-path floor applies in the review step (#746)
    assert tiers.step(env, "screenshot_review", "", "7") == "standard"


# --- eligibility on the tier's model ------------------------------------------------------------

def claude_wrote_on_sonnet(env):
    state = str(env.dirs.state)
    vendors.record_author(state, "7", "claude")
    vendors.record_author_model(state, "7", "claude", "claude-sonnet-5-5")


def pick_review(env):
    return pick.choose(env, "reviewer", "agent", "review", ["claude"], pr="7", issue="142")


def test_a_review_tier_on_the_writers_model_is_still_eligible_for_pick(env, tmp_path, monkeypatch):
    env = with_routes(env, tmp_path, monkeypatch, LIGHT_REVIEW)
    claude_wrote_on_sonnet(env)
    assert pick_review(env) == "claude"
    tiers.write(env, "142", {"review": "light"})
    assert pick_review(env) == "claude"   # on another configured model (#221)


def test_a_saved_retry_keeps_a_same_vendor_reviewer_on_any_tier(env, tmp_path, monkeypatch):
    env = with_routes(env, tmp_path, monkeypatch, LIGHT_REVIEW)
    claude_wrote_on_sonnet(env)
    record = {"action": "retry_step", "role": "reviewer", "failed_vendor": "claude", "exclusions": [],
              "pinned": False}

    def select():
        return recovery.select_vendor(env, record, mode="review", candidates=["claude"], pr="7", issue="142")

    assert recovery.retry_candidates(env, "reviewer", ["claude"], mode="review", pr="7", issue="142") == ["claude"]
    assert select() == "claude"
    tiers.write(env, "142", {"review": "light"})
    assert recovery.retry_candidates(env, "reviewer", ["claude"], mode="review", pr="7", issue="142") == ["claude"]
    assert select() == "claude"


def test_the_spec_fallback_uses_a_distinct_model_even_with_a_light_route(env, tmp_path, monkeypatch):
    env = with_routes(env, tmp_path, monkeypatch,
                      '\n[models.routes.spec_review_light]\ncodex = { model = "codex_fast" }\n')
    for vendor in ("claude", "grok"):
        (env.config.paths.state / f"{vendor}-cooldown-until").write_text("1999999999\n")

    def choose():
        return pick.choose(env, "spec_reviewer", "agent", "review", ["claude", "codex"], issue="142",
                           exclude="codex", other_model="gpt-6.2-sol")

    assert choose() == "codex"   # standard review runs codex_strong, another model than the writer's
    tiers.write(env, "142", {"spec_review": "light"})
    assert choose() == "codex"
    assert dispatch.configure("codex", "spec_review", env.with_runtime(
        issue="142", spec_previous_model="gpt-6.2-sol"))[0] == "gpt-6.2-astra"


@pytest.mark.parametrize("choice, listed, expected", [
    (tiers.Choice("profile", "light", "light", "light"), ["bin/guard.sh"],
     tiers.Choice("profile", "light", "standard", "standard")),
    (tiers.Choice("profile", "light", "light", "light"), None,
     tiers.Choice("profile", "light", "standard", "standard")),
    (tiers.Choice("profile", "light", "light", "light"), [], tiers.Choice("profile", "light", "light", "light")),
    (tiers.Choice("profile", "", "", "light"), ["x"], tiers.Choice("profile", "", "", "standard")),   # legacy scalar
    (tiers.Choice("override", tier="light"), ["x"], tiers.Choice("override", tier="light")),
])
def test_the_path_floor_raises_only_a_profile_light_review(choice, listed, expected):
    calls = []
    assert tiers.path_floor(choice, lambda: calls.append(1) or listed) == expected
    assert calls == ([1] if choice.source == "profile" else [])


def test_the_path_floor_lists_no_files_unless_the_step_requests_light():
    standard = tiers.Choice("profile", "light", "light", "standard")   # observe: light advised, standard requested
    assert tiers.path_floor(standard, lambda: pytest.fail("listed")) == standard
