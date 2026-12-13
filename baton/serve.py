"""`python -m baton serve`: the resident supervisor that runs one tick child per repository
(ADR 0011, ADR 0012, #271, #291).

It schedules and, under contention, lists GitHub read-only to order work by priority across
repositories. It never writes to GitHub or a repository's state and never calls an agent CLI. A
child is `python -m baton --repo OWNER/NAME --serve-child` with optional `--issue N` or
`--no-new-issue`, and `--resume-rank R` while a higher-priority new issue waits. The rotation and every timer are in memory; after a restart the locks and GitHub
say what there is to do. <state>/serve.json is for telemetry, never read back.

A child outlives the supervisor (ADR 0026 rule 2, ADR 0042, #517). Before it starts one, the
supervisor takes a flock on <state>/repos/<owner>/<name>/serve-child.<pid>.<n>.lock and hands the
descriptor to the child, so the lock lives exactly as long as the child. Every loop it probes those
files: a held one is a live child (of this supervisor or an earlier one), a free one is removed.
Under baton-serve.service (BATON_CHILD_SCOPES=1) each child runs in its own systemd scope in
baton-children.slice, so a stop or restart never signals it. SIGTERM raises Stopping wherever the
supervisor is; it exits within one second and leaves its children running.
"""
import fcntl
import itertools
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid

from . import eligibility, maintenance, notify, statefile
from .config import load as load_config, repo_dirs
from .tick import rotation

POLL = 0.5   # how often a wait looks for an exited child
MAX_BACKOFF = 900   # ADR 0034
ALERT_AFTER = 3   # consecutive failures that send one alert per streak
NOTIFY_DRAIN = 1   # seconds from SIGTERM: the one deadline of a shutdown
CHAIN = 80   # a child's exit code after a partial slice merged: start it again at once
IDLE = 81    # an assigned child that ran no item: due at once, that assignment suppressed
STATUS = 'serve.json'
LOCKS = 'serve-child.*.lock'   # in <state>/repos/<owner>/<name>/
SLICE = 'baton-children.slice'


class Stopping(BaseException):
    """Raised by the SIGTERM handler; a BaseException, so no `except Exception` swallows it."""


def command(config_path, name, *, issue=None, no_new_issue=False, resume_rank=None):
    argv = [sys.executable, '-m', 'baton', '--config', str(config_path), '--repo', name, '--serve-child']
    if issue:
        argv.extend(['--issue', str(issue)])
    elif no_new_issue:
        argv.append('--no-new-issue')
    if resume_rank is not None:
        argv.extend(['--resume-rank', str(resume_rank)])
    return argv


def scope_command(argv, name):
    """ARGV in its own scope in SLICE, so stopping the unit never signals it (ADR 0042)."""
    unit = f'baton-child-{name.replace("/", "-")}-{uuid.uuid4().hex[:8]}'
    return ['systemd-run', '--user', '--scope', '--collect', '--quiet', f'--slice={SLICE}',
            '--unit', unit, '--', *argv]


def spawn_child(config_path, name, *, issue=None, no_new_issue=False, resume_rank=None, lock_fd=None):
    """Start the child and hand it LOCK_FD. With BATON_CHILD_SCOPES set there is no fallback to a
    plain Popen: a child in the service cgroup would die with the supervisor."""
    argv = command(config_path, name, issue=issue, no_new_issue=no_new_issue, resume_rank=resume_rank)
    if os.environ.get('BATON_CHILD_SCOPES'):
        argv = scope_command(argv, name)
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, pass_fds=() if lock_fd is None else (lock_fd,))


def priority_label(rank):
    return f'P{rank}' if rank < 4 else 'no priority'


