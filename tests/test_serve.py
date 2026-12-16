"""`python -m baton serve`, the resident supervisor (#271, ADR 0011): which tick children it starts
and when, on a fake clock, and its shutdown with real processes."""
from conftest import runner_log
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from baton import bootstrap, config, eligibility, migrate, serve
from test_repos import SHOP, TWO

ROOT = Path(__file__).resolve().parents[1]
SITE = SHOP.replace('acme/shop', 'acme/site')
THREE = TWO.replace('[models]', SITE + '[models]', 1)
APP, SHOP_, SITE_ = 'acme/app', 'acme/shop', 'acme/site'
ONE = TWO.replace(SHOP, '')


def setting(text, name, value):
    line = next(line for line in text.splitlines() if line.startswith(f'{name} = '))
    return text.replace(f'\n{line}\n', f'\n{name} = {value}\n', 1)


class Child:
    def __init__(self, world, name, seconds, code):
        self.world, self.name, self.ends, self.code = world, name, world.t + seconds, code

    def poll(self):
        return self.code if self.world.t >= self.ends else None


class World:
    """A supervisor on a fake clock: `plan[repo]` lists (seconds, exit code) of its next children
    (then (10, 0)), None for a spawn that fails; `at(t, fn)` changes the world while it runs."""
    def __init__(self, tmp_path, text=TWO, **settings):
        self.path = tmp_path / 'config.toml'
        self.text = text.replace('~/', f'{tmp_path}/home/')
        for name, value in settings.items():
            self.text = setting(self.text, name, value)
        self.path.write_text(self.text)
        self.config = config.load(self.path)
        self.state = self.config.paths.state
        self.t, self.until, self.plan, self.events = 0.0, 0, {}, []
        self.starts, self.spawned, self.children = [], [], []
        self.bars = []   # the resume_rank of each spawn
        self.listings = {}   # repo -> eligibility.RepoListing for the injected lister
        self.sent = []   # (repository, title, text) of each notification the worker delivered
        self.notifier = self.record   # replaced by a test to block or raise
        self.supervisor = serve.Supervisor(
            self.path, spawn=self.spawn, clock=lambda: self.t, sleep=self.sleep, list_repos=self.list_repos,
            notifier=lambda *message: self.notifier(*message))

    def record(self, name, title, text):
        self.sent.append((name, title, text))

    def list_repos(self, config, names, **kwargs):
        from baton.eligibility import RepoListing
        return {name: self.listings.get(name, RepoListing(name=name, failed=True)) for name in names}

    def spawn(self, path, name, *, issue=None, no_new_issue=False, resume_rank=None, lock_fd=None):
        self.bars.append(resume_rank)
        assert path == self.path
        assert not [c for c in self.live() if c.name == name], f'two children of {name}'
        self.starts.append((self.t, name))
        self.spawned.append((self.t, name, issue, no_new_issue))
        planned = self.plan.get(name)
        step = planned.pop(0) if planned else (10, 0)
        if step is None:
            raise OSError('no such interpreter')
        self.children.append(Child(self, name, *step))
        return self.children[-1]

    def live(self):
        return [c for c in self.children if c.poll() is None]

    def at(self, t, fn):
        self.events.append((t, fn))

    def sleep(self, seconds):
        assert seconds > 0
        if self.supervisor.outbox.unfinished_tasks:
            time.sleep(0.002)   # the worker thread runs in real time
        self.t += seconds
        for event in [e for e in self.events if e[0] <= self.t]:
            self.events.remove(event)
            event[1]()
        if self.t >= self.until:
            self.supervisor.stop()

    def rewrite(self, **settings):
        for name, value in settings.items():
            self.text = setting(self.text, name, value)
        self.path.write_text(self.text)

    def run(self, until):
        self.until = until
        try:
            self.supervisor.run()
        except serve.Stopping:
            assert self.supervisor.shutdown() == 0
        return self.starts

    def log(self):
        return runner_log(self.config.paths.logs)

    def status(self):
        return json.loads((self.state / 'serve.json').read_text())


def test_one_at_a_time_another_repository_at_once_and_a_finished_one_a_poll_later(tmp_path):
    world = World(tmp_path)
    world.plan = {APP: [(100, 0)], SHOP_: [(30, 0)]}
    assert world.run(161) == [(0, APP), (100, SHOP_), (160, APP)]
    assert f'serve: {APP} exited 0' in world.log() and f'serve: {SHOP_} exited 0' in world.log()


def test_an_idle_repository_never_restarts_sooner_than_a_poll_after_its_exit(tmp_path):
    world = World(tmp_path, ONE)
    world.plan = {APP: [(5, 0), (5, 0)]}
    assert world.run(131) == [(0, APP), (65, APP), (130, APP)]


