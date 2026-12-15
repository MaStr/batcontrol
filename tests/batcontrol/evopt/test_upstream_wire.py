""" Wire form of real answers against a live upstream optimizer

fixtures/upstream_responses/ holds what a live evcc-io/optimizer answered
for every upstream and evcc request (see fixtures/upstream/README.md). The
values differ by design (heuristic, not MILP), the form must not: same HTTP
status, same keys in the same order, same array lengths, same JSON types.
"""
# pylint: disable=missing-function-docstring
import datetime
import json
import pathlib

import pytest
import pytz
from fastapi.testclient import TestClient

from batcontrol.evopt.__main__ import bind_solver
from batcontrol.evopt.app import create_app

from .helpers import post_json, server_config

FIXTURES = pathlib.Path(__file__).parent / 'fixtures'
RESPONSES = FIXTURES / 'upstream_responses'
INDEX = json.loads((RESPONSES / 'index.json').read_text(encoding='utf-8'))
NOW = pytz.utc.localize(datetime.datetime(2026, 12, 14, 15, 52, 43))
PATH = '/optimize/charge-schedule'


def _request_file(name):
    if name.startswith('evcc_'):
        return FIXTURES / 'evcc' / name[len('evcc_'):]
    return FIXTURES / 'upstream' / name


def _request(name):
    body = json.loads(_request_file(name).read_text(encoding='utf-8'))
    return body.get('request', body)


@pytest.fixture(name='client', scope='module')
def fixture_client():
    solver = bind_solver(server_config().logic_context(),
                         clock=NOW.astimezone)
    return TestClient(create_app(solver), raise_server_exceptions=False)


def _form(value):
    """ The JSON form of a value: keys, lengths and types, no numbers. """
    if isinstance(value, dict):
        return {key: _form(item) for key, item in value.items()}
    if isinstance(value, list):
        return ('list', len(value),
                sorted({json.dumps(_form(item)) for item in value}))
    if isinstance(value, bool):
        return 'bool'
    if isinstance(value, (int, float)):
        return 'number'
    return type(value).__name__


def test_every_recorded_case_has_its_request():
    assert len(INDEX['cases']) == 25
    for case in INDEX['cases']:
        assert _request_file(case['name']).is_file(), case['name']


@pytest.mark.parametrize('case', INDEX['cases'], ids=lambda c: c['name'])
def test_answer_has_the_form_of_upstreams(client, case):
    upstream = json.loads(
        (RESPONSES / case['name']).read_text(encoding='utf-8'))
    resp = post_json(client, PATH, _request(case['name']))
    assert resp.status_code == case['http_status'], resp.text
    got = resp.json()
    assert list(got) == list(upstream)
    assert _form(got) == _form(upstream)
    assert len(got['batteries']) == case['batteries']
    assert len(got['grid_import']) == case['slots']
    assert set(got['flow_direction']) <= {0, 1}
