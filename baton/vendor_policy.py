"""Shared vendor availability and quota/preference policy for reviews and analysis.

Role-specific author exclusions, model choices and budgets remain with the caller.
Strict consumers require fresh authenticated capacity; workloads rank stale or invalid
readings without a synchronous probe (the quota worker refreshes them; ADR 0015).
"""
from dataclasses import dataclass
import json

from . import agents, quota, statefile, vendor_state


SHORT, LONG = 'short', 'long'
AUTH_FAILURES = {"auth": "auth_expired", "auth_denied": "auth_denied"}


@dataclass(frozen=True)
class Availability:
    reason: str = ''
    detail: str = ''
    # How long a blocked vendor stays blocked (ADR 0002): SHORT is back within hours, so
    # same-vendor review waits for it; LONG lets same-vendor review run.
    horizon: str = ''


def cooldown_path(state, vendor):
    """The one place a vendor's cooldown file path is built."""
    return vendor_state.cooldown(state, vendor)


def cooldown_until(state, vendor, now):
    """The epoch VENDOR's cooldown ends at, or None when it is not resting."""
    try:
        value = cooldown_path(state, vendor).read_text().splitlines()[0]
    except (OSError, IndexError):
        return None
    return int(value) if value.isdecimal() and now < int(value) else None


def rest(state, vendor, deadline):
    """Write VENDOR's cooldown until DEADLINE, unless a later one is already there."""
    path = cooldown_path(state, vendor)
    new = str(deadline)
    with statefile.locked(state):
        try:
            existing = path.read_text().splitlines()[0]
        except (OSError, IndexError, UnicodeDecodeError):
            existing = ''
        if not (existing.isdecimal() and new.isdecimal() and int(existing) > int(new)):
            statefile.replace(path, new + '\n')


def rest_failed(state, vendor, kind, deadline, now):
    """The one entry point for a failed run's cooldown: KIND is auth, quota or busy and
    DEADLINE the end parsed from the failure (an epoch, string or int; may be empty).
    A quota end is bounded by the saved window resets; callers record this run's windows
    first. Rests until the returned end, whatever wall-clock now says."""
    if kind == 'quota':
        deadline = quota.quota_deadline(state, vendor, deadline, now)
    rest(state, vendor, deadline)
    return deadline


def cooldown(state, vendor, now):
    until = cooldown_until(state, vendor, now)
    return f'cooldown until epoch {until}' if until is not None else ''


def quota_cooldown(state, vendor, busy_minutes, now):
    """The epoch of VENDOR's quota cooldown, or None. The file holds only its end, so a live cooldown
    counts as a quota cooldown when the vendor is not logged out and more than the longest busy rest
    is left: a busy rest is written for at most that long (agents.BUSY_MINUTES or the configured
    busy_minutes) and `rest` never shortens a later one."""
    until = cooldown_until(state, vendor, now)
    if until is None or quota.credential_expired(state, vendor):
        return None
    bound = max(agents.BUSY_MINUTES, busy_minutes) * 60
    return until if until - now > bound else None


def end_quota_cooldown(state, settings, vendor, seen, began, now):
    """Remove VENDOR's cooldown when a probe that started at BEGAN shows quota back. SEEN is the
    epoch the probe was allowed under. True when it ended. Every required window must be observed by
    that probe, reset after NOW and be under the limit `quota.assess` uses; a cooldown rewritten
    since SEEN stays."""
    windows = quota.reading(state, vendor, now, settings.quota_stale_minutes).snapshot['windows']
    limits = dict(five_hour=settings.five_hour_max_of(vendor), seven_day=settings.cap_of(vendor))
    for name in agents.ADAPTERS[vendor].QUOTA_WINDOWS:
        window = windows.get(name)
        if (window is None or window.get('observed_at', 0) < began or window['resets_at'] <= now
                or name not in limits or window['used'] >= limits[name]):
            return False
    with statefile.locked(state):
        if cooldown_until(state, vendor, now) != seen:
            return False
        cooldown_path(state, vendor).unlink(missing_ok=True)
    return True


def end_auth_cooldown(state, vendor, seen, began, now):
    """Remove VENDOR's cooldown when a login check at or after BEGAN found it logged in. SEEN is the
    epoch the probe was allowed under; a cooldown rewritten since stays. True when it ended. Usage
    windows play no part: only the login ends an auth cooldown."""
    if not quota.credential_verified_since(state, vendor, began):
        return False
    with statefile.locked(state):
        if cooldown_until(state, vendor, now) != seen:
            return False
        cooldown_path(state, vendor).unlink(missing_ok=True)
    return True


