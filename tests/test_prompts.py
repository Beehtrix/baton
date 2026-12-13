"""Unattended runs cannot answer a skill's confirmation step; the prompts say who does."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from conftest import full_text
from baton import agents, checks, config, initialization, prompts, session

BIN = Path(__file__).resolve().parent.parent / "bin"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "spec-reviser"


def reviser_prompt(vendor, pairs=(), env=None):
    """The spec reviser prompt as the revision loop renders it for VENDOR."""
    return prompts.render_reviser(agents.ADAPTERS[vendor], BIN, list(pairs), env=env)


def text(name):
    """The shipped template with its partials expanded and the checks heading filled in."""
    expanded = prompts.expand_partials((BIN / name).read_text(), (BIN / "partials",), SimpleNamespace(prompt_dir=None))
    return expanded.replace("{{CHECKS_HEADING}}", checks.HEADING)


def test_dev_prompt_takes_the_test_seams_as_confirmed_and_never_blocks_on_a_skill():
    prompt = text("dev-prompt.md")
    assert "`## Test seams`" in prompt
    assert "Never stop with `RESULT: blocked` because a skill wants a confirmation" in prompt


def test_fix_prompts_answer_the_tdd_seam_confirmation():
    for name in ("fix-prompt.md", "codex-fix-prompt.md"):
        assert "`## Test seams`" in text(name), name


def test_spec_reviewer_asks_for_test_seams_and_authors_add_them_as_decidable():
    assert "**Test seams:**" in text("spec-review-prompt.md")
    for vendor in agents.ADAPTERS:
        assert "**Test seams** point is `decidable`" in reviser_prompt(vendor), vendor


@pytest.mark.parametrize("vendor", sorted(agents.ADAPTERS))
@pytest.mark.parametrize("note", ["The issue was last drafted by claude (opus).", "The drafting agent is unknown."])
def test_spec_revisers_are_told_who_drafted_the_issue(vendor, note):
    prompt = reviser_prompt(vendor, [("VENDOR", "agy"), ("OWNER", "alice"), ("AUTHOR_NOTE", note)])
    opening = prompt.splitlines()[0]
    assert opening.startswith("You are the agy agent") and note in opening
    assert "wrote GitHub issue" not in prompt


@pytest.mark.parametrize("vendor", sorted(agents.ADAPTERS))
def test_spec_revisers_treat_an_advisor_adoption_as_the_advisor_not_the_owner(vendor):
    prompt = " ".join(reviser_prompt(vendor).split())
    assert "`<advisor-adoption>` block is the advisor, not the owner" in prompt
    assert "owner comments, including one that lands after the adoption, still win over it" in prompt


def test_dev_prompt_delivers_the_whole_issue_or_answers_too_large():
    prompt = text("dev-prompt.md")
    assert "Deliver every remaining acceptance item in this one PR" in prompt
    assert "`RESULT: too-large <one-line reason>`" in prompt
    assert "partial slice" not in prompt and "## Acceptance advanced" not in prompt
    assert "Implement the next safely deployable slice" not in prompt


HUMAN_ONLY = "real credentials, a third-party account or a person's judgement"


def test_every_dev_review_and_fix_prompt_carries_the_human_only_rule():
    vendors = ("", "codex-", "grok-", "agy-", "stub-")
    names = ["dev-prompt.md"] + [f"{v}{kind}-prompt.md" for v in vendors for kind in ("review", "fix")]
    for name in names:
        prompt = text(name)
        assert HUMAN_ONLY in prompt and "`## Checks to verify`" in prompt, name
        if "review" in name:
            assert "is not \"an acceptance criterion of the issue not met\"" in prompt, name
            assert "a new dev PR is complete-only" in prompt, name


def test_dev_prompt_keeps_closing_keywords_to_its_own_issue():
    assert "To mention another issue, write its number without one" in text("dev-prompt.md")


def test_fix_prompts_route_description_fixes_through_the_runner():
    for name in ("fix-prompt.md", "codex-fix-prompt.md"):
        prompt = text(name)
        assert "`{{PR_DESCRIPTION_FILE}}`" in prompt, name
        assert "`{{REPLY_FILE}}.body`" in prompt, name
        assert "adopt a description review point" in prompt, name
        assert "make that description inaccurate" in prompt, name
        assert "keeping the task relation" in prompt, name
        assert "`TASK: complete`" in prompt and "Do not change a complete PR to partial" in prompt, name
        assert "allowed only for issue #{{ISSUE}}" in prompt, name
        assert "Mention any other issue by its number without a keyword" in prompt, name


def test_fix_prompts_answer_nits_in_the_form_the_runner_reads():
    for name in ("fix-prompt.md", "codex-fix-prompt.md", "grok-fix-prompt.md", "stub-fix-prompt.md"):
        assert "`## Nits` section" in text(name), name
        assert "`- <citation> adopted — what you changed`" in text(name), name


def test_spec_review_knows_the_e2e_gate():
    # The gate is a repository's Playwright convention: it reaches the reviewer through the repo's notes.
    assert "## E2E gate" in prompts.render(BIN / "spec-review-prompt.md", [])


def test_the_implementer_leaves_the_e2e_gate_to_the_runner():
    assert "the runner runs it before pushing" in prompts.render(BIN / "dev-prompt.md", [])


def test_the_repositorys_e2e_hook_fills_its_notes():
    prompt = prompts.render(BIN / "dev-prompt.md", [("WORKTREE", "/wt")])
    assert "{{E2E_HOOK}}" not in prompt and "/hooks/e2e.sh /wt [playwright arguments]" in prompt


# --- #326 slice 1b: the prompts name no repository; the repository's own docs and config fill in ---

TEMPLATES = sorted(p.name for p in BIN.glob("*-prompt.md"))
PROJECT_WORDS = re.compile(r"principles\.md|docs/architecture|\bP-[0-9]|Linear|task ci:changed"
                           r"|Playwright|jsdom|sub-project")


@pytest.mark.parametrize("name", TEMPLATES)
def test_templates_carry_no_project_conventions(name):
    found = {m.group(0) for m in PROJECT_WORDS.finditer(text(name))}
    assert not found, f"{name}: {sorted(found)}"


def other_repo(tmp_path, **extra):
    """A Session for another project, built from the shipped config with a different [[repos]] entry."""
    source = full_text()
    body = '\n'.join([
        '[[repos]]', 'gh_repo = "acme/shop"', 'owner = "alice"', 'ci_fixable_checks = []',
        'scan_areas = []', 'env_files = "~/e"', 'secret_env_file = "~/e/s"', 'secret_env_keys = []', 'tmp_prefixes = []',
        'ci_command = "make check BASE={base}"', f'prompt_dir = "{extra.get("prompt_dir", "")}"',
        'verify_hook = ""', 'e2e_hook = ""', 'gate_hook = ""', 'nightly_hook = ""', 'gate_target = ""', 'gate_option = ""', '',
        '[repos.areas]', '', '[repos.env]', '', '[repos.prompt_notes]', *extra.get("notes", []), '', ''])
    source = re.sub(r"(?ms)^\[\[repos\]\]\n.*?(?=^\[models\])", body, source).replace("scan = true", "scan = false")
    path = tmp_path / "config.toml"
    path.write_text(source)
    (tmp_path / "bin").symlink_to(BIN)
    c = config.load(path, home=tmp_path)
    return session.Session(c, initialization.Runtime(), {}, tmp_path)


def test_render_fills_the_repository_owner_repo_and_ci_command(tmp_path):
    env = other_repo(tmp_path)
    spec = reviser_prompt("claude", [("ISSUE", "7")], env=env)
    fix = prompts.render(BIN / "verify-fix-prompt.md", [("BASE", "abc123")], env=env)
    assert "(`alice`)" in spec and "{{OWNER}}" not in spec and "acme/shop" in spec
    assert "`make check BASE=abc123`" in fix
    assert "{{REPO_NOTES}}" not in spec and "\n\n\n" not in spec


def test_notes_reach_only_their_template_and_data_is_never_expanded(tmp_path):
    env = other_repo(tmp_path, notes=['dev = "Run `bin/smoke {{WORKTREE}}` before you finish."'])
    dev = prompts.render(BIN / "dev-prompt.md", [("WORKTREE", "/w"), ("CONTEXT_FILE", "{{OWNER}}")], env=env)
    review = prompts.render(BIN / "review-prompt.md", [], env=env)
    assert "Run `bin/smoke /w` before you finish." in dev and "Run `bin/smoke" not in review
    assert "`{{OWNER}}` first" in dev    # caller data stays data


def test_a_prompt_dir_overrides_a_template_by_name(tmp_path):
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "spec-prompt.md").write_text("Scan {{GH_REPO}} for {{OWNER}}.\n")
    env = other_repo(tmp_path, prompt_dir=str(custom))
    assert prompts.render(BIN / "spec-prompt.md", [], env=env) == "Scan acme/shop for alice."
    assert prompts.render(BIN / "review-prompt.md", [], env=env).startswith("You are running unattended")


# --- #28: an agent tries before it claims a limitation, and runs the terminal checks itself ---

TRY_FIRST = "try it once and quote the command and its exact error"
RUN_IT = "run it yourself and report its output"
UNPROVEN = "without the quoted command and its exact error is Must fix"


@pytest.mark.parametrize("name", ["dev-prompt.md", "fix-prompt.md", "codex-fix-prompt.md",
                                  "grok-fix-prompt.md", "stub-fix-prompt.md"])
def test_authors_try_before_claiming_a_limit_and_run_terminal_checks(name):
    prompt = text(name)
    assert TRY_FIRST in prompt
    assert RUN_IT in prompt


@pytest.mark.parametrize("name", ["review-prompt.md", "codex-review-prompt.md", "grok-review-prompt.md",
                                  "stub-review-prompt.md"])
def test_reviewers_flag_an_unproven_limitation(name):
    assert UNPROVEN in text(name)


@pytest.mark.parametrize("name", [*sorted(agents.ADAPTERS), "spec-review-prompt.md"])
def test_spec_prompts_keep_the_gate_line_and_the_owners_manual_checks(name):
    prompt = reviser_prompt(name) if name in agents.ADAPTERS else text(name)
    assert "the text of `## E2E gate`, with blank lines and whitespace around it ignored, is exactly one line" in prompt
    assert "Blank lines or whitespace around that line are not a finding and need no edit" in prompt
    assert "raises a broken gate as a `decidable` point" in prompt
    assert "the point comes back to the reviser" in prompt
    assert "`## Checks to verify`" in prompt and "{{>" not in prompt


@pytest.mark.parametrize("name", ["spec-prompt.md", "spec-review-prompt.md"])
def test_the_gate_rule_lives_only_in_its_partial(name):
    template = (BIN / name).read_text()
    assert "{{> gate-rule}}" in template and "Runner sections" not in template


# --- #38: the verify-fix agent keeps to simple commands and retries a refused one ---

KEY = "A command refused for its form"
HABIT = "Don't infer the runner from habit"
SHELL_TEMPLATES = ("dev-prompt.md", "verify-fix-prompt.md", "conflict-fix-prompt.md")


def render_for(name, vendor, tmp_path):
    repo = other_repo(tmp_path)
    pairs = [("VENDOR", vendor), ("FAILURE", "boom"), ("FAILURE_FILE", "/f")]
    return prompts.render(BIN / name, pairs, env=repo, adapter=agents.ADAPTERS[vendor])


@pytest.mark.parametrize("name", SHELL_TEMPLATES)
def test_a_claude_render_delivers_the_shared_shell_rules_once(tmp_path, name):
    prompt = render_for(name, "claude", tmp_path)
    assert prompt.count(KEY) == 1 and prompt.count(HABIT) == 1
    assert "Quote paths containing parentheses, brackets or spaces" in prompt and "variable assignments" in prompt
    assert "Treat any denial beginning with `baton guard:` as final" in prompt
    assert "Quote the command and its exact error" in prompt
    assert "`make check BASE=origin/main`" in prompt   # the CI command, substituted in the partial
    assert "{{>" not in prompt and "{{SHELL" not in prompt


@pytest.mark.parametrize("vendor", ["codex", "grok", "agy", "stub"])
@pytest.mark.parametrize("name", SHELL_TEMPLATES)
def test_other_vendors_keep_plain_shell_guidance(tmp_path, name, vendor):
    prompt = render_for(name, vendor, tmp_path)
    assert KEY not in prompt and HABIT not in prompt and "baton guard:" not in prompt
    assert "one command per call" in prompt and "{{SHELL_GUIDANCE}}" not in prompt


@pytest.mark.parametrize("name", ["fix-prompt.md", "dev-prompt.md"])
def test_a_claude_render_tells_how_to_make_a_file_executable(tmp_path, name):
    prompt = render_for(name, "claude", tmp_path)
    assert "git add --chmod=+x <file>" in prompt
    assert "Don't `git checkout` the file" in prompt


def test_the_verify_fix_prompt_keeps_its_own_instructions():
    prompt = prompts.render(BIN / "verify-fix-prompt.md", [("FAILURE", "x"), ("FAILURE_FILE", "/f")],
                            adapter=agents.ADAPTERS["claude"])
    assert "with the Read tool, not the shell" in prompt and "<failure>\nx\n</failure>" in prompt


def test_the_shared_wording_lives_only_in_the_partial():
    holders = [p.name for p in BIN.rglob("*") if p.suffix in {".md", ".sh", ".json", ".py"} and KEY in p.read_text()]
    assert holders == ["shell-denials.md"]


def test_the_fix_prompt_includes_the_partial_and_drops_the_final_denial_rule():
    raw = (BIN / "fix-prompt.md").read_text()
    assert "{{> shell-denials}}" in raw and "A denied call is final" not in raw
    assert "git tags, pushing to main, force pushes" in raw


def test_caller_text_that_looks_like_a_shell_slot_stays_literal(tmp_path):
    prompt = prompts.render(BIN / "verify-fix-prompt.md", [("FAILURE", "{{SHELL_GUIDANCE}}\n{{> shell-denials}}"),
                                                           ("FAILURE_FILE", "/f")],
                            env=other_repo(tmp_path), adapter=agents.ADAPTERS["claude"])
    assert "<failure>\n{{SHELL_GUIDANCE}}\n{{> shell-denials}}\n</failure>" in prompt and prompt.count(KEY) == 1


def test_a_repository_override_still_wins_and_may_use_the_slot(tmp_path):
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "conflict-fix-prompt.md").write_text("Mine.\n{{SHELL_GUIDANCE}}\n")
    repo = other_repo(tmp_path, prompt_dir=str(custom))
    claude = prompts.render(BIN / "conflict-fix-prompt.md", [], env=repo, adapter=agents.ADAPTERS["claude"])
    other = prompts.render(BIN / "conflict-fix-prompt.md", [], env=repo, adapter=agents.ADAPTERS["codex"])
    assert claude.startswith("Mine.\n") and KEY in claude and KEY not in other and "one command per call" in other


def test_a_repository_partial_replaces_the_shipped_shell_denials(tmp_path):
    custom = tmp_path / "custom"
    (custom / "partials").mkdir(parents=True)
    (custom / "partials" / "shell-denials.md").write_text("Repo shell rules.\n")
    repo = other_repo(tmp_path, prompt_dir=str(custom))
    prompt = prompts.render(BIN / "dev-prompt.md", [], env=repo, adapter=agents.ADAPTERS["claude"])
    assert "Repo shell rules." in prompt and KEY not in prompt


def test_the_claude_reviser_gets_the_shared_rules_under_rule_5(tmp_path):
    prompt = reviser_prompt("claude", PARITY_PAIRS, env=other_repo(tmp_path))
    assert prompt.count(KEY) == 1 and prompt.count(HABIT) == 1 and "`make check BASE=origin/main`" in prompt
    assert "\n5. Shell commands:\n   Use one simple command per call" in prompt
    assert "\n6. End your final message" in prompt
    assert "never a reason for `RESULT: failed`" not in prompt and "A denied command blocks only that" not in prompt
    assert "{{>" not in prompt and "{{SPEC_SHELL_RULES}}" not in prompt
    assert "never a reason for `RESULT: failed`" not in agents.ADAPTERS["claude"].SPEC_TEXT.get("SPEC_SHELL_RULES", "")


@pytest.mark.parametrize("vendor", ["codex", "agy", "grok", "stub"])
def test_other_revisers_do_not_get_the_shared_rules(tmp_path, vendor):
    prompt = reviser_prompt(vendor, PARITY_PAIRS, env=other_repo(tmp_path))
    assert KEY not in prompt and HABIT not in prompt


def test_the_prompt_cli_gives_the_claude_reviser_the_shared_rules(tmp_path):
    other_repo(tmp_path)
    shutil.copytree(BIN.parent / "baton", tmp_path / "baton", ignore=shutil.ignore_patterns("__pycache__"))
    args = [arg for pair in PARITY_PAIRS for arg in pair]
    result = subprocess.run([sys.executable, "-m", "baton.prompts", "bin/spec-prompt.md", *args],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0 and result.stdout.count(KEY) == 1


@pytest.mark.parametrize("vendor", ["grok", "stub"])
def test_the_prompt_cli_honours_the_vendor_for_a_shared_template_name(tmp_path, vendor):
    other_repo(tmp_path)
    shutil.copytree(BIN.parent / "baton", tmp_path / "baton", ignore=shutil.ignore_patterns("__pycache__"))
    pairs = [("VENDOR", vendor) if key == "VENDOR" else (key, value) for key, value in PARITY_PAIRS]
    args = [arg for pair in pairs for arg in pair]
    result = subprocess.run([sys.executable, "-m", "baton.prompts", "bin/spec-prompt.md", *args],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert KEY not in result.stdout and "baton guard:" not in result.stdout


def test_a_claude_override_keeps_a_standalone_spec_shell_placeholder(tmp_path):
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "spec-prompt.md").write_text("Mine.\n## Shell\n{{SPEC_SHELL_RULES}}\n")
    repo = other_repo(tmp_path, prompt_dir=str(custom))
    prompt = reviser_prompt("claude", PARITY_PAIRS, env=repo)
    assert "{{SPEC_SHELL_RULES}}" not in prompt and "{{>" not in prompt
    assert prompt.count(KEY) == 1 and "never a reason for `RESULT: failed`" not in prompt


def test_a_claude_override_keeps_an_inline_spec_shell_placeholder(tmp_path):
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "spec-prompt.md").write_text("Mine.\n- Shell guidance: {{SPEC_SHELL_RULES}} (end)\n")
    repo = other_repo(tmp_path, prompt_dir=str(custom))
    prompt = reviser_prompt("claude", PARITY_PAIRS, env=repo)
    assert "{{SPEC_SHELL_RULES}}" not in prompt and "{{>" not in prompt
    assert prompt.count(KEY) == 1 and "never a reason for `RESULT: failed`" not in prompt



def test_a_claude_override_resolves_every_inline_spec_shell_placeholder_on_a_line(tmp_path):
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "spec-prompt.md").write_text("Mine.\n- Shell: {{SPEC_SHELL_RULES}} and {{SPEC_SHELL_RULES}} (end)\n")
    repo = other_repo(tmp_path, prompt_dir=str(custom))
    prompt = reviser_prompt("claude", PARITY_PAIRS, env=repo)
    assert "{{SPEC_SHELL_RULES}}" not in prompt and "{{>" not in prompt
    assert prompt.count(KEY) == 2 and "- Shell:" in prompt and "and" in prompt and "(end)" in prompt
    assert "never a reason for `RESULT: failed`" not in prompt

# --- shared partials (#94) ---------------------------------------------------------------

def first_line(name):
    return (BIN / "partials" / f"{name}.md").read_text().splitlines()[0].replace("{{CHECKS_HEADING}}", checks.HEADING)


@pytest.mark.parametrize("name, role_partial", [
    ("dev-prompt.md", None),
    ("fix-prompt.md", "fix-reply"), ("codex-fix-prompt.md", "fix-reply"), ("grok-fix-prompt.md", "fix-reply"),
    ("stub-fix-prompt.md", "fix-reply"),
    ("review-prompt.md", "checks-review"), ("codex-review-prompt.md", "checks-review"),
    ("grok-review-prompt.md", "checks-review"),
    *((vendor, "checks-keep") for vendor in sorted(agents.ADAPTERS)),
])
def test_every_vendors_prompt_carries_the_shared_rules_under_the_new_heading(tmp_path, name, role_partial):
    def rendered(env):
        return reviser_prompt(name, env=env) if name in agents.ADAPTERS else prompts.render(BIN / name, [], env=env)

    out = rendered(other_repo(tmp_path))
    assert "{{>" not in out and "{{CHECKS_HEADING}}" not in out and "Manual checks" not in out
    assert first_line("checks-rules") in out
    if role_partial:
        assert first_line(role_partial) in out

    custom = tmp_path / "custom"
    (custom / "partials").mkdir(parents=True)
    (custom / "partials" / "checks-rules.md").write_text("Our own rules for ## {{CHECKS_HEADING}}.\n")
    overridden = rendered(other_repo(custom, prompt_dir=str(custom)))
    assert "Our own rules for ## Checks to verify." in overridden and first_line("checks-rules") not in overridden
    if role_partial:
        assert first_line(role_partial) in overridden


# --- the base note and the no-GitHub sentence (#412) --------------------------------------

REVIEW_TEMPLATES = [f"{prefix}review-prompt.md" for prefix in ("", "codex-", "grok-", "agy-", "stub-")]
ACCESS_EXCEPTION = "(fetching `origin/main` excepted: the base note governs it)"
NOT_WRITER_OR_REVIEW = {"conflict-fix-prompt.md", "verify-fix-prompt.md", "spec-review-prompt.md",
                        "screenshot-review-prompt.md",
                        "stub-dev-prompt.md"}   # no run renders it: dev.py renders dev-prompt.md for every vendor
NO_GITHUB = "You have no GitHub access, by design: no `git push`, `gh`, `git fetch` or tags; the runner does them."


def by_role(*suffixes):
    return {name for name in TEMPLATES if name.endswith(suffixes) and name not in NOT_WRITER_OR_REVIEW}


def includes(name, partial):
    """Whether the template NAME pulls in PARTIAL, on a line of its own or through another partial."""
    used = set()
    prompts.expand_partials((BIN / name).read_text(), (BIN / "partials",), SimpleNamespace(prompt_dir=None), used)
    return partial in used


def test_every_writer_and_review_template_includes_the_base_note():
    names = by_role("dev-prompt.md", "fix-prompt.md", "review-prompt.md")
    assert set(REVIEW_TEMPLATES) < names
    assert not [name for name in sorted(names) if not includes(name, "base-note")]


def test_the_templates_without_github_access_share_one_sentence():
    # The claude reviewer may fetch a cut issue or PR itself, so it is not one of them.
    names = by_role("dev-prompt.md", "fix-prompt.md", "review-prompt.md", "spec-prompt.md") - {"review-prompt.md"}
    names |= {"spec-review-prompt.md", "conflict-fix-prompt.md"}
    assert not [name for name in sorted(names) if not includes(name, "no-github")]
    for name in TEMPLATES:
        assert "do not run `git fetch`" not in (BIN / name).read_text(), name   # only the base note says it
        assert "You have no GitHub access" not in (BIN / name).read_text(), name
    assert (BIN / "partials" / "no-github.md").read_text().strip() == NO_GITHUB


EXACT_ERROR_OVERRIDE = (
    "overrides any rule that asks for the quoted command and exact error of an access limitation, "
    "including when a writer reports that no `origin/main` was available")
FETCH_PREREQUISITE = (
    "skipping the agent-side fetch, including when no `origin/main` is available, satisfies that prerequisite")


@pytest.mark.parametrize("name", REVIEW_TEMPLATES)
def test_only_writers_are_instructed_to_run_ci_when_main_is_unavailable(tmp_path, name):
    out = prompts.render(BIN / name, [("BASE_FACTS", "Base facts: No `origin/main` is available now.")],
                         env=other_repo(tmp_path))
    assert ("When the facts say no `origin/main` is available, writers should run the repository's CI "
            "as they can and report the result.") in out


@pytest.mark.parametrize("name", REVIEW_TEMPLATES)
def test_reviews_still_require_an_open_legacy_partial_pr_that_delivers_everything_to_close_its_issue(tmp_path, name):
    out = prompts.render(BIN / name, [], env=other_repo(tmp_path))
    assert "whose acceptance items main plus this PR now all deliver must become `complete`" in out
    assert "does not keep a legacy partial PR `partial`" in out


@pytest.mark.parametrize("name", REVIEW_TEMPLATES)
def test_review_instructions_except_the_fetch_from_their_must_fix_rules(tmp_path, name):
    facts = ("BASE_FACTS", "Base facts: the writer's base is unknown. The writer had no `origin/main` available. "
             "No `origin/main` is available now.")
    shipped = prompts.render(BIN / name, [facts], env=other_repo(tmp_path))
    must_fix = re.search(r"\*\*Must fix\*\*: .*?(?=- \*\*Nit\*\*)", shipped, re.S)[0]
    assert must_fix.count("without the quoted command") == 1
    assert f"without the quoted command and its exact error is Must fix {ACCESS_EXCEPTION}" in must_fix
    assert re.search(r"a rule in AGENTS\.md( or a principle)? broken " + re.escape(ACCESS_EXCEPTION), must_fix)
    assert EXACT_ERROR_OVERRIDE in shipped and facts[1] in shipped

    custom = tmp_path / "custom"
    (custom / "partials").mkdir(parents=True)
    (custom / "partials" / "base-note.md").write_text(
        "Our base rule, also when no `origin/main` is available.\n{{BASE_FACTS}}\n")
    overridden = prompts.render(BIN / name, [facts], env=other_repo(custom, prompt_dir=str(custom)))
    assert "Our base rule, also when no `origin/main` is available." in overridden and facts[1] in overridden


@pytest.mark.parametrize("name", ["dev-prompt.md", *REVIEW_TEMPLATES])
def test_the_repository_fetch_prerequisite_is_excused_when_main_is_unavailable(tmp_path, name):
    facts = ("BASE_FACTS", "Base facts: no `origin/main` is available.")
    out = prompts.render(BIN / name, [facts], env=other_repo(tmp_path))
    assert FETCH_PREREQUISITE in out
    assert facts[1] in out
    if name == "dev-prompt.md":
        rule, = [line for line in out.splitlines() if line.startswith("1. Read and follow `AGENTS.md`")]
        assert ACCESS_EXCEPTION in rule


def test_a_caller_value_that_looks_like_a_partial_stays_data(tmp_path):
    out = prompts.render(BIN / "dev-prompt.md", [("RESUME_NOTE", "{{> checks-rules}}")], env=other_repo(tmp_path))
    assert "{{> checks-rules}}" in out.splitlines()


def test_an_unknown_partial_is_an_error(tmp_path):
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "spec-prompt.md").write_text("Scan.\n{{> nope}}\n")
    with pytest.raises(ValueError, match="unknown prompt partial"):
        prompts.render(BIN / "spec-prompt.md", [], env=other_repo(tmp_path, prompt_dir=str(custom)))


def test_a_partial_can_include_another_partial_with_the_marker_indent(tmp_path):
    shipped = tmp_path / "partials"
    shipped.mkdir()
    (shipped / "outer.md").write_text("one\n{{> inner}}\n")
    (shipped / "inner.md").write_text("two\n")
    out = prompts.expand_partials("a\n  {{> outer}}\nb\n", (shipped,), SimpleNamespace(prompt_dir=None))
    assert out == "a\n  one\n  two\nb\n"


def test_a_base_note_included_by_a_partial_is_not_added_again(tmp_path):
    out = prompts.render(BIN / "agy-review-prompt.md", [("BASE_FACTS", "THE-FACTS")], env=other_repo(tmp_path))
    assert out.count("THE-FACTS") == 1


def test_partials_that_include_each_other_are_an_error(tmp_path):
    shipped = tmp_path / "partials"
    shipped.mkdir()
    (shipped / "loop.md").write_text("{{> loop}}\n")
    with pytest.raises(ValueError, match="too deep"):
        prompts.expand_partials("{{> loop}}\n", (shipped,), SimpleNamespace(prompt_dir=None))


# --- #426: one spec reviser template; each adapter declares its own words ------------------

PARITY_PAIRS = [("VENDOR", "somevendor"), ("ISSUE", "7"), ("GH_REPO", "acme/shop"), ("WORKTREE", "/wt"),
                ("BRANCH", "spec/issue-7"), ("ROUND", "2"), ("CONTEXT_FILE", "/ctx/issue-7.md"),
                ("OUT", "/scratch/spec-7-2"), ("AUTHOR_NOTE", "The drafting agent is unknown.")]
# The fixtures are the renders of the templates this one replaced; legacy.md is the Claude wording Grok and stub keep.
PARITY = {"claude": "claude", "grok": "legacy", "stub": "legacy", "codex": "codex", "agy": "agy"}


@pytest.mark.parametrize("vendor", sorted(agents.ADAPTERS))
def test_each_adapters_reviser_prompt_is_what_its_own_template_rendered(tmp_path, vendor):
    out = reviser_prompt(vendor, PARITY_PAIRS, env=other_repo(tmp_path))
    assert out == (FIXTURES / f"{PARITY[vendor]}.md").read_text()


@pytest.mark.parametrize("vendor", ["codex", "agy"])
def test_reviser_finds_partials_beside_shared_template_symlink_target(tmp_path, vendor):
    self_dir = tmp_path / "linked-templates"
    self_dir.mkdir()
    (self_dir / "spec-prompt.md").symlink_to(BIN / "spec-prompt.md")

    out = prompts.render_reviser(agents.ADAPTERS[vendor], self_dir, PARITY_PAIRS, env=other_repo(tmp_path))
    assert out == (FIXTURES / f"{vendor}.md").read_text()


@pytest.mark.parametrize(("name", "vendor"), [
    ("spec-prompt.md", "claude"),
    ("codex-spec-prompt.md", "codex"),
    ("agy-spec-prompt.md", "agy"),
])
def test_prompt_cli_renders_each_reviser_lookup_name(tmp_path, name, vendor):
    other_repo(tmp_path)
    shutil.copytree(BIN.parent / "baton", tmp_path / "baton", ignore=shutil.ignore_patterns("__pycache__"))
    args = [arg for pair in PARITY_PAIRS for arg in pair]

    result = subprocess.run([sys.executable, "-m", "baton.prompts", f"bin/{name}", *args],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout == (FIXTURES / f"{vendor}.md").read_text()


def test_one_shipped_spec_reviser_template():
    assert sorted(p.name for p in BIN.glob("*spec-prompt.md")) == ["spec-prompt.md"]


@pytest.mark.parametrize("vendor", sorted(agents.ADAPTERS))
def test_reviser_prompts_carry_no_project_conventions(tmp_path, vendor):
    assert not PROJECT_WORDS.findall(reviser_prompt(vendor, PARITY_PAIRS, env=other_repo(tmp_path)))


def test_an_override_of_spec_prompt_reaches_only_the_adapters_that_look_it_up(tmp_path):
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "spec-prompt.md").write_text("Our reviser.\n")
    env = other_repo(tmp_path, prompt_dir=str(custom))
    assert reviser_prompt("claude", PARITY_PAIRS, env=env) == "Our reviser."
    for vendor in ("codex", "agy"):
        shipped = (FIXTURES / f"{vendor}.md").read_text()
        assert reviser_prompt(vendor, PARITY_PAIRS, env=env) == shipped, vendor


def test_each_adapter_takes_its_own_override_and_notes(tmp_path):
    custom = tmp_path / "custom"
    custom.mkdir()
    names = {"claude": "spec", "codex": "codex-spec", "agy": "agy-spec"}
    for vendor, name in names.items():
        (custom / f"{name}-prompt.md").write_text(f"Override for {vendor}.\n{{{{REPO_NOTES}}}}\n")
    env = other_repo(tmp_path, prompt_dir=str(custom),
                     notes=[f'{name} = "Notes for {vendor}."' for vendor, name in names.items()])
    for vendor in names:
        assert reviser_prompt(vendor, env=env) == f"Override for {vendor}.\nNotes for {vendor}.", vendor


# --- #458: the spec loop revises the issue and never adds an ADR or changes a decision ------

def one_line(s):
    return " ".join(s.split())


def test_reviser_prompt_sends_adr_decisions_to_the_owner():
    out = one_line(reviser_prompt("claude", PARITY_PAIRS))
    assert "can change freely" not in out
    assert "If you escalate anything, end with a `### Questions for the owner` list" not in out
    assert "### Decisions for the owner" in out and "### Questions for the owner" in out
    assert "adds no ADR and changes no decision" in out
    assert "revert your own earlier ADR edits" in out
    assert "git show origin/main:docs/adr/" in out
    assert "even when it differs from your proposal" in out
    assert "supersedes the old one" in out and "Superseded by ADR-NNNN" in out
    assert "names the rules it amends" in out and "(amended by ADR NNNN)" in out
    assert "amends it instead" in out
    assert "one heading per kind of escalation present" in out
    assert "implementation choice" in out


def test_reviewer_prompt_marks_adr_decision_points_owner_and_blocks_accept():
    out = one_line(text("spec-review-prompt.md"))
    assert "can change freely" not in out
    assert "marked `owner`, not `decidable`" in out
    assert "never `accept`" in out and "adds an ADR file or changes an ADR's decision" in out
    assert "git show origin/main:docs/adr/" in out
    assert "even when that choice differs from the reviser's proposal" in out
    assert "supersedes the old ADR" in out
    assert "read the old ADR on `origin/main`" in out and "Superseded by ADR-NNNN" in out
    assert "or amends named rules of it" in out and "(amended by ADR NNNN)" in out
    assert "Either form resolves the point" in out


def test_an_owner_comment_resolves_an_owner_point_and_an_adr_is_checked_only_when_linked():
    """#812: whether a point needs an ADR is the owner's call; a merged ADR is checked only when linked."""
    review = one_line(text("spec-review-prompt.md"))
    assert "an owner comment (one that doesn't start with `<!-- baton`) that answers an `owner` point resolves it" in review
    assert "When the answer says no ADR is needed" in review and "the point is closed: don't raise it again" in review
    assert "note any disagreement under the verdict, never as a point" in review
    assert "Only when the answer links an ADR as the record of the owner's choice, read it on `origin/main`" in review
    reviser = one_line(reviser_prompt("claude", PARITY_PAIRS))
    assert "When the answer says no ADR is needed, follow it in the issue body and don't escalate the point again" in reviser
    assert "Only when the answer links an ADR as the record of the owner's choice" in reviser


