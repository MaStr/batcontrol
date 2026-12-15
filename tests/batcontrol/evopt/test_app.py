""" Tests for the HTTP application: routes, bodies and status codes """
import json

import pytest
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from batcontrol.evopt.app import create_app
from batcontrol.evopt.models import (BatteryResult, OptimizationInput,
                                     OptimizationResult)

from .helpers import case_files, minimal, post_json

PATH = '/optimize/charge-schedule'
CASES = case_files()


class FakeSolver:
    """ Records the request, answers with a canned result. """

    def __init__(self, result=None, error=None):
        self.requests = []
        self.result = result
        self.error = error

    def __call__(self, request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        n_steps = len(request.time_series.dt)
        return OptimizationResult(
            status='Feasible', objective_value=1,
            batteries=[BatteryResult(
                charging_power=[0] * n_steps, discharging_power=[0] * n_steps,
                state_of_charge=[5] * n_steps) for _ in request.batteries],
            grid_import=[1] * n_steps, grid_export=[0] * n_steps,
            flow_direction=[0] * n_steps)


@pytest.fixture(name='solver')
def fixture_solver():
    return FakeSolver()


@pytest.fixture(name='client')
def fixture_client(solver):
    return TestClient(create_app(solver), raise_server_exceptions=False)


def test_solve_returns_every_key_with_json_types(client, solver):
    resp = post_json(client, PATH, minimal())
    assert resp.status_code == 200
    assert resp.headers['content-type'] == 'application/json'
    body = resp.json()
    assert list(body) == [
        'status', 'objective_value', 'limit_violations', 'batteries',
        'grid_import', 'grid_export', 'flow_direction',
        'grid_import_overshoot', 'grid_export_overshoot']
    assert body['limit_violations'] == {
        'grid_import_limit_exceeded': False, 'grid_export_limit_hit': False}
    assert body['grid_import_overshoot'] == []
    assert body['grid_export_overshoot'] == []
    assert list(body['batteries'][0]) == [
        'charging_power', 'discharging_power', 'state_of_charge']
    assert isinstance(solver.requests[0], OptimizationInput)


def test_wire_text_matches_flask_restx_format(client):
    text = post_json(client, PATH, minimal()).text
    assert text.endswith('\n')
    assert '"status": "Feasible", "objective_value": 1.0, ' in text
    assert '"flow_direction": [0, 0]' in text
    assert '"state_of_charge": [5.0, 5.0]' in text


def test_flow_direction_is_int_in_json(client, solver):
    solver.result = OptimizationResult(flow_direction=[1, 0, 1])
    text = post_json(client, PATH, minimal()).text
    assert '"flow_direction": [1, 0, 1]' in text


def test_unsolved_result_is_http_200(client, solver):
    solver.result = OptimizationResult(status='Infeasible')
    resp = post_json(client, PATH, minimal())
    assert resp.status_code == 200
    body = resp.json()
    assert body['status'] == 'Infeasible'
    assert body['objective_value'] is None
    assert body['batteries'] == []


def test_dict_result_from_solver_is_accepted(client, solver):
    solver.result = {'status': 'Feasible', 'objective_value': 2.5}
    assert post_json(client, PATH, minimal()).json()['objective_value'] == 2.5


def test_empty_batteries_are_served(client):
    resp = post_json(client, PATH, minimal(batteries=[]))
    assert resp.status_code == 200
    assert resp.json()['batteries'] == []


def test_unknown_fields_are_ignored(client):
    assert post_json(client, PATH, minimal(M=1e6)).status_code == 200


def test_schema_error_format(client, solver):
    resp = post_json(client, PATH, {})
    assert resp.status_code == 400
    assert resp.json() == {
        'message': 'Input payload validation failed',
        'details': {
            'batteries': "'batteries' is a required property",
            'time_series': "'time_series' is a required property"}}
    assert solver.requests == []


def test_schema_error_text_is_exactly_upstreams(client):
    resp = post_json(client, PATH, minimal(
        strategy={'charging_strategy': 'bogus'}))
    assert resp.text == (
        '{"message": "Input payload validation failed", "details":'
        ' {"strategy.charging_strategy": "\'bogus\' is not one of [\'none\','
        ' \'charge_before_export\', \'attenuate_demand_peaks\','
        ' \'attenuate_feedin_peaks\', \'attenuate_grid_peaks\']"}}\n')


def test_never_the_fastapi_422(client):
    for payload in ([], None, 'text', 5, {'batteries': 3}):
        resp = client.post(PATH, content=json.dumps(payload),
                           headers={'Content-Type': 'application/json'})
        assert resp.status_code == 400
        assert resp.json()['message'] == 'Input payload validation failed'


def test_non_object_json(client):
    resp = post_json(client, PATH, [])
    assert resp.json()['details'] == {'': "[] is not of type 'object'"}


def test_length_mismatch_has_lengths_and_no_details(client, solver):
    body = minimal()
    body['time_series']['gt'] = [1, 2, 3]
    body['batteries'][0]['p_demand'] = [1]
    resp = post_json(client, PATH, body)
    assert resp.status_code == 400
    assert resp.json() == {
        'message': 'All time series must have the same length',
        'lengths': {'dt': 2, 'gt': 3, 'ft': 2, 'p_N': 2, 'p_E': 2,
                    'p_demand': [1], 's_goal': [], 's_cap': []}}
    assert solver.requests == []


def test_empty_series(client):
    body = minimal()
    body['time_series'] = {k: [] for k in ('dt', 'gt', 'ft', 'p_N', 'p_E')}
    resp = post_json(client, PATH, body)
    assert resp.status_code == 400
    assert resp.json() == {'message': 'Time series must not be empty'}


def test_c_min_above_c_max(client):
    body = minimal()
    body['batteries'][0].update(c_min=6000, c_max=5000)
    assert post_json(client, PATH, body).json() == {
        'message': 'Minimum charge power must not exceed maximum charge'
                   ' power',
        'details': {'batteries.0.c_min': '6000 exceeds c_max 5000'}}


def test_s_initial_above_capacity(client):
    body = minimal()
    body['batteries'][0].update(s_initial=5001, s_capacity=5000)
    resp = post_json(client, PATH, body)
    assert resp.status_code == 400
    assert resp.json()['message'] == \
        'Initial state of charge must not exceed capacity'
    assert list(resp.json()['details']) == ['batteries.0.s_initial']


def test_s_initial_above_s_max_is_accepted(client):
    body = minimal()
    body['batteries'][0].update(s_initial=6000, s_capacity=7000)
    assert post_json(client, PATH, body).status_code == 200


def test_circuit_index_out_of_range(client):
    resp = post_json(client, PATH, minimal(
        circuits=[{'p_max': 100, 'batteries': [3]}]))
    assert resp.status_code == 400
    assert resp.json() == {'message': 'Circuit battery index out of range'}


def test_malformed_json_is_400(client):
    for raw in (b'{', b'', b'\xff\xfe'):
        resp = client.post(PATH, content=raw,
                           headers={'Content-Type': 'application/json'})
        assert resp.status_code == 400
        assert resp.json() == {
            'message': 'The browser (or proxy) sent a request that this'
                       ' server could not understand.'}


def test_wrong_or_missing_content_type_is_415(client, solver):
    expected = {'message': "Did not attempt to load JSON data because the"
                           " request Content-Type was not"
                           " 'application/json'."}
    resp = client.post(PATH, content=json.dumps(minimal()),
                       headers={'Content-Type': 'text/plain'})
    assert resp.status_code == 415
    assert resp.json() == expected
    resp = client.post(PATH, content=b'{}')
    assert resp.status_code == 415
    assert solver.requests == []


def test_content_type_with_charset_and_plus_json(client):
    body = json.dumps(minimal())
    for ctype in ('application/json; charset=utf-8',
                  'application/vnd.x+json', 'Application/JSON'):
        resp = client.post(PATH, content=body, headers={'Content-Type': ctype})
        assert resp.status_code == 200, ctype


def test_solver_exception_is_500(solver):
    solver.error = RuntimeError('cbc missing')
    client = TestClient(create_app(solver), raise_server_exceptions=False)
    resp = post_json(client, PATH, minimal())
    assert resp.status_code == 500
    # the reason stays in the log
    assert resp.json() == {
        'message': 'Optimization failed, see the optimizer log'}


def test_non_finite_result_is_500(client, solver):
    solver.result = OptimizationResult(objective_value=float('nan'))
    resp = post_json(client, PATH, minimal())
    assert resp.status_code == 500
    assert resp.json()['message'].startswith('Optimization failed')


def test_health(client):
    resp = client.get('/optimize/health')
    assert resp.status_code == 200
    assert resp.json() == {
        'status': 'healthy', 'message': 'EV Charging MILP API is running'}


def test_get_on_post_route_is_405_json(client):
    resp = client.get(PATH)
    assert resp.status_code == 405
    assert resp.json() == {
        'message': 'The method is not allowed for the requested URL.'}


def test_unknown_path_is_404_json_message(client):
    resp = client.get('/nothing')
    assert resp.status_code == 404
    assert 'message' in resp.json()


def test_no_docs_endpoints(client):
    for path in ('/docs', '/openapi.json', '/redoc'):
        assert client.get(path).status_code == 404


def test_explain_is_503(client):
    resp = post_json(client, '/optimize/explain', {
        'req': minimal(), 'res': {'status': 'Feasible', 'batteries': []}})
    assert resp.status_code == 503
    assert resp.json() == {'message': 'Plan explanations are not configured'}


def test_explain_validates_first(client):
    resp = post_json(client, '/optimize/explain', {})
    assert resp.status_code == 400
    assert resp.json() == {
        'message': 'Input payload validation failed',
        'details': {'req': "'req' is a required property",
                    'res': "'res' is a required property"}}
    resp = post_json(client, '/optimize/explain', {'req': {}, 'res': {}})
    assert set(resp.json()['details']) == {'req.batteries',
                                           'req.time_series'}


def test_explain_content_type(client):
    resp = client.post('/optimize/explain', content=b'{}')
    assert resp.status_code == 415


def test_explain_feedback_is_503(client):
    resp = post_json(client, '/optimize/explain/feedback', {
        'req': minimal(), 'res': {}, 'explanation': 'x', 'vote': 'up'})
    assert resp.status_code == 503
    assert resp.json() == {'message': 'Explanation feedback is not configured'}
    resp = post_json(client, '/optimize/explain/feedback', {
        'req': minimal(), 'res': {}, 'explanation': 'x', 'vote': 'maybe'})
    assert resp.status_code == 400
    assert resp.json()['details'] == {'vote': "'maybe' is not one of"
                                              " ['up', 'down']"}


@pytest.mark.parametrize('path', CASES, ids=lambda p: p.stem)
def test_upstream_cases_round_trip(path):
    """ Every upstream request passes validation and an echo solver returns
    the upstream response unchanged. """
    case = json.loads(path.read_text(encoding='utf-8'))
    expected = case['expected_response']
    solver = FakeSolver(result=OptimizationResult.model_validate(expected))
    client = TestClient(create_app(solver), raise_server_exceptions=False)
    resp = post_json(client, PATH, case['request'])
    assert resp.status_code == 200, resp.text
    got = resp.json()
    assert got['status'] == expected['status']
    assert got['batteries'] == expected['batteries']
    assert got['flow_direction'] == expected['flow_direction']
    assert len(solver.requests) == 1


@pytest.mark.parametrize('status, text', [(400, 'Bad Request'),
                                          (418, "I'm a Teapot"),
                                          (599, 'Request failed')])
def test_other_http_errors_answer_a_fixed_text(solver, status, text):
    """ Never the exception's detail, only a fixed text per status. """
    app = create_app(solver)

    @app.get('/boom')
    def _boom():
        raise StarletteHTTPException(status, detail='internal detail')

    resp = TestClient(app, raise_server_exceptions=False).get('/boom')
    assert resp.status_code == status
    assert resp.json() == {'message': text}
