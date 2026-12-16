"""The live token counter and its end-of-run reconciliation (#992), Antigravity first.

The fixtures are redacted step sequences in the shape of a captured Antigravity stream: usage sits at
`step_update.usage` as per-step increments, tool steps carry none, and the final `result.usage` is the
conversation's cumulative total. Tool outputs and paths are replaced; ids and sums are synthetic."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_registry as registry
from baton import agy_cli, claude_cli, grok_cli

t, OWNER = registry.t, registry.OWNER
TYPES = ('input', 'cache_read', 'cache_write', 'output', 'reasoning')
LINE = re.compile(r'baton_tokens_total\{agent="(\w+)",type="(\w+)"\} (\d+)')


def step(input_tokens, output_tokens, thinking_tokens, cache_read_tokens=0):
    usage = {'input_tokens': input_tokens, 'output_tokens': output_tokens, 'thinking_tokens': thinking_tokens,
             'cache_read_tokens': cache_read_tokens,
             'total_tokens': input_tokens + output_tokens + thinking_tokens + cache_read_tokens}
    return {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'usage': usage}}


TOOL = {'event': 'step_update', 'step_update': {'step_type': 'tool_call', 'output': '<redacted>'}}
INIT = {'event': 'init', 'init': {'model': 'gemini-test'}}
STEPS = [step(1000, 100, 50), TOOL, step(2000, 200, 70, 500), step(3000, 300, 90), step(4000, 400, 110)]


def summed(rows):
    """What the usage-bearing steps add up to, in the counter's type names."""
    total = dict.fromkeys(TYPES, 0)
    for row in rows:
        usage = row.get('step_update', {}).get('usage', {})
        for key, name in (('input_tokens', 'input'), ('cache_read_tokens', 'cache_read'),
                          ('output_tokens', 'output'), ('thinking_tokens', 'reasoning')):
            total[name] += usage.get(key, 0)
    return total


def result_line(total):
    usage = {'inputTokens': total['input'], 'outputTokens': total['output'],
             'thinkingTokens': total['reasoning'], 'cacheReadTokens': total['cache_read']}
    return {'event': 'result', 'result': {'status': 'SUCCESS', 'usage': usage}}


class TokenCase(unittest.TestCase):
    def setUp(self):
        registry.RegistryTests.setUp(self)       # temporary state, config and ledger
        self.logs = self.root / 'logs'
        self.logs.mkdir()
        self.config.write_text(self.config.read_text().replace('logs = "~/.local/state/baton/logs"',
                                                               f'logs = "{self.logs}"'))
        self.tokens = self.state / 'telemetry' / 'tokens.json'
        self.runs = 0

    def begin(self, vendor='agy', log=None):
        extra = ('--log', str(log)) if log is not None else ()
        with patch.object(t, '_declared_from_runner_config', return_value=t.VENDORS):
            return registry.RegistryTests.begin_cli(self, vendor, True, *extra)

    def settle(self, run_id, log, expected, mismatches=0):
        """End the run, then collect twice: it is reconciled once and a second collect adds nothing."""
        self.ledger.end(run_id, 'success', log)
        for _ in range(2):
            text = self.collect()
            self.assertEqual(self.totals(text), expected)
            self.assertEqual(self.mismatch(text), mismatches)

    def record(self, run_id):
        return t.read(self.ledger.root / 'runs' / f'{run_id}.json')

    def log_path(self, name='run'):
        self.runs += 1
        return self.logs / f'{name}-{self.runs}.jsonl'

    def write(self, path, rows, mode='w'):
        with open(path, mode) as stream:
            stream.write(''.join(json.dumps(row) + '\n' for row in rows))

    def collect(self, reconcile=None, healthy=True):
        metrics = self.root / 'metrics'
        owner = OWNER if healthy else {}
        with patch.object(t, 'unit_state', return_value=(1, 1, 100)), patch.object(t, 'identity', return_value=owner), \
                patch.object(t.Ledger, 'flush'), patch.object(t.Tasks, 'flush'), \
                patch.object(t, '_declared_from_runner_config', return_value=t.VENDORS):
            if reconcile:
                with patch.object(self.ledger, 'reconcile', side_effect=reconcile):
                    t.collect(self.ledger, self.config, metrics)
            else:
                t.collect(self.ledger, self.config, metrics)
        return metrics.read_text()

    def totals(self, text, agent='agy'):
        return {kind: int(value) for who, kind, value in LINE.findall(text) if who == agent}

    def mismatch(self, text, agent='agy'):
        found = re.search(r'baton_tokens_reconcile_mismatch_total\{agent="' + agent + r'"\} (\d+)', text)
        return int(found.group(1)) if found else None

    def reconciled(self, text, agent='agy'):
        found = re.search(r'baton_tokens_reconciled_total\{agent="' + agent + r'"\} (\d+)', text)
        return int(found.group(1)) if found else None

    def start(self):
        """The first collect fixes the baseline; runs begun after it count."""
        self.collect()