MILESTONE = "Commit locally each time a step of the work is complete and its tests pass"


@pytest.mark.parametrize("name", ["dev-prompt.md", "fix-prompt.md", "codex-fix-prompt.md", "grok-fix-prompt.md",
                                  "agy-fix-prompt.md", "stub-fix-prompt.md"])
def test_dev_and_fix_prompts_ask_for_a_commit_at_each_green_step(name):
    prompt = text(name)
    assert MILESTONE in prompt
    assert "refactor in its own commit" in prompt


@pytest.mark.parametrize("vendor", sorted(agents.ADAPTERS))
def test_spec_revision_prompt_commits_adr_edits_without_a_final_ci_run(vendor):
    prompt = reviser_prompt(vendor)
    assert MILESTONE not in prompt
    assert "commit each ADR edit as soon as it is complete" in prompt
    assert "one commit is fine" not in prompt
    assert "a check you are not permitted to run is reported as not run and does not block the commit" in prompt
    assert "there is no final CI run in this role" in prompt
    assert "changes only the issue body needs no commit" in prompt


def test_agy_spec_prompt_lets_an_unrunnable_check_not_block_the_adr_commit():
    prompt = reviser_prompt("agy")
    assert "A check that needs another command is reported as not run." in prompt
    assert "does not block the commit" in prompt


