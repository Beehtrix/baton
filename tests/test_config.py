"""Configuration contract: side effects and invalid input."""
from dataclasses import FrozenInstanceError
import os
import re
from pathlib import Path
import subprocess
import sys

import pytest

from baton import config
from conftest import without_tier_tables

ROOT = Path(__file__).resolve().parents[1]
TEXT = (ROOT / 'config.example.toml').read_text()


def test_full_config_cache_is_keyed_on_the_full_path(tmp_path, monkeypatch):
    import conftest
    a, b = tmp_path / 'a.toml', tmp_path / 'b.toml'
    monkeypatch.setattr(conftest, 'FULL', a)
    first = conftest._full_config(lambda path, home: path, 'home-cache-key')
    monkeypatch.setattr(conftest, 'FULL', b)
    second = conftest._full_config(lambda path, home: path, 'home-cache-key')
    assert (first, second) == (a, b)


def write(tmp_path, text):
    path = tmp_path / 'config.toml'
    path.write_text(text)
    return path


def test_loading_is_typed_immutable_and_does_not_initialize(tmp_path, monkeypatch):
    home = tmp_path / 'missing-home'
    monkeypatch.setenv('AUTO_MERGE', '0')
    monkeypatch.setenv('MODEL_CODEX_DEV', 'ambient-model')
    before = dict(os.environ)
    c = config.load(ROOT / 'config.example.toml', home=home)
    assert c.scheduling.auto_merge is True
    assert c.models.route("dev", "codex").model == 'gpt-6.2-sol'
    assert c.paths.clones == home / 'baton/repos'
    assert config.repo_dirs(c.paths, c.repos[0]).clone == home / 'baton/repos/acme/app'
    assert c.repos[0].gh_repo == 'acme/app' and c.repos[0].owner == 'acme-owner'   # the baseline's example
    assert c.paths.self_dir == ROOT / 'bin'
    assert not home.exists() and dict(os.environ) == before
    assert c.repos[0].secret_env_file == home / '.config/baton/env-files/acme/app/.secrets'
    with pytest.raises(FrozenInstanceError):
        c.scheduling.cross_review = False
    assert isinstance(c.vendor("codex").fallback_models, tuple)


def test_repository_auto_merge_defaults_on_and_turns_off_per_repository(tmp_path):
    head, repo = TEXT.split('\n[[repos]]\n', 1)
    omitted = write(tmp_path, head + '\n[[repos]]\n' + repo.replace('\nauto_merge = true\n', '\n', 1))
    assert config.load(omitted, home=tmp_path).repos[0].auto_merge is True
    off = write(tmp_path, head + '\n[[repos]]\n' + repo.replace('\nauto_merge = true\n', '\nauto_merge = false\n', 1))
    c = config.load(off, home=tmp_path)
    assert c.scheduling.auto_merge is True and c.repos[0].auto_merge is False


def test_repository_weight_defaults_to_one_and_rejects_bad_values(tmp_path):
    head, repo = TEXT.split('\n[[repos]]\n', 1)
    stripped = repo.replace('\nweight = 1\n', '\n', 1)
    omitted = write(tmp_path, head + '\n[[repos]]\n' + stripped)
    assert config.load(omitted, home=tmp_path).repos[0].weight == 1
    set_five = write(tmp_path, TEXT.replace('\nweight = 1\n', '\nweight = 5\n', 1))
    assert config.load(set_five, home=tmp_path).repos[0].weight == 5
    for value, message in (
        ('0', 'repos.weight: expected a positive integer'),
        ('1.5', 'repos.weight: expected int'),
        ('"2"', 'repos.weight: expected int'),
        ('true', 'repos.weight: expected int'),
    ):
        bad = write(tmp_path, TEXT.replace('\nweight = 1\n', f'\nweight = {value}\n', 1))
        with pytest.raises(config.ConfigError, match=re.escape(message)):
            config.load(bad, home=tmp_path)


