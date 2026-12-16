"""Refresh stale shared quota observations independently of workload scheduling.

python -m baton.quota_worker --config config.toml
"""
import argparse
import json
from pathlib import Path
import sys
import time

from . import agents, notify, quota, session, settle, vendor_policy, vendor_state
from .config import ConfigError, default_config_path, load


def run(config):
    state, settings = config.paths.state, config.quota
    state.mkdir(parents=True, exist_ok=True)
    config.paths.logs.mkdir(parents=True, exist_ok=True)
    results = []
    # The probes use runner helpers, but carry no issue or workload identity.
    token = session.bind(session.create(config, repo=config.repos[0]))
    try:
        for vendor in dict.fromkeys((*settings.vendor_pool, *settings.vendor_extra)):
            path = vendor_state.probe_result(state, vendor)

            by_api = agents.ADAPTERS[vendor].QUOTA_SOURCE == 'api'
            # The cooldown epoch a probe was allowed under; set by needed() only for a quota cooldown.
            allowed = {}

            def needed():
                # Called under the vendor's probe lock, so no other probe is between this
                # check and its request. Runs in flight may still be updating the
                # observations. No storage lock spans I/O.
                now = time.time()
                allowed.clear()
                read = quota.reading(state, vendor, now, settings.quota_stale_minutes)
                denied_at = quota.credential_denied_at(state, vendor)
                if denied_at is not None:
                    interval = 4 * settings.quota_cooldown_probe_minutes * 60
                    if now - max(denied_at, read.probed_at) < interval:
                        return False
                    # Reserve the attempt under the probe lock before starting the CLI.
                    quota.mark_probed(state, vendor, now)
                    allowed["access_denied"] = True
                    return True
                resting = vendor_policy.quota_cooldown(state, vendor, config.models.busy_minutes, now)
                until = vendor_policy.cooldown_until(state, vendor, now)
                auth = resting is None and until is not None and quota.credential_expired(state, vendor)
                if resting is None and until is not None and not auth:
                    return False   # a busy rest: a probe would not end it
                cooled = now - read.probed_at < settings.quota_cooldown_probe_minutes * 60
                if auth:
                    # Only a working login ends it; the last attempt's age decides.
                    if now - read.probed_at < settings.quota_auth_probe_minutes * 60:
                        return False
                elif by_api:
                    # Timer-driven: their run output carries no quota, so the last attempt's age decides.
                    interval = settings.quota_api_probe_minutes if resting is None else settings.quota_cooldown_probe_minutes
                    if now - read.probed_at < interval * 60:
                        return False
                elif read.status == 'fresh' and quota.credential_current(state, vendor, now):
                    return False
                elif resting is not None and cooled:
                    return False
                previous = json.loads(path.read_text()) if path.exists() else {}
                if now < previous.get('next_attempt', 0):
                    return False
                failures = previous.get('failures', 0)
                delay = min(settings.quota_probe_max_retry_minutes,
                            settings.quota_probe_retry_minutes * 2 ** min(failures, 16)) * 60
                # Persist before invoking: crashes and failed probes also back off.
                quota.atomic_json(path, dict(failures=failures + 1, next_attempt=now + delay))
                if resting is not None:
                    allowed['cooldown'] = resting
                elif auth:
                    allowed['auth_cooldown'] = until
                return True

            try:
                model = config.probe_model(vendor) if agents.ADAPTERS[vendor].PROBE_SENDS_MODEL else ""
                began = time.time()
                attempted = settle.probe(str(state), str(config.paths.logs), vendor, model, needed=needed)
                now = time.time()
                read = quota.reading(state, vendor, now, settings.quota_stale_minutes)
                fresh = read.status == 'fresh' and quota.credential_current(state, vendor, now)
                if by_api:
                    # The backoff stays until a refresh succeeds, even while the old reading is fresh.
                    refreshed = attempted and any(w.get('observed_at', 0) >= began
                                                  for w in read.snapshot['windows'].values())
                    if refreshed:
                        path.unlink(missing_ok=True)
                elif fresh or (allowed.get("access_denied") and quota.credential_verified_since(state, vendor, began)):
                    # A normal call can also recover a previously failed probe.
                    path.unlink(missing_ok=True)
                if attempted and 'cooldown' in allowed and vendor_policy.end_quota_cooldown(
                        state, settings, vendor, allowed['cooldown'], began, now):
                    notify.log(f"quota: {vendor} cooldown ended early by probe (was until epoch {allowed['cooldown']})")
                if attempted and 'auth_cooldown' in allowed and vendor_policy.end_auth_cooldown(
                        state, vendor, allowed['auth_cooldown'], began, now):
                    notify.log(f"credential: {vendor} logged in again, auth cooldown ended early "
                               f"(was until epoch {allowed['auth_cooldown']})")
                results.append(dict(vendor=vendor, state='fresh' if fresh else
                                    'probe_incomplete' if attempted else 'deferred'))
            except (OSError, ValueError, TypeError, KeyError):
                results.append(dict(vendor=vendor, state='probe_failed'))
    finally:
        session._active.reset(token)
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=default_config_path())
    args = parser.parse_args(argv)
    try:
        results = run(load(args.config))
    except (ConfigError, OSError):
        print('Quota refresh failed: check configuration and local state.', file=sys.stderr)
        return 2
    for result in results:
        print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
