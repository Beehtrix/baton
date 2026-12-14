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


def test_dashboard_busy_fraction_and_quota_follow_at_a_glance():
    panels = {p['title']: p for p in json.loads(DASHBOARD.read_text())['panels']}
    assert panels['Activity & quota']['gridPos']['y'] == 4
    previous = panels['Activity & quota']['gridPos']
    for title in ('Agent busy fraction', 'Quota balances by provider', 'Agent activity'):
        grid = panels[title]['gridPos']
        assert grid['y'] == previous['y'] + previous['h'], title
        previous = grid
    assert previous['y'] + previous['h'] == 28
    assert 'timeline above' not in panels['Agent busy fraction']['description']
    assert 'busy fraction below' not in panels['Agent activity']['description']
