"""An auth cooldown ends when the login works again (#658): the quota worker probes an
auth-expired vendor, and only a login check changes the credential or ends the cooldown."""
import json
import time
from types import SimpleNamespace

import pytest

from baton import grok_cli
# Fixtures and helpers of the #533 cooldown tests, which this builds on.
from test_settle import _grok_snapshot, _rest, _worker_config, grok_worker, log, probe_cli  # noqa: F401

REAL_REFRESH = grok_cli.refresh_quota   # before grok_worker replaces it


def _credential(state, vendor):
    return json.loads((state / f'credential-{vendor}.json').read_text())['result']


def test_the_auth_probe_interval_defaults_to_thirty_minutes(gh):
    from baton import session
    assert session.resolve().config.quota.quota_auth_probe_minutes == 30


def _claude_in_auth_cooldown():
    from baton import quota
    c = _worker_config('claude')
    state, now = c.paths.state, int(time.time())
    state.mkdir(parents=True, exist_ok=True)
    quota.credential(str(state), 'claude', 'auth_expired', now - 3600)
    (state / 'quota-claude.json').write_text(json.dumps({"probed_at": now - 31 * 60, "windows": {}}))
    until = now + 4 * 3600
    (state / 'claude-cooldown-until').write_text(f'{until}\n')
    return c, state, until


def test_a_probe_that_finds_the_login_working_ends_the_auth_cooldown(gh, tmp_path, probe_cli):
    from baton import quota_worker, vendor_policy
    c, state, until = _claude_in_auth_cooldown()
    quota_worker.run(c)
    assert _credential(state, 'claude') == 'authenticated'
    assert not (state / 'claude-cooldown-until').exists()
    assert (f"credential: claude logged in again, auth cooldown ended early (was until epoch {until})"
            in log(tmp_path))
    assert vendor_policy.availability(str(state), c.quota, 'claude', time.time()).reason == ''


@pytest.mark.parametrize("out,rc", [("Failed to authenticate", "0"), ("boom", "1")])
def test_a_probe_that_finds_no_working_login_leaves_the_auth_cooldown(gh, tmp_path, probe_cli, monkeypatch, out, rc):
    from baton import quota_worker, vendor_policy
    c, state, until = _claude_in_auth_cooldown()
    monkeypatch.setenv('FAKE_OUT', out)
    monkeypatch.setenv('FAKE_RC', rc)
    quota_worker.run(c)
    assert (probe_cli / 'calls').exists()
    assert (state / 'claude-cooldown-until').read_text() == f'{until}\n'
    assert _credential(state, 'claude') == 'auth_expired'
    assert vendor_policy.quota_cooldown(str(state), 'claude', c.models.busy_minutes, time.time()) is None
    assert not any('logged in again' in line for line in log(tmp_path))


def test_denied_access_is_probed_at_a_fixed_slower_interval(gh, monkeypatch):
    from baton import quota, quota_worker

    config = _worker_config('claude')
    state = config.paths.state
    state.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    quota.credential(state, 'claude', 'auth_denied', now)
    quarter = config.quota.quota_cooldown_probe_minutes * 60
    attempts = []

    def probe(state_dir, logs, vendor, model, *, needed):
        if not needed():
            return False
        attempts.append(now)
        quota.mark_probed(state_dir, vendor, now)
        quota.credential(state_dir, vendor, 'probe_failed', now)
        return True

    monkeypatch.setattr(quota_worker, 'time', SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(quota_worker.settle, 'probe', probe)
    denied_at = now
    for quarters, expected in ((0, 0), (1, 0), (4, 1), (5, 1), (7, 1), (8, 2)):
        now = denied_at + quarters * quarter
        quota_worker.run(config)
        assert len(attempts) == expected



def _real_grok(monkeypatch, mode, fake_billing):
    fake_billing(mode)
    monkeypatch.setattr(grok_cli, 'refresh_quota', REAL_REFRESH)


def _grok_auth_cooldown(cw):
    from baton import quota
    quota.credential(str(cw.state), 'grok', 'auth_expired', cw.now)
    until = _rest(cw, 5 * 3600)
    _grok_snapshot(cw, probed_ago=31 * 60)
    return until


def test_billing_that_says_authentication_required_does_not_end_an_auth_cooldown(
        grok_worker, tmp_path, monkeypatch, fake_billing):
    from baton import quota_worker, vendor_policy
    cw = grok_worker
    until = _grok_auth_cooldown(cw)
    _real_grok(monkeypatch, 'logged_out', fake_billing)
    quota_worker.run(cw.config)
    assert (cw.state / 'grok-cooldown-until').read_text() == f'{until}\n'
    assert _credential(cw.state, 'grok') == 'auth_expired'
    assert not any('ended early' in line for line in log(tmp_path))
    assert vendor_policy.quota_cooldown(str(cw.state), 'grok', cw.config.models.busy_minutes, time.time()) is None


def test_a_billing_answer_ends_the_auth_cooldown(grok_worker, tmp_path, monkeypatch, fake_billing):
    from baton import quota_worker, vendor_policy
    cw = grok_worker
    until = _grok_auth_cooldown(cw)
    _real_grok(monkeypatch, 'ok', fake_billing)
    quota_worker.run(cw.config)
    assert not (cw.state / 'grok-cooldown-until').exists()
    assert f"credential: grok logged in again, auth cooldown ended early (was until epoch {until})" in log(tmp_path)
    assert vendor_policy.availability(str(cw.state), cw.config.quota, 'grok', time.time()).reason == ''
    assert json.loads((cw.state / 'quota-grok.json').read_text())['windows']['seven_day']['used'] == 0.94


def test_the_auth_cooldown_stays_when_its_epoch_changed_during_the_probe(
        grok_worker, tmp_path, monkeypatch, fake_billing):
    from baton import quota_worker
    cw = grok_worker
    _grok_auth_cooldown(cw)
    later = cw.now + 9 * 3600
    _real_grok(monkeypatch, 'ok', fake_billing)

    def refresh(state, at):
        windows = REAL_REFRESH(state, at)
        (cw.state / 'grok-cooldown-until').write_text(f'{later}\n')
        return windows
    monkeypatch.setattr(grok_cli, 'refresh_quota', refresh)
    quota_worker.run(cw.config)
    assert (cw.state / 'grok-cooldown-until').read_text() == f'{later}\n'


def test_a_failed_probe_does_not_replace_auth_expired_during_a_live_auth_cooldown(tmp_path):
    from baton import quota
    state = str(tmp_path)
    now = time.time()
    quota.credential(state, 'codex', 'auth_expired', now - 100)
    (tmp_path / 'codex-cooldown-until').write_text(f'{int(now) + 3600}\n')
    quota.credential(state, 'codex', 'probe_failed', now)
    assert json.loads((tmp_path / 'credential-codex.json').read_text()) == {
        "result": "auth_expired", "observed_at": now - 100}
    quota.credential(state, 'codex', 'authenticated', now)
    assert _credential(tmp_path, 'codex') == 'authenticated'
    (tmp_path / 'codex-cooldown-until').unlink()
    quota.credential(state, 'codex', 'auth_expired', now + 1)
    quota.credential(state, 'codex', 'probe_failed', now + 2)
    assert _credential(tmp_path, 'codex') == 'probe_failed'