def cooldown_horizon(state, settings, vendor, until, now):
    """A cooldown file holds only its end, so its horizon is how far away that end is, or the
    saved week's reset when that week is at the cap and resets later; except after an auth
    failure: the vendor stays out until someone logs it in again."""
    if quota.credential_expired(state, vendor):
        return LONG
    snap = quota.reading(state, vendor, now, settings.quota_stale_minutes).snapshot
    end = max(until, quota.week_reset_at_cap(snap, settings.cap_of(vendor), now) or 0)
    return SHORT if end - now <= settings.same_vendor_wait_max_minutes * 60 else LONG


def stale_horizon(state, settings, vendor, now):
    """A reading that is not fresh is a short block while the quota worker may still refresh it
    (ADR 0015). Once a probe attempt since the newest observation left it stale, the saved week
    decides, as for a cooldown (ADR 0049)."""
    read = quota.reading(state, vendor, now, settings.quota_stale_minutes)
    observed = max((w.get('observed_at', 0) for w in read.snapshot['windows'].values()), default=0)
    if read.probed_at <= observed:
        return SHORT
    return cooldown_horizon(state, settings, vendor, now, now)


def availability(state, settings, vendor, now, *, strict=False):
    if quota.credential_denied(state, vendor):
        return Availability('credential_unavailable', 'provider denied account access', horizon=LONG)
    if (until := cooldown_until(state, vendor, now)) is not None:
        return Availability('vendor_cooldown', cooldown(state, vendor, now),
                            horizon=cooldown_horizon(state, settings, vendor, until, now))
    if not strict:
        return Availability()
    if not quota.credential_current(state, vendor, now):
        return Availability('credential_unavailable', 'credential unavailable', horizon=LONG)
    read = quota.reading(state, vendor, now, settings.quota_stale_minutes)
    if read.status != 'fresh':
        return Availability('quota_stale', 'quota observations stale or unavailable',
                            horizon=stale_horizon(state, settings, vendor, now))
    snap = read.snapshot
    cap = settings.cap_of(vendor)
    five = settings.five_hour_max_of(vendor)
    _, blocked = quota.assess(snap, cap, five, now)
    if not blocked:
        return Availability()
    return Availability('quota_exhausted', blocked,
                        horizon=quota.horizon(snap, cap, five, now))


def choose(state, settings, pool, candidates, now, *, prefer=(), current='', extras=False):
    """Required burn rate within the pool; preferences break close ties. With extras=True
    (review-style selection):

    1. A vendor named by PREFER wins, in its order: an extra whatever its rate, a pool
       vendor only when the burn rate over the pool candidates selects it.
    2. Otherwise the best eligible pool vendor by burn rate.
    3. Otherwise burn rate over the eligible extras.

    Candidates must already pass role-specific eligibility and availability checks.
    """
    candidates = list(dict.fromkeys(candidates))
    snapshots = {v: quota.reading(state, v, now, settings.quota_stale_minutes).snapshot for v in candidates}
    caps = {v: settings.cap_of(v) for v in candidates}
    limits = {v: settings.five_hour_max_of(v) for v in candidates}
    if not extras:
        return quota.pick(candidates, snapshots, caps, limits, now, current, prefer)
    pooled = [v for v in candidates if v in pool]
    best, summary = quota.pick(pooled, snapshots, caps, limits, now, current, prefer)
    eligible = [v for v in candidates if not quota.assess(
        snapshots[v], caps[v], limits[v], now)[1]]
    chosen = next((v for v in dict.fromkeys(prefer or ())
                   if v in eligible and (v not in pool or v == best)), best)
    if chosen is None:
        chosen, _ = quota.pick(eligible, snapshots, caps, limits, now)
    return chosen, summary


def observe_failure(state, vendor, result, now):
    """Persist explicit vendor failures using the existing global gate file formats.
    Safe beside other runs of the vendor; analysis never emits workload notifications.
    """
    if credential := AUTH_FAILURES.get(result['state']):
        quota.credential(state, vendor, credential, now)
    until = result.get('cooldown_until')
    if result['state'] in ('auth', 'quota', 'busy') and type(until) is int and until > now:
        rest_failed(state, vendor, result['state'], until, now)