def test_shared_commit_prompt_lets_the_last_milestone_commit_satisfy_the_pre_ci_commit():
    partial = (BIN / "partials" / "milestone-commits.md").read_text()
    assert "in addition to" not in partial
    assert "last milestone commit" in partial


def test_the_shared_commit_prompt_makes_no_promise_about_interrupted_runs():
    assert "interrupted" not in (BIN / "partials" / "milestone-commits.md").read_text()


# --- #526: agents shoot screenshots and run e2e only through the repository's e2e hook ---

HOOK_TEMPLATES = ("dev-prompt.md", "fix-prompt.md", "codex-fix-prompt.md", "grok-fix-prompt.md", "agy-fix-prompt.md",
                  "stub-fix-prompt.md", "verify-fix-prompt.md")


@pytest.mark.parametrize("name", HOOK_TEMPLATES)
def test_prompts_name_the_e2e_hook_only_when_it_is_set(tmp_path, name):
    pairs = [("WORKTREE", "/wt"), ("SHOTS_DIR", "/shots")]
    hook = str(session.resolve(None).repo.e2e_hook)
    assert hook.startswith("/")
    set_prompt = prompts.render(BIN / name, pairs)
    empty_prompt = prompts.render(BIN / name, pairs, env=other_repo(tmp_path))
    assert f"`{hook} /wt [playwright arguments]`" in set_prompt
    assert hook not in empty_prompt and "e2e.sh" not in empty_prompt
    assert "prompt_notes" not in set_prompt and "prompt_notes" not in empty_prompt
    assert "{{E2E_HOOK}}" not in set_prompt and "{{E2E_HOOK}}" not in empty_prompt