def test_two_repositories_run_together_and_the_third_waits_in_rotation(tmp_path):
    world = World(tmp_path, THREE, max_parallel=2)
    world.plan = {APP: [(100, 0)], SHOP_: [(40, 0)], SITE_: [(200, 0)]}
    # site takes shop's slot at once; shop starts again when app's slot is free and its poll has passed.
    assert world.run(101) == [(0, APP), (0, SHOP_), (40, SITE_), (100, SHOP_)]


def test_exit_80_restarts_at_once_at_most_chain_max_times_in_a_row(tmp_path):
    world = World(tmp_path, ONE, chain_max=2)
    world.plan = {APP: [(10, 80)] * 6}
    assert [t for t, _ in world.run(181)] == [0, 10, 20, 90, 100, 110, 180]


def test_any_other_exit_resets_the_chain_count(tmp_path):
    world = World(tmp_path, ONE, chain_max=1)
    world.plan = {APP: [(10, 80), (10, 0), (10, 80), (10, 80)]}
    assert [t for t, _ in world.run(161)] == [0, 10, 80, 90, 160]


def test_exit_80_yields_its_slot_to_the_next_repository_in_rotation(tmp_path):
    world = World(tmp_path)
    world.plan = {APP: [(10, 80)], SHOP_: [(10, 0)]}
    assert world.run(21) == [(0, APP), (10, SHOP_), (20, APP)]


def test_failures_double_the_wait_up_to_15_minutes_and_success_resets_it(tmp_path):
    world = World(tmp_path, ONE)
    failures = [(0.5, 1), (0.5, -9), None, (0.5, 2), (0.5, 1), (0.5, 1), (0.5, 1), (0.5, 1)]
    world.plan = {APP: [*failures, (0.5, 0), (0.5, 1), (0.5, 80), (0.5, 1)]}
    starts = [t for t, _ in world.run(11200)]
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    waits = [gap - (0 if i == 2 else 0.5) for i, gap in enumerate(gaps)]
    # ...seven failures and more, then success, one failure, exit 80 and one failure again
    assert waits[:12] == [60, 120, 240, 480, 900, 900, 900, 900, 60, 60, 0, 60]
    assert f'serve: {APP} exited -9' in world.log() and f'serve: {APP} could not start' in world.log()


def test_the_third_failure_in_a_row_alerts_once_and_the_streak_s_end_says_so(tmp_path):
    world = World(tmp_path, ONE)
    world.plan = {APP: [(1, 1)] * 5}
    starts = world.run(1000)
    assert [t for t, _ in starts][:5] == [0, 61, 182, 423, 904]
    [(name, title, text)] = [m for m in world.sent if m[1] == 'failing']
    assert name == APP and 'exited 1' in text and '3 failures' in text and '240s' in text
    assert f'{world.config.paths.logs}/runner-' in text and 'runner.log' not in text.replace('runner-', '')
    assert len(world.sent) == 1   # not again on the 4th and 5th


def test_two_failures_send_nothing_and_a_third_then_a_success_sends_the_notice(tmp_path):
    world = World(tmp_path, ONE)
    world.plan = {APP: [(1, 1), (1, 1), (1, 0), (1, 1), (1, 1), (1, 1), (1, 0)]}
    world.run(2000)
    assert [m[1] for m in world.sent] == ['failing', 'no longer failing']
    assert '3 consecutive failures' in world.sent[1][2]


@pytest.mark.parametrize('code', [0, 80, 81])
def test_an_alerted_streak_ends_with_one_notice_on_exit_0_80_or_81(tmp_path, code):
    world = World(tmp_path, ONE)
    world.plan = {APP: [(1, 1)] * 3 + [(1, code)]}
    world.run(500)
    assert [m[1] for m in world.sent] == ['failing', 'no longer failing']
    assert world.sent[1][0] == APP
    assert f'exited {code} after 3 consecutive failures' in world.sent[1][2]


def test_spawn_failures_count_and_the_alert_says_the_child_could_not_start(tmp_path):
    world = World(tmp_path, ONE)
    world.plan = {APP: [None, None, None]}
    world.run(300)
    assert world.sent[0][1] == 'failing' and 'could not start' in world.sent[0][2]


