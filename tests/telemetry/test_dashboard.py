"""Check how Grafana wires vendor discovery and display labels."""

import json
from pathlib import Path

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


def test_dashboard_token_rate_by_vendor_counts_tokens_and_joins_display_names():
    panel, expression = _token_rate_panel('Token rate by vendor', '{{display_name}}')
    assert (
        'sum by (agent) (rate(baton_tokens_total{hostname="$host",type!="cache_read"}[$__rate_interval])'
        ' unless rate(baton_tokens_total{hostname="$host",agent="codex",type="reasoning"}'
        '[$__rate_interval])) * 60 * on(agent) group_left(display_name)' in expression
    )
    for phrase in ('Codex', 'reasoning', 'cache reads', 'reconciliation', 'Agent or Role'):
        assert phrase in panel['description']
    assert 'baton_vendor_info{hostname="$host"}' in expression
    assert 'group_left(display_name)' in expression
    assert '${agent' not in expression
    assert '${role' not in expression


def test_dashboard_token_rate_by_type_follows_agent_filter_with_cache_read_on_right_axis():
    panel, expression = _token_rate_panel('Token rate by type', '{{type}}')
    assert expression == (
        'sum by (type) (rate(baton_tokens_total{hostname="$host",agent=~"${agent:regex}"}'
        '[$__rate_interval])) * 60'
    )
    assert 'reasoning is already included in output' in panel['description']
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
        ('Task outcomes and investigation', 0, 131, 24, 1),
        ('Task history · select a task to inspect events', 0, 132, 24, 10),
        ('Task events · reviews, CI and handoffs', 0, 142, 24, 10),
        ('Detailed logs in Loki Explore', 0, 152, 24, 3),
        ('Recent run traces', 0, 155, 24, 8),
        ('Coverage and interpretation', 0, 163, 24, 5),
        ('Vendor contribution · last 30 days (collect only)', 0, 168, 24, 1),
        ('How contribution is counted', 0, 169, 24, 4),
        ('Implementation by author vendor and model', 0, 173, 24, 8),
        ('Handoffs by author and reason', 0, 181, 24, 7),
        ('Reviews by reviewer vendor', 0, 188, 24, 6),
        ('Runs by vendor, role and model', 0, 194, 24, 9),
        ('GitHub rate limit remaining', 0, 203, 24, 8),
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
    for phrase in ('Host and Agent', 'all roles', 'live usage', 'reconciliation', 'baseline reset',
                   'partially covered', 'backfilled', 'insufficient samples', 'N/A', 'zero'):
        assert phrase in panel['description']
    if range_query:
        assert 'rolling one-hour total' in panel['description']


def test_dashboard_overview_explains_live_token_coverage():
    description = json.loads(DASHBOARD.read_text())['description']
    for phrase in ('Host and Agent', 'all roles', 'live usage', 'reconciliation',
                   'partially covered', 'baseline reset', 'backfilled', 'insufficient samples', 'N/A'):
        assert phrase in description
