"""Check how Grafana wires vendor discovery and display labels."""

import json
from pathlib import Path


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


def test_dashboard_token_rate_by_vendor_joins_display_names_without_cache_reads():
    _, expression = _token_rate_panel('Token rate by vendor', '{{display_name}}')
    assert 'type!="cache_read"' in expression
    assert 'baton_vendor_info{hostname="$host"}' in expression
    assert 'group_left(display_name)' in expression
    assert '${agent' not in expression


def test_dashboard_token_rate_by_type_follows_agent_filter_with_cache_read_on_right_axis():
    panel, expression = _token_rate_panel('Token rate by type', '{{type}}')
    assert 'agent=~"${agent:regex}"' in expression
    assert 'sum by (type)' in expression
    (override,) = [
        override for override in panel['fieldConfig']['overrides']
        if override['matcher'] == {'id': 'byName', 'options': 'cache_read'}
    ]
    assert {'id': 'custom.axisPlacement', 'value': 'right'} in override['properties']