def test_a_failing_or_blocked_notifier_never_delays_scheduling(tmp_path, capsys):
    import threading
    release, entered = threading.Event(), threading.Event()

    def expected_broken(path):
        reference = World(path)
        reference.plan = {APP: [(1, 1)] * 3 + [(1, 0)]}
        return reference.run(500)[:4]

    def blocked(name, title, text):
        entered.set()
        assert release.wait(10)
        world.record(name, title, text)
    for sub in ('ref', 'ref2', 'blocked', 'broken'):
        (tmp_path / sub).mkdir()
    reference = World(tmp_path / 'ref')
    reference.plan = {APP: [(1, 1)] * 6}
    expected = reference.run(1000)
    world = World(tmp_path / 'blocked')
    world.plan = {APP: [(1, 1)] * 6}
    world.notifier = blocked
    world.supervisor.notifier = blocked
    assert world.run(1000) == expected
    assert entered.is_set() and world.sent == []   # still blocked at t = 900+
    release.set()
    world.supervisor.outbox.join()

    broken = World(tmp_path / 'broken')
    broken.plan = {APP: [(1, 1)] * 3 + [(1, 0)]}
    broken.supervisor.notifier = lambda *message: (_ for _ in ()).throw(OSError('disk full'))
    assert broken.run(500)[:4] == [(t, n) for t, n in expected_broken(tmp_path / 'ref2')]
    assert 'serve: notify failed: OSError' in capsys.readouterr().out
    assert broken.supervisor.outbox.unfinished_tasks == 0


def test_alert_then_notice_arrive_in_order_after_a_stall(tmp_path):
    import threading
    release = threading.Event()
    world = World(tmp_path, ONE)
    world.plan = {APP: [(1, 1)] * 3 + [(1, 0)]}
    world.supervisor.notifier = lambda *message: (release.wait(10), world.record(*message))
    world.at(600, release.set)   # after the shutdown drain gave up
    world.run(430)   # the 4th child exits 0 at t = 424: the notice queues behind the stalled alert
    assert world.sent == [] and world.supervisor.outbox.unfinished_tasks == 2
    release.set()
    world.supervisor.outbox.join()
    assert [m[1] for m in world.sent] == ['failing', 'no longer failing']


def test_shutdown_gives_queued_notifications_one_second_and_logs_the_rest(tmp_path):
    import threading
    release, entered = threading.Event(), threading.Event()
    world = World(tmp_path, ONE)
    world.plan = {APP: [(1, 1)] * 3}

    def blocked(*message):
        entered.set()
        release.wait(10)
    world.supervisor.notifier = blocked
    world.until = 10 ** 6
    seen = {}

    def stop_when_queued():
        if world.supervisor.outbox.unfinished_tasks and 'stopped' not in seen:
            entered.wait(5)
            seen['stopped'] = world.t
            world.supervisor.stop()
    for t in range(1, 400):
        world.at(t, stop_when_queued)
    with pytest.raises(serve.Stopping):
        world.supervisor.run()
    assert world.supervisor.shutdown() == 0
    assert 0.9 <= world.t - seen['stopped'] <= 1.1
    assert 'serve: stopping, 1 notifications not sent' in world.log()
    release.set()


def test_a_crashing_repository_does_not_stop_the_others(tmp_path):
    world = World(tmp_path)
    world.plan = {APP: [None, (10, 1)]}
    assert world.run(81) == [(0, APP), (0, SHOP_), (60, APP), (70, SHOP_)]


@pytest.mark.parametrize('switch', ['paused', 'maintenance'])
def test_paused_or_maintenance_starts_nothing_and_running_children_finish(tmp_path, switch):
    world = World(tmp_path)
    world.plan = {APP: [(100, 0)]}

    def on():
        if switch == 'paused':
            world.rewrite(paused='true')
        else:
            (world.state / 'maintenance').write_text(json.dumps({'expires': time.time() + 600}))

    def off():
        if switch == 'paused':
            world.rewrite(paused='false')
        else:
            (world.state / 'maintenance').unlink()

    world.at(30, on)
    world.at(300, off)
    starts = world.run(400)
    assert f'serve: {APP} exited 0' in world.log()
    assert starts[0] == (0, APP) and starts[1][0] >= 300


def test_the_config_is_read_again_and_an_invalid_one_starts_nothing(tmp_path):
    world = World(tmp_path)
    world.plan = {APP: [(100, 0)], SHOP_: [(500, 0)]}
    world.at(30, lambda: world.path.write_text('[scheduling'))
    world.at(200, lambda: world.rewrite(max_parallel=2))
    starts = world.run(230)
    assert starts[0] == (0, APP) and [name for _, name in starts[1:3]] == [SHOP_, APP]
    assert 200 <= starts[1][0] <= 260
    assert 'serve: invalid configuration, starting nothing: invalid TOML syntax' in world.log()
    assert f'serve: {APP} exited 0' in world.log()


def test_a_removed_repository_finishes_and_is_not_started_again(tmp_path):
    world = World(tmp_path, max_parallel=2)
    world.plan = {SHOP_: [(100, 0)]}
    world.at(30, lambda: (setattr(world, 'text', world.text.replace(
        SHOP.replace('~/', f'{tmp_path}/home/'), '')), world.rewrite(max_parallel=1)))
    starts = world.run(400)
    assert [name for _, name in starts].count(SHOP_) == 1
    assert f'serve: {SHOP_} exited 0' in world.log()
    assert [t for t, name in starts if name == APP][:2] == [0, 100]   # one slot, held by shop until 100


