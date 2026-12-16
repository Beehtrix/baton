#!/usr/bin/env python3
"""Quota snapshots of the pool vendors, read from what each run reports, and the pick.

Neither subscription has a public quota API. Each run's own output carries it:
Each adapter parses its own run output (parse_quota_log) or, when its QUOTA_SOURCE is
"api", asks its own API (refresh_quota); this module stores and compares the snapshots.
  python -m baton.quota record VENDOR LOG   merge LOG into $STATE/quota-VENDOR.json
  python -m baton.quota probed VENDOR       note a probe attempt
  python -m baton.quota refresh VENDOR      read the API-sourced vendor's usage now and print it
  python -m baton.quota credential VENDOR RESULT  record credential health
  python -m baton.quota stale VENDOR        exit 0 for a stale snapshot
  python -m baton.quota pick [--current V] [--prefer "V ..."] VENDOR...
                               print the vendor to use and a one-line summary; exit 1 if none
"""

from . import agents, session, statefile, vendor_state
import json
from contextlib import contextmanager
import fcntl
import math
from pathlib import Path
import sys
import time
from typing import NamedTuple

WINDOW_SECONDS = {"five_hour": 5 * 3600, "seven_day": 7 * 24 * 3600}
TIE = 0.05   # rates within this fraction of the best count as equal: preference, then pool order decides
RESET_FLOOR = 300   # seconds; a reset closer than this does not raise the rate further


def json_lines(lines):
    for line in lines:
        try:
            yield json.loads(line)
        except (ValueError, TypeError):
            continue


def _path(state, vendor):
    return vendor_state.quota_snapshot(state, vendor)


def load(state, vendor):
    try:
        return json.loads(_path(state, vendor).read_text())
    except (OSError, ValueError):
        return None


def _save(state, vendor, snap):
    atomic_json(_path(state, vendor), snap)


def atomic_json(path, value):
    """Readers see a complete generation; writers never share a temporary file."""
    statefile.replace(path, json.dumps(value), mode=0o600)


@contextmanager
def locked(state, vendor):
    """Short storage lock: runs of one vendor may be in flight together."""
    path = vendor_state.lock(state, vendor)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _window_ok(window):
    return (isinstance(window, dict) and _finite(window.get("used")) and 0 <= window["used"] <= 1
            and _finite(window.get("resets_at"))
            and ("observed_at" not in window or _finite(window["observed_at"])))


def _required(vendor):
    return tuple(agents.ADAPTERS[vendor].QUOTA_WINDOWS)


def _parse(state, vendor):
    """(status, snapshot, probed_at) before freshness: status is "invalid", "unknown" or "" (usable).
    Only the adapter's required windows are looked at; the rest are ignored."""
    try:
        raw = _path(state, vendor).read_text()
    except FileNotFoundError:
        return "unknown", {"windows": {}}, 0
    except (OSError, ValueError):
        return "invalid", {"windows": {}}, 0
    try:
        snap = json.loads(raw)
    except ValueError:
        return "invalid", {"windows": {}}, 0
    if not isinstance(snap, dict):
        return "invalid", {"windows": {}}, 0
    probed = snap.get("probed_at")
    probed = probed if _finite(probed) else 0
    windows = snap.get("windows", {})
    if not isinstance(windows, dict):
        return "invalid", {"windows": {}}, probed
    present = {name: windows[name] for name in _required(vendor) if name in windows}
    if not all(_window_ok(window) for window in present.values()):
        return "invalid", {"windows": {}}, probed
    return ("" if present or not _required(vendor) else "unknown"), {"windows": present}, probed


class Reading(NamedTuple):
    status: str       # fresh, stale, invalid or unknown
    snapshot: dict    # {"windows": {...}}: validated required windows only
    probed_at: float  # the last probe attempt, 0 when none is saved


def reading(state, vendor, now, minutes):
    """VENDOR's quota as a validated snapshot plus a status; never raises on saved data (ADR 0015)."""
    status, snap, probed = _parse(state, vendor)
    if status:
        return Reading(status, snap, probed)
    windows = snap["windows"]
    fresh_now = set(_required(vendor)) <= windows.keys() and all(
        0 <= now - w.get("observed_at", 0) <= minutes * 60 and w["resets_at"] > now
        for w in windows.values())
    return Reading("fresh" if fresh_now else "stale", snap, probed)


def _base(state, vendor):
    """The saved snapshot a writer builds on, under the lock: an invalid one starts over (keeping a
    valid probe attempt), other windows are dropped, and a malformed top-level timestamp is absent."""
    status, clean, probed = _parse(state, vendor)
    saved = load(state, vendor)
    snap = {"windows": clean["windows"]}
    if status != "invalid" and isinstance(saved, dict):
        snap.update({k: v for k, v in saved.items() if k not in ("windows", "observed_at", "probed_at")})
        if _finite(saved.get("observed_at")):
            snap["observed_at"] = saved["observed_at"]
    if probed:
        snap["probed_at"] = probed
    return snap


