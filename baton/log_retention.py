"""Retention of the `logs/` tree (#599), run by `tick.housekeeping` under its lock.

- `runner-YYYY-MM-DD.log`: compressed from the day before yesterday on, deleted after 90 days.
- A run is the files sharing one `YYYY-MM-DD-HHMMSS-<tag>` basename in one directory: its `.log` or
  `.jsonl` (plain or gzip) and its `-artifacts/` directory. Runs older than `max_age_days` go, then the
  oldest runs go until the tree fits `max_total_bytes`. Plain logs older than seven days are compressed.
- The legacy `runner.log`, `guard.log` and unrecognized files are never touched but count toward the cap.
- A run is touched only when nothing can still be using it: its repository's work and nightly locks, its
  vendor's probe lock and the directory's `.verify.lock` (held shared by `bin/verify.sh`) are free, and
  nothing in it changed within a day. Age by itself proves nothing.

How to find a log from its original path: `<path>.gz` holds a compressed log. A path resolves until its
run is older than `max_age_days` (90 by default) or the size cap evicts it, whichever comes first.
"""
import contextlib
import datetime
import fcntl
import gzip
import os
from pathlib import Path
import re
import shutil

from . import runner_log, vendor_state

DAILY_KEEP_DAYS = 90
COMPRESS_AFTER_DAYS = 7
GRACE_SECONDS = 86400
LOG_FILE = re.compile(r"(\d{4}-\d\d-\d\d-\d{6}-.+?)\.(log|jsonl)(\.gz)?")
ARTIFACTS = re.compile(r"(\d{4}-\d\d-\d\d-\d{6}-.+)-artifacts")
PROBE_TAG = re.compile(r"\d{4}-\d\d-\d\d-\d{6}-quota-probe-([\w-]+)")
VERIFY_LOCK = ".verify.lock"


class Run:
    def __init__(self, directory, key):
        self.directory, self.key, self.paths = directory, key, []
        self.when = datetime.datetime.strptime(key[:17], "%Y-%m-%d-%H%M%S")
        self.probe = (PROBE_TAG.fullmatch(key) or [None, None])[1]

    def size(self):
        return sum(_tree_size(path) for path in self.paths)

    def newest(self):
        return max(_newest_mtime(path) for path in self.paths)


def _walk(path):
    if path.is_dir() and not path.is_symlink():
        for child in path.iterdir():
            yield from _walk(child)
    else:
        yield path


def _tree_size(path):
    total = 0
    for item in _walk(path):
        with contextlib.suppress(OSError):
            total += item.lstat().st_size
    return total


def _newest_mtime(path):
    """The newest file change under PATH; an empty directory counts by its own."""
    newest = None
    for item in _walk(path):
        with contextlib.suppress(OSError):
            newest = max(newest or 0.0, item.lstat().st_mtime)
    if newest is None:
        with contextlib.suppress(OSError):
            newest = path.lstat().st_mtime
    return newest or 0.0


def _runs(directory):
    """The runs in DIRECTORY by key, with every file and artifact directory of each."""
    runs = {}
    for path in directory.iterdir():
        if path.is_dir() and not path.is_symlink():
            match = ARTIFACTS.fullmatch(path.name)
        else:
            match = LOG_FILE.fullmatch(path.name)
        if not match:
            continue
        try:
            run = runs.get(match[1]) or Run(directory, match[1])
        except ValueError:
            continue    # a name that only looks like a run
        run.paths.append(path)
        runs[match[1]] = run
    return runs


def _try_lock(path, mode=fcntl.LOCK_EX):
    """An open, locked file; None when someone holds it. A lock file that does not exist is nobody's."""
    try:
        file = open(path, "a")
    except OSError:
        return None
    try:
        fcntl.flock(file, mode | fcntl.LOCK_NB)
    except OSError:
        file.close()
        return None
    return file


@contextlib.contextmanager
def _held(paths, stack):
    """Lock every existing path; True when all were free."""
    ok = True
    for path in paths:
        if not path.exists():
            continue
        file = _try_lock(path)
        if file is None:
            ok = False
        else:
            stack.callback(file.close)
    yield ok


