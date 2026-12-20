"""Real Alloy integration tests. No credentials, external services or model calls.

Requires `alloy` or `grafana-alloy` on PATH (or ALLOY_BIN). Opens only ephemeral loopback ports.
"""
import copy
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes.util import find_library
from functools import cache
import gzip
import http.server
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from alloy_bin import RequiresAlloy, alloy_bin

MODULE = Path(__file__).resolve().parents[2] / 'telemetry/codex.alloy'
MARKER = 'BATON_PRIVATE_SENTINEL_81bd'
TRACE = '1234567890abcdef1234567890abcdef'
RUN = '12345678-1234-1234-1234-123456789abc'
HOST = 'example-host'  # the modules take the host name as an argument

@cache
def snappy_library():
    library = ctypes.CDLL(find_library('snappy') or 'libsnappy.so.1')
    library.snappy_uncompressed_length.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    library.snappy_uncompressed_length.restype = ctypes.c_int
    library.snappy_uncompress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]
    library.snappy_uncompress.restype = ctypes.c_int
    return library


def snappy_decompress(data):
    # Remote write is one raw snappy block. Compressed bytes may contain NUL, so the
    # buffer is passed by address rather than as a C string.
    library = snappy_library()
    src = ctypes.create_string_buffer(data)
    length = ctypes.c_size_t()
    status = library.snappy_uncompressed_length(ctypes.cast(src, ctypes.c_void_p), len(data), ctypes.byref(length))
    if status != 0:
        raise ValueError(f'snappy_uncompressed_length returned {status}')
    dst = ctypes.create_string_buffer(length.value)
    status = library.snappy_uncompress(ctypes.cast(src, ctypes.c_void_p), len(data),
                                      ctypes.cast(dst, ctypes.c_void_p), ctypes.byref(length))
    if status != 0:
        raise ValueError(f'snappy_uncompress returned {status}')
    return dst.raw[:length.value]


