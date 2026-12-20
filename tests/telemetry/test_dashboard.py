"""Check how Grafana wires vendor discovery and display labels."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest


DASHBOARD = Path(__file__).resolve().parents[2] / 'telemetry/grafana/dashboard.json'


def test_dashboard_names_no_cursor():
    assert 'cursor' not in DASHBOARD.read_text().lower()


def test_dashboard_discovers_vendors_by_host():
    dashboard = json.loads(DASHBOARD.read_text())
    agent = next(variable for variable in dashboard['templating']['list'] if variable['name'] == 'agent')
    assert agent['type'] == 'query'
    assert agent['query']['query'] == 'label_values(baton_vendor_info{hostname="$host"}, agent)'
    assert agent['includeAll'] and agent['allValue'] == '.*'

    panels = {panel['title']: panel for panel in dashboard['panels']}
    timeline = panels['Agent activity']
    executions = panels['Current executions']
    for panel in (timeline, executions):
        expression = panel['targets'][0]['expr']
        assert 'baton_vendor_info{hostname="$host"}' in expression
        assert 'group_left(display_name)' in expression
        assert '${agent' not in expression

    assert timeline['targets'][0]['legendFormat'] == '{{display_name}}'
    join, organize = executions['transformations']
    assert join['options']['byField'] == 'agent'
    assert organize['options']['renameByName']['display_name'] == 'Agent'


def _top_level_panels():
    return {p['title']: p for p in json.loads(DASHBOARD.read_text())['panels']}


def test_dashboard_busy_fraction_and_quota_follow_at_a_glance():
    panels = _top_level_panels()
    assert panels['Activity & quota']['gridPos']['y'] == 4
    previous = panels['Activity & quota']['gridPos']
    for title in ('Agent busy fraction', 'Quota balances by provider'):
        grid = panels[title]['gridPos']
        assert grid['y'] == previous['y'] + previous['h'], title
        previous = grid
    rate_y = previous['y'] + previous['h']
    assert rate_y == 20
    for title, x in (('Token rate by vendor', 0), ('Token rate by type', 12)):
        grid = panels[title]['gridPos']
        assert (grid['x'], grid['y'], grid['w'], grid['h']) == (x, rate_y, 12, 8), title
    agent_activity = panels['Agent activity']['gridPos']
    assert agent_activity['y'] == rate_y + 8
    assert agent_activity['y'] + agent_activity['h'] == 36
    assert 'timeline above' not in panels['Agent busy fraction']['description']
    assert 'busy fraction below' not in panels['Agent activity']['description']


def test_dashboard_top_level_panels_do_not_overlap():
    rectangles = [(p['title'], p['gridPos']) for p in _top_level_panels().values()]
    for index, (title, a) in enumerate(rectangles):
        for other, b in rectangles[index + 1:]:
            apart = (
                a['x'] + a['w'] <= b['x'] or b['x'] + b['w'] <= a['x']
                or a['y'] + a['h'] <= b['y'] or b['y'] + b['h'] <= a['y']
            )
            assert apart, f'{title} overlaps {other}'


def _token_rate_panel(title, legend):
    panel = _top_level_panels()[title]
    assert panel['type'] == 'timeseries'
    assert panel['interval'] == '1m'
    assert panel['fieldConfig']['defaults']['custom']['lineInterpolation'] == 'stepAfter'
    (target,) = panel['targets']
    assert target['legendFormat'] == legend
    assert '* 60' in target['expr']
    return panel, target['expr']


_RATE = '[$__rate_interval]'


def _native_piece(by, selector, typ):
    return (f'sum by ({by}) (rate(grok_code_token_usage_total{{{selector},type="{typ}"}}{_RATE}))')


def _native_consumption(by, selector):
    """(input - cache_read) + output, and empty when both input and output are absent."""
    incoming, outgoing, cached = (_native_piece(by, selector, typ) for typ in ('input', 'output', 'cache_read'))
    anchor = f'({incoming} or on({by}) {outgoing})'
    return (f'(({incoming} or on({by}) {outgoing} * 0) + ({outgoing} or on({by}) {incoming} * 0)'
            f' - ({cached} or on({by}) {anchor} * 0))')


def vendor_rate_expr():
    grok = 'host_name="$host",agent="grok"'
    ledger = (
        'sum by (agent) (rate(baton_tokens_total{hostname="$host",agent!="grok",type!="cache_read"}'
        + _RATE + ') unless rate(baton_tokens_total{hostname="$host",agent="codex",type="reasoning"}'
        + _RATE + '))'
    )
    native = _native_consumption('agent', grok)
    present = f'({_native_piece("agent", grok, "input")} or on(agent) {_native_piece("agent", grok, "output")})'
    joined = (
        f'({ledger} or on(agent) {native}) * 60 * on(agent) group_left(display_name) '
        '(max by (agent, display_name) (baton_vendor_info{hostname="$host"}) or on() '
        'max by (agent, display_name) (last_over_time(baton_vendor_info{hostname="$host"}[5m])))'
    )
    missing = (
        'label_replace((max by (agent, display_name) (baton_vendor_info{hostname="$host",agent="grok"}) '
        f'unless on(agent) {present}) * 0 + (0/0), "display_name", "$1 native unavailable", '
        '"display_name", "(.*)")'
    )
    return f'{joined} or {missing}'


def type_rate_expr():
    ledger = (
        'sum by (type) (rate(baton_tokens_total{hostname="$host",agent=~"${agent:regex}",agent!="grok"}'
        f'{_RATE}))'
    )
    native = (
        'sum by (type) (rate(grok_code_token_usage_total{host_name="$host",agent="grok",'
        f'agent=~"${{agent:regex}}"}}{_RATE}))'
    )
    combined = f'(({ledger} or on(type) {native} * 0) + ({native} or on(type) {ledger} * 0))'
    # The vendor chart treats Grok as present when input or output exists. Reasoning-only
    # or cache-read-only samples are not enough for either live panel.
    present = (
        'count(rate(grok_code_token_usage_total{host_name="$host",agent="grok",'
        f'agent=~"${{agent:regex}}",type="input"}}{_RATE})) or '
        'count(rate(grok_code_token_usage_total{host_name="$host",agent="grok",'
        f'agent=~"${{agent:regex}}",type="output"}}{_RATE}))'
    )
    incomplete = (
        'count(baton_vendor_info{hostname="$host",agent="grok",agent=~"${agent:regex}"}) unless on() '
        f'({present})'
    )
    gate = f'((vector(1) unless on() ({incomplete})) or on() vector(0/0))'
    return f'{combined} * on() group_left() {gate} * 60'


def test_dashboard_token_rate_by_vendor_counts_tokens_and_joins_display_names():
    panel, expression = _token_rate_panel('Token rate by vendor', '{{display_name}}')
    assert expression == vendor_rate_expr()
    for phrase in ('Codex', 'reasoning', 'cache reads', 'reconciliation', 'Agent or Role',
                   'native unavailable', 'ledger'):
        assert phrase in panel['description']
    assert 'agent!="grok"' in expression
    assert expression.count('type="reasoning"') == 1
    assert 'type="cache_creation"' not in expression
    assert 'baton_vendor_info{hostname="$host"}' in expression
    assert 'group_left(display_name)' in expression
    assert '${agent' not in expression
    assert '${role' not in expression


def test_dashboard_token_rate_by_type_follows_agent_filter_with_cache_read_on_right_axis():
    panel, expression = _token_rate_panel('Token rate by type', '{{type}}')
    assert expression == type_rate_expr()
    assert 'reasoning is already included in output' in panel['description']
    assert 'input and output are both missing' in panel['description']
    assert 'agent!="grok"' in expression and 'grok_code_token_usage_total' in expression
    assert 'vector(0/0)' in expression and '${agent:regex}' in expression
    (override,) = [
        override for override in panel['fieldConfig']['overrides']
        if override['matcher'] == {'id': 'byName', 'options': 'cache_read'}
    ]
    assert {'id': 'custom.axisPlacement', 'value': 'right'} in override['properties']


def test_dashboard_reflows_native_and_investigation_panels():
    panels = _top_level_panels()
    assert panels.keys().isdisjoint({
        'Input and cache token rate', 'Output and reasoning token rate', 'Claude token rate by type',
    })
    expected = [
        ('Codex native telemetry · historical trends', 0, 112, 24, 1),
        ('Native metric semantics', 0, 113, 24, 3),
        ('Tool calls per second', 0, 116, 12, 7),
        ('Mean tool duration', 12, 116, 12, 7),
        ('Claude native telemetry · historical trends', 0, 123, 24, 1),
        ('Claude cost rate (API list price)', 0, 124, 24, 7),
        ('Grok native telemetry', 0, 131, 24, 1),
        ('Grok token rate by model', 0, 132, 24, 7),
        ('Grok token rate by type', 0, 139, 24, 7),
        ('Task outcomes and investigation', 0, 146, 24, 1),
        ('Task history · select a task to inspect events', 0, 147, 24, 10),
        ('Task events · reviews, CI and handoffs', 0, 157, 24, 10),
        ('Detailed logs in Loki Explore', 0, 167, 24, 3),
        ('Recent run traces', 0, 170, 24, 8),
        ('Coverage and interpretation', 0, 178, 24, 5),
        ('Vendor contribution · last 30 days (collect only)', 0, 183, 24, 1),
        ('How contribution is counted', 0, 184, 24, 4),
        ('Implementation by author vendor and model', 0, 188, 24, 8),
        ('Handoffs by author and reason', 0, 196, 24, 7),
        ('Reviews by reviewer vendor', 0, 203, 24, 6),
        ('Runs by vendor, role and model', 0, 209, 24, 9),
        ('GitHub rate limit remaining', 0, 218, 24, 8),
    ]
    for title, *position in expected:
        grid = panels[title]['gridPos']
        assert [grid[key] for key in ('x', 'y', 'w', 'h')] == position, title
    semantics = panels['Native metric semantics']['options']['content']
    for phrase in ('tool counters', 'duration histogram', 'API list prices', 'subscription',
                   'missing', 'idle', 'ignore the Role filter'):
        assert phrase in semantics
    assert 'token' not in semantics
    assert 'not yet connected' not in semantics


@pytest.mark.parametrize(('label', 'window', 'range_query'), [
    ('last hour', '1h', True), ('24h', '24h', False), ('7d', '7d', False),
])
def test_dashboard_token_stat_counts_live_usage(label, window, range_query):
    panel = _top_level_panels()[f'Tokens · {label}']
    (target,) = panel['targets']
    assert panel['type'] == 'stat'
    assert panel['datasource'] == target['datasource'] == {'type': 'prometheus', 'uid': '${prometheus}'}
    assert target['range'] is range_query
    assert target['instant'] is not range_query
    assert 'queryType' not in target
    selector = 'hostname="$host",agent=~"${agent:regex}"'
    assert target['expr'] == (
        f'(sum(increase(baton_tokens_total{{{selector},type!="cache_read"}}[{window}])'
        f' unless increase(baton_tokens_total{{{selector},agent="codex",type="reasoning"}}[{window}])))'
        ' or on() vector(0/0)'
    )
    defaults = panel['fieldConfig']['defaults']
    assert defaults['noValue'] == 'N/A'
    assert {
        'type': 'special',
        'options': {'match': 'nan', 'result': {'text': 'N/A'}},
    } in defaults['mappings']
    assert panel['options']['reduceOptions']['calcs'] == ['last']
    assert panel['options']['graphMode'] == ('area' if range_query else 'none')
    for phrase in ('Ledger totals for every vendor', 'Host and Agent', 'all roles', 'live usage',
                   'reconciliation', 'baseline reset', 'partially covered', 'backfilled',
                   'insufficient samples', 'N/A', 'zero'):
        assert phrase in panel['description']
    assert 'grok_code_token_usage' not in target['expr']
    if range_query:
        assert 'rolling one-hour total' in panel['description']


def test_dashboard_overview_explains_live_token_coverage():
    description = json.loads(DASHBOARD.read_text())['description']
    for phrase in ('Host and Agent', 'all roles', 'live usage', 'reconciliation',
                   'partially covered', 'baseline reset', 'backfilled', 'insufficient samples', 'N/A',
                   'ledger for every vendor'):
        assert phrase in description


def _grok_model_expr():
    selector = 'host_name="$host",agent="grok",agent=~"${agent:regex}"'
    return _native_consumption('model', selector) + ' * 60'


def _grok_type_expr():
    return ('sum by (type) (rate(grok_code_token_usage_total{host_name="$host",agent="grok",'
            'agent=~"${agent:regex}"}[$__rate_interval])) * 60')


def test_dashboard_grok_native_rates_follow_host_and_agent():
    panels = _top_level_panels()
    model, kind = panels['Grok token rate by model'], panels['Grok token rate by type']
    assert model['targets'][0]['expr'] == _grok_model_expr()
    assert kind['targets'][0]['expr'] == _grok_type_expr()
    assert model['targets'][0]['legendFormat'] == '{{model}}'
    assert kind['targets'][0]['legendFormat'] == '{{type}}'
    for panel in (model, kind):
        assert panel['fieldConfig']['defaults']['noValue'] == 'N/A'
        assert 'or vector(0)' not in panel['targets'][0]['expr']
        assert 'host_name="$host"' in panel['targets'][0]['expr']
        assert 'agent=~"${agent:regex}"' in panel['targets'][0]['expr']
    assert 'must not be summed' in kind['description']
    assert 'cache reads' in model['description']
    override = next(item for item in kind['fieldConfig']['overrides']
                    if item['matcher'] == {'id': 'byName', 'options': 'cache_read'})
    assert {'id': 'custom.axisPlacement', 'value': 'right'} in override['properties']
    historical = ('Implementation by author vendor and model', 'Runs by vendor, role and model',
                  'Reviews by reviewer vendor', 'Handoffs by author and reason')
    for title in historical:
        assert 'grok_code' not in json.dumps(panels[title])


def native_consumption(samples):
    """Tokens consumed from one native sample. None when neither input nor output was exported."""
    if 'input' not in samples and 'output' not in samples:
        return None
    return samples.get('input', 0) - samples.get('cache_read', 0) + samples.get('output', 0)


def live_vendor_rates(ledger, grok_native, *, grok_known):
    """Ledger consumption by agent, with Grok replaced by its native total when that exists."""
    rates = {agent: value for agent, value in ledger.items() if agent != 'grok'}
    if grok_native is not None:
        rates['grok'] = grok_native
    return rates, bool(grok_known and 'grok' not in rates)


def test_native_series_exclude_duplicate_consumption_and_overlapping_categories():
    overlapped = {'input': 100, 'cache_read': 40, 'cache_creation': 5, 'output': 10, 'reasoning': 8}
    assert native_consumption(overlapped) == 70
    assert native_consumption({'input': 100, 'output': 10, 'reasoning': 8}) == 110
    assert native_consumption({'output': 10, 'reasoning': 10}) == 10
    assert native_consumption({'cache_read': 40, 'reasoning': 8}) is None
    assert native_consumption({}) is None
    # Grok-only: the ledger value is not added to, or substituted for, the native total.
    rates, unavailable = live_vendor_rates({'grok': 999}, native_consumption(overlapped), grok_known=True)
    assert rates == {'grok': 70} and not unavailable
    # Mixed selection keeps other vendors' ledger totals and Grok's native total.
    rates, unavailable = live_vendor_rates({'claude': 12, 'grok': 999}, 70, grok_known=True)
    assert rates == {'claude': 12, 'grok': 70} and not unavailable
    # A non-Grok filter never invents a Grok series.
    rates, unavailable = live_vendor_rates({'codex': 5}, None, grok_known=False)
    assert rates == {'codex': 5} and not unavailable
    # Missing native samples stay unavailable rather than falling back to the Grok ledger.
    rates, unavailable = live_vendor_rates({'claude': 12, 'grok': 999}, None, grok_known=True)
    assert rates == {'claude': 12} and unavailable
    vendor = vendor_rate_expr()
    assert 'agent!="grok"' in vendor and 'type="input"' in vendor and 'type="cache_read"' in vendor
    assert 'type="reasoning"' in vendor and vendor.count('type="reasoning"') == 1
    kind = type_rate_expr()
    assert 'agent!="grok"' in kind and 'vector(0/0)' in kind
    assert kind.count('type="input"') == 1 and kind.count('type="output"') == 1


def _dashboard_expr(title):
    return _top_level_panels()[title]['targets'][0]['expr']


def _promql(expr, agent='.*'):
    """Grafana fills these when the dashboard runs. The rate window is five minutes here."""
    return expr.replace('$__rate_interval', '5m').replace('${agent:regex}', agent).replace('$host', 'testhost')


def _series(name, labels, values):
    body = ','.join(f'{key}="{value}"' for key, value in labels.items())
    return f"      - series: '{name}{{{body}}}'\n        values: '{values}'"


def _expect(expr, samples, eval_time='5m'):
    lines = ['      - expr: |', *[f'          {expr}']]
    lines.append(f'        eval_time: {eval_time}')
    if not samples:
        lines.append('        exp_samples: []')
        return '\n'.join(lines)
    lines.append('        exp_samples:')
    for labels, value in samples:
        lines.append(f"          - labels: '{labels}'")
        lines.append(f'            value: {value}')
    return '\n'.join(lines)


def _rule(series, checks):
    return '  - interval: 1m\n    input_series:\n' + '\n'.join(series) + '\n    promql_expr_test:\n' + '\n'.join(checks)


def _native(labels, token_type, values):
    return _series('grok_code_token_usage_total', {**labels, 'type': token_type}, values)


def _ledger(agent, token_type, values):
    return _series(
        'baton_tokens_total', {'hostname': 'testhost', 'agent': agent, 'type': token_type}, values,
    )


def _vendor_info(*agents, span):
    """Vendor discovery rows. Every rule reads the same metric, so build it here."""
    names = {'grok': 'Grok', 'claude': 'Claude'}
    return [
        _series(
            'baton_vendor_info',
            {'hostname': 'testhost', 'agent': agent, 'display_name': names[agent]},
            span,
        )
        for agent in agents
    ]


def test_dashboard_expressions_evaluate_representative_series():
    """Prometheus evaluates the dashboard text. The Python helpers are not the oracle."""
    promtool = shutil.which('promtool')
    if not promtool:
        if os.environ.get('CI'):
            pytest.fail('promtool is required to evaluate the dashboard expressions in CI')
        pytest.skip('promtool is required to evaluate the dashboard expressions')
    vendor = _promql(_dashboard_expr('Token rate by vendor'))
    kind = _promql(_dashboard_expr('Token rate by type'))
    assert _dashboard_expr('Token rate by vendor') == vendor_rate_expr()
    assert _dashboard_expr('Token rate by type') == type_rate_expr()
    native = {'host_name': 'testhost', 'agent': 'grok', 'model': 'grok-4.7'}
    # One token per second, so rate()*60 is 60 tokens per minute.
    step = '0+60x10'
    fresh = '1+0x10'
    rules = [
        _rule([
            _native(native, 'input', step),
            _native(native, 'output', step),
            _native(native, 'cache_read', step),
            _native(native, 'reasoning', step),
            _native(native, 'cache_creation', step),
            _ledger('grok', 'input', '0+600x10'),
            _ledger('claude', 'input', step),
            *_vendor_info('grok', 'claude', span=fresh),
        ], [
            _expect(vendor, [
                ('{agent="claude",display_name="Claude"}', 60),
                ('{agent="grok",display_name="Grok"}', 60),
            ]),
            _expect(kind, [
                ('{type="cache_creation"}', 60),
                ('{type="cache_read"}', 60),
                ('{type="input"}', 120),
                ('{type="output"}', 60),
                ('{type="reasoning"}', 60),
            ]),
        ]),
        _rule([
            _native(native, 'input', step),
            _native(native, 'output', step),
            *_vendor_info('grok', span=fresh),
        ], [
            _expect(vendor, [('{agent="grok",display_name="Grok"}', 120)]),
            _expect(kind, [('{type="input"}', 60), ('{type="output"}', 60)]),
        ]),
        _rule([
            _native(native, 'reasoning', step),
            _ledger('claude', 'input', step),
            *_vendor_info('grok', 'claude', span=fresh),
        ], [
            _expect(f'count by (agent, display_name) ({vendor})', [
                ('{agent="claude",display_name="Claude"}', 1),
                ('{agent="grok",display_name="Grok native unavailable"}', 1),
            ]),
            _expect(f'({vendor}) and on(agent) (baton_vendor_info{{hostname="testhost",agent="claude"}})',
                    [('{agent="claude",display_name="Claude"}', 60)]),
            _expect('count(((' + vendor + ') and on(agent) (baton_vendor_info{hostname="testhost",agent="grok"}))'
                    ' == ((' + vendor + ') and on(agent) (baton_vendor_info{hostname="testhost",agent="grok"})))', []),
            _expect(f'count(({kind}) == ({kind}))', []),
        ]),
        _rule([
            _native(native, 'cache_read', step),
            *_vendor_info('grok', span=fresh),
        ], [
            _expect(f'count by (display_name) ({vendor})', [('{display_name="Grok native unavailable"}', 1)]),
            _expect(f'count(({kind}) == ({kind}))', []),
        ]),
        _rule([
            _native(native, 'input', '0+60x2'),
            _ledger('claude', 'input', '0+60x40'),
            *_vendor_info('grok', 'claude', span='1+0x40'),
        ], [
            _expect(f'({vendor}) and on(agent) (baton_vendor_info{{hostname="testhost",agent="claude"}})',
                    [('{agent="claude",display_name="Claude"}', 60)], eval_time='30m'),
            _expect(f'count by (display_name) (({vendor}) and on(agent) (baton_vendor_info{{hostname="testhost",agent="grok"}}))',
                    [('{display_name="Grok native unavailable"}', 1)], eval_time='30m'),
            _expect(f'count(({kind}) == ({kind}))', [], eval_time='30m'),
        ]),
        _rule([
            _ledger('claude', 'output', step),
            _native(native, 'reasoning', step),
            *_vendor_info('grok', 'claude', span=fresh),
        ], [
            _expect(_promql(_dashboard_expr('Token rate by type'), agent='claude'),
                    [('{type="output"}', 60)]),
        ]),
    ]
    document = 'evaluation_interval: 1m\ntests:\n' + '\n'.join(rules) + '\n'
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'dashboard.yml'
        path.write_text(document)
        result = subprocess.run([promtool, 'test', 'rules', str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
