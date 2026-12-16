"""Origin and cost of the battery content in REST and MCP."""
from batcontrol.web.service import BatcontrolService

from .conftest import accounting_state


def test_battery_reports_the_content_by_origin(client):
    content = client.get('/api/v1/battery').json()['data']['content']
    assert content == {
        'grid_energy': 2000.0, 'pv_energy': 6844.0,
        'grid_cost': 0.5, 'pv_cost': 0.0,
        'average_price': 0.0565, 'currency': 'EUR',
        'data_quality': {'accurate': True, 'tracked_percent': 100.0},
    }


def test_a_gap_makes_both_estimates_inaccurate(fake_bc):
    fake_bc.accounting_state = accounting_state(fake_bc.last_run_time, gap_hours=6)
    service = BatcontrolService(fake_bc)
    expected = {'accurate': False, 'tracked_percent': 75.0}
    assert service.battery()['content']['data_quality'] == expected
    assert service.schedule()['estimated_savings_quality'] == expected


def test_without_accounting_the_content_is_unknown(fake_bc):
    fake_bc.accounting_state = None
    service = BatcontrolService(fake_bc)
    assert service.battery()['content'] is None
    assert service.schedule()['estimated_savings_quality'] == {
        'accurate': False, 'tracked_percent': 0.0}
