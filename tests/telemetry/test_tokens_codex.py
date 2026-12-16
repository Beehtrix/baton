"""Live token usage for Codex from its rollout file (#994).

The run log reports usage only at `turn.completed`; the rollout carries one `token_count` event per
model request with the conversation's cumulative `total_token_usage`. Ids and numbers are synthetic."""
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import test_tokens
from baton import codex_cli

THREAD = '0199aaaa-1111-7222-8333-444455556666'
STARTED = {'type': 'thread.started', 'thread_id': THREAD}


def total(input_tokens, cached, output, reasoning=0):
    return {'input_tokens': input_tokens, 'cached_input_tokens': cached, 'output_tokens': output,
            'reasoning_output_tokens': reasoning, 'total_tokens': input_tokens + output}


def counted(usage, at):
    """A rollout `token_count` event at epoch AT."""
    stamp = datetime.fromtimestamp(at, timezone.utc).isoformat().replace('+00:00', 'Z')
    info = None if usage is None else {'total_token_usage': usage, 'last_token_usage': usage}
    return {'timestamp': stamp, 'type': 'event_msg', 'payload': {'type': 'token_count', 'info': info}}


def expected(usage):
    """The counter's view of a cumulative total: cache split out of input."""
    return {'input': usage['input_tokens'] - usage['cached_input_tokens'], 'cache_read': usage['cached_input_tokens'],
            'cache_write': 0, 'output': usage['output_tokens'], 'reasoning': usage['reasoning_output_tokens']}


class CodexCase(test_tokens.TokenCase):
    def setUp(self):
        super().setUp()
        self.home = self.root / 'codex-home'
        env = patch.dict(os.environ, {'CODEX_HOME': str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def rollout(self, rows, day=None, thread=THREAD):
        day = day or datetime.now()
        path = self.home / 'sessions' / f'{day:%Y/%m/%d}' / f'rollout-{day:%Y-%m-%dT%H-%M-%S}-{thread}.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        self.write(path, rows)
        return path

    def begin_codex(self, rows=(STARTED,)):
        self.start()
        log = self.log_path()
        run_id = self.begin('codex', log=log)
        self.write(log, rows)
        return run_id, log, self.record(run_id)['started']

    def totals(self, text, agent='codex'):
        return super().totals(text, agent)

    def mismatch(self, text, agent='codex'):
        return super().mismatch(text, agent)


class Counting(CodexCase):
    def test_a_fresh_run_counts_the_latest_total_and_reconciles_to_the_record(self):
        run_id, log, began = self.begin_codex()
        final = total(5000, 3000, 400, 120)
        self.rollout([counted(None, began + 1), counted(total(1000, 500, 100, 20), began + 2),
                      counted(final, began + 3)])
        self.assertEqual(self.totals(self.collect()), expected(final))
        self.write(log, [{'type': 'turn.completed', 'usage': {
            'input_tokens': 5000, 'cached_input_tokens': 3000, 'output_tokens': 400, 'reasoning_output_tokens': 120}}],
            'a')
        self.settle(run_id, log, expected(final))
        self.assertEqual(self.record(run_id)['input_tokens'], 2000)

    def test_a_resumed_run_counts_only_the_increase_after_it_started(self):
        run_id, log, began = self.begin_codex()
        earlier, now = total(9000, 6000, 700, 50), total(12000, 8000, 900, 80)
        self.rollout([counted(earlier, began - 3600), counted(now, began + 5)])
        self.assertEqual(self.totals(self.collect()),
                         {'input': 1000, 'cache_read': 2000, 'cache_write': 0, 'output': 200, 'reasoning': 30})

    def test_a_finished_run_without_a_rollout_reconciles_to_its_record(self):
        run_id, log, _ = self.begin_codex()
        self.write(log, [{'type': 'turn.completed', 'usage': {
            'input_tokens': 800, 'cached_input_tokens': 300, 'output_tokens': 60}}], 'a')
        self.settle(run_id, log, {'input': 500, 'cache_read': 300, 'cache_write': 0, 'output': 60, 'reasoning': 0})


class Hook(CodexCase):
    def sample(self, rows, began, log_rows=(STARTED,)):
        log = self.log_path()
        self.write(log, log_rows)
        return codex_cli.usage_so_far(str(log), {'started': began})

    def test_each_missing_piece_is_none(self):
        began = time.time() - 10
        self.assertIsNone(self.sample([], began, log_rows=[{'type': 'turn.started'}]))      # no thread.started
        self.assertIsNone(self.sample([], began))                                           # no rollout
        self.rollout([{'type': 'session_meta'}])
        self.assertIsNone(self.sample([], began))                                           # no token_count
        self.rollout([counted(None, began + 1)])
        self.assertIsNone(self.sample([], began))                                           # info: null only
        self.rollout([counted(total(10, 5, 1), began - 100)])
        self.assertIsNone(self.sample([], began))                                           # nothing since the start

    def test_a_partial_last_line_is_ignored(self):
        began = time.time() - 10
        path = self.rollout([counted(total(100, 40, 9), began + 1)])
        with open(path, 'ab') as stream:
            stream.write(b'{"timestamp": "2026-' + "中".encode()[:1])
        self.assertEqual(self.sample([], began), {'input_tokens': 60, 'cache_read_tokens': 40, 'output_tokens': 9,
                                                  'reasoning_tokens': 0})

    def test_cache_above_input_drops_input_and_bad_values_are_ignored(self):
        began = time.time() - 10
        self.rollout([counted({'input_tokens': 5, 'cached_input_tokens': 9, 'output_tokens': True,
                               'reasoning_output_tokens': 10**13}, began + 1)])
        self.assertEqual(self.sample([], began), {'cache_read_tokens': 9})

    def test_the_run_date_directories_are_searched_before_the_whole_tree(self):
        began = time.time() - 10
        path = self.rollout([counted(total(10, 0, 1), began + 1)])
        with patch.object(Path, 'rglob', side_effect=AssertionError('full scan')):
            self.assertEqual(codex_cli._rollout(THREAD, began), path)

    def test_a_resumed_rollout_under_an_older_day_is_found_by_the_fallback(self):
        began = time.time() - 10
        path = self.rollout([], day=datetime.now() - timedelta(days=30))
        self.assertEqual(codex_cli._rollout(THREAD, began), path)

    def test_a_thread_id_that_is_not_an_id_finds_nothing(self):
        self.assertIsNone(codex_cli._rollout('../x*', time.time()))

    def test_a_non_string_thread_id_does_not_match_a_rollout(self):
        began = time.time() - 10
        self.rollout([counted(total(100, 40, 9), began + 1)], thread='123')
        self.assertIsNone(self.sample([], began, log_rows=[dict(STARTED, thread_id=123)]))


if __name__ == '__main__':
    test_tokens.unittest.main()
