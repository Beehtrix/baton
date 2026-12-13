"""Run a clone-level Git command, retrying when another Git process holds a lock file (#508).

A detached `git maintenance` or a Git run by hand can hold `<name>.lock` for a moment; the
tick's next fetch or worktree change then fails with `Unable to create '<path>.lock': File
exists.` Only that failure is retried, at most three attempts with 1 s and 2 s of backoff, all
inside one absolute deadline. Every other command and failure runs once, unchanged.
"""
import os
import re
import subprocess
import sys
import time

from . import transient

ATTEMPTS = 3
BACKOFF = (1, 2)
LOCK_HELD = re.compile(r"Unable to create '[^\n]*\.lock': File exists")
_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}


def clock():
    return time.time()


def sleep(seconds):
    time.sleep(seconds)


def lock_held(stderr):
    """True when STDERR (text or bytes) carries Git's lock-file contention message."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    return bool(stderr) and LOCK_HELD.search(stderr) is not None


def _split(command):
    """(repo directory or None, subcommand, its arguments) of a `git ...` argv, or None."""
    if len(command) < 2 or os.path.basename(str(command[0])) != "git":
        return None
    cwd, index = None, 1
    while index < len(command) and str(command[index]).startswith("-"):
        if command[index] in _VALUE_OPTIONS:
            if command[index] == "-C":
                cwd = str(command[index + 1]) if index + 1 < len(command) else None
            index += 2
        else:
            index += 1
    if index >= len(command):
        return None
    return cwd, str(command[index]), [str(a) for a in command[index + 1:]]


def _kind(split):
    """The retried command's name, or None for a command this helper never replays."""
    if split is None:
        return None
    _, sub, args = split
    if sub == "fetch":
        return "fetch"
    if sub == "worktree" and args and args[0] in ("add", "remove", "prune"):
        return f"worktree {args[0]}"
    return None


def _worktree_add(args):
    """(path, -b branch, whether -B was given) of `worktree add` ARGS."""
    path, branch, force, index = None, None, False, 1
    while index < len(args):
        arg = args[index]
        if arg in ("-b", "-B"):
            value = args[index + 1] if index + 1 < len(args) else None
            if arg == "-b":
                branch = value
            else:
                force = True
            index += 2
            continue
        if not arg.startswith("-") and path is None:
            path = arg
        index += 1
    return path, branch, force


def _replayable(split, runner, kwargs):
    """Whether a lock failure of this command may be run again as it is."""
    cwd, sub, args = split
    if sub != "worktree" or args[0] != "add":
        return True
    path, branch, force = _worktree_add(args)
    if force:
        return True
    if path is None or os.path.exists(os.path.join(cwd or "", path)):
        return False
    if branch is not None:
        # Only a lookup that confirms the branch is absent (exit 1) makes the replay safe.
        probe = runner(["git", *(["-C", cwd] if cwd else []), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                       capture_output=True, **({"env": kwargs["env"]} if "env" in kwargs else {}))
        return probe.returncode == 1
    return True


def _log(log, message):
    if log is None:
        try:
            from . import notify
            notify.log(message)
        except Exception:
            pass
        return
    log(message)


def run(command, *, runner=None, deadline=None, timeout=None, kill=False, log=None, network=False, **kwargs):
    """COMMAND's last attempt as the caller's own direct call would return it.

    RUNNER is subprocess.run by default through baton.session. DEADLINE is an absolute time;
    TIMEOUT is a per-call limit turned into a deadline once, here. With KILL each attempt runs
    under `timeout -s KILL <time left>`, and None means no time was left for the first attempt.
    A command that is not a fetch or worktree add/remove/prune runs once. With NETWORK a fetch
    that fails with a transport error is retried with pr.MERGE_BACKOFF, each pause only while it
    ends before the deadline (#453)."""
    if runner is None:
        from . import session
        runner = session.run_process
    split = _split(command)
    kind = _kind(split)
    limit = deadline
    if limit is None and timeout is not None:
        limit = clock() + timeout
    capture = kwargs.get("capture_output") or kwargs.get("stderr") == subprocess.PIPE
    own_stderr = kind is not None and not capture and kwargs.get("stderr") is None
    attempts = ATTEMPTS if kind else 1
    pauses = ()
    if network and kind == "fetch":
        from . import pr as pr_helpers
        pauses = pr_helpers.MERGE_BACKOFF
    locked, dropped = 0, 0   # lock retries taken, network retries taken
    done = None
    first = True
    while True:
        argv, options = list(command), dict(kwargs)
        if limit is not None:
            left = limit - clock()
            budget = int(max(left, 0) * 1000) / 1000
            if kill:
                if not budget:
                    return done
                argv = ["timeout", "-s", "KILL", str(budget), *argv]
            elif timeout is not None:
                if not first and not budget:
                    return done
                options["timeout"] = budget
        first = False
        if own_stderr:
            options["stderr"] = subprocess.PIPE
        done = runner(argv, **options)
        if own_stderr:
            if isinstance(done.stderr, bytes):
                sys.stderr.flush()
                sys.stderr.buffer.write(done.stderr)
            elif done.stderr:
                sys.stderr.write(done.stderr)
            lock = lock_held(done.stderr)
            net = bool(pauses) and transient.network_failure(done.stderr)
            done.stderr = None
        else:
            lock = kind is not None and lock_held(done.stderr)
            net = bool(pauses) and transient.network_failure(done.stderr)
        if done.returncode == 0:
            return done
        if lock and locked + 1 < attempts:
            delay = BACKOFF[locked]
            if limit is not None and clock() + delay >= limit:
                return done
            if not _replayable(split, runner, kwargs):
                return done
            _log(log, f"git {kind}: lock held, retry {locked + 2}/{attempts}")
            if limit is not None and clock() + delay >= limit:
                return done
            sleep(delay)
            if not _replayable(split, runner, kwargs):
                return done
            locked += 1
            continue
        if net and dropped < len(pauses):
            delay = pauses[dropped]
            if limit is not None and clock() + delay >= limit:
                return done
            _log(log, f"git {kind}: network error, retry {dropped + 2}/{len(pauses) + 1}")
            sleep(delay)
            dropped += 1
            continue
        return done
