"""How an agent run ends, for the bash runner (migration slice 4a, #273): the run count,
the quota snapshot, the cooldown file, runner.log and Telegram, and the quota probe.

Bash keeps the parts that need its own scope: the telemetry hooks and `defer_vendor`'s
`exit 75`. `settle` prints JSON with the new `outcome` and, when the item must yield,
the `defer` reason; its exit code is 0 ok, 1 failed, 75 deferred.
"""

from . import session
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from . import agents, capacity, claude_cli, hooks as telemetry, notify, quota, statefile, vendor_policy
from .common import child_env, read
from .config import ConfigError
from .credentials import CredentialError

# What an expired or missing login looks like in a probe's output (grep -Ei before).
PROBE_AUTH = (r'"error"\s*:\s*"authentication_failed"|Failed to authenticate|OAuth session expired|authentication_error'
              r"|unauthorized|authentication (failed|required)|invalid[_ ]token|token (has )?expired"
              r"|please (log|sign) in|login required|not (logged|signed) in")


def runs_file(state, vendor, day):
    """Runs per vendor and day, for telemetry only; nothing caps them."""
    stem = agents.ADAPTERS[vendor].RUNS_STEM
    return Path(state, f"{stem}-{day}")


def count_run(state, vendor, day=None):
    path = runs_file(state, vendor, day or time.strftime("%F"))
    with statefile.locked(state):
        try:
            before = int(path.read_text().split()[0])
        except (OSError, IndexError, ValueError):
            before = 0
        statefile.replace(path, f"{before + 1}\n")


def refresh_api(state, vendor):
    """An API-sourced adapter's usage; a failure only leaves it unknown."""
    adapter = agents.ADAPTERS[vendor]
    try:
        windows = adapter.refresh_quota(state, time.time())
    except Exception as error:
        notify.log(f"quota: refreshing {vendor} failed: {error}")
        return
    if week := windows.get("seven_day"):
        notify.log(f"quota {vendor}: week {week['used']:.0%} (resets epoch {week['resets_at']})")


def record_quota(state, vendor, log):
    """Keep the quota the run reported. An API vendor's run reports none; the quota worker asks its API."""
    adapter = agents.ADAPTERS[vendor]
    if adapter.QUOTA_SOURCE == "probe-run" and log:
        try:
            quota.record_log(state, vendor, log, time.time())
        except Exception:
            notify.log(f"quota: recording {vendor} from {log} failed")


def record_credential(state, vendor, result):
    try:
        quota.credential(state, vendor, result, time.time())
    except Exception:
        notify.log(f"credential: recording {vendor}={result} failed")


def settle(state, vendor, status, rc, log, tag, deadline="", outcome="", credential=False):
    """How a run ended: (exit code, outcome, defer reason). A quota, a busy vendor or an
    expired login rests the vendor until DEADLINE and defers the item (75); another
    failure rewrites OUTCOME as "RESULT: failed VENDOR STATUS ..." (1)."""
    observed = vendor_policy.AUTH_FAILURES.get(status, "authenticated" if status == "success" else "")
    if credential and observed:
        record_credential(state, vendor, observed)
    record_quota(state, vendor, log)
    cooldown = vendor_policy.cooldown_path(state, vendor)
    if status in ("auth", "quota", "busy"):
        parsed, deadline = deadline, vendor_policy.rest_failed(state, vendor, status, deadline, time.time())
        if status == "quota" and deadline != parsed:
            notify.log(f"{tag}: {vendor} quota windows reset by epoch {deadline}, before the error text's {parsed or 'none'}")
    if status == "auth_denied":
        reason = "provider denied account access"
        notify.log(f"{tag}: vendor={vendor} outcome={status} rc={rc}")
        notify.notify(f"{tag}: {vendor} access denied",
                      f"Work will use another eligible vendor until access is verified.{f' See {log}' if log else ''}")
        return 75, outcome, reason
    if status == "auth":
        notify.log(f"{tag}: vendor={vendor} outcome=auth rc={rc} retry={deadline} {outcome}")
        notify.notify(f"{tag}: {vendor} auth failure", f"Log {vendor} in again on the runner host, then rm {cooldown} "
                      f"to resume before epoch {deadline}.{f' See {log}' if log else ''}")
        return 75, outcome, f"authentication failed; cooldown until epoch {deadline}"
    if status == "quota":
        notify.log(f"{tag}: vendor={vendor} outcome=quota rc={rc} reset={deadline}")
        notify.notify(f"{tag}: {vendor} quota exhausted", f"Paused until epoch {deadline}; see {log}")
        return 75, outcome, f"quota exhausted; cooldown until epoch {deadline}"
    if status == "busy":
        notify.log(f"{tag}: vendor={vendor} outcome=busy rc={rc} retry={deadline}")
        return 75, outcome, f"model at capacity; cooldown until epoch {deadline}"
    notify.log(f"{tag}: vendor={vendor} outcome={status} rc={rc}")
    if status != "success":
        detail = f": {outcome.removeprefix('RESULT: failed ')}" if outcome else ""
        return 1, f"RESULT: failed {vendor} {status} rc={rc}{detail} (log {log})", ""
    return 0, outcome, ""


def probe_command(vendor, model, directory):
    return agents.ADAPTERS[vendor].probe_command(model, directory)


