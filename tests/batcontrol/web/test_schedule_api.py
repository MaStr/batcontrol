"""The schedule preview over REST and MCP (F-01)."""
import asyncio
import time

from fastapi.testclient import TestClient

from batcontrol.web import mcp as mcp_module
from batcontrol.web.app import create_app
from batcontrol.web.service import BatcontrolService


def test_rest_reports_the_plan_in_epoch_ms_with_units(client, fake_bc):
    body = client.get('/api/v1/schedule').json()
    assert body['ok'] is True
    data = body['data']
    plan = fake_bc.schedule_plan
    assert data['computed_at'] == int(plan.computed_at * 1000)
    assert data['horizon_end'] == int(plan.horizon_end * 1000)
    assert data['interval_minutes'] == 60
    assert data['gross_capacity_wh'] == 11000.0
    assert data['overrides'] == []
    assert data['currency'] == 'EUR'
    assert data['estimated_savings'] == 0.8425
    first = data['slots'][0]
    assert first['time_start'] == int(plan.slots[0].start * 1000)
    assert first['time_end'] - first['time_start'] == 3_600_000
    assert first['mode'] == -1
    assert first['mode_code'] == 'force_charge'
    assert first['grid_charge_energy_wh'] == 2200.0
    assert first['charge_rate_w'] == 2200
    assert data['slots'][2]['charge_limit_w'] == 600
    assert data['slots'][3]['battery_energy_wh'] == -385.0


def test_rest_names_the_ignored_overrides(fake_bc):
    fake_bc.schedule_plan = fake_bc.schedule_plan.__class__(
        **{**fake_bc.schedule_plan.__dict__,
           'overrides': ('api_mode', 'grid_charge_lock')})
    data = BatcontrolService(fake_bc).schedule()
    assert data['overrides'] == ['api_mode', 'grid_charge_lock']


def test_rest_is_503_before_the_first_plan(empty_bc):
    with TestClient(create_app(empty_bc), base_url='http://127.0.0.1') as client:
        response = client.get('/api/v1/schedule')
    assert response.status_code == 503
    assert response.json()['error'] == 'no_data_yet'


def test_rest_is_503_when_the_whole_plan_has_passed(fake_bc):
    plan = fake_bc.schedule_plan
    old = tuple(
        slot.__class__(**{**slot.__dict__, 'start': slot.start - 86400,
                          'end': slot.end - 86400})
        for slot in plan.slots)
    fake_bc.schedule_plan = plan.__class__(**{**plan.__dict__, 'slots': old})
    assert old[-1].end < time.time()
    with TestClient(create_app(fake_bc), base_url='http://127.0.0.1') as client:
        response = client.get('/api/v1/schedule')
    assert response.status_code == 503
    assert response.json()['error'] == 'forecast_expired'


def test_mcp_tool_returns_the_same_plan(fake_bc):
    server = mcp_module.build_server(BatcontrolService(fake_bc))
    result = asyncio.run(server.call_tool('batcontrol_get_schedule', {}))
    content = result.structured_content
    assert content['available'] is True
    assert content['data'] == BatcontrolService(fake_bc).schedule()


def test_mcp_tool_reports_no_plan_inside_the_result(empty_bc):
    server = mcp_module.build_server(BatcontrolService(empty_bc))
    result = asyncio.run(server.call_tool('batcontrol_get_schedule', {}))
    assert result.structured_content['available'] is False