def test_claude_settings_allow_the_e2e_hook_and_no_command_runner():
    import fnmatch
    import json
    allow = json.loads((BIN / "settings.json").read_text())["permissions"]["allow"]
    globs = [e[len("Bash("):-1] for e in allow if e.startswith("Bash(")]

    def matching(command):
        return [g for g in globs if fnmatch.fnmatchcase(command, g)]
    assert matching("fnm exec --using=x -- pnpm exec playwright test") == []
    assert len(matching("/opt/x/baton/hooks/e2e.sh /wt e2e/zz-shots.spec.ts")) == 1


def test_the_screenshot_naming_rule_lives_in_one_partial():
    holders = [p.relative_to(BIN).as_posix() for p in BIN.rglob("*.md") if "NN-<slug>-<variant>.png" in p.read_text()]
    assert holders == ["partials/screenshots.md"]


def test_an_empty_shots_dir_tells_the_agent_to_take_no_screenshots():
    prompt = prompts.render(BIN / "fix-prompt.md", [("WORKTREE", "/wt"), ("SHOTS_DIR", "")])
    assert "If that path is empty, take no screenshots" in prompt and "{{SHOTS_DIR}}" not in prompt


MUST_FIX_TEMPLATES = ("review-prompt.md", "codex-review-prompt.md", "grok-review-prompt.md", "agy-review-prompt.md",
                    "stub-review-prompt.md", "screenshot-review-prompt.md")