def probe(state, logs, vendor, model, *, needed=None, settings=None):
    """SETTINGS: the vendor's config entry (Claude's env_file); default: the bound session's
    (quota_worker.run binds one)."""
    if vendor not in agents.ADAPTERS:
        return
    if settings is None:
        try:
            settings = session.resolve().config.vendor(vendor)
        except ConfigError:
            settings = None   # undeclared: no env_file to use
    # Probes exclude each other only; runs of the vendor neither stop one nor wait for it.
    with capacity.probing(state, vendor) as held:
        if held and (needed is None or needed()):
            _probe(state, logs, vendor, model, settings)
            return True
    return False


def _probe(state, logs, vendor, model, settings=None):
    """One tiny request whose only use is the quota its output reports; the snapshot is
    stale, and the owner's own sessions share the quota. Not counted against the daily
    caps. No repo context or usable credentials; probe-run adapters disable tools or run
    read-only. An API-sourced probe is a refresh: no agent runs and no usage is spent."""
    adapter = agents.ADAPTERS.get(vendor)
    if not adapter:
        return
    try:
        quota.mark_probed(state, vendor, int(time.time()))
    except Exception:
        return
    if adapter.QUOTA_SOURCE == "api":
        refresh_api(state, vendor)
        return
    if adapter.QUOTA_SOURCE == "none":
        # No quota data to read and no agent to run: the probe only checks the login is there.
        record_credential(state, vendor, "auth_expired" if agents.preflight(vendor, settings) else "authenticated")
        return
    try:
        token = claude_cli.oauth_env(settings)
    except CredentialError as error:
        # Like a failed login: no claude starts and no telemetry run is opened.
        notify.log(f"quota probe {vendor}: {error}")
        record_credential(state, vendor, "auth_expired")
        return
    started = time.monotonic()
    hooks = telemetry.from_env()  # Global overhead, never charged to an issue's task totals.
    probe_run = hooks.begin(vendor, "probe", 2, requested_model=model if adapter.PROBE_SENDS_MODEL else "")
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as scratch:
        capture = Path(scratch, "probe.out")    # temporary: only a failed probe's output is kept (#599)
        cmd, env = probe_command(vendor, model, directory)
        with open(capture, "w") as out:
            try:
                rc = session.run_process(["timeout", "--kill-after=10", "2m", *cmd], cwd=directory, env=child_env(**{**env, **token}),
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT).returncode
            except OSError as e:
                out.write(f"baton: cannot start {cmd[0]}: {e}\n")
                rc = 127
        hooks.end(probe_run, "success" if rc == 0 else "failure", str(capture))   # usage and actual model, while it exists
        record_quota(state, vendor, str(capture))
        text = read(capture)
        status, until = agents.classify(vendor, rc, text)
        if status == "auth_denied":
            result = vendor_policy.AUTH_FAILURES[status]
        elif re.search(PROBE_AUTH, text, re.I):
            result = "auth_expired"
        else:
            result = "authenticated" if rc == 0 else "probe_failed"
        record_credential(state, vendor, result)
        if result == "probe_failed" and status == "quota":
            # An exhausted account answers a probe with its quota error and no windows; only the
            # error's reset ends the wait, so rest as a failed run would.
            until = vendor_policy.rest_failed(state, vendor, status, until, time.time())
            notify.log(f"quota probe {vendor}: quota exhausted; cooldown until epoch {until}")
        kept = ""
        if result != "authenticated" and text:
            kept = Path(logs, f"{time.strftime('%F-%H%M%S')}-quota-probe-{vendor}.jsonl")
            try:
                shutil.copyfile(capture, kept)
            except OSError as error:
                notify.log(f"quota probe {vendor}: keeping the raw output failed: {error}")
                kept = ""
    names = ",".join(parsed_windows(adapter, text)) or "none"
    notify.log(f"quota probe {vendor}: {result} windows={names} duration={time.monotonic() - started:.1f}s"
               + (f" log={kept}" if kept else ""))


def parsed_windows(adapter, text):
    """The quota windows one attempt's output reported."""
    if adapter.QUOTA_SOURCE != "probe-run":
        return []
    try:
        return sorted(adapter.parse_quota_log(text.splitlines()))
    except Exception:
        return []


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("count").add_argument("vendor")
    s = sub.add_parser("settle")
    s.add_argument("--vendor", required=True)
    s.add_argument("--status", required=True)
    s.add_argument("--rc", required=True)
    s.add_argument("--log", default="")
    s.add_argument("--tag", required=True)
    s.add_argument("--cooldown-until", default="")
    s.add_argument("--outcome", default="")
    s.add_argument("--credential", action="store_true", help="also record the login's health")
    p = sub.add_parser("probe")
    p.add_argument("vendor")
    args = parser.parse_args(argv)
    env = session.resolve()
    if args.command == "count":
        count_run(str(env.config.paths.state), args.vendor)
    elif args.command == "probe":
        probe(str(env.config.paths.state), str(env.config.paths.logs), args.vendor,
              env.config.probe_model(args.vendor), settings=env.config.vendor(args.vendor))
    else:
        rc, outcome, defer = settle(str(env.config.paths.state), args.vendor, args.status, args.rc, args.log, args.tag,
                                    args.cooldown_until, args.outcome, args.credential)
        print(json.dumps({"outcome": outcome, "defer": defer}, ensure_ascii=False))
        return rc
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"settle: {exc}", file=sys.stderr)
        sys.exit(1)