def test_needs_verify_limit_defaults_to_ten_and_rejects_bad_values(tmp_path):
    head, repo = TEXT.split('\n[[repos]]\n', 1)
    stripped = repo.replace('\nneeds_verify_limit = 10\n', '\n', 1)
    assert stripped != repo
    omitted = write(tmp_path, head + '\n[[repos]]\n' + stripped)
    assert config.load(omitted, home=tmp_path).repos[0].needs_verify_limit == 10
    set_three = write(tmp_path, TEXT.replace('\nneeds_verify_limit = 10\n', '\nneeds_verify_limit = 3\n', 1))
    assert config.load(set_three, home=tmp_path).repos[0].needs_verify_limit == 3
    for value, message in (
        ('0', 'repos.needs_verify_limit: expected a positive integer'),
        ('-2', 'repos.needs_verify_limit: expected a positive integer'),
        ('1.5', 'repos.needs_verify_limit: expected int'),
        ('"2"', 'repos.needs_verify_limit: expected int'),
        ('true', 'repos.needs_verify_limit: expected int'),
    ):
        bad = write(tmp_path, TEXT.replace('\nneeds_verify_limit = 10\n', f'\nneeds_verify_limit = {value}\n', 1))
        with pytest.raises(config.ConfigError, match=re.escape(message)):
            config.load(bad, home=tmp_path)


def test_the_example_config_validates_with_the_needs_verify_limit(tmp_path):
    done = subprocess.run([sys.executable, '-m', 'baton', '--config', str(ROOT / 'config.example.toml'), '--validate'],
                          cwd=ROOT, env={'HOME': str(tmp_path), 'PATH': os.defpath}, capture_output=True, text=True)
    assert done.returncode == 0 and 'needs_verify_limit = 10' in TEXT


def test_the_readme_records_the_limit_the_command_and_its_exit_codes():
    readme = (ROOT / 'README.md').read_text()
    assert 'needs_verify_limit' in readme and 'python -m baton [--repo OWNER/NAME] verify-queue' in readme
    assert 'Exit 0' in readme and 'Exit 1' in readme and 'Exit 2' in readme


ROLES_LINE = 'roles = ["dev", "fixer", "reviewer", "screenshot_reviewer", "spec_reviewer", "reviser", "retrospective"]'


@pytest.mark.parametrize('old,new', [
    ('auto_merge = true', 'auto_merge = 1'),
    ('chain_max = 5', 'chain_max = true'),
    ('chain_max = 5', 'chain_max = 0'),
    ('chain_max = 5', 'chain_max = "secret-value"'),
    ('cap = 0.90', 'cap = 1.1'),
    ('cap = 0.90', 'cap = nan'),
    ('quota = "pool"', 'quota = true'),
    (ROLES_LINE,
     'roles = ["bogus"]'),
    ('quota = "pool"', 'quota = "both"'),
    ('effort = "medium" }', 'effort = "secret-value" }'),
    ('reviewer = ["claude", "codex"]', 'reviewer = ["unknown"]'),
    ('reviewer = ["claude", "codex"]', 'reviewer = []'),
    ('chain_max = 5', 'chain_mxa = 5'),
    ('chain_max = 5', ''),
    ('self_dir = "bin"', 'self_dir = "$HOME/bin"'),
])
def test_invalid_fields_fail_without_creating_state_or_leaking_values(tmp_path, old, new):
    source = write(tmp_path, TEXT.replace(old, new))
    with pytest.raises(config.ConfigError) as error:
        config.load(source, home=tmp_path / 'missing')
    assert 'secret-value' not in str(error.value)
    assert not (tmp_path / 'missing').exists()


def test_relative_paths_do_not_depend_on_cwd(tmp_path, monkeypatch):
    source = write(tmp_path, TEXT)
    monkeypatch.chdir('/')
    assert config.load(source).paths.self_dir == tmp_path / 'bin'