class Counting(TokenCase):
    def test_a_growing_log_adds_the_step_increments(self):
        self.start()
        log = self.log_path()
        run_id = self.begin(log=log)
        text = self.collect()           # the CLI has not created the log yet
        self.assertEqual(self.totals(text).get('input', 0), 0)
        self.assertEqual(self.record(run_id)['log'], str(log.resolve()))
        self.assertNotIn(run_id, t.read(self.tokens)['live'])
        chunks = [[INIT, STEPS[0], STEPS[1]], [STEPS[2]], [STEPS[3], STEPS[4]]]
        seen = []
        for chunk in chunks:
            self.write(log, chunk, 'a')
            seen += chunk
            self.assertEqual(self.totals(self.collect()), summed(seen))
        self.assertEqual(self.totals(self.collect()), summed(STEPS))
        self.assertEqual(summed(STEPS)['reasoning'], 320)
        self.write(log, [result_line(summed(STEPS))], 'a')
        self.settle(run_id, log, summed(STEPS))

    def test_a_partly_written_last_line_is_ignored_until_complete(self):
        self.start()
        log = self.log_path()
        self.begin(log=log)
        log.write_text(json.dumps(STEPS[0]) + '\n' + json.dumps(STEPS[2])[:40])
        self.assertEqual(self.totals(self.collect())['input'], 1000)
        with open(log, 'a') as stream:
            stream.write(json.dumps(STEPS[2])[40:] + '\n')
        self.assertEqual(self.totals(self.collect())['input'], 3000)

    def test_a_missing_or_shrinking_log_adds_nothing_and_keeps_the_mark(self):
        self.start()
        log = self.log_path()
        run_id = self.begin(log=log)
        self.collect()
        self.assertNotIn(run_id, t.read(self.tokens)['live'])
        self.write(log, STEPS[:3])
        self.assertEqual(self.totals(self.collect()), summed(STEPS[:3]))
        self.write(log, STEPS[:1])      # lower than the mark
        self.assertEqual(self.totals(self.collect()), summed(STEPS[:3]))
        no_thinking = {'event': 'step_update', 'step_update': {'usage': {'input_tokens': 5000}}}
        self.write(log, STEPS[:3] + [no_thinking])   # a field the sample lacks keeps its own mark
        self.assertEqual(self.totals(self.collect())['reasoning'], summed(STEPS[:3])['reasoning'])
        self.assertEqual(self.totals(self.collect())['input'], summed(STEPS[:3])['input'] + 5000)
        self.assertEqual(self.mismatch(self.collect()), 0)

    def test_the_first_collect_sets_the_baseline_and_concurrent_runs_stay_distinct(self):
        before = self.log_path()
        old = self.begin(log=before)
        self.write(before, STEPS)
        self.ledger.end(old, 'success', before)
        self.assertEqual(self.totals(self.collect()), {})
        self.assertIn('baseline', t.read(self.tokens))
        self.assertEqual(self.totals(self.collect()).get('input', 0), 0)   # history never counts
        first, second = self.log_path(), self.log_path()
        self.begin(log=first)
        self.begin(log=second)
        self.write(first, STEPS[:1])
        self.write(second, STEPS[2:4])
        expected = {k: summed(STEPS[:1])[k] + summed(STEPS[2:4])[k] for k in TYPES}
        self.assertEqual(self.totals(self.collect()), expected)
        self.assertEqual(len(t.read(self.tokens)['live']), 2)

    def test_a_corrupt_state_file_restarts_from_zero(self):
        self.start()
        log = self.log_path()
        self.begin(log=log)
        self.write(log, STEPS)
        self.collect()
        self.tokens.write_text('{not json')
        self.assertEqual(self.totals(self.collect()).get('input', 0), 0)
        self.assertIn('baseline', t.read(self.tokens))