def test_serve_json_follows_the_children_and_is_not_legacy_state(tmp_path):
    world = World(tmp_path, max_parallel=2)
    world.plan = {APP: [(100, 0)], SHOP_: [(200, 0)]}
    seen = []
    world.at(50, lambda: seen.append(world.status()))
    world.at(150, lambda: seen.append(world.status()))
    world.at(190, lambda: seen.append(world.status()))
    world.run(10000)
    assert [s['running'] for s in seen] == [[APP, SHOP_], [SHOP_], [SHOP_]]
    assert all(s['pid'] == os.getpid() and abs(s['heartbeat'] - time.time()) < 60 for s in seen)
    assert not migrate.pending(world.config)


def test_a_stopping_supervisor_exits_at_once_and_leaves_its_children(tmp_path):
    world = World(tmp_path)
    world.plan = {APP: [(300, 0)]}
    assert world.run(30) == [(0, APP)]
    assert world.t == 30 and f'serve: {APP} exited 0' not in world.log()
    assert 'serve: stopping, 1 running' in world.log()


def test_a_child_is_the_same_interpreter_with_the_same_config(monkeypatch):
    calls = []
    monkeypatch.setattr(serve.subprocess, 'Popen', lambda argv, **kwargs: calls.append((argv, kwargs)))
    serve.spawn_child(Path('/etc/baton.toml'), APP)
    (argv, kwargs), = calls
    assert argv == [sys.executable, '-m', 'baton', '--config', '/etc/baton.toml', '--repo', APP, '--serve-child']
    assert not {'start_new_session', 'cwd', 'env'} & kwargs.keys()
    calls.clear()
    serve.spawn_child(Path('/etc/baton.toml'), APP, issue='12')
    assert calls[0][0][-2:] == ['--issue', '12']
    calls.clear()
    serve.spawn_child(Path('/etc/baton.toml'), APP, no_new_issue=True)
    assert calls[0][0][-1] == '--no-new-issue'
    calls.clear()
    serve.spawn_child(Path('/etc/baton.toml'), APP, issue='12', resume_rank=0)
    assert calls[0][0][-4:] == ['--issue', '12', '--resume-rank', '0']


@pytest.mark.parametrize('argv', [['serve', 'now'], ['--repo', APP, 'serve'], ['--serve-child'],
                                  ['--repo', APP, '--serve-child', '7'], ['--serve-child', 'serve'],
                                  ['--issue', '1'], ['--repo', APP, '--serve-child', '--issue', 'x'],
                                  ['--repo', APP, '--serve-child', '--issue', '1', '--no-new-issue'],
                                  ['--resume-rank', '1'], ['--repo', APP, '--serve-child', '--resume-rank', '5']])
def test_serve_usage_errors_exit_2(tmp_path, monkeypatch, capsys, argv):
    path = tmp_path / 'config.toml'
    path.write_text(TWO.replace('~/', f'{tmp_path}/home/'))
    monkeypatch.setattr(bootstrap, 'prepare', lambda _: pytest.fail('initialized'))
    assert bootstrap.main(['--config', str(path), *argv]) == 2
    assert 'usage' in capsys.readouterr().err
    assert not (tmp_path / 'home').exists()


def test_scheduling_settings_are_optional_and_bounded(tmp_path):
    path = tmp_path / 'config.toml'
    without = TWO.replace('\nmax_parallel = 1\n', '\n').replace('\n[serve]\n', '\n').replace('\npoll_seconds = 60\n', '\n')
    assert 'max_parallel =' not in without and 'poll_seconds =' not in without
    path.write_text(without)
    loaded = config.load(path)
    assert (loaded.scheduling.max_parallel, loaded.serve.poll_seconds) == (1, 60)
    for name, value in (('max_parallel', 0), ('max_parallel', 'true'), ('poll_seconds', 9), ('poll_seconds', '1.5')):
        path.write_text(setting(TWO, name, value))
        with pytest.raises(config.ConfigError, match=name):
            config.load(path)
    path.write_text(setting(TWO, 'poll_seconds', 10))
    assert config.load(path).serve.poll_seconds == 10


# --- global priority across repositories (#291, ADR 0012) -----------------------------------------
def _listing(name, *, priority_issue=None, priority=4, in_flight=False, failed=False):
    from baton.eligibility import Candidate, RepoListing
    candidates = [Candidate(priority_issue, priority)] if priority_issue is not None else []
    return RepoListing(name=name, in_flight=in_flight, candidates=candidates, failed=failed)