def _proto_varint(buf, index):
    shift = 0
    value = 0
    while True:
        byte = buf[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, index
        shift += 7


def _proto_fields(buf):
    index = 0
    found = []
    while index < len(buf):
        key, index = _proto_varint(buf, index)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, index = _proto_varint(buf, index)
        elif wire == 1:
            value, index = buf[index:index + 8], index + 8
        elif wire == 2:
            length, index = _proto_varint(buf, index)
            value, index = buf[index:index + length], index + length
        elif wire == 5:
            value, index = buf[index:index + 4], index + 4
        else:
            raise ValueError(f'unsupported protobuf wire type {wire}')
        found.append((field, value))
    return found


def decode_remote_write(blob):
    """Prometheus WriteRequest: timeseries of labels and samples. Unknown fields are ignored."""
    samples = []
    for field, series in _proto_fields(blob):
        if field != 1 or not isinstance(series, (bytes, bytearray)):
            continue
        labels = {}
        points = []
        for inner, value in _proto_fields(series):
            if inner == 1 and isinstance(value, (bytes, bytearray)):
                name = decoded = None
                for part, item in _proto_fields(value):
                    if part == 1 and isinstance(item, (bytes, bytearray)):
                        name = item.decode()
                    elif part == 2 and isinstance(item, (bytes, bytearray)):
                        decoded = item.decode()
                if name is not None:
                    labels[name] = decoded
            elif inner == 2 and isinstance(value, (bytes, bytearray)):
                sample_value = timestamp = None
                for part, item in _proto_fields(value):
                    if part == 1 and isinstance(item, (bytes, bytearray)) and len(item) == 8:
                        sample_value = struct.unpack('<d', item)[0]
                    elif part == 2 and isinstance(item, int):
                        timestamp = item
                points.append((timestamp, sample_value))
        for timestamp, sample_value in points:
            samples.append({'labels': labels, 'value': sample_value, 'timestamp': timestamp})
    return samples


def av(key, value):
    typ = 'boolValue' if isinstance(value, bool) else 'intValue' if isinstance(value, int) else 'stringValue'
    return {'key': key, 'value': {typ: str(value) if typ == 'intValue' else value}}


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class AlloyHarness:
    def __init__(self, kind='codex'):
        self.kind = kind

    def __enter__(self):
        self.received = []
        self.payloads = []
        self.errors = []
        harness = self
        class Sink(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                if self.headers.get('Content-Encoding') == 'gzip': body = gzip.decompress(body)
                try:
                    if harness.kind == 'grok':
                        if self.headers.get('Content-Encoding') == 'snappy':
                            body = snappy_decompress(body)
                        harness.payloads.append(body)
                        harness.received.append({'samples': decode_remote_write(body)})
                    else:
                        harness.received.append((self.path, json.loads(body)))
                except (ValueError, UnicodeDecodeError, struct.error, IndexError) as exc:
                    harness.errors.append(f'undecodable output: {exc}')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{}')
            def log_message(self, *_args): pass
        self.sink = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Sink)
        threading.Thread(target=self.sink.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory(prefix='baton-alloy-test-')
        self.port, self.http_port = free_port(), free_port()
        config = Path(self.tmp.name) / 'config.alloy'
        content = '''
logging { level = "error" }
livedebugging { enabled = false }
import.file "codex" { filename = %s }
codex.baton_codex_ingest "test" {
  listen_address = "127.0.0.1:%d"
  host_name = %s
  logs_output = [otelcol.exporter.otlphttp.sink.input]
  traces_output = [otelcol.exporter.otlphttp.sink.input]
  metrics_output = [otelcol.exporter.otlphttp.sink.input]
}
otelcol.exporter.otlphttp "sink" {
  client { endpoint = "http://127.0.0.1:%d" }
  encoding = "json"
  retry_on_failure { enabled = false }
}
''' % (json.dumps(str(MODULE)), self.port, json.dumps(HOST), self.sink.server_port)
        if self.kind == 'runner':
            content = content.replace('codex.alloy', 'runner.alloy').replace('codex.baton_codex_ingest', 'codex.baton_runner_ingest')
            content = content.replace('  metrics_output = [otelcol.exporter.otlphttp.sink.input]\n', '')
        if self.kind in ('claude', 'grok'):
            content = content.replace('codex.alloy', f'{self.kind}.alloy').replace(
                'codex.baton_codex_ingest', f'codex.baton_{self.kind}_ingest')
            content = content.replace('  logs_output = [otelcol.exporter.otlphttp.sink.input]\n', '')
            content = content.replace('  traces_output = [otelcol.exporter.otlphttp.sink.input]\n', '')
        if self.kind == 'grok':
            content = content.replace(
                '  metrics_output = [otelcol.exporter.otlphttp.sink.input]\n',
                '  metrics_output = [otelcol.exporter.prometheus.native.input]\n',
            )
            # The production path is the prometheus exporter plus remote write, not the OTLP sink.
            content = content.replace(
                f'''otelcol.exporter.otlphttp "sink" {{
  client {{ endpoint = "http://127.0.0.1:{self.sink.server_port}" }}
  encoding = "json"
  retry_on_failure {{ enabled = false }}
}}''',
                f'''otelcol.exporter.prometheus "native" {{
  include_scope_labels = false
  include_target_info = false
  resource_to_telemetry_conversion = true
  forward_to = [prometheus.remote_write.sink.receiver]
}}
prometheus.remote_write "sink" {{
  endpoint {{
    url = "http://127.0.0.1:{self.sink.server_port}/api/v1/write"
    queue_config {{
      batch_send_deadline = "50ms"
      min_shards = 1
      max_shards = 1
      capacity = 250000
    }}
  }}
}}''',
            )
        config.write_text(content)
        self.proc = subprocess.Popen([alloy_bin(), 'run', '--disable-reporting', '--stability.level=experimental',
                                      f'--server.http.listen-addr=127.0.0.1:{self.http_port}',
                                      f'--storage.path={self.tmp.name}/state', str(config)],
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.diagnostics = []
        self.reader = threading.Thread(target=lambda: self.diagnostics.extend(self.proc.stdout), daemon=True)
        self.reader.start()
        for _ in range(100):
            if self.proc.poll() is not None:
                self.__exit__(None, None, None)
                raise RuntimeError('Alloy failed to start: ' + ''.join(self.diagnostics)[-4000:])
            try:
                with socket.create_connection(('127.0.0.1', self.port), timeout=0.1): break
            except OSError: time.sleep(0.1)
        else:
            self.__exit__(None, None, None)
            raise RuntimeError('Alloy receiver did not start')
        return self

    def send(self, signal, payload):
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}/v1/{signal}',
                                     json.dumps(payload).encode(), {'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                result = json.loads(response.read() or '{}')
                if result.get('partialSuccess', {}).get('rejectedLogRecords', 0):
                    raise AssertionError('unexpected rejected records')
        except urllib.error.HTTPError as error:
            message = error.read().decode()
            error.close()
            raise AssertionError(message + ''.join(self.diagnostics)[-2500:]) from None

    def wait(self, predicate):
        for _ in range(100):
            if predicate(): return
            time.sleep(0.1)
        raise AssertionError('Alloy output not received')

    def __exit__(self, *_args):
        if getattr(self, 'proc', None):
            self.proc.terminate()
            try: self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired: self.proc.kill(); self.proc.wait()
            self.reader.join(timeout=2)
            self.proc.stdout.close()
        self.sink.shutdown()
        self.sink.server_close()
        self.tmp.cleanup()


def resource():
    return {'attributes': [av('service.name', MARKER), av('user.email', MARKER), av('baton.run_id', RUN),
                           av('baton.role', 'review'), av('baton.stage', 'review'), av('baton.issue', '142'), av('baton.pr', '168'),
                           {'key': 'unknown', 'value': {'kvlistValue': {'values': [av('nested', MARKER)]}}}]}


def scope():
    return {'name': MARKER, 'version': MARKER, 'attributes': [av('private', MARKER)]}


def metric_payload(value, start, end):
    point = {'startTimeUnixNano': str(start), 'timeUnixNano': str(end), 'count': '1', 'sum': value,
             'bucketCounts': ['1'], 'explicitBounds': [],
             'attributes': [av('token_type', 'input'), av('model', 'gpt-6.1-sol'),
                            av('baton.run_id', RUN), av('prompt', MARKER)],
             'exemplars': [{'filteredAttributes': [av('output', MARKER)], 'timeUnixNano': str(end), 'asDouble': value}]}
    return {'resourceMetrics': [{'resource': resource(), 'scopeMetrics': [{'scope': scope(), 'metrics': [
        {'name': 'codex.turn.token_usage', 'description': MARKER, 'unit': MARKER,
         'histogram': {'aggregationTemporality': 1, 'dataPoints': [point]}},
        {'name': MARKER, 'gauge': {'dataPoints': [{'asInt': '1', 'timeUnixNano': str(end)}]}}
    ]}]}]}


def claude_payload(value, start, end, model='claude-opus-5-5'):
    def point(extra):
        return {'startTimeUnixNano': str(start), 'timeUnixNano': str(end), 'asDouble': value,
                'attributes': [av('model', model), av('session.id', MARKER), av('user.email', MARKER),
                               av('organization.id', MARKER), av('user.account_uuid', MARKER),
                               av('terminal.type', MARKER), av('baton.run_id', RUN)] + extra}
    def total(name, extra):
        return {'name': name, 'description': MARKER, 'unit': MARKER,
                'sum': {'aggregationTemporality': 1, 'isMonotonic': True, 'dataPoints': [point(extra)]}}
    return {'resourceMetrics': [{'resource': resource(), 'scopeMetrics': [{'scope': scope(), 'metrics': [
        total('claude_code.token.usage', [av('type', 'cacheRead'), av('query_source', 'main')]),
        total('claude_code.cost.usage', [av('query_source', MARKER)]),
        total('claude_code.user_prompt.private', [av('type', 'input')]),
    ]}]}]}


class ClaudeMetricsTest(RequiresAlloy, unittest.TestCase):
    def test_only_bounded_claude_metrics_leave_the_host(self):
        with AlloyHarness('claude') as h:
            stamp = time.time_ns()
            h.send('metrics', claude_payload(100, stamp-2000000, stamp-1000000))
            h.send('metrics', claude_payload(200, stamp-1000000, stamp))
            h.send('metrics', claude_payload(7, stamp-1000000, stamp, model=MARKER))
            h.wait(lambda: len(h.received) >= 3)
            self.assertFalse(h.errors)
            serialized = json.dumps(h.received)
            self.assertNotIn(MARKER, serialized)
            self.assertNotIn(RUN, serialized)
            self.assertNotIn('claude_code.user_prompt', serialized)
            metrics = [m for _, p in h.received for r in p['resourceMetrics'] for s in r['scopeMetrics'] for m in s['metrics']]
            tokens = [m['sum'] for m in metrics if m['name'] == 'claude_code.token.usage']
            self.assertEqual([x['aggregationTemporality'] for x in tokens], [2, 2, 2])
            opus = [x['dataPoints'][0] for x in tokens if 'claude-opus-5-5' in json.dumps(x)]
            # Export requests may arrive out of order; cumulative values follow sample time.
            opus.sort(key=lambda p: int(p['timeUnixNano']))
            self.assertEqual([p['asDouble'] for p in opus], [100, 300])
            self.assertEqual(sorted(a['key'] for a in opus[0]['attributes']), ['model', 'query_source', 'type'])
            resource_attrs = {a['key']: a['value']['stringValue'] for a in h.received[0][1]['resourceMetrics'][0]['resource']['attributes']}
            self.assertEqual(resource_attrs, {'service.name': 'claude-code', 'host.name': HOST, 'agent': 'claude'})


class AlloyIntegrationTest(RequiresAlloy, unittest.TestCase):
    def test_invalid_allowlisted_values_are_removed(self):
        with AlloyHarness() as h:
            # A key allowlist alone would leak these malicious allowed-key values.
            attrs = [av('event.name', 'codex.tool_result'), av('tool_name', MARKER),
                     av('model', MARKER), av('duration_ms', MARKER), av('baton.issue', MARKER),
                     {'key': 'baton.run_id', 'value': {'arrayValue': {'values': [{'stringValue': MARKER}]}}}]
            h.send('logs', {'resourceLogs': [{'resource': resource(), 'scopeLogs': [{
                'scope': scope(), 'logRecords': [{'attributes': attrs, 'body': {'stringValue': MARKER}}]
            }]}]})
            h.wait(lambda: bool(h.received))
            self.assertNotIn(MARKER, json.dumps(h.received))
            self.assertNotIn(MARKER, ''.join(h.diagnostics))
            self.assertIn('codex.tool_result', json.dumps(h.received))
            self.assertIn(json.dumps(av('baton.issue', 142)), json.dumps(h.received))
            self.assertIn(json.dumps(av('baton.pr', 168)), json.dumps(h.received))

    def test_runner_keeps_known_agent_labels_in_both_pipelines(self):
        from test_tasks import export_rows, run_record
        records = [dict(run_record(f'aaaaaaaa-0000-4000-8000-00000000002{i}'), agent=agent)
                   for i, agent in enumerate(('grok', 'grok', 'gemini'))]
        with AlloyHarness('runner') as h:
            for rows in export_rows(h, records).values():
                self.assertEqual({r['run_id']: rows[r['run_id']].get('agent') for r in records},
                                 {r['run_id']: r['agent'] if r['agent'] != 'gemini' else None for r in records})

    def test_runner_keeps_merged_by_owner_only(self):
        with AlloyHarness('runner') as h:
            stamp = time.time_ns()
            def attrs(value):
                return [av('event_kind', 'merged'), av('task_status', 'merged'), av('merged_by', value)]
            records = [{'timeUnixNano': str(stamp), 'body': {'stringValue': 'baton.task_event'}, 'attributes': attrs(v)}
                       for v in ('owner', MARKER)]
            h.send('logs', {'resourceLogs': [{'resource': resource(), 'scopeLogs': [{'scope': scope(), 'logRecords': records}]}]})
            spans = [{'traceId': TRACE, 'spanId': span_id, 'name': 'baton.run', 'kind': 1,
                      'startTimeUnixNano': str(stamp), 'endTimeUnixNano': str(stamp + 1000), 'attributes': attrs(v)}
                     for span_id, v in (('1234567890abcdef', 'owner'), ('abcdef1234567890', MARKER))]
            h.send('traces', {'resourceSpans': [{'resource': resource(), 'scopeSpans': [{'scope': scope(), 'spans': spans}]}]})
            h.wait(lambda: {path for path, _ in h.received} >= {'/v1/logs', '/v1/traces'})
            serialized = json.dumps(h.received)
            self.assertNotIn(MARKER, serialized)
            logs = [r['attributes'] for path, p in h.received if path == '/v1/logs'
                    for rl in p['resourceLogs'] for sl in rl['scopeLogs'] for r in sl['logRecords']]
            spans = [s['attributes'] for path, p in h.received if path == '/v1/traces'
                     for rs in p['resourceSpans'] for ss in rs['scopeSpans'] for s in ss['spans']]
            for rows in (logs, spans):
                self.assertEqual(sorted(any(a == av('merged_by', 'owner') for a in row) for row in rows), [False, True])
                self.assertTrue(all(any(a['key'] == 'event_kind' for a in row) for row in rows))

    def test_real_filter_and_delta_accumulation(self):
        with AlloyHarness() as h:
            stamp = time.time_ns()
            attrs = [av('event.name', 'codex.tool_result'), av('tool_name', 'exec_command'),
                     av('duration_ms', 123), av('model', 'gpt-6.1-sol'), av('success', True),
                     av('arguments', MARKER), av('output', MARKER), av('error', MARKER),
                     av('unknown', MARKER), av('input_token_count', MARKER)]
            record = {'timeUnixNano': str(stamp), 'body': {'kvlistValue': {'values': [av('body', MARKER)]}},
                      'severityText': MARKER, 'eventName': MARKER, 'traceId': TRACE,
                      'spanId': '1234567890abcdef', 'attributes': attrs}
            h.send('logs', {'resourceLogs': [{'resource': resource(), 'scopeLogs': [{'scope': scope(), 'logRecords': [record]}]}]})
            span = {'traceId': TRACE, 'spanId': '1234567890abcdef', 'parentSpanId': 'abcdef1234567890',
                    'traceState': MARKER, 'name': MARKER, 'kind': 1, 'startTimeUnixNano': str(stamp),
                    'endTimeUnixNano': str(stamp+1000000), 'attributes': attrs,
                    'status': {'code': 2, 'message': MARKER},
                    'events': [{'name': MARKER, 'timeUnixNano': str(stamp), 'attributes': attrs}],
                    'links': [{'traceId': TRACE, 'spanId': 'abcdef1234567890', 'traceState': MARKER, 'attributes': attrs}]}
            h.send('traces', {'resourceSpans': [{'resource': resource(), 'scopeSpans': [{'scope': scope(), 'spans': [span]}]}]})
            h.send('metrics', metric_payload(100, stamp-2000000, stamp-1000000))
            h.send('metrics', metric_payload(200, stamp-1000000, stamp))
            h.wait(lambda: len(h.received) >= 4)
            self.assertFalse(h.errors)
            serialized = json.dumps(h.received)
            self.assertNotIn(MARKER, serialized)
            self.assertNotIn(MARKER, ''.join(h.diagnostics))
            self.assertIn(RUN, serialized)  # run drilldown retained for logs/traces
            for path, payload in h.received:
                if path == '/v1/metrics':
                    self.assertNotIn(RUN, json.dumps(payload))
            logs = [p for path, p in h.received if path == '/v1/logs'][0]
            log = logs['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0]
            self.assertEqual(log['body']['stringValue'], 'codex.tool_result')
            log_host = {a['key']: a['value'] for a in logs['resourceLogs'][0]['resource']['attributes']}['host.name']
            self.assertEqual(log_host, {'stringValue': HOST})
            self.assertEqual(log['traceId'], TRACE)
            self.assertIn('duration_ms', json.dumps(log))
            spans = [p for path, p in h.received if path == '/v1/traces'][0]
            clean = spans['resourceSpans'][0]['scopeSpans'][0]['spans'][0]
            self.assertEqual(clean['parentSpanId'], 'abcdef1234567890')
            self.assertFalse(clean.get('links'))
            histograms = [metric['histogram'] for path,p in h.received if path=='/v1/metrics'
                          for r in p['resourceMetrics'] for s in r['scopeMetrics'] for metric in s['metrics']]
            self.assertEqual([x['aggregationTemporality'] for x in histograms], [2, 2])
            histograms.sort(key=lambda x: int(x['dataPoints'][0]['timeUnixNano']))
            self.assertEqual([x['dataPoints'][0]['sum'] for x in histograms], [100, 300])


def grok_request(metrics, resource_attrs=None):
    attrs = [av('service.name', MARKER), av('user.email', MARKER), av('user.id', MARKER), av('session.id', MARKER)]
    if resource_attrs:
        attrs.extend(resource_attrs)
    return {'resourceMetrics': [{'resource': {'attributes': attrs},
                                 'scopeMetrics': [{'scope': scope(), 'metrics': metrics}]}]}


def grok_point(value, start, end, *, typ='input', model='grok-4.7', session='sess-a'):
    attrs = [av('type', typ), av('model', model), av('user.email', MARKER), av('user.id', MARKER),
             av('organization.id', MARKER), av('team.id', MARKER), av('deployment.id', MARKER), av('account', MARKER)]
    if session is not None:
        attrs.insert(0, av('session.id', session))
    return {'startTimeUnixNano': str(start), 'timeUnixNano': str(end), 'asInt': str(int(value)),
            'attributes': attrs,
            'exemplars': [{'filteredAttributes': [av('leak', MARKER)], 'timeUnixNano': str(end), 'asDouble': value}]}


def grok_sum(points, *, name='grok_code.token.usage', temporality=1, monotonic=True):
    return {'name': name, 'description': MARKER, 'unit': MARKER,
            'sum': {'aggregationTemporality': temporality, 'isMonotonic': monotonic, 'dataPoints': points}}


def grok_outputs(received):
    found = [sample for item in received if isinstance(item, dict) for sample in item.get('samples', [])]
    found.sort(key=lambda sample: sample['timestamp'] or 0)
    return found


def grok_series(received, model, typ):
    return [sample['value'] for sample in grok_outputs(received)
            if sample['labels'].get('model') == model and sample['labels'].get('type') == typ]


def grok_observe(h, points, model, typ, value, label, **kw):
    resource_attrs = kw.pop('resource_attrs', None)
    before = len(grok_series(h.received, model, typ))
    h.send('metrics', grok_request([grok_sum(points, **kw)], resource_attrs))
    try:
        h.wait(lambda: len(grok_series(h.received, model, typ)) > before
               and grok_series(h.received, model, typ)[-1] == value)
    except AssertionError:
        raise AssertionError(f'{label}: {grok_series(h.received, model, typ)} '
                             + ''.join(h.diagnostics)[-1500:]) from None


def grok_holds(h, model, typ, count, label, seconds=2):
    """A dropped point must stay absent for longer than a remote-write batch."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        seen = grok_series(h.received, model, typ)
        if len(seen) != count:
            raise AssertionError(f'{label}: {seen} ' + ''.join(h.diagnostics)[-1500:])
        time.sleep(0.05)


class GrokConfigTest(unittest.TestCase):
    def test_grok_metrics_join_the_prometheus_remote_write(self):
        text = (Path(__file__).resolve().parents[2] / 'telemetry/config.alloy').read_text()
        self.assertIn('filename = file.path_join(module_path, "grok.alloy")', text)
        start = text.index('grok.baton_grok_ingest "agent"')
        block = text[start:text.index('\n}', start) + 2]
        self.assertIn('listen_address = "127.0.0.1:4321"', block)
        self.assertIn('metrics_output = [otelcol.exporter.prometheus.native.input]', block)
        self.assertNotIn('logs_output', block)
        self.assertNotIn('traces_output', block)


class GrokMetricsTest(RequiresAlloy, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            snappy_library()
        except OSError as exc:
            if os.environ.get('CI'):
                raise AssertionError('libsnappy required for Grok remote-write tests in CI') from exc
            raise unittest.SkipTest('libsnappy required for Grok remote-write tests') from exc

    def test_independent_producers_combine_without_leaking_identity(self):
        with AlloyHarness('grok') as h:
            now, clock = time.time_ns(), time.time_ns()

            def nxt():
                nonlocal clock
                clock += 1_000_000
                return clock

            def observe(points, model, typ, value, label, **kw):
                grok_observe(h, points, model, typ, value, label, **kw)

            recent = now
            observe([grok_point(100, recent, nxt(), session='sess-a')],
                    'grok-4.7', 'input', 100, 'first delta producer')
            observe([grok_point(40, recent, nxt(), session='sess-b')],
                    'grok-4.7', 'input', 140, 'interleaved producer')
            observe([grok_point(50, recent, nxt(), session='sess-a')],
                    'grok-4.7', 'input', 190, 'first producer increment')
            observe([grok_point(30, recent, nxt(), session='sess-b')],
                    'grok-4.7', 'input', 220, 'second producer increment')
            observe([grok_point(20, recent, nxt(), session='sess-c')],
                    'grok-4.7', 'input', 240, 'successive run')
            observe([grok_point(7, recent, nxt(), session=None)],
                    'grok-4.7', 'input', 247, 'delta without identity')
            observe([grok_point(11, recent, nxt(), session=None)],
                    'grok-4.7', 'input', 258, 'resource identity is stripped',
                    resource_attrs=[av('service.instance.id', 'inst-9')])

            before = len(grok_outputs(h.received))
            held = len(grok_series(h.received, 'grok-4.7', 'input'))
            rejected = [
                grok_sum([grok_point(999, recent, nxt(), model=MARKER)]),
                grok_sum([grok_point(999, recent, nxt(), model='grok-CustomerAccount123')]),
                grok_sum([grok_point(999, recent, nxt(), typ='prompt')]),
                grok_sum([grok_point(999, recent, nxt())], monotonic=False),
                grok_sum([grok_point(999, recent, nxt())], temporality=0),
                grok_sum([grok_point(999, recent, nxt())], temporality=2),
                grok_sum([grok_point(1000, recent, nxt(), session=None)], temporality=2),
                grok_sum([grok_point(999, recent, nxt())], name='grok_code.cost.usage'),
                {'name': 'grok_code.token.usage', 'description': MARKER, 'gauge': {'dataPoints': [{
                    'asDouble': 999, 'timeUnixNano': str(nxt()),
                    'attributes': [av('type', 'input'), av('model', 'grok-4.7'), av('session.id', 'sess-z')]}]}},
                {'name': 'grok_code.token.usage', 'histogram': {'aggregationTemporality': 1, 'dataPoints': [{
                    'startTimeUnixNano': str(recent), 'timeUnixNano': str(nxt()), 'count': '1', 'sum': 999,
                    'bucketCounts': ['1'], 'explicitBounds': [],
                    'attributes': [av('type', 'input'), av('model', 'grok-4.7'), av('session.id', 'sess-z')]}]}},
            ]
            h.send('metrics', grok_request(rejected))
            grok_holds(h, 'grok-4.7', 'input', held, 'unsupported kinds, labels and cumulative samples are dropped')
            self.assertEqual(len(grok_outputs(h.received)), before)
            observe([grok_point(1, recent, nxt(), session='')],
                    'grok-4.7', 'input', 259, 'later delta with empty identity still counts')
            observe([grok_point(9, recent, nxt(), model='grok-4.6-build', session='sess-m')],
                    'grok-4.6-build', 'input', 9, 'another model is its own counter')
            self.assertEqual(grok_series(h.received, 'grok-4.7', 'input')[-1], 259)
            observe([grok_point(4, recent, nxt(), typ='cache_creation', session=None)],
                    'grok-4.7', 'cache_creation', 4, 'cache_creation stays a separate category')
            observe([grok_point(8, recent, nxt(), typ='output', session=None)],
                    'grok-4.7', 'output', 8, 'output')
            observe([grok_point(5, recent, nxt(), typ='reasoning', session=None)],
                    'grok-4.7', 'reasoning', 5, 'reasoning is not added to output')

            blob = b''.join(h.payloads)
            self.assertNotIn(MARKER.encode(), blob)
            self.assertNotIn(b'sess-a', blob)
            self.assertNotIn(b'inst-9', blob)
            self.assertNotIn(b'grok-CustomerAccount123', blob)
            self.assertFalse(h.errors)
            self.assertTrue(grok_outputs(h.received))
            for sample in grok_outputs(h.received):
                labels = sample['labels']
                self.assertEqual(labels.get('__name__'), 'grok_code_token_usage_total')
                self.assertEqual(sorted(key for key in labels if key != '__name__'),
                                 ['agent', 'host_name', 'job', 'model', 'service_name', 'type'])
                self.assertEqual(labels['job'], 'grok-cli', labels)
                self.assertEqual(labels['service_name'], 'grok-cli')
                self.assertEqual(labels['host_name'], HOST)
                self.assertEqual(labels['agent'], 'grok')

    def test_overlapping_equal_and_delayed_timestamps_keep_every_increment(self):
        with AlloyHarness('grok') as h:
            now = time.time_ns()
            grok_observe(h, [
                grok_point(10, now, now + 5_000_000, session='ov-a'),
                grok_point(20, now, now + 1_000_000, session='ov-b'),
            ], 'grok-4.7', 'input', 30, 'out-of-order timelines in one batch')
            grok_observe(h, [
                grok_point(4, now, now + 8_000_000, session='eq-a'),
                grok_point(6, now, now + 8_000_000, session='eq-b'),
            ], 'grok-4.7', 'input', 40, 'equal timestamps')
            grok_observe(h, [
                grok_point(5, now, now + 100_000, session='ov-a'),
                grok_point(5, now, now + 200_000, session='ov-b'),
            ], 'grok-4.7', 'input', 50, 'delayed increments older than each producer already saw')
            grok_observe(h, [
                grok_point(7, now, now + 50_000, session='late'),
            ], 'grok-4.7', 'input', 57, 'delayed export older than the aggregate')

    def test_concurrent_exports_share_one_counter(self):
        with AlloyHarness('grok') as h:
            now = time.time_ns()
            def send(i):
                point = grok_point(1, now, now + 1, session=f'concurrent-{i}')
                payload = grok_request([grok_sum([point])], [av('service.instance.id', f'instance-{i}')])
                resource = payload['resourceMetrics'][0]
                resource['schemaUrl'] = f'https://example.invalid/{MARKER}/{i}'
                resource['resource']['droppedAttributesCount'] = i
                scope_metrics = resource['scopeMetrics'][0]
                scope_metrics['schemaUrl'] = f'https://example.invalid/{MARKER}/scope/{i}'
                scope_metrics['scope']['droppedAttributesCount'] = i
                h.send('metrics', payload)
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(send, range(40)))
            h.wait(lambda: grok_series(h.received, 'grok-4.7', 'input')[-1:] == [40])
            self.assertNotIn(MARKER.encode(), b''.join(h.payloads))

    def test_many_producers_share_the_ten_reviewed_series(self):
        with AlloyHarness('grok') as h:
            now = time.time_ns()
            points = [grok_point(1, now, now + i + 1, session=f'producer-{i}') for i in range(1002)]
            grok_observe(h, points, 'grok-4.7', 'input', 1002, 'many producers share one counter')
            models = ('grok-4.7', 'grok-4.6-build')
            types = ('input', 'output', 'cache_read', 'reasoning', 'cache_creation')
            for model in models:
                for typ in types:
                    prior = 1002 if (model, typ) == ('grok-4.7', 'input') else 0
                    grok_observe(h, [grok_point(1, now, now + 2000, model=model, typ=typ)],
                                 model, typ, prior + 1, 'all reviewed model/type pairs fit the cap')
            series = {(sample['labels']['model'], sample['labels']['type']) for sample in grok_outputs(h.received)}
            self.assertEqual(series, {(model, typ) for model in models for typ in types})
            self.assertNotIn(b'producer-1001', b''.join(h.payloads))

    def test_metadata_changes_do_not_reset_and_repeated_deltas_count(self):
        with AlloyHarness('grok') as h:
            now = time.time_ns()
            grok_observe(h, [grok_point(100, now, now + 1_000_000, session='meta')],
                         'grok-4.7', 'input', 100, 'first increment')
            point = grok_point(80, now, now + 2_000_000, session='meta')
            point['attributes'].append(av('trace.id', MARKER))
            metric = grok_sum([point])
            metric['description'] = 'changed-description'
            metric['unit'] = 'tokens'
            before = len(grok_series(h.received, 'grok-4.7', 'input'))
            h.send('metrics', grok_request([metric], [av('service.version', MARKER)]))
            h.wait(lambda: len(grok_series(h.received, 'grok-4.7', 'input')) > before)
            self.assertEqual(grok_series(h.received, 'grok-4.7', 'input')[-1], 180,
                             'extra metadata must not start a new baseline')
            grok_observe(h, [grok_point(3, now, now + 3_000_000, session=None)],
                         'grok-4.7', 'input', 183, 'first repeated delta', temporality=1)
            grok_observe(h, [grok_point(3, now, now + 4_000_000, session=None)],
                         'grok-4.7', 'input', 186, 'second repeated delta', temporality=1)
            held = len(grok_series(h.received, 'grok-4.7', 'input'))
            h.send('metrics', grok_request([grok_sum([
                grok_point(9, now, now + 5_000_000, session='meta', model='grok-CustomerAccount123')])]))
            grok_holds(h, 'grok-4.7', 'input', held, 'a syntactically shaped unknown model is dropped')
            self.assertFalse(any(sample['labels'].get('model') == 'grok-CustomerAccount123'
                                 for sample in grok_outputs(h.received)))
            self.assertNotIn(MARKER.encode(), b''.join(h.payloads))


if __name__ == '__main__': unittest.main()