@pytest.mark.parametrize("name", MUST_FIX_TEMPLATES)
def test_every_review_template_renders_the_shared_must_fix_classes_once(tmp_path, name):
    prompt = prompts.render(BIN / name, [], env=other_repo(tmp_path), adapter=agents.ADAPTERS["claude"])
    assert prompt.count("`1. [test] path:line — what is wrong — what to do`") == 1
    assert prompt.count("- `payments`:") == 1 and "{{>" not in prompt
    assert "numbered; each item" not in prompt


def test_a_repository_template_replaces_the_shipped_review_with_or_without_the_partial(tmp_path):
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "review-prompt.md").write_text("Mine.\n")
    (custom / "codex-review-prompt.md").write_text("Mine too.\n{{> must-fix-classes}}\n")
    repo = other_repo(tmp_path, prompt_dir=str(custom))
    plain = prompts.render(BIN / "review-prompt.md", [], env=repo, adapter=agents.ADAPTERS["claude"])
    opted = prompts.render(BIN / "codex-review-prompt.md", [], env=repo, adapter=agents.ADAPTERS["codex"])
    assert plain.startswith("Mine.") and "[test] path:line" not in plain
    assert opted.startswith("Mine too.") and opted.count("[test] path:line") == 1


# --- #574: reviews compare new code against the repository's existing implementations ----------