class Pathing(TokenCase):
    def test_paths_outside_the_logs_directory_are_neither_stored_nor_read(self):
        self.start()
        outside = self.root / 'elsewhere.jsonl'
        self.write(outside, STEPS)
        link = self.logs / 'link.jsonl'
        link.symlink_to(outside)
        inside = self.log_path()
        self.assertIn('log', self.record(self.begin(log=inside)))
        for path in (outside, link):
            self.assertNotIn('log', self.record(self.begin(log=path)))
        self.write(inside, [])
        with patch.object(agy_cli, 'usage_so_far', wraps=agy_cli.usage_so_far) as hook:
            self.collect()
        self.assertEqual([call.args[0] for call in hook.call_args_list], [str(inside.resolve())])

    def test_a_stored_log_that_moved_outside_is_never_opened(self):
        self.start()
        log = self.log_path()
        run_id = self.begin(log=log)
        self.write(log, STEPS)
        elsewhere = self.root / 'elsewhere.jsonl'
        elsewhere.write_text(log.read_text())
        log.unlink()
        log.symlink_to(elsewhere)       # swapped for a link after begin
        with patch.object(agy_cli, 'usage_so_far') as hook:
            text = self.collect()
        hook.assert_not_called()
        self.assertEqual(self.totals(text).get('input', 0), 0)
        self.assertIn('log', self.record(run_id))