def record(state, vendor, windows, now):
    with locked(state, vendor):
        snap = _base(state, vendor)
        for window in snap["windows"].values():
            window.setdefault("observed_at", 0)
        kept = {name: window for name, window in windows.items() if name in _required(vendor)}
        for name, window in kept.items():
            if now >= snap['windows'].get(name, {}).get('observed_at', 0):
                snap['windows'][name] = dict(window, observed_at=now)
        if kept:
            snap['observed_at'] = max(now, snap.get('observed_at', 0))
        _save(state, vendor, snap)


def fresh(state, vendor, now, minutes):
    """A probe attempt or a successful call without quota data is not an observation."""
    return reading(state, vendor, now, minutes).status == "fresh"


def record_log(state, vendor, log, now):
    """Merge the quota a run's LOG reported into VENDOR's snapshot via the adapter parser."""
    adapter = agents.ADAPTERS.get(vendor)
    if adapter is None or adapter.QUOTA_SOURCE != "probe-run":
        return
    lines = Path(log).read_text(errors="replace").splitlines() if Path(log).exists() else []
    record(state, vendor, adapter.parse_quota_log(lines), now)


def mark_probed(state, vendor, now):
    with locked(state, vendor):
        snap = _base(state, vendor)
        snap["probed_at"] = max(now, snap.get('probed_at', 0))
        _save(state, vendor, snap)


def credential(state, vendor, result, now):
    """Persist a credential check, retaining explicit access denial until a check succeeds."""
    if vendor not in agents.ADAPTERS or result not in (
            "authenticated", "auth_expired", "auth_denied", "probe_failed"):
        raise ValueError("invalid credential result")
    path = vendor_state.credential(state, vendor)
    with locked(state, vendor):
        try:
            previous = json.loads(path.read_text()) if path.exists() else {}
        except ValueError:
            previous = {}
        if previous.get("result") == "auth_denied" and result not in ("auth_denied", "authenticated"):
            return   # only confirmed access clears an explicit provider denial
        if result == "probe_failed" and previous.get('result') == "auth_expired":
            from . import vendor_policy   # function-level: vendor_policy imports this module
            if vendor_policy.cooldown_until(state, vendor, now) is not None:
                return   # during a live auth cooldown only a login check changes the credential
        if now >= previous.get('observed_at', 0):
            atomic_json(path, {"result": result, "observed_at": now})


def credential_current(state, vendor, now):
    try:
        row = json.loads(vendor_state.credential(state, vendor).read_text())
        return row.get('result') == 'authenticated' and 0 <= now - row.get('observed_at', 0) <= 86400
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def credential_verified_since(state, vendor, since):
    """The latest credential check found VENDOR logged in, at or after SINCE."""
    try:
        row = json.loads(vendor_state.credential(state, vendor).read_text())
        return row.get('result') == 'authenticated' and row.get('observed_at', 0) >= since
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def credential_observation(state, vendor):
    try:
        row = json.loads(vendor_state.credential(state, vendor).read_text())
        return row if isinstance(row, dict) else {}
    except (OSError, ValueError):
        return {}


def credential_expired(state, vendor):
    """The latest credential check found VENDOR logged out."""
    return credential_observation(state, vendor).get("result") == "auth_expired"


def credential_denied(state, vendor):
    """The provider rejected access independently of the credential's expiry."""
    return credential_denied_at(state, vendor) is not None


def credential_denied_at(state, vendor):
    row = credential_observation(state, vendor)
    if row.get("result") != "auth_denied":
        return None
    observed = row.get("observed_at")
    return observed if type(observed) in (int, float) else 0


def stale(state, vendor, now, minutes):
    snap = load(state, vendor) or {}
    seen = max(snap.get("observed_at") or 0, snap.get("probed_at") or 0)
    return now - seen > minutes * 60


def _used(snap, name, now):
    window = ((snap or {}).get("windows") or {}).get(name)
    if not window or window.get("resets_at", 0) <= now:
        return None, None
    return window["used"], window["resets_at"]


def week_reset_at_cap(snap, cap, now):
    """The weekly reset epoch while SNAP's week is at CAP, else None. Usage only falls at a reset,
    so a stale snapshot still proves the vendor blocked until then."""
    week, reset = _used(snap, "seven_day", now)
    return reset if week is not None and week >= cap else None


