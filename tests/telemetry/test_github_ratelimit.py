"""GitHub rate-limit gauges: one `rate_limit` probe per App installation the host serves (#1026)."""
import dataclasses
import importlib.util
import json
import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from baton import config as baton_config, github_app, pr

BIN = Path(__file__).resolve().parents[2] / 'bin'
DASHBOARD = Path(__file__).resolve().parents[2] / 'telemetry/grafana/dashboard.json'
spec = importlib.util.spec_from_file_location('telemetry', BIN / 'telemetry.py')
t = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t)

REAL_RUN = subprocess.run
NOW = 1793000000
RESET = NOW + 1800
INSTALLATIONS = {'acme/a': 11, 'acme/b': 11, 'acme/c': 22}
GAUGES = ('limit', 'remaining', 'reset_seconds')


class Github:
    """The App HTTP calls and the `gh` probe, stubbed; records what was asked."""

    def __init__(self, installations, probe, broken_mints=()):
        self.installations, self.probe, self.broken_mints = installations, probe, broken_mints
        self.lookups, self.mints, self.probes = [], [], []

    def call(self, tokens, repo, method, path, headers, payload, deadline):
        if method == 'GET':
            self.lookups.append(repo)
            return 200, {'id': self.installations[repo]}
        installation = int(re.search(r'/installations/(\d+)/', path)[1])
        if installation in self.broken_mints:
            raise github_app.GitHubAppError('mint refused')
        self.mints.append(installation)
        return 201, {'token': f'token-{installation}', 'expires_at': '2999-01-01T00:00:00Z'}

    def run(self, argv, **kwargs):
        if argv[:3] != ['gh', 'api', 'rate_limit']:
            return REAL_RUN(argv, **kwargs)
        env = kwargs.get('env')
        self.probes.append(env['GH_TOKEN'] if env and 'GH_TOKEN' in env else None)
        return self.probe(env)


def rate_limit(core=(5000, 4321), graphql=(5000, 4000)):
    body = {'resources': {'core': {'limit': core[0], 'remaining': core[1], 'reset': RESET},
                          'graphql': {'limit': graphql[0], 'remaining': graphql[1], 'reset': RESET}}}
    return lambda env: subprocess.CompletedProcess(['gh'], 0, json.dumps(body), '')


def timing_out(env):
    raise subprocess.TimeoutExpired(['gh'], 5)


def invalid(env):
    return subprocess.CompletedProcess(['gh'], 0, json.dumps({'resources': {'core': {'limit': 1}}}), '')


@pytest.fixture
def run(tmp_path, monkeypatch):
    pr._tokens.clear()
    key = tmp_path / 'app.pem'
    key.write_text('not a real key')
    key.chmod(0o600)
    state = tmp_path / 'state'
    state.mkdir()
    config = tmp_path / 'config.toml'
    config.write_text((BIN.parent / 'config.example.toml').read_text())
    loaded = t._runner_config(config)

    def collect(installations=INSTALLATIONS, probe=None, installation_id=None, app=True, broken_mints=()):
        github = Github(installations, probe or rate_limit(), broken_mints)
        served = tuple(dataclasses.replace(loaded.repos[0], gh_repo=name) for name in installations)
        configured = baton_config.GitHubApp(424242, key, 'baton-runner[bot]', installation_id) if app else None
        effective = dataclasses.replace(loaded, repos=served, github_app=configured)
        output = tmp_path / 'agent.prom'
        with patch.object(t, '_runner_config', return_value=effective), \
                patch.object(t, 'unit_state', return_value=(1, 1, NOW)), \
                patch.object(t.time, 'time', return_value=NOW), \
                patch.object(t.subprocess, 'run', github.run), \
                patch.object(github_app.AppTokens, '_jwt', return_value='jwt'), \
                patch.object(github_app.AppTokens, '_call',
                             lambda self, *args: github.call(self, *args)):
            t.collect(t.Ledger(state), config, output)
        return github, output.read_text()

    yield collect
    pr._tokens.clear()


def gauges(text):
    found = {}
    for line in text.splitlines():
        if found_ := re.fullmatch(r'baton_github_ratelimit_(\w+)\{installation="(\w+)",resource="(\w+)"\} (\S+)', line):
            found[found_[1], found_[2], found_[3]] = found_[4]
    return found