EXISTING_CODE_SENTENCE = "search the repository (outside the diff) for an existing implementation of the same job"
WITHIN_DIFF_SENTENCE = "blocks added together in the diff that repeat the same logic or test setup"


@pytest.mark.parametrize("name", REVIEW_TEMPLATES)
def test_every_review_template_renders_the_existing_code_check_once(tmp_path, name):
    prompt = prompts.render(BIN / name, [], env=other_repo(tmp_path), adapter=agents.ADAPTERS["claude"])
    assert prompt.count(EXISTING_CODE_SENTENCE) == 1
    assert prompt.count(WITHIN_DIFF_SENTENCE) == 1
    assert "Must fix of class `other`" in prompt and "{{>" not in prompt


@pytest.mark.parametrize("name", REVIEW_TEMPLATES)
def test_review_templates_include_the_existing_code_partial_without_its_text(name):
    assert includes(name, "existing-code-review")
    assert EXISTING_CODE_SENTENCE not in (BIN / name).read_text()


# --- #915: reviews flag a changed rule whose docs/modules/ doc is stale or wrong ----------------

STALE_DOC_SENTENCE = "names a file the PR changes, that file's behaviour no longer matches the rule the doc states"
WRONG_DOC_SENTENCE = "the PR edits a module doc so that it does not match the code at the PR head"
DOC_EXEMPT_SENTENCE = "a refactor that keeps behaviour, a test-only change, or a change to a file no module doc names"
MODULE_DOC_SENTENCES = (STALE_DOC_SENTENCE, WRONG_DOC_SENTENCE, DOC_EXEMPT_SENTENCE)