class Supervisor:
    """SPAWN(config path, repository, issue=/no_new_issue=/resume_rank=) starts a child with a
    Popen's poll(); CLOCK and SLEEP time the waits; LOAD reads the config, again on every loop; LIST
    lists due repositories under contention (injected in tests)."""
    def __init__(self, config_path, *, spawn=spawn_child, load=load_config, clock=time.monotonic,
                 sleep=time.sleep, list_repos=None, notifier=None):
        self.config_path, self.spawn, self.load = config_path, spawn, load
        self.clock, self.sleep = clock, sleep
        self.list_repos = list_repos or eligibility.list_due
        self.notifier = notifier or self.send   # (repository, title, text); runs on the worker thread
        self.outbox = queue.Queue()   # FIFO: a repository's alert goes before its notice
        self.worker = None
        self.alerted = set()   # repositories whose current failure streak got its alert
        self.minted = set()   # (repository, reason) of App token failures already alerted, until a mint works
        self.config = None   # the last valid one
        self.children = {}   # repository -> its running child
        self.eligible = {}   # repository -> the clock time it may start again
        self.chains, self.failures = {}, {}   # consecutive exits 80 and failures
        self.last = ''       # the last repository started: the rotation goes on after it
        self.born = None     # clock at first schedule: hour-idle is counted from here
        self.last_child = {}  # repository -> clock when a child last started
        self.assignment = {}  # repository -> the running child's eligibility.turn_key() after its name
        self.suppress = {}    # turn_key() -> clock until which it is left out of ranking
        self.yields = {}      # repository -> (waiting issue, repository ahead, issue ahead), as logged
        self.owner_cache = {}   # (repo, issue, updatedAt) -> the owner check, across listing passes
        self.foreign = set()   # repositories whose child lock is held by a child that is not ours
        self.numbers = itertools.count(1)   # the n of serve-child.<pid>.<n>.lock
        self.lock_paths = {}   # repository -> the lock file of its own child
        self.stopped_at = None   # clock at SIGTERM
        self.problem = ''

    def stop(self):
        """The SIGTERM handler: raise Stopping in whatever the supervisor is doing (a blocked flock,
        a sleep, a subprocess wait). The first call only; no child is signalled."""
        if self.stopped_at is None:
            self.stopped_at = self.clock()
            raise Stopping

    def run(self):
        """Loops until Stopping is raised (see main)."""
        while True:
            self.wait(self.step())

    def shutdown(self):
        """After Stopping: send queued notifications until the one deadline, leave the children."""
        self.log(f'stopping, {len(self.running())} running')
        self.drain_outbox()
        if self.outbox.unfinished_tasks:
            self.log(f'stopping, {self.outbox.unfinished_tasks} notifications not sent')
        return 0

    def running(self):
        """The live set: our own children and those whose child lock is held."""
        return set(self.children) | self.foreign

    def lock_child(self, name):
        """Create and take the exclusive child lock for NAME's next child; (fd, path)."""
        state = repo_dirs(self.config.paths, self.config.repo(name)).state
        state.mkdir(parents=True, exist_ok=True)
        path = state / f'serve-child.{os.getpid()}.{next(self.numbers)}.lock'
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(fd)
            path.unlink(missing_ok=True)
            raise
        return fd, path

    def probe(self):
        """Probe every child lock under <state>/repos: a held one is a live child of the repository
        its directory names (also one no longer in the config), a free one is removed. A repository
        whose old child just ended is due after a poll: its exit code is unknown."""
        live = set()
        for path in sorted((self.config.paths.state / 'repos').glob(f'*/*/{LOCKS}')):
            name = f'{path.parent.parent.name}/{path.parent.name}'
            if name in self.children:
                continue
            try:
                fd = os.open(path, os.O_RDWR)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                live.add(name)
            else:
                path.unlink(missing_ok=True)
            finally:
                os.close(fd)
        for name in self.foreign - live - set(self.children):
            self.eligible[name] = self.clock() + self.config.serve.poll_seconds
        self.foreign = live

    def send(self, name, title, text):
        notify.send(self.config, name, title, text)

    def notify(self, name, title, text):
        """Queue a message; the worker thread sends it, so a slow Telegram never delays scheduling."""
        if self.worker is None:
            self.worker = threading.Thread(target=self.work, daemon=True)
            self.worker.start()
        self.outbox.put((name, title, text))

    def mint_failure(self, repo, reason):
        """A listing call's App token mint failed (REASON), or succeeded (REASON None). The journal
        hears it; one alert per repository and reason is queued until a mint for the repository works."""
        if reason is None:
            self.minted -= {entry for entry in self.minted if entry[0] == repo}
        elif (repo, reason) not in self.minted:
            self.minted.add((repo, reason))
            self.log(f'{repo}: GitHub App token failed: {reason}')
            self.notify(repo, 'GitHub App token failed', f'{repo}: {reason}')

    def work(self):
        while True:
            message = self.outbox.get()
            try:
                self.notifier(*message)
            except Exception as error:   # a full disk or Telegram must not end the worker
                print(f'serve: notify failed: {type(error).__name__}', flush=True)
            finally:
                self.outbox.task_done()

    def drain_outbox(self):
        """Wait until nothing is queued or in flight, but only until NOTIFY_DRAIN after SIGTERM."""
        deadline = self.stopped_at + NOTIFY_DRAIN
        while self.outbox.unfinished_tasks:
            remaining = deadline - self.clock()
            if remaining <= 0:
                return
            self.sleep(min(POLL, remaining))

    def wait(self, seconds):
        """Up to SECONDS; less when a child exits."""
        deadline = self.clock() + seconds
        while all(child.poll() is None for child in self.children.values()):
            remaining = deadline - self.clock()
            if remaining <= 0:
                return
            self.sleep(min(POLL, remaining))

    def step(self):
        """One loop: reap, read the config, start what is due. Returns how long to wait."""
        self.reap()
        valid = self.read_config()
        if self.config is not None:
            self.probe()
        if valid:
            self.schedule()
        self.write_status()
        delay = self.config.serve.poll_seconds if self.config else 60
        now = self.clock()
        return min([delay, *(at - now for name, at in self.eligible.items()
                             if at > now and name not in self.children)])

    def reap(self):
        for name, child in list(self.children.items()):
            code = child.poll()
            if code is None:
                continue
            del self.children[name]
            if name in self.lock_paths:
                self.lock_paths.pop(name).unlink(missing_ok=True)
            self.log(f'{name} exited {code}')
            self.settle(name, code)

    def settle(self, name, code):
        """When NAME is eligible again after a child exited CODE (None: it could not be started)."""
        poll = self.config.serve.poll_seconds
        wait = poll
        assigned = self.assignment.pop(name, None)
        messages = []
        if code is not None and code in (0, CHAIN, IDLE) and name in self.alerted:
            self.alerted.discard(name)
            messages.append((name, 'no longer failing',
                             f'its tick exited {code} after {self.failures.get(name, 0)} consecutive failures; '
                             'that is the end of the failures, not proof that it did work'))
        if code == CHAIN:
            self.failures.pop(name, None)
            self.chains[name] = self.chains.get(name, 0) + 1
            if self.chains[name] <= self.config.scheduling.chain_max:
                wait = 0
            else:
                del self.chains[name]
        elif code == IDLE:
            self.failures.pop(name, None)
            self.chains.pop(name, None)
            wait = 0
            if assigned:
                self.suppress[(name,) + assigned] = self.clock() + poll
        elif code == 0:
            self.failures.pop(name, None)
            self.chains.pop(name, None)
        else:
            self.chains.pop(name, None)
            self.failures[name] = self.failures.get(name, 0) + 1
            wait = min(poll * 2 ** (self.failures[name] - 1), MAX_BACKOFF)
            if self.failures[name] == ALERT_AFTER:
                self.alerted.add(name)
                cause = 'its tick could not start' if code is None else f'its tick exited {code}'
                messages.append((name, 'failing', f'{cause}; {ALERT_AFTER} failures in a row, retrying in '
                                 f'{wait:g}s; see {self.config.paths.logs}/runner-YYYY-MM-DD.log'))
        self.eligible[name] = self.clock() + wait
        for message in messages:   # after the state is committed; never sends here
            self.notify(*message)

    def read_config(self):
        """Whether the config on disk is valid; self.config keeps the last one that was."""
        try:
            self.config = self.load(self.config_path)
        except Exception as error:   # whatever a half-written file raises, the supervisor stays up
            # ConfigError messages name fields, never values.
            problem = str(error) if isinstance(error, ValueError) else type(error).__name__
            if problem != self.problem:
                self.problem = problem
                self.log(f'invalid configuration, starting nothing: {problem}')
            return False
        self.problem = ''
        return True

    def weight(self, name):
        """Per-repository scheduling weight from the current config (#300). One accessor so a
        runtime override (#293) can land here without touching ranking."""
        return self.config.repo(name).weight

    def schedule(self):
        config = self.config
        if config.scheduling.paused:
            return
        # An expired flag is left for a tick to remove and log.
        if maintenance.admit(config.paths.state, None, acquire=False).reason is not None:
            return
        if self.born is None:
            self.born = self.clock()
        now = self.clock()
        self.suppress = {key: until for key, until in self.suppress.items() if until > now}
        names = [repo.gh_repo for repo in config.repos]
        order = rotation(names, self.last)
        due = [name for name in order
               if name not in self.running() and self.eligible.get(name, now) <= now]
        free = config.scheduling.max_parallel - len(self.running())
        if free <= 0 or not due:
            return
        listings, bar = {}, None
        if len(due) <= free:
            starts = [(name, None, False) for name in due]
        else:
            hook = {'on_mint_failure': self.mint_failure} if config.github_app else {}
            listings = self.list_repos(config, due, clock=self.clock, cache=self.owner_cache, log=self.log, **hook)
            # Children that finished while we listed are reaped so slots stay accurate.
            self.reap()
            free = config.scheduling.max_parallel - len(self.running())
            due = [name for name in due if name not in self.running()]
            if free <= 0 or not due:
                return
            starts = eligibility.rank(
                due, listings, order=order, last_child=self.last_child, born=self.born, now=now,
                suppress=self.suppress, weight=self.weight, free=free)
            waiting = eligibility.resume_bar(starts, due, listings, suppress=self.suppress, free=free)
            bar = waiting[0] if waiting else None
            self.log_yields(due, listings, starts[:free], waiting)
        for name, issue, no_new in starts:
            if len(self.running()) >= config.scheduling.max_parallel:
                return
            if name in self.running() or self.eligible.get(name, self.clock()) > self.clock():
                continue
            resume = bar if name in listings and not listings[name].failed else None
            try:
                self.start(name, issue, no_new, resume)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                self.log(f'{name} could not start: {type(error).__name__}')
                self.settle(name, None)
                continue
            self.last = name
            self.last_child[name] = self.clock()
            if name not in listings:
                self.yields.pop(name, None)
            if issue or no_new or resume is not None:
                self.assignment[name] = eligibility.turn_key(name, issue, no_new, resume)[1:]
            else:
                self.assignment.pop(name, None)

    def start(self, name, issue, no_new, resume):
        """Take NAME's child lock, start the child with it, close our copy: the lock is then held
        exactly as long as the child lives, with no window between start and lock."""
        fd, path = self.lock_child(name)
        try:
            self.children[name] = self.spawn(self.config_path, name, issue=issue, no_new_issue=no_new,
                                             resume_rank=resume, lock_fd=fd)
        except Exception:   # not Stopping: a child may exist by then, and its lock file must stay
            path.unlink(missing_ok=True)
            raise
        finally:
            os.close(fd)
        self.lock_paths[name] = path

    def log_yields(self, due, listings, served, waiting):
        """Log in-flight work that waits for higher-priority work: when it starts to, or when the
        waiting item or the item ahead changes. SERVED fill the free slots; WAITING is resume_bar()."""
        turns = {turn[0]: turn for turn in served}
        ahead = [waiting] if waiting else []
        for name, issue, _ in served:
            listing = listings[name]
            if issue:
                ahead += [(c.priority, name, issue) for c in listing.candidates if str(c.number) == issue]
            elif listing.in_flight and listing.rank > eligibility.NEVER:
                ahead.append((listing.rank, name, listing.waiting))
        for name in due:
            listing = listings[name]
            if listing.failed:
                continue
            better = [item for item in ahead if item[1] != name and item[0] < listing.rank]
            turn = turns.get(name)
            resumes = turn and (turn[1] or not waiting or listing.rank <= waiting[0])
            if not listing.in_flight or listing.rank == eligibility.NEVER or resumes or not better:
                self.yields.pop(name, None)
                continue
            rank, other, number = min(better, key=lambda item: item[0])
            state = (listing.waiting, other, number)
            if self.yields.get(name) != state:
                self.yields[name] = state
                self.log(f'{name} #{listing.waiting} waits for {other} #{number}, '
                         f'{priority_label(listing.rank)} behind {priority_label(rank)}')

    def write_status(self):
        if self.config is None:
            return
        status = {'pid': os.getpid(), 'heartbeat': time.time(), 'running': sorted(self.running())}
        try:
            statefile.replace(self.config.paths.state / STATUS, json.dumps(status) + '\n')
        except OSError as error:
            self.log(f'{STATUS} not written: {type(error).__name__}')

    def log(self, message):
        """To the journal and, once a config was read, runner.log."""
        line = f'serve: {message}'
        print(line, flush=True)
        if self.config is None:
            return
        try:
            self.config.paths.logs.mkdir(parents=True, exist_ok=True)
            notify.append(self.config.paths.logs, line)
        except OSError:
            pass


def main(config):
    supervisor = Supervisor(config.source)
    try:
        signal.signal(signal.SIGTERM, lambda *_: supervisor.stop())
        supervisor.run()
    except Stopping:
        return supervisor.shutdown()