def test_under_contention_a_p0_elsewhere_starts_before_a_p3_next_in_rotation(tmp_path):
    world = World(tmp_path, THREE, max_parallel=1)
    world.listings = {
        APP: _listing(APP, priority_issue=1, priority=3),
        SHOP_: _listing(SHOP_, priority_issue=2, priority=2),
        SITE_: _listing(SITE_, priority_issue=9, priority=0),
    }
    world.plan = {SITE_: [(10, 0)]}
    assert world.run(1) == [(0, SITE_)]
    assert world.spawned == [(0, SITE_, '9', False)]


def test_with_two_slots_a_p0_is_always_one_of_the_two_started(tmp_path):
    world = World(tmp_path, THREE, max_parallel=2)
    world.listings = {
        APP: _listing(APP, priority_issue=1, priority=1),
        SHOP_: _listing(SHOP_, priority_issue=2, priority=1),
        SITE_: _listing(SITE_, priority_issue=9, priority=0),
    }
    world.plan = {n: [(100, 0)] for n in (APP, SHOP_, SITE_)}
    world.run(1)
    assert len(world.spawned) == 2
    assert (SITE_, '9') in {(name, issue) for _, name, issue, _ in world.spawned}


def test_equal_priority_breaks_ties_by_rotation(tmp_path):
    world = World(tmp_path, THREE, max_parallel=1)
    world.listings = {
        APP: _listing(APP, priority_issue=3, priority=1),
        SHOP_: _listing(SHOP_, priority_issue=1, priority=1),
        SITE_: _listing(SITE_, priority_issue=2, priority=1),
    }
    world.plan = {APP: [(10, 0)]}
    world.run(1)
    # Same priority: rotation (APP, SHOP, SITE) then issue number — APP's #3 before SHOP's #1.
    assert world.spawned == [(0, APP, '3', False)]


def test_equal_priority_higher_weight_starts_before_rotation(tmp_path):
    # SHOP is second in rotation; weight = 5 makes it start first at equal priority (#300).
    text = TWO.replace('gh_repo = "acme/shop"\n', 'gh_repo = "acme/shop"\nweight = 5\n', 1)
    world = World(tmp_path, text, max_parallel=1)
    world.listings = {
        APP: _listing(APP, priority_issue=3, priority=1),
        SHOP_: _listing(SHOP_, priority_issue=7, priority=1),
    }
    world.plan = {SHOP_: [(10, 0)]}
    world.run(1)
    assert world.spawned == [(0, SHOP_, '7', False)]


def test_in_flight_work_takes_a_free_slot_before_any_new_issue(tmp_path):
    world = World(tmp_path, THREE, max_parallel=1)
    world.listings = {
        APP: _listing(APP, in_flight=True),
        SHOP_: _listing(SHOP_, priority_issue=2, priority=1),
        SITE_: _listing(SITE_, priority_issue=9, priority=0),
    }
    world.plan = {APP: [(10, 0)]}
    world.run(1)
    assert world.spawned == [(0, APP, None, True)]


def test_failed_listing_ranks_after_candidates(tmp_path):
    world = World(tmp_path, THREE, max_parallel=1)
    world.listings = {
        APP: _listing(APP, failed=True),
        SHOP_: _listing(SHOP_, priority_issue=2, priority=2),
        SITE_: _listing(SITE_, failed=True),
    }
    world.plan = {SHOP_: [(10, 0)]}
    world.run(1)
    assert world.spawned == [(0, SHOP_, '2', False)]


def test_exit_81_is_due_at_once_and_suppresses_that_assignment_for_a_poll(tmp_path):
    world = World(tmp_path, THREE, max_parallel=1)
    world.listings = {
        APP: _listing(APP, priority_issue=1, priority=3),
        SHOP_: _listing(SHOP_),
        SITE_: _listing(SITE_, priority_issue=9, priority=0),
    }
    world.plan = {SITE_: [(5, 81)], APP: [(5, 0)]}
    starts = world.run(11)
    assert world.spawned[0] == (0, SITE_, '9', False)
    # SITE's P0 is suppressed; APP's P3 takes the slot at once (exit 81 wait is 0).
    assert starts[1] == (5, APP)
    assert world.spawned[1] == (5, APP, '1', False)


def test_exit_0_from_in_flight_waits_a_poll_then_group_1_again(tmp_path):
    world = World(tmp_path, THREE, max_parallel=1)
    world.listings = {
        APP: _listing(APP, in_flight=True),
        SHOP_: _listing(SHOP_, priority_issue=2, priority=0),
        SITE_: _listing(SITE_),
    }
    world.plan = {APP: [(10, 0), (10, 0)], SHOP_: [(10, 80), (50, 0)], SITE_: [(10, 0)]}
    starts = world.run(81)
    assert world.spawned[0] == (0, APP, None, True)
    # During APP's poll wait a P0 elsewhere may run; when APP is due again it is still group 1.
    assert starts[1] == (10, SHOP_)
    assert world.spawned[1] == (10, SHOP_, '2', False)
    assert starts[2] == (20, SHOP_)   # exit 80: due at once, still the P0
    assert starts[3] == (70, APP)
    assert world.spawned[3] == (70, APP, None, True)