@pytest.mark.parametrize("name", REVIEW_TEMPLATES)
def test_every_review_template_renders_the_module_docs_check_once(tmp_path, name):
    prompt = prompts.render(BIN / name, [], env=other_repo(tmp_path), adapter=agents.ADAPTERS["claude"])
    for sentence in MODULE_DOC_SENTENCES:
        assert prompt.count(sentence) == 1
    assert "`docs/modules/`" in prompt and "only when the repository under review has a `docs/modules/` directory" in prompt
    assert "Must fix of class `other`" in prompt and "{{>" not in prompt


@pytest.mark.parametrize("name", REVIEW_TEMPLATES)
def test_review_templates_include_the_module_docs_partial_without_its_text(name):
    assert includes(name, "module-docs-review")
    assert STALE_DOC_SENTENCE not in (BIN / name).read_text()


def test_the_module_docs_check_lives_in_one_partial():
    holders = [p.relative_to(BIN).as_posix() for p in BIN.rglob("*.md") if STALE_DOC_SENTENCE in p.read_text()]
    assert holders == ["partials/module-docs-review.md"]


def test_the_screenshot_review_renders_without_the_module_docs_check(tmp_path):
    prompt = prompts.render(BIN / "screenshot-review-prompt.md", [], env=other_repo(tmp_path),
                            adapter=agents.ADAPTERS["claude"])
    assert "docs/modules/" not in prompt