def _compress(path):
    """gzip PATH beside itself: write a temporary, rename it into place, then unlink the plain file. A gzip
    already published for the same bytes only needs the unlink; one that holds other bytes is rewritten."""
    packed = path.with_name(path.name + ".gz")
    if packed.exists():
        try:
            with gzip.open(packed, "rb") as file:
                same = file.read() == path.read_bytes()
        except (OSError, EOFError):
            same = False
        if same:
            path.unlink()
            return
    temporary = path.with_name(path.name + ".gz.tmp")
    try:
        with open(path, "rb") as source, gzip.open(temporary, "wb") as target:
            shutil.copyfileobj(source, target)
        shutil.copystat(path, temporary)
        os.replace(temporary, packed)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise
    path.unlink()


def _remove(run):
    """Delete every file of RUN, even past an error, and raise the first one for a later pass to retry."""
    first = None
    for path in run.paths:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            first = first or error
    if first:
        raise first


def _daily(logs, now, report):
    today = now.date()
    for path in sorted(logs.iterdir()):
        match = runner_log.DAILY.fullmatch(path.name)
        if not match:
            continue
        try:
            age = (today - datetime.date.fromisoformat(match[1])).days
        except ValueError:
            continue
        try:
            if age > DAILY_KEEP_DAYS:
                path.unlink()
            elif age >= 2 and not match[2]:
                _compress(path)
        except OSError as error:
            report.append(f"log retention: {path.name}: {error}")


def _directories(logs):
    yield logs
    for owner in sorted(logs.iterdir()):
        if owner.is_dir() and not owner.is_symlink():
            for name in sorted(owner.iterdir()):
                if name.is_dir() and not name.is_symlink():
                    yield name


def sweep(logs, state, retention, now):
    """One housekeeping pass over LOGS (the shared root and every logs/OWNER/NAME on disk); NOW is local
    time. Returns the lines to report in the runner log; an empty list means nothing to say."""
    logs, state = Path(str(logs)), Path(str(state))
    report = []
    try:
        _daily(logs, now, report)
    except OSError as error:
        report.append(f"log retention: {logs}: {error}")
    clock = now.timestamp()
    eligible, removed_old, compressed = [], 0, 0
    probes = {}
    with contextlib.ExitStack() as stack:
        for directory in _directories(logs):
            try:
                runs = _runs(directory)
            except OSError as error:
                report.append(f"log retention: {directory}: {error}")
                continue
            if not runs:
                continue
            relative = directory.relative_to(logs)
            locks = [state / "repos" / relative / "lock", state / "repos" / relative / "nightly.lock"] if relative.parts else []
            with contextlib.ExitStack() as taken:
                with _held([*locks], taken) as free:
                    if not free:
                        continue
                verify = directory / VERIFY_LOCK
                if verify.exists():
                    file = _try_lock(verify)       # a standalone verifier holds it shared for its whole attempt
                    if file is None:
                        continue
                    taken.callback(file.close)
                stack.push(taken.pop_all())
            for key in sorted(runs):
                run = runs[key]
                if run.probe:
                    if run.probe not in probes:
                        probes[run.probe] = _held_free(vendor_state.probe_lock(state, run.probe), stack)
                    if not probes[run.probe]:
                        continue
                if clock - run.newest() < GRACE_SECONDS:
                    continue
                try:
                    age = now - run.when
                    if age > datetime.timedelta(days=retention.max_age_days):
                        _remove(run)
                        removed_old += 1
                        continue
                except OSError as error:
                    report.append(f"log retention: {run.key}: {error}")
                    continue
                for path in run.paths:
                    if (not path.is_dir() and not path.name.endswith(".gz")
                            and age > datetime.timedelta(days=COMPRESS_AFTER_DAYS)):
                        try:
                            _compress(path)
                            compressed += 1
                        except OSError as error:
                            report.append(f"log retention: {run.key}: {error}")
                eligible.append(run)
        evicted = 0
        total = _tree_size(logs)
        for run in sorted(eligible, key=lambda run: (run.when, str(run.directory), run.key)):
            if total <= retention.max_total_bytes:
                break
            try:
                run.paths = _runs(run.directory)[run.key].paths   # compression changed the names
                _remove(run)
                evicted += 1
            except OSError as error:
                report.append(f"log retention: {run.key}: {error}")
            total = _tree_size(logs)
        if evicted:
            report.append(f"log retention: removed {evicted} runs over the size cap")
        if total > retention.max_total_bytes:
            report.append(f"log retention: {total} bytes in logs, over the {retention.max_total_bytes}-byte cap, "
                          "with the rest protected from eviction")
    if removed_old:
        report.append(f"log retention: removed {removed_old} runs older than {retention.max_age_days} days")
    return report


def _held_free(path, stack):
    with _held([path], stack) as free:
        return free