def test_exit_80_from_in_flight_is_due_at_once_within_chain_max(tmp_path):
    world = World(tmp_path, ONE, chain_max=2)
    world.listings = {APP: _listing(APP, in_flight=True)}
    world.plan = {APP: [(10, 80)] * 3}
    # One due repo: no contention, plain --serve-child (not --no-new-issue).
    assert [t for t, _ in world.run(31)] == [0, 10, 20]
    assert all(issue is None and not no_new for _, _, issue, no_new in world.spawned)


def test_hour_idle_repository_gets_no_new_issue_ahead_of_new_candidates(tmp_path):
    world = World(tmp_path, THREE, max_parallel=1)
    world.listings = {
        APP: _listing(APP, priority_issue=1, priority=3),
        SHOP_: _listing(SHOP_, priority_issue=2, priority=1),
        SITE_: _listing(SITE_, priority_issue=9, priority=0),
    }
    # SITE runs past one hour; APP and SHOP never started (idle from supervisor birth).
    world.plan = {SITE_: [(3601, 0)], APP: [(10, 0)], SHOP_: [(10, 0)]}
    starts = world.run(3612)
    assert world.spawned[0] == (0, SITE_, '9', False)
    # SITE waits a poll; APP and SHOP are already due and hour-idle → --no-new-issue ahead of P0/P1.
    assert starts[1] == (3601, APP)
    assert world.spawned[1] == (3601, APP, None, True)


def test_the_owner_check_is_cached_across_passes_and_a_failed_read_is_retried(tmp_path):
    from functools import partial
    events, failures = [], [None]   # the first events read fails

    def gh(*args):
        if eligibility.parent_request(args):
            return eligibility.NO_PARENT
        if args[0] == 'api':
            events.append(args[1])
            return failures.pop() if failures else [[]]
        if args[:2] == ('issue', 'list') and 'ready-for-agent' in args and APP in args:
            return [{'number': 1, 'labels': [{'name': 'claude-found'}], 'updatedAt': 't1'}]
        return []

    world = World(tmp_path, TWO, max_parallel=1)
    world.supervisor.list_repos = partial(eligibility.list_due, gh_json=gh)
    seen = []
    for _ in range(3):   # each pass: both repositories due, one slot
        world.supervisor.eligible.clear()
        world.supervisor.step()
        seen.append(len(events))
        for child in world.supervisor.children.values():
            child.poll = lambda: 0
        world.supervisor.reap()
    assert seen == [1, 2, 2]


# --- waiting steps yield to higher priority (#301, ADR 0012) ---------------------------------------
def _flying(name, rank, waiting, *, priority_issue=None, priority=4):
    listing = _listing(name, priority_issue=priority_issue, priority=priority, in_flight=True)
    listing.rank, listing.waiting = rank, waiting
    return listing


class RepoGH:
    """GitHub, read-only, for the real listing: per repository its open PRS, its open ISSUES
    {number: labels} and the READY numbers."""
    def __init__(self, repos):
        self.repos, self.calls = repos, []

    def __call__(self, *args):
        self.calls.append(args)
        if eligibility.parent_request(args):
            return eligibility.NO_PARENT
        if args[0] == 'api' and 'labels=needs-verify' in args[1]:   # an empty needs-verify queue
            return [[]]
        if args[0] == 'api' and '/sub_issues?' in args[1]:   # no sub-issues
            return [[]]
        name = args[3] if args[0] != 'api' else '/'.join(args[1].split('/')[1:3])
        data = self.repos[name]
        issues = data.get('issues', {})
        if args[0] == 'api':
            return [[{'event': 'labeled', 'id': 1, 'label': {'name': 'ready-for-agent'},
                      'actor': {'login': data['owner']}}]]
        if args[0] == 'pr':
            return data.get('prs', [])
        if 'agent-wip' in args:
            return []
        numbers = data.get('ready', []) if 'ready-for-agent' in args else list(issues)
        return [{'number': n, 'labels': [{'name': x} for x in issues[n]], 'updatedAt': 't'} for n in numbers]


def _listed_world(tmp_path, gh):
    """A one-slot supervisor whose passes run the real listing over GH. No hourly turn is due."""
    from functools import partial
    from baton.config import repo_dirs
    world = World(tmp_path, TWO, max_parallel=1)
    world.supervisor.list_repos = partial(eligibility.list_due, gh_json=gh)
    world.repo_state = {}
    for repo in world.config.repos:
        gh.repos[repo.gh_repo]['owner'] = repo.owner
        world.repo_state[repo.gh_repo] = repo_dirs(world.config.paths, repo).state
        world.repo_state[repo.gh_repo].mkdir(parents=True, exist_ok=True)
    return world