# --- #938: a reviewer runs a quoted command from its exact bytes before calling it broken -------

QUOTED_RUN_SENTENCE = "run it from its exact bytes in the context file, without typing it into another quoting layer"
QUOTED_REPORT_SENTENCE = "quote the context-file line number you ran it from, the exit code and the output"


@pytest.mark.parametrize("name", REVIEW_TEMPLATES)
def test_every_review_template_renders_the_quoted_command_check_once(tmp_path, name):
    prompt = prompts.render(BIN / name, [], env=other_repo(tmp_path), adapter=agents.ADAPTERS["claude"])
    assert prompt.count(QUOTED_RUN_SENTENCE) == 1
    assert prompt.count(QUOTED_REPORT_SENTENCE) == 1
    assert "{{>" not in prompt


@pytest.mark.parametrize("name", REVIEW_TEMPLATES)
def test_review_templates_include_the_quoted_command_partial_without_its_text(name):
    assert includes(name, "quoted-command-review")
    assert QUOTED_RUN_SENTENCE not in (BIN / name).read_text()


def test_the_quoted_command_check_lives_in_one_partial():
    holders = [p.relative_to(BIN).as_posix() for p in BIN.rglob("*.md") if QUOTED_RUN_SENTENCE in p.read_text()]
    assert holders == ["partials/quoted-command-review.md"]


# --- #641, #951: writers are told the reuse and duplicate-check rules -------------------------

REUSE_SENTENCE = "including blocks the change itself writes twice"
DUP_REMOVE_RULE = "When the duplicate check fails, remove the clone: call or extend the existing code."
DUP_MARKER_RULE = (
    "never spans imports, mock declarations (`jest.mock`, `vi.mock`, `unittest.mock.patch` decorators), "
    "type declarations or constant fixtures"
)
DUP_MOVED_RULE = "When the check flags code the change did not write and only moved"
DUP_RULES = (DUP_REMOVE_RULE, DUP_MARKER_RULE, DUP_MOVED_RULE)
REUSE_TEMPLATES = [
    "dev-prompt.md",
    "verify-fix-prompt.md",
    *(adapter.FIX_TEMPLATE for adapter in agents.ADAPTERS.values()),
]


@pytest.mark.parametrize("name", REUSE_TEMPLATES)
def test_dev_and_fix_templates_render_the_reuse_rules_once(tmp_path, name):
    prompt = render_for(name, "claude", tmp_path)
    source = (BIN / name).read_text()
    assert prompt.count(REUSE_SENTENCE) == 1 and "{{>" not in prompt
    assert includes(name, "reuse-rules") and REUSE_SENTENCE not in source
    for rule in DUP_RULES:
        assert prompt.count(rule) == 1
        assert rule not in source
    assert "Where those rules forbid markers, add none." in prompt
    assert "one marker pair per clone, each with its own reason" in prompt
    assert "Don't wrap moved code." in prompt
    assert "RESULT: blocked" in prompt
    assert "verification repair adds no extra reporting" in prompt


def test_the_reuse_rules_live_in_one_partial():
    for snippet in (REUSE_SENTENCE, *DUP_RULES):
        holders = [p.relative_to(BIN).as_posix() for p in BIN.rglob("*.md") if snippet in p.read_text()]
        assert holders == ["partials/reuse-rules.md"], snippet