class Reconciling(TokenCase):
    def counted_run(self, rows):
        self.start()
        log = self.log_path()
        run_id = self.begin(log=log)
        self.write(log, rows)
        self.collect()
        return run_id, log

    def test_final_usage_beyond_the_count_is_added_once(self):
        run_id, log = self.counted_run(STEPS[:3])
        self.write(log, STEPS[3:], 'a')           # lines landed after the last collect
        self.settle(run_id, log, summed(STEPS))

    def test_a_lower_final_value_subtracts_nothing_and_counts_one_mismatch_per_run(self):
        run_id, log = self.counted_run(STEPS)
        self.write(log, STEPS[:1])                 # every field now lower than counted
        self.settle(run_id, log, summed(STEPS), mismatches=1)

    def finish_unseen(self):
        """A run that began and ended between two collects."""
        self.start()
        log = self.log_path()
        run_id = self.begin(log=log)
        self.write(log, STEPS)
        self.ledger.end(run_id, 'success', log)

    def test_a_short_run_between_two_collects_adds_its_final_usage_once(self):
        self.finish_unseen()
        self.assertEqual(self.totals(self.collect()), summed(STEPS))
        self.assertEqual(self.totals(self.collect()), summed(STEPS))

    def test_a_vendor_without_the_hook_counts_its_record_once(self):
        self.start()
        log = self.log_path()
        run_id = self.begin('claude', log=log)
        log.write_text(json.dumps({'type': 'result', 'usage': {'input_tokens': 10, 'output_tokens': 5,
                                                               'cache_read_input_tokens': 3}}) + '\n')
        self.assertEqual(self.totals(self.collect(), 'claude').get('input', 0), 0)   # nothing live
        self.ledger.end(run_id, 'success', log)
        self.assertEqual(self.totals(self.collect(), 'claude'),
                         {'input': 10, 'cache_read': 3, 'cache_write': 0, 'output': 5, 'reasoning': 0})
        self.assertEqual(self.totals(self.collect(), 'claude')['input'], 10)

    def test_an_interrupted_run_keeps_its_live_counts_and_is_retired(self):
        run_id, log = self.counted_run(STEPS[:3])
        log.unlink()                                # no final usage to read
        text = self.collect(healthy=False)
        self.assertEqual(self.record(run_id)['status'], 'interrupted')
        self.assertEqual(self.totals(text), summed(STEPS[:3]))
        self.assertIn(run_id, t.read(self.tokens)['retired'])
        self.assertNotIn(run_id, t.read(self.tokens)['live'])
        self.assertEqual(self.totals(self.collect(healthy=False)), summed(STEPS[:3]))
        self.assertEqual(self.mismatch(self.collect()), 0)

    def test_the_probe_path_reconciles_from_the_record(self):
        self.start()
        run_id = self.begin('agy')
        self.assertNotIn('log', self.record(run_id))
        capture = self.root / 'probe-capture.jsonl'            # outside the logs directory
        self.write(capture, [result_line({'input': 7, 'cache_read': 0, 'output': 2, 'reasoning': 1})])
        self.ledger.end(run_id, 'success', capture)
        self.assertEqual(self.record(run_id)['input_tokens'], 7)
        self.assertEqual(self.totals(self.collect()), {'input': 7, 'cache_read': 0, 'cache_write': 0,
                                                       'output': 2, 'reasoning': 1})

    def resume_fixtures(self):
        original = [step(40000, 900, 100), step(46089, 1100, 200)]                       # 86,089 input
        resumed = [step(8000, 300, 50), step(10088, 500, 60)]                             # 18,088 input
        first, second = self.log_path('original'), self.log_path('resume')
        self.write(first, original + [result_line(summed(original))])
        cumulative = {k: summed(original)[k] + summed(resumed)[k] for k in TYPES}
        self.write(second, resumed + [result_line(cumulative)])
        self.assertEqual((summed(original)['input'], summed(resumed)['input'], cumulative['input']),
                         (86089, 18088, 104177))
        return first, second

    def test_a_resumed_conversation_counts_once_whether_seen_running_or_not(self):
        for seen_running in (True, False):
            with self.subTest(seen_running=seen_running):
                self.setUp()
                self.start()
                first, second = self.resume_fixtures()
                ids = [self.begin(log=first), self.begin(log=second)]
                if seen_running:
                    self.assertEqual(self.totals(self.collect())['input'], 104177)
                for run_id, log in zip(ids, (first, second)):
                    self.ledger.end(run_id, 'success', log)
                text = self.collect()
                self.assertEqual(self.totals(text)['input'], 104177)
                self.assertEqual(self.mismatch(text), 0)

    def test_tokens_added_at_reconciliation_are_counted_across_all_types(self):
        run_id, log = self.counted_run(STEPS[:3])
        self.assertEqual(self.reconciled(self.collect()), 0)      # live increases never count
        self.write(log, STEPS[3:], 'a')
        self.ledger.end(run_id, 'success', log)
        late = sum(summed(STEPS).values()) - sum(summed(STEPS[:3]).values())
        for _ in range(2):
            self.assertEqual(self.reconciled(self.collect()), late)

    def test_a_run_first_seen_finished_is_wholly_reconciled(self):
        self.finish_unseen()
        self.assertEqual(self.reconciled(self.collect()), sum(summed(STEPS).values()))

    def test_a_lower_final_value_reconciles_nothing(self):
        run_id, log = self.counted_run(STEPS)
        self.write(log, STEPS[:1])
        self.ledger.end(run_id, 'success', log)
        self.assertEqual(self.reconciled(self.collect()), 0)

    def test_every_declared_agent_has_an_untyped_reconciled_counter(self):
        self.start()
        text = self.collect()
        declared = re.findall(r'baton_tokens_reconcile_mismatch_total\{agent="(\w+)"\}', text)
        self.assertTrue(declared)
        for agent in declared:
            self.assertIn(f'baton_tokens_reconciled_total{{agent="{agent}"}} 0\n', text)

    def test_a_legacy_state_without_reconciled_keeps_its_totals(self):
        self.counted_run(STEPS)
        saved = t.read(self.tokens)
        del saved['reconciled']
        self.tokens.write_text(json.dumps(saved))
        text = self.collect()
        self.assertEqual(self.totals(text), summed(STEPS))
        self.assertEqual(self.reconciled(text), 0)

    def test_a_malformed_reconciled_resets_the_state(self):
        self.counted_run(STEPS)
        saved = t.read(self.tokens)
        saved['reconciled'] = {'agy': -1}
        self.tokens.write_text(json.dumps(saved))
        self.assertEqual(self.totals(self.collect()).get('input', 0), 0)

    def test_a_failed_ledger_read_changes_nothing(self):
        run_id, log = self.counted_run(STEPS[:3])
        self.write(log, STEPS[3:], 'a')
        self.ledger.end(run_id, 'success', log)
        before = self.tokens.read_bytes()
        text = self.collect(reconcile=ValueError('corrupt'))
        self.assertEqual(self.tokens.read_bytes(), before)
        self.assertEqual(self.totals(text), summed(STEPS[:3]))
        self.assertIn(run_id, t.read(self.tokens)['live'])
        self.assertEqual(self.totals(self.collect()), summed(STEPS))
        self.assertEqual(self.totals(self.collect()), summed(STEPS))

    def test_a_failed_read_with_no_state_emits_nothing(self):
        self.assertNotIn('baton_tokens_total', self.collect(reconcile=ValueError('corrupt')))
        self.assertFalse(self.tokens.exists())

    def test_retired_ids_and_live_entries_are_pruned_with_the_ledger(self):
        run_id, log = self.counted_run(STEPS)
        self.ledger.end(run_id, 'success', log)
        self.collect()
        self.assertIn(run_id, t.read(self.tokens)['retired'])
        (self.ledger.root / 'runs' / f'{run_id}.json').unlink()
        self.collect()
        state = t.read(self.tokens)
        self.assertEqual((state['retired'], state['live']), ([], {}))
        self.assertEqual(self.totals(self.collect()), summed(STEPS))