def _pr(number, branch, *labels, body=''):
    return {'number': number, 'headRefName': branch, 'labels': [{'name': x} for x in labels], 'body': body}


def _pass(world):
    """One scheduling pass with every repository due and every earlier child gone."""
    world.supervisor.children.clear()
    world.children.clear()
    world.supervisor.eligible.clear()
    world.supervisor.step()


def test_a_new_p0_elsewhere_starts_before_a_waiting_p3_review_which_runs_next(tmp_path):
    gh = RepoGH({APP: {'prs': [_pr(11, 'agent/issue-5')], 'issues': {5: ['P3']}},
                 SHOP_: {'ready': [9], 'issues': {9: ['ready-for-agent', 'P0']}}})
    world = _listed_world(tmp_path, gh)
    checkpoint = world.repo_state[APP] / 'review-pending-11'
    checkpoint.write_text('')
    world.supervisor.step()
    assert world.spawned == [(0, SHOP_, '9', False)] and world.bars == [None]
    assert checkpoint.read_text() == ''
    for call in gh.calls:
        assert call[:2] in (('issue', 'list'), ('pr', 'list')) or call[0] == 'api'
        assert not {'-X', '--method', '-f', '-F', '--field', '--raw-field', '--input'} & set(call)
    world.t = 10   # SHOP's child ends: SHOP waits its poll, the slot is free and nothing higher waits
    world.supervisor.step()
    assert world.spawned[1:] == [(10, APP, None, False)] and world.bars[1] is None


@pytest.mark.parametrize('body', ['', 'Fixes #5'])
def test_an_owner_pr_without_an_agent_branch_is_never_preempted(tmp_path, body):
    prs = [_pr(12, 'feature/x', 'agent-review', body=body), _pr(11, 'agent/issue-5', 'agent-fix')]
    gh = RepoGH({APP: {'prs': prs, 'issues': {5: ['P3']}},
                 SHOP_: {'ready': [9], 'issues': {9: ['ready-for-agent', 'P0']}}})
    world = _listed_world(tmp_path, gh)
    world.supervisor.step()
    assert world.spawned == [(0, APP, None, True)]
    assert world.bars == [0]   # SHOP's P0 waits: this child does not resume APP's P3 fix


def test_at_equal_priority_in_flight_goes_first_even_before_a_heavier_repository(tmp_path):
    text = TWO.replace('gh_repo = "acme/shop"\n', 'gh_repo = "acme/shop"\nweight = 5\n', 1)
    world = World(tmp_path, text, max_parallel=1)
    world.listings = {APP: _flying(APP, 1, '5'), SHOP_: _listing(SHOP_, priority_issue=7, priority=1)}
    world.supervisor.step()
    assert world.spawned == [(0, APP, None, True)] and world.bars == [1]


def test_between_new_issues_of_one_priority_the_heavier_repository_still_starts_first(tmp_path):
    text = THREE.replace('gh_repo = "acme/shop"\n', 'gh_repo = "acme/shop"\nweight = 5\n', 1)
    world = World(tmp_path, text, max_parallel=1)
    world.listings = {APP: _listing(APP, priority_issue=3, priority=1),
                      SHOP_: _listing(SHOP_, priority_issue=7, priority=1),
                      SITE_: _flying(SITE_, 3, '2')}
    world.supervisor.step()
    assert world.spawned == [(0, SHOP_, '7', False)]


def test_a_running_child_is_never_signalled_for_a_higher_priority(tmp_path):
    signals = []

    class Recorded:
        def poll(self):
            return None

        def terminate(self):
            signals.append('terminate')

        def kill(self):
            signals.append('kill')

        def send_signal(self, number):
            signals.append(number)

    running = Recorded()
    world = World(tmp_path, TWO, max_parallel=1)
    world.supervisor.spawn = lambda *args, **kwargs: running
    world.listings = {APP: _flying(APP, 3, '5'), SHOP_: _listing(SHOP_)}
    world.supervisor.step()
    assert world.supervisor.children == {APP: running}
    world.listings[SHOP_] = _listing(SHOP_, priority_issue=9, priority=0)
    world.t = 100
    world.supervisor.step()
    assert world.supervisor.children == {APP: running} and signals == []


def test_the_hourly_turn_of_a_yielded_repository_carries_the_bar(tmp_path):
    world = World(tmp_path, TWO, max_parallel=1)
    world.listings = {APP: _flying(APP, 3, '5'), SHOP_: _listing(SHOP_, priority_issue=9, priority=0)}
    world.supervisor.born = 0
    world.supervisor.last_child = {SHOP_: 3600}
    world.t = 3600
    world.supervisor.step()
    assert world.spawned == [(3600, APP, None, True)] and world.bars == [0]