def test_one_probe_per_installation_with_its_own_token(run):
    github, text = run()
    assert github.lookups == ['acme/a', 'acme/b', 'acme/c']
    assert sorted(github.mints) == [11, 22]
    assert sorted(github.probes) == ['token-11', 'token-22']
    found = gauges(text)
    assert len(found) == 12
    for installation in ('11', '22'):
        assert found['limit', installation, 'core'] == '5000'
        assert found['remaining', installation, 'core'] == '4321'
        assert found['remaining', installation, 'graphql'] == '4000'
        assert found['reset_seconds', installation, 'graphql'] == str(RESET - NOW)
    assert 'baton_state_collect_success 1' in text


def test_a_configured_installation_id_means_one_lookup_one_mint_one_probe(run):
    github, text = run(installation_id=11)
    assert (len(github.lookups), github.mints, github.probes) == (1, [11], ['token-11'])
    assert {key[1] for key in gauges(text)} == {'11'}


def test_without_an_app_the_ambient_credential_probes_once(run):
    github, text = run(app=False)
    assert (github.lookups, github.mints, github.probes) == ([], [], [None])
    found = gauges(text)
    assert {key[1] for key in found} == {'none'}
    assert {key[2] for key in found} == {'core', 'graphql'}
    assert found['remaining', 'none', 'core'] == '4321'


def test_a_reset_in_the_past_floors_at_zero(run):
    body = {'resources': {name: {'limit': 5000, 'remaining': 1, 'reset': NOW - 50} for name in ('core', 'graphql')}}
    _, text = run(app=False, probe=lambda env: subprocess.CompletedProcess(['gh'], 0, json.dumps(body), ''))
    assert gauges(text)['reset_seconds', 'none', 'core'] == '0'


@pytest.mark.parametrize('probe', [timing_out, invalid,
                                   lambda env: subprocess.CompletedProcess(['gh'], 1, '', 'boom'),
                                   lambda env: subprocess.CompletedProcess(['gh'], 0, 'not json', '')])
def test_a_failed_probe_gives_nan_and_leaves_the_collection_healthy(run, probe):
    _, text = run(probe=probe)
    found = gauges(text)
    assert len(found) == 12 and set(found.values()) == {'NaN'}
    assert 'baton_state_collect_success 1' in text
    assert 'baton_paused ' in text


def test_a_failing_mint_only_blanks_its_installation(run):
    github, text = run(broken_mints={22})
    found = gauges(text)
    assert github.probes == ['token-11']
    assert found['remaining', '11', 'core'] == '4321'
    assert {found[name, '22', resource] for name in GAUGES for resource in ('core', 'graphql')} == {'NaN'}
    assert 'baton_state_collect_success 1' in text


def test_a_repository_whose_lookup_fails_is_skipped(tmp_path):
    pr._tokens.clear()
    key = tmp_path / 'app.pem'
    key.write_text('x')
    key.chmod(0o600)
    app = baton_config.GitHubApp(1, key, 'x[bot]')

    def call(self, repo, method, path, headers, payload, deadline):
        if method == 'GET':
            if repo == 'acme/a':
                raise github_app.GitHubAppError('no installation')
            return 200, {'id': 7}
        if '/installations/7/' in path:
            raise github_app.GitHubAppError('mint failed')
        return 201, {'token': 't', 'expires_at': '2999-01-01T00:00:00Z'}
    with patch.object(github_app.AppTokens, '_jwt', return_value='jwt'), \
            patch.object(github_app.AppTokens, '_call', call):
        assert pr.installation_tokens(app, ['acme/a', 'acme/b'], 5) == [(7, None)]
    pr._tokens.clear()


def test_dashboard_panel_charts_remaining_and_limit_per_installation_and_resource():
    panels = {p['title']: p for p in json.loads(DASHBOARD.read_text())['panels']}
    panel = next(p for title, p in panels.items() if 'rate limit' in title.lower())
    exprs = {target['expr'] for target in panel['targets']}
    for metric in ('baton_github_ratelimit_remaining', 'baton_github_ratelimit_limit'):
        (expr,) = [e for e in exprs if metric + '{' in e]
        assert 'hostname="$host"' in expr
        assert 'by (installation, resource)' in expr