class Adapter(unittest.TestCase):
    def sample(self, text):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'log.jsonl'
            log.write_text(text)
            return agy_cli.usage_so_far(str(log), None)

    def test_sums_the_usage_bearing_steps_in_baton_field_names(self):
        rows = '\n'.join(json.dumps(row) for row in STEPS + [result_line(summed(STEPS))]) + '\n{broken'
        self.assertEqual(self.sample(rows), {'input_tokens': 10000, 'cache_read_tokens': 500,
                                             'output_tokens': 1000, 'reasoning_tokens': 320})

    def test_camel_case_and_bad_values_are_normalised_or_ignored(self):
        row = {'event': 'step_update', 'step_update': {'usage': {
            'inputTokens': 5, 'outputTokens': True, 'thinkingTokens': 10**13, 'cacheReadTokens': 'x', 'totalTokens': 9}}}
        self.assertEqual(self.sample(json.dumps(row)), {'input_tokens': 5})

    def test_no_log_or_no_usage_is_none(self):
        self.assertIsNone(agy_cli.usage_so_far('/nonexistent/log.jsonl', None))
        self.assertIsNone(self.sample(json.dumps(TOOL)))

    def test_a_result_that_reports_thinking_tokens_carries_them_to_the_record(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'log.jsonl'
            log.write_text(json.dumps(result_line(summed(STEPS))) + '\n')
            self.assertEqual(t.usage('agy', log, 'success')['reasoning_tokens'], 320)


def assistant(message_id, usage, parent=None):
    message = {'usage': usage, **({'id': message_id} if message_id is not None else {})}
    return {'type': 'assistant', 'parent_tool_use_id': parent, 'message': message}


def use(input_tokens, output_tokens, cache_read=0, cache_write=0):
    return {'input_tokens': input_tokens, 'output_tokens': output_tokens,
            'cache_read_input_tokens': cache_read, 'cache_creation_input_tokens': cache_write}


# Redacted shape of a Claude stream: msg_a streams twice (the last line wins), one subagent message, an
# id-less and a non-string-id event (skipped). The result's output is larger than the stream's.
CLAUDE_ROWS = [assistant('msg_a', use(10, 5, 100, 20)), assistant('msg_b', use(3, 7, 200, 0)),
               assistant('msg_a', use(10, 40, 100, 20)), assistant('msg_s', use(4, 11, 50, 5), parent='toolu_1'),
               assistant(None, use(999, 999, 999, 999)), assistant(7, use(999, 999, 999, 999)),
               {'type': 'user', 'message': {'usage': use(999, 999)}}]
CLAUDE_STREAM = {'input': 17, 'cache_read': 350, 'cache_write': 25, 'output': 58, 'reasoning': 0}
CLAUDE_RESULT = {'type': 'result', 'subtype': 'success', 'usage': use(17, 300, 350, 25)}
GROK_ROWS = [{'type': 'assistant', 'usage': use(10, 5, 100, 20)}, {'type': 'tool'},
             {'type': 'assistant', 'usage': use(3, 7, 200, 0)}]
GROK_SUM = {'input': 13, 'cache_read': 300, 'cache_write': 20, 'output': 12, 'reasoning': 0}
GROK_RESULT = {'type': 'result', 'subtype': 'success', 'usage': use(13, 12, 300, 20)}


class VendorHooks(TokenCase):
    def log(self, rows, raw=()):
        path = self.log_path()
        self.write(path, rows)
        with open(path, 'a') as stream:
            stream.write(''.join(line + '\n' for line in raw))
        return str(path)

    def test_grok_sums_assistant_usage_in_baton_names_and_equals_the_result(self):
        got = grok_cli.usage_so_far(self.log(GROK_ROWS + [GROK_RESULT], ['not json', '[1]']), None)
        self.assertEqual(got, {'input_tokens': 13, 'cache_read_tokens': 300, 'cache_write_tokens': 20,
                               'output_tokens': 12})
        self.assertEqual(got, {k: GROK_RESULT['usage'][grok_cli.USAGE_FIELDS[k]] for k in got})

    def test_a_missing_or_usage_free_log_gives_none(self):
        for hook, rows in ((grok_cli.usage_so_far, [{'type': 'assistant'}, GROK_RESULT]),
                           (claude_cli.usage_so_far, [assistant('m', None), CLAUDE_RESULT])):
            self.assertIsNone(hook(self.log(rows), None))
            self.assertIsNone(hook(str(self.logs / 'absent.jsonl'), None))

    def test_values_outside_the_range_are_ignored_and_sums_are_capped(self):
        rows = [assistant('a', {'input_tokens': 10**12, 'output_tokens': True, 'cache_read_input_tokens': -1}),
                assistant('b', {'input_tokens': 10**12, 'output_tokens': 10**13})]
        self.assertEqual(claude_cli.usage_so_far(self.log(rows), None), {'input_tokens': 10**12})

    def test_a_torn_utf8_line_keeps_usage_from_complete_grok_events(self):
        log = self.log(GROK_ROWS)
        with open(log, 'ab') as stream:
            stream.write(b'{"text": "' + "中".encode()[:1])
        self.assertEqual(grok_cli.usage_so_far(log, None)['output_tokens'], GROK_SUM['output'])

    def test_claude_uses_the_last_message_even_when_it_has_no_usage(self):
        rows = [assistant('a', use(5, 10)), assistant('b', use(7, 13)), assistant('a', None)]
        self.assertEqual(claude_cli.usage_so_far(self.log(rows), None)['output_tokens'], 13)

    def test_claude_counts_each_message_id_once_at_its_last_occurrence(self):
        got = claude_cli.usage_so_far(self.log(CLAUDE_ROWS + [CLAUDE_RESULT], ['oops']), None)
        self.assertEqual(got, {'input_tokens': 17, 'cache_read_tokens': 350, 'cache_write_tokens': 25,
                               'output_tokens': 58})     # 40 + 7 + 11 against the result's 300
        for field in ('input_tokens', 'cache_read_tokens', 'cache_write_tokens'):
            self.assertEqual(CLAUDE_RESULT['usage'][claude_cli.USAGE_FIELDS[field]], got[field])


class Finishing(TokenCase):
    def finish(self, vendor, rows, final):
        """Run VENDOR over ROWS while running, then end it with FINAL appended; returns its running totals."""
        self.start()
        log = self.log_path()
        run_id = self.begin(vendor, log=log)
        self.write(log, rows)
        running = self.totals(self.collect(), vendor)
        self.write(log, [final], 'a')
        self.ledger.end(run_id, 'success', log)
        return running

    def test_claude_is_the_stream_sum_while_running_and_the_result_once_finished(self):
        self.assertEqual(self.finish('claude', CLAUDE_ROWS, CLAUDE_RESULT), CLAUDE_STREAM)
        for _ in range(2):
            text = self.collect()
            self.assertEqual(self.totals(text, 'claude'), dict(CLAUDE_STREAM, output=300))
            self.assertEqual(self.mismatch(text, 'claude'), 0)

    def test_claude_input_below_the_live_count_is_a_mismatch(self):
        self.finish('claude', CLAUDE_ROWS, dict(CLAUDE_RESULT, usage=use(1, 300, 350, 25)))
        text = self.collect()
        self.assertEqual(self.totals(text, 'claude')['input'], 17)
        self.assertEqual(self.mismatch(text, 'claude'), 1)

    def test_claude_without_result_usage_falls_back_to_the_log_sum(self):
        self.finish('claude', CLAUDE_ROWS, {'type': 'result', 'subtype': 'success'})
        self.assertEqual(self.totals(self.collect(), 'claude'), CLAUDE_STREAM)

    def test_grok_finishes_at_the_log_sum(self):
        self.assertEqual(self.finish('grok', GROK_ROWS, GROK_RESULT), GROK_SUM)
        text = self.collect()
        self.assertEqual(self.totals(text, 'grok'), GROK_SUM)
        self.assertEqual(self.mismatch(text, 'grok'), 0)

    def test_antigravity_still_reconciles_against_the_log(self):
        running = self.finish('agy', STEPS[:3], result_line(summed(STEPS)))
        self.assertEqual(running, summed(STEPS[:3]))
        self.assertEqual(self.totals(self.collect()), summed(STEPS[:3]))   # not the cumulative result


if __name__ == '__main__':
    unittest.main()