def test_cli_has_no_initialization_and_syntax_errors_hide_values(tmp_path):
    source = write(tmp_path, TEXT)
    result = subprocess.run([sys.executable, '-m', 'baton.config', '--config', str(source)],
                            cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0 and result.stdout == 'Configuration valid\n'
    source.write_text('secret = "secret-value')
    result = subprocess.run([sys.executable, '-m', 'baton.config', '--config', str(source)],
                            cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 2 and 'secret-value' not in result.stderr
    assert sorted(p.name for p in tmp_path.iterdir()) == ['config.toml']


def test_preferences_support_roles_and_areas(tmp_path):
    c = config.load(write(tmp_path, TEXT.replace('reviewer = ["claude", "codex"]',
                  'spec_reviewer_ui = ["codex", "claude"]')))
    assert ('spec_reviewer_ui', ('codex', 'claude')) in c.preferences


def test_the_shipped_config_routes_the_screenshot_review_for_pool_vendors():
    c = config.load(ROOT / 'config.example.toml', home=Path('/nonexistent'))
    routes = {vendor: c.models.route('screenshot_review', vendor) for vendor in ('claude', 'codex')}
    assert routes['codex'] == config.ModelRoute('gpt-6.1-terra', 'low')
    assert routes['claude'] == config.ModelRoute('opus', 'low')
    assert c.models.budget_screenshot_review == c.models.budget_review
    # The base route serves every round: a follow-up table is rejected, so none can replace it.
    assert c.models.route('screenshot_review', 'codex', followup=True) == routes['codex']


def test_a_missing_screenshot_review_base_entry_is_rejected(tmp_path):
    text = TEXT.replace('codex = { model = "codex_terra", effort = "low" }\n', '')
    with pytest.raises(config.ConfigError, match='models.routes.screenshot_review.codex'):
        config.load(write(tmp_path, text))


def test_a_screenshot_review_follow_up_table_is_rejected(tmp_path):
    text = TEXT + '\n[models.routes.screenshot_review_followup]\ncodex = { model = "codex_fast" }\n'
    with pytest.raises(config.ConfigError, match='models.routes'):
        config.load(write(tmp_path, text))


def test_the_screenshot_review_budget_is_required(tmp_path):
    with pytest.raises(config.ConfigError):
        config.load(write(tmp_path, TEXT.replace('budget_screenshot_review = 4\n', '')))


def test_screenshot_reviewer_preferences_take_the_role_and_area_keys(tmp_path):
    c = config.load(write(tmp_path, TEXT.replace('reviewer = ["claude", "codex"]',
                          'screenshot_reviewer = ["codex", "claude"]\nscreenshot_reviewer_ui = ["claude", "codex"]')))
    assert ('screenshot_reviewer', ('codex', 'claude')) in c.preferences
    assert ('screenshot_reviewer_ui', ('claude', 'codex')) in c.preferences


def test_an_unknown_screenshot_reviewer_area_is_rejected(tmp_path):
    with pytest.raises(config.ConfigError, match='preferences'):
        config.load(write(tmp_path, TEXT.replace('reviewer = ["claude", "codex"]',
                                                 'screenshot_reviewer_nowhere = ["claude"]')))


def test_load_never_calls_initialization_or_subprocess(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('configuration loading invoked an initialization side effect')
    monkeypatch.setattr(Path, 'mkdir', forbidden)
    monkeypatch.setattr(subprocess, 'run', forbidden)
    assert config.load(ROOT/'config.example.toml', home=tmp_path/'absent')


def test_cache_directories_must_be_writable_by_codex(tmp_path):
    with pytest.raises(config.ConfigError, match='must include'):
        config.load(write(tmp_path, TEXT.replace('gocache = "~/.cache/go-build"', 'gocache = "~/other-cache"')))


def test_fractional_budget_and_integer_quota_are_supported(tmp_path):
    c = config.load(write(tmp_path, TEXT.replace('budget_review = 4', 'budget_review = 0.5')
                          .replace('cap = 0.95\nmax_minutes = 60\nfallback_models = ["codex_prev"',
                                   'cap = 1\nmax_minutes = 60\nfallback_models = ["codex_prev"', 1)))
    assert c.models.budget_review == 0.5 and c.cap("codex") == 1.0


@pytest.mark.parametrize('old,new', [
    ('reviewer = ["claude", "codex"]', 'reviewer_ = ["claude"]'),
    ('reviewer = ["claude", "codex"]', 'reviewer_unknown = ["claude"]'),
    ('path_prefix = ["~/.local/share/mise/shims", "~/.local/bin"]', 'path_prefix = []'),
    ('path_prefix = ["~/.local/share/mise/shims", "~/.local/bin"]', 'path_prefix = [""]'),
])
def test_invalid_preference_suffix_and_empty_paths(tmp_path, old, new):
    with pytest.raises(config.ConfigError):
        config.load(write(tmp_path, TEXT.replace(old, new)))


@pytest.mark.parametrize('old,new,field', [
    ('codex = { model = "codex_fast", effort = "medium" }', 'codex = { model = "missing" }', 'models.routes.dev.codex.model'),
    ('codex = { model = "codex_fast", effort = "medium" }\n', '', 'models.routes.dev.codex'),
    ('codex = { model = "codex_fast", effort = "medium" }', 'codex = {}', 'models.routes.dev.codex.model'),
    ('codex = { model = "codex_fast", effort = "medium" }', 'codex = { model = "codex_fast", effort = "medium", typo = "" }', 'models.routes.dev.codex'),
    ('grok = { model = "grok_default", effort = "high" }', 'grok = { model = "grok_default", effort = "" }',
     'models.routes.dev.grok.effort'),
    ('grok = { model = "grok_default", effort = "high" }', 'grok = { model = "grok_default" }', 'models.routes.dev.grok.effort'),
    ('fallback_models = ["codex_prev", "codex_strong"]', 'fallback_models = ["missing", "codex_strong"]',
     'vendors.codex.fallback_models'),
    ('quota_probe_model = "claude_probe"', 'quota_probe_model = "missing"', 'vendors.claude.quota_probe_model'),
    ('model_codex = "codex_fast"', 'model_codex = "missing"', 'retrospectives.model_codex'),
    ('[models]', '[models]\ncodex_model = ""', r'models.aliases.*models.routes'),
])
def test_model_route_config_rejects_invalid_references_and_entries(tmp_path, old, new, field):
    assert old in TEXT
    with pytest.raises(config.ConfigError, match=field):
        config.load(write(tmp_path, TEXT.replace(old, new, 1)))


def test_tier_route_tables_load_and_resolve_per_vendor(tmp_path):
    tables = ''.join(f'\n[models.routes.{role}_{tier}]\nclaude = {{ model = "claude_probe" }}\n'
                     for role in ('dev', 'fix', 'review', 'spec_review', 'spec') for tier in ('light', 'heavy'))
    routes = config.load(write(tmp_path, without_tier_tables(TEXT) + tables), home=tmp_path).models
    assert routes.route('dev', 'claude', tier='light').model == 'haiku'
    assert routes.route('dev', 'claude').model == 'sonnet'
    assert routes.route('dev', 'codex', tier='light') == routes.route('dev', 'codex')   # no entry: base
    # A present entry replaces the whole entry; a follow-up ignores the tier.
    assert routes.route('review', 'claude', tier='heavy') == config.ModelRoute('haiku')
    assert routes.route('review', 'claude', followup=True, tier='heavy') == routes.route('review', 'claude',
                                                                                        followup=True)
    assert routes.route('dev', 'claude', followup=True, tier='light').model == 'sonnet'


@pytest.mark.parametrize('table, entry, field', [
    (name, 'claude = { model = "claude_fast" }', 'models.routes')
    for name in ('screenshot_review_heavy', 'dev_standard', 'review_light_followup')
] + [
    ('dev_light', 'claude = { model = "missing" }', 'models.routes.dev_light.claude.model'),
    ('dev_light', 'claude = {}', 'models.routes.dev_light.claude.model'),
    ('spec_heavy', 'grok = { model = "grok_default", effort = "high" }', 'models.routes.spec_heavy.grok'),
    ('dev_light', 'grok = { model = "grok_default" }', 'models.routes.dev_light.grok.effort'),
])
def test_invalid_tier_route_tables_are_rejected(tmp_path, table, entry, field):
    with pytest.raises(config.ConfigError, match=field):
        config.load(write(tmp_path, f'{without_tier_tables(TEXT)}\n[models.routes.{table}]\n{entry}\n'), home=tmp_path)


def test_an_unknown_tier_mode_is_rejected(tmp_path):
    with pytest.raises(config.ConfigError, match='models.tier_mode'):
        config.load(write(tmp_path, TEXT.replace('tier_mode = "observe"', 'tier_mode = "on"')), home=tmp_path)


def test_the_baseline_tier_routes_follow_the_agreed_table_and_never_use_xhigh(tmp_path):
    routes = config.load(write(tmp_path, TEXT), home=tmp_path).models
    assert routes.tier_mode == 'observe'
    models = lambda role, vendor, tier: (lambda r: (r.model, r.effort))(routes.route(role, vendor, tier=tier))
    for tier, effort in (('light', 'low'), ('standard', 'medium'), ('heavy', 'high')):
        assert models('dev', 'codex', tier) == ('gpt-6.2-sol', effort)
        assert models('dev', 'claude', tier) == (('opus' if tier == 'heavy' else 'sonnet'), effort)
        assert models('fix', 'claude', tier) == (('opus' if tier == 'heavy' else 'sonnet'), effort)
        assert models('review', 'codex', tier) == ('gpt-6.2-astra', effort)
        assert models('spec_review', 'claude', tier) == ('opus', effort)
        assert models('spec', 'codex', tier) == ('gpt-6.2-sol', effort)
        assert routes.route('review', 'claude', tier=tier).subagent_model == 'sonnet'
    assert routes.route('dev', 'grok', tier='heavy') == routes.route('dev', 'grok')   # model IDs carry effort
    assert 'xhigh' not in {route.effort for _, _, route in routes.routes}


def test_claude_route_accepts_a_fable_alias(tmp_path):
    old = 'claude = { model = "claude_strong", subagent_model = "claude_fast", effort = "high" }'
    assert old in TEXT
    text = TEXT.replace('claude_probe = "haiku"', 'claude_probe = "haiku"\nclaude_fable = "fable"')
    c = config.load(write(tmp_path, text.replace(old, 'claude = { model = "claude_fable" }')), home=tmp_path)
    assert 'fable' in {route.model for _, vendor, route in c.models.routes if vendor == 'claude'}


def test_retrospective_aliases_default_and_preserve_legacy_opt_in(tmp_path):
    base = TEXT.split('[retrospectives]')[0].replace('codex_fast = "gpt-6.2-sol"', 'codex_fast = "gpt-6.1-sol"')
    for suffix, enabled in [('', False), ('[retrospectives]\nmodel = "legacy"\n', True),
                            ('[retrospectives]\nmodel = "legacy"\nenabled = false\n', False),
                            ('[retrospectives]\nmodel_codex = "codex_fast"\n', False)]:
        retro = config.load(write(tmp_path, base + suffix)).retrospectives
        assert (retro.model_claude, retro.model_codex, retro.model_grok) == (
            'opus', 'gpt-6.1-sol', 'grok-4.7')
        assert retro.enabled is enabled


def test_alloy_model_filters_match_shipped_codex_config():
    cfg = config.load(ROOT / 'config.example.toml')
    identifiers = {route.model for _, vendor, route in cfg.models.routes if vendor == 'codex' and route.model}
    identifiers.update(cfg.vendor("codex").fallback_models)
    identifiers.add(cfg.retrospectives.model_codex)
    filters = re.findall(r'IsMatch\(attributes\["model"\], "\^\(([^"]+)\)\$"\)',
                         (ROOT / 'telemetry/codex.alloy').read_text())
    assert filters
    for pattern in filters:
        assert set(pattern.replace('[.]', '.').split('|')) == identifiers


def load_repo_setting(tmp_path, key, value=None):
    """The first repository's KEY after the example config's `KEY = []` line is replaced by VALUE (dropped for None)."""
    head, repo = TEXT.split('\n[[repos]]\n', 1)
    line = '\n' if value is None else f'\n{key} = {value}\n'
    text = head + '\n[[repos]]\n' + repo.replace(f'\n{key} = []\n', line, 1)
    return getattr(config.load(write(tmp_path, text), home=tmp_path).repos[0], key)


@pytest.mark.parametrize('key', ['owner_review_paths', 'one_way_door_paths'])
def test_glob_settings_default_empty_and_reject_absolute_paths(tmp_path, key):
    assert load_repo_setting(tmp_path, key) == ()
    assert load_repo_setting(tmp_path, key, '["bin/guard.sh", "baton/advisor*.py"]') == ("bin/guard.sh", "baton/advisor*.py")
    for bad in ('"/etc/passwd"', '"../x"', '"a/../x"'):
        with pytest.raises(config.ConfigError, match=key):
            load_repo_setting(tmp_path, key, f'[{bad}]')


def test_one_way_door_labels_default_empty_and_list_names(tmp_path):
    assert load_repo_setting(tmp_path, 'one_way_door_labels') == ()
    assert load_repo_setting(tmp_path, 'one_way_door_labels', '["security", "billing"]') == ("security", "billing")


def test_repository_advisor_excerpt_flags_default_off_and_opt_in(tmp_path):
    # Older repository config that omits the excerpt flags keeps them false.
    head, repo = TEXT.split('\n[[repos]]\n', 1)
    stripped = repo
    for flag in ("advisor_diff_excerpts", "advisor_ci_log_excerpts", "advisor_local_documents",
                 "advisor_commit_subjects", "advisor"):
        stripped = re.sub(rf'^{flag} = .*\n', '', stripped, flags=re.M)
    omitted = write(tmp_path, head + '\n[[repos]]\n' + stripped)
    c = config.load(omitted, home=tmp_path)
    assert c.repos[0].advisor is True
    assert c.repos[0].advisor_diff_excerpts is False
    assert c.repos[0].advisor_ci_log_excerpts is False
    assert c.repos[0].advisor_local_documents is False
    assert c.repos[0].advisor_commit_subjects is False
    on = write(tmp_path, TEXT.replace('advisor_diff_excerpts = false\n', 'advisor_diff_excerpts = true\n', 1))
    assert config.load(on, home=tmp_path).repos[0].advisor_diff_excerpts is True


def test_the_advisor_section_is_optional_and_validated(tmp_path):
    plain = write(tmp_path, TEXT)
    assert config.load(plain, home=tmp_path).advisor.mode == "off"
    without = write(tmp_path, TEXT.split('\n[advisor]\n', 1)[0] + '\n')
    c = config.load(without, home=tmp_path)
    assert c.advisor.mode == "off" and c.advisor.env_file is None
    for old, new in (('mode = "off"', 'mode = "always"'), ('base_url = "https://api.deepseek.com"', 'base_url = "http://x"')):
        broken = write(tmp_path, TEXT.replace(old, new, 1))
        with pytest.raises(config.ConfigError):
            config.load(broken, home=tmp_path)


def test_log_retention_is_optional_and_defaults_to_ninety_days_and_five_gigabytes(tmp_path):
    for text in (TEXT, TEXT + "\n[log_retention]\n"):
        c = config.load(write(tmp_path, text), home=tmp_path)
        assert (c.log_retention.max_age_days, c.log_retention.max_total_bytes) == (90, 5_000_000_000)
    c = config.load(write(tmp_path, TEXT + "\n[log_retention]\nmax_age_days = 7\n"), home=tmp_path)
    assert (c.log_retention.max_age_days, c.log_retention.max_total_bytes) == (7, 5_000_000_000)


def test_the_example_documents_log_retention_and_its_uncommented_form_validates(tmp_path):
    assert "# [log_retention]" in TEXT and "# max_age_days = 90" in TEXT and "# max_total_bytes = 5000000000" in TEXT
    text = TEXT.replace("# [log_retention]\n# max_age_days", "[log_retention]\nmax_age_days").replace("\n# max_total_bytes", "\nmax_total_bytes")
    assert "\n[log_retention]\n" in text
    c = config.load(write(tmp_path, text), home=tmp_path)
    assert c.log_retention == config.LogRetention()


@pytest.mark.parametrize("key", ["max_age_days", "max_total_bytes"])
@pytest.mark.parametrize("value", ["0", "-1", "1.5", '"90"', "true", "[]"])
def test_log_retention_rejects_non_positive_and_non_integer_values(tmp_path, key, value):
    with pytest.raises(config.ConfigError, match=f"log_retention.{key}"):
        config.load(write(tmp_path, TEXT + f"\n[log_retention]\n{key} = {value}\n"), home=tmp_path)


def test_validate_accepts_the_example_and_rejects_a_bad_log_retention(tmp_path):
    good, bad = write(tmp_path, TEXT), tmp_path / "bad.toml"
    bad.write_text(TEXT + "\n[log_retention]\nmax_age_days = 0\n")
    run = lambda path: subprocess.run([sys.executable, "-m", "baton", "--config", str(path), "--validate"],
                                      capture_output=True, text=True, cwd=ROOT, env={**os.environ, "HOME": str(tmp_path)})
    assert run(good).returncode == 0
    assert run(bad).returncode != 0


def with_removed_scheduling_key(tmp_path, key):
    return write(tmp_path, TEXT.replace('\n[scheduling]\n', f'\n[scheduling]\n{key} = "^x$"\n', 1))


@pytest.mark.parametrize('key', ['cursor_login_re', 'cursor_branch_re'])
def test_the_removed_grok_scheduling_keys_fail_with_the_removal_message(tmp_path, key):
    with pytest.raises(config.ConfigError, match=f'^scheduling\\.{key} was removed'):
        config.load(with_removed_scheduling_key(tmp_path, key), home=tmp_path)


def test_validate_rejects_a_config_that_still_sets_cursor_login_re(tmp_path):
    bad = with_removed_scheduling_key(tmp_path, 'cursor_login_re')
    done = subprocess.run([sys.executable, '-m', 'baton', '--config', str(bad), '--validate'],
                          capture_output=True, text=True, cwd=ROOT, env={**os.environ, 'HOME': str(tmp_path)})
    assert done.returncode != 0 and 'scheduling.cursor_login_re was removed' in done.stdout + done.stderr


def advisor_with(tmp_path, lines):
    return write(tmp_path, TEXT.split('\n[advisor]\n', 1)[0] + '\n[advisor]\nenv_file = "d.env"\n' + lines + '\n')


def test_the_advisor_backends_default_to_claude_then_deepseek(tmp_path):
    without = write(tmp_path, TEXT.split('\n[advisor]\n', 1)[0] + '\n')
    for path in (without, advisor_with(tmp_path, '')):
        c = config.load(path, home=tmp_path).advisor
        assert c.backend_order == ("claude", "deepseek")
        assert (c.claude.model, c.claude.effort) == ("opus", "medium")
    c = config.load(advisor_with(tmp_path, 'backend_order = ["deepseek"]\nclaude = { effort = "low" }'),
                    home=tmp_path).advisor
    assert c.backend_order == ("deepseek",) and (c.claude.model, c.claude.effort) == ("opus", "low")
    c = config.load(advisor_with(tmp_path, 'claude = { model = "claude_fast" }'), home=tmp_path).advisor
    assert c.claude.model == "sonnet" and c.claude.effort == "medium"


@pytest.mark.parametrize("line, message", [
    ('backend_order = []', "advisor.backend_order"),
    ('backend_order = ["claude", "claude"]', "advisor.backend_order"),
    ('backend_order = ["codex"]', "advisor.backend_order"),
    ('backend_order = "claude"', "advisor.backend_order"),
    ('claude = { model = "no_such_alias" }', "advisor.claude.model"),
    ('claude = { effort = "extreme" }', "advisor.claude.effort"),
    ('claude = { budget = 1 }', "advisor.claude: unknown fields"),
    ('claude = "opus"', "advisor.claude: expected a table"),
])
def test_invalid_advisor_backends_are_refused(tmp_path, line, message):
    with pytest.raises(config.ConfigError, match=message):
        config.load(advisor_with(tmp_path, line), home=tmp_path)


def test_the_shipped_config_runs_every_grok_role_on_grok_4_7_at_high_effort():
    c = config.load(ROOT / 'config.example.toml', home=Path('/nonexistent'))
    assert c.allows('grok', 'screenshot_reviewer')
    for role in ('dev', 'fix', 'review', 'screenshot_review', 'spec_review'):
        assert c.models.route(role, 'grok') == config.ModelRoute('grok-4.7', 'high')


@pytest.mark.parametrize('role', ['dev', 'screenshot_review'])
@pytest.mark.parametrize('alias, identifier', [('grok_other', 'auto'), ('grok_shout', 'AuTo')])
def test_an_auto_grok_route_is_rejected(tmp_path, role, alias, identifier):
    text = TEXT.replace('grok_default = "grok-4.7"', f'grok_default = "grok-4.7"\n{alias} = "{identifier}"')
    head, tail = text.split(f'[models.routes.{role}]\n')
    text = f'{head}[models.routes.{role}]\n' + tail.replace(
        'grok = { model = "grok_default", effort = "high" }', f'grok = {{ model = "{alias}", effort = "high" }}', 1)
    with pytest.raises(config.ConfigError, match=f'models.routes.{role}.grok.model.*auto'):
        config.load(write(tmp_path, text))


def test_max_extra_rounds_defaults_to_one_and_a_repository_may_override_it(tmp_path):
    c = config.load(write(tmp_path, TEXT), home=tmp_path)
    assert c.advisor.max_extra_rounds == 1 and c.repos[0].advisor_max_extra_rounds is None
    text = TEXT.replace('advisor_diff_excerpts = false\n',
                        'advisor_diff_excerpts = false\nadvisor_max_extra_rounds = 0\n', 1)
    c = config.load(write(tmp_path, text), home=tmp_path)
    assert [r.advisor_max_extra_rounds for r in c.repos][:2] == [0, None][:len(c.repos)]
    assert config.load(advisor_with(tmp_path, 'max_extra_rounds = 0'), home=tmp_path).advisor.max_extra_rounds == 0


@pytest.mark.parametrize("value", ["-1", '"3"'])
def test_validate_rejects_a_bad_max_extra_rounds(tmp_path, value):
    for source, key in ((advisor_with(tmp_path, f"max_extra_rounds = {value}"), "advisor.max_extra_rounds"),
                        (None, "advisor_max_extra_rounds")):
        source = source or write(tmp_path, TEXT.replace(
            'advisor_diff_excerpts = false\n', f'advisor_diff_excerpts = false\n{key} = {value}\n', 1))
        result = subprocess.run([sys.executable, '-m', 'baton.config', '--config', str(source)],
                                cwd=ROOT, capture_output=True, text=True)
        assert result.returncode == 2 and f"{key}: expected a non-negative integer" in result.stderr


ADVISOR_CAPABILITIES = (
    "allow_extra_round_any_point",
    "allow_retry_other_vendor",
    "allow_adopt_recommendation",
    "allow_merge_and_queue",
)


def test_advisor_capability_settings_default_off_and_accept_booleans(tmp_path):
    without = write(tmp_path, TEXT.split('\n[advisor]\n', 1)[0] + '\n')
    for path in (without, advisor_with(tmp_path, '')):
        adv = config.load(path, home=tmp_path).advisor
        assert all(getattr(adv, key) is False for key in ADVISOR_CAPABILITIES)
    enabled = config.load(advisor_with(tmp_path, '\n'.join(f'{k} = true' for k in ADVISOR_CAPABILITIES)),
                          home=tmp_path).advisor
    assert all(getattr(enabled, key) is True for key in ADVISOR_CAPABILITIES)
    disabled = config.load(advisor_with(tmp_path, '\n'.join(f'{k} = false' for k in ADVISOR_CAPABILITIES)),
                           home=tmp_path).advisor
    assert all(getattr(disabled, key) is False for key in ADVISOR_CAPABILITIES)


@pytest.mark.parametrize("key", ADVISOR_CAPABILITIES)
@pytest.mark.parametrize("bad", ['"true"', '1', '0'])
def test_advisor_capability_settings_reject_non_booleans(tmp_path, key, bad):
    with pytest.raises(config.ConfigError, match=rf"advisor\.{key}: expected bool"):
        config.load(advisor_with(tmp_path, f'{key} = {bad}'), home=tmp_path)


def test_unknown_advisor_key_is_rejected_naming_the_key(tmp_path):
    with pytest.raises(config.ConfigError, match=r"advisor: unknown fields: allow_unknown_capability"):
        config.load(advisor_with(tmp_path, 'allow_unknown_capability = true'), home=tmp_path)


SCAN_ROUTE = '\n[models.routes.{}]\nclaude = {{ model = "claude_fast", effort = "low" }}\n'


@pytest.mark.parametrize('old,new,message', [
    ('[scheduling]\n', '[scheduling]\nscan = false\n', 'scheduling: unknown fields: scan'),
    ('[scheduling]\n', '[scheduling]\nscan_interval_hours = 6\n', 'scheduling: unknown fields: scan_interval_hours'),
    ('[scheduling]\n', '[scheduling]\nscan_max_waiting = 2\n', 'scheduling: unknown fields: scan_max_waiting'),
    ('[[repos]]\n', '[[repos]]\nscan_areas = ["api"]\n', 'repos: unknown fields: scan_areas'),
    ('[models]\n', '[models]\nbudget_scan = 3\n', 'unknown fields: budget_scan'),
    (None, SCAN_ROUTE.format('scan'), 'models.routes: expected tables for known roles'),
    (None, SCAN_ROUTE.format('scan_followup'), 'models.routes: expected tables for known roles'),
    (ROLES_LINE, ROLES_LINE.replace('"retrospective"]', '"retrospective", "scan"]'), 'unknown roles: scan'),
])
def test_retired_scan_settings_fail_to_load(tmp_path, old, new, message):
    text = TEXT + new if old is None else TEXT.replace(old, new, 1)
    assert text != TEXT
    with pytest.raises(config.ConfigError, match=message):
        config.load(write(tmp_path, text), home=tmp_path / 'missing')


@pytest.mark.parametrize("value, expected", [(None, 2.0), ("0", 0), ("0.5", 0.5),
                                             ("-1", None), ("nan", None), ("inf", None),
                                             ("true", None), ('"2"', None)])
def test_spec_growth_config(tmp_path, value, expected):
    text = re.sub(r"^max_spec_growth = .*\n", "", TEXT, flags=re.M)
    if value is not None:
        text = text.replace("max_spec_rounds = 3", f"max_spec_rounds = 3\nmax_spec_growth = {value}")
    path = write(tmp_path, text)
    if value is not None and expected is None:
        with pytest.raises(config.ConfigError, match="scheduling.max_spec_growth"):
            config.load(path, home=tmp_path)
    else:
        assert config.load(path, home=tmp_path).scheduling.max_spec_growth == expected


def test_other_float_fields_still_require_positive_values(tmp_path):
    path = write(tmp_path, TEXT.replace("budget_dev = 10", "budget_dev = 0"))
    with pytest.raises(config.ConfigError, match="budget_dev: expected a positive finite number"):
        config.load(path, home=tmp_path)