def assess(snap, cap, five_hour_max, now):
    """(rate, reason): the required burn rate, the fraction of quota per second that would use up
    the headroom under CAP by the weekly reset (higher goes first); reason set, and no rate, when
    the vendor must not run."""
    five, _ = _used(snap, "five_hour", now)
    week, week_reset = _used(snap, "seven_day", now)
    if five is not None and five >= five_hour_max:
        return None, f"5h {five:.0%} >= {five_hour_max:.0%}"
    if week is not None and week >= cap:
        return None, f"week {week:.0%} >= cap {cap:.0%}"
    if week is not None:
        rate = (cap - week) / max(week_reset - now, RESET_FLOOR)
    else:
        rate = cap / WINDOW_SECONDS["seven_day"]   # unmeasured: exactly on linear pace
    if five is not None:
        rate *= 1 - max(0.0, five - 0.7)
    return rate, None


def horizon(snap, cap, five_hour_max, now):
    """How long the vendor's quota stops it (ADR 0002): "long" while its week is at the cap,
    "short" while only its 5-hour window is full, "" when quota does not stop it."""
    five, _ = _used(snap, "five_hour", now)
    week, _ = _used(snap, "seven_day", now)
    if week is not None and week >= cap:
        return "long"
    if five is not None and five >= five_hour_max:
        return "short"
    return ""


def quota_deadline(state, vendor, deadline, now):
    """The cooldown end for a quota failure: DEADLINE (an epoch string, parsed from the vendor's
    error text) unless the saved quota already has every required window resetting sooner. The
    reset times the vendor reports for its windows win over the error text ("resets in 1 day"),
    since vendors move them. A wrong early end costs one more quota failure, which rests again."""
    status, snap, _ = _parse(state, vendor)
    resets = [_used(snap, name, now)[1] for name in _required(vendor)]
    if status or not resets or None in resets:
        return deadline
    bound = int(max(resets))
    return str(bound) if not str(deadline).isdecimal() or bound < int(deadline) else deadline


def preference_order(vendors, prefer=()):
    """VENDORS with the PREFER ones first, in PREFER's order; the rest keep their order."""
    first = [v for v in dict.fromkeys(prefer or ()) if v in vendors]
    return [*first, *(v for v in vendors if v not in first)]


def pick(vendors, snapshots, caps, five_hour_maxes, now, current=None, prefer=()):
    rates, parts = {}, []
    for vendor in vendors:
        rate, reason = assess(snapshots.get(vendor), caps.get(vendor, 0.95),
                              five_hour_maxes[vendor], now)
        if reason:
            parts.append(f"{vendor}=blocked({reason})")
        else:
            rates[vendor] = rate
            parts.append(f"{vendor}={rate * 86400:.1%}/d")
    summary = " ".join(parts)
    if not rates:
        return None, summary
    if current in rates:
        return current, summary
    best = max(rates.values())
    return next(v for v in preference_order(vendors, prefer)
                if v in rates and rates[v] >= best * (1 - TIE)), summary


def main(argv):
    cfg = session.resolve().config
    state = str(cfg.paths.state)
    now = time.time()
    command, args = argv[0], argv[1:]
    if command == "record":
        record_log(state, *args, now)
        return 0
    if command == "probed":
        mark_probed(state, args[0], now)
        return 0
    if command == "refresh":
        # The named vendor only, and only an adapter whose quota comes from an API (#252).
        vendor = args[0] if args else ""
        adapter = agents.ADAPTERS.get(vendor)
        if adapter is None or adapter.QUOTA_SOURCE != "api":
            api = " ".join(v for v, a in agents.ADAPTERS.items() if a.QUOTA_SOURCE == "api")
            print(f"quota refresh: expected an API-sourced vendor ({api}), got {vendor or 'none'}",
                  file=sys.stderr)
            return 2
        if reason := cfg.admission_error(vendor):
            print(reason, file=sys.stderr)
            return 1
        print(json.dumps(agents.ADAPTERS[vendor].refresh_quota(state, now)))
        return 0
    if command == "credential":
        credential(state, args[0], args[1], now)
        return 0
    if command == "stale":
        return 0 if stale(state, args[0], now, int(session.resolve().config.quota.quota_stale_minutes)) else 1
    if command == "pick":
        current, prefer = None, ()
        while args[:1] in (["--current"], ["--prefer"]):
            if args[0] == "--current":
                current = args[1]
            else:
                prefer = args[1].split()
            args = args[2:]
        caps = {v: cfg.cap(v) for v in args}
        limits = {v: cfg.quota.five_hour_max_of(v) for v in args}
        chosen, summary = pick(args, {v: load(state, v) for v in args}, caps,
                               limits, now, current, prefer)
        print(chosen or "")
        print(summary)
        return 0 if chosen else 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