def test_a_barred_turn_that_ran_nothing_is_suppressed_only_under_that_bar(tmp_path):
    world = World(tmp_path, THREE, max_parallel=1)
    world.listings = {APP: _flying(APP, 1, '5'), SHOP_: _listing(SHOP_, priority_issue=9, priority=2),
                      SITE_: _listing(SITE_)}
    world.plan = {APP: [(5, 81)]}
    world.supervisor.step()
    assert world.spawned == [(0, APP, None, True)] and world.bars == [2]
    world.t = 5
    world.supervisor.step()   # APP: the same turn under the same bar is left out
    assert world.spawned[1] == (5, SHOP_, '9', False)
    world.listings[SHOP_] = _listing(SHOP_)   # no candidate waits: no bar, another assignment
    _pass(world)
    assert world.spawned[2] == (5, APP, None, True) and world.bars[2] is None


def test_yielded_work_gets_no_plain_turn_beside_a_waiting_higher_candidate():
    listings = {APP: _flying(APP, 3, '5'), SHOP_: _listing(SHOP_, priority_issue=9, priority=0),
                SITE_: _listing(SITE_, priority_issue=2, priority=0)}
    order = [SITE_, SHOP_, APP]
    got = eligibility.rank(order, listings, order=order, last_child={}, born=0, now=0, free=1)
    assert got == [(SITE_, '2', False), (SHOP_, '9', False), (APP, None, True)]
    got = eligibility.rank(order, listings, order=order, last_child={}, born=0, now=0, free=1,
                           suppress={(APP, 'no-new', '', 0)})
    assert got == [(SITE_, '2', False), (SHOP_, '9', False)]


def test_a_repository_with_in_flight_work_competes_only_with_its_new_p0(tmp_path):
    world = World(tmp_path, TWO, max_parallel=1)
    world.listings = {APP: _flying(APP, 3, '5', priority_issue=6, priority=1),
                      SHOP_: _listing(SHOP_, priority_issue=9, priority=2)}
    world.supervisor.step()
    assert world.spawned == [(0, SHOP_, '9', False)]
    world.listings[APP] = _flying(APP, 3, '5', priority_issue=6, priority=0)
    _pass(world)
    assert world.spawned[1] == (0, APP, '6', False)


def test_a_yield_is_logged_once_and_again_when_it_changes(tmp_path):
    world = World(tmp_path, TWO, max_parallel=1)
    world.listings = {APP: _flying(APP, 3, '5'), SHOP_: _listing(SHOP_, priority_issue=9, priority=0)}

    def yields():
        return [line.split('serve: ')[1] for line in world.log().splitlines() if 'waits for' in line]

    for _ in range(3):
        _pass(world)
    first = f'{APP} #5 waits for {SHOP_} #9, P3 behind P0'
    assert yields() == [first]
    world.listings[SHOP_] = _listing(SHOP_, priority_issue=10, priority=1)
    _pass(world)
    _pass(world)
    assert yields() == [first, f'{APP} #5 waits for {SHOP_} #10, P3 behind P1']
    world.listings[APP] = _flying(APP, 4, '6')
    _pass(world)
    assert yields()[2:] == [f'{APP} #6 waits for {SHOP_} #10, no priority behind P1']
    world.listings[SHOP_] = _listing(SHOP_)   # the yield ends, then starts anew
    _pass(world)
    world.listings[SHOP_] = _listing(SHOP_, priority_issue=10, priority=1)
    _pass(world)
    assert len(yields()) == 4


CHILD = '''import pathlib, signal, sys, time
box = pathlib.Path(sys.argv[1])
name = sys.argv[2].replace('/', '-')
for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(number, lambda n, _: (box / f'signalled-{name}').write_text(str(n)))
(box / f'started-{name}').touch()
deadline = time.monotonic() + 30
while not (box / 'release').exists() and time.monotonic() < deadline:
    time.sleep(0.05)
(box / f'finished-{name}').touch()
'''
# The real entry, signal handler and Popen; only the child's command line is replaced.
DRIVER = '''import sys
from baton import bootstrap, serve
box = sys.argv[1]
serve.command = lambda config, name, **kwargs: [sys.executable, box + '/child.py', box, name]
raise SystemExit(bootstrap.main(['--config', box + '/config.toml', 'serve']))
'''


def wait_for(condition, seconds=20):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(0.05)


def test_the_notification_wait_never_sleeps_a_negative_time_when_the_clock_jumps(tmp_path):
    world = World(tmp_path, ONE)
    world.supervisor.outbox.put(('x', 'y', 'z'))   # no worker: one task stays unfinished
    readings = iter([0.1, 5])
    slept = []
    world.supervisor.stopped_at = 0
    world.supervisor.clock = lambda: next(readings)
    world.supervisor.sleep = slept.append
    world.supervisor.drain_outbox()
    assert slept == [serve.POLL]
