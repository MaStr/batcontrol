""" Hostile or oversized requests: bounded cost, always a JSON answer

Regression tests: missing limits, nested JSON gave a text/plain 500,
validation answer amplification, one huge dt pinned a CPU core, and the key
order of error bodies.
"""
# pylint: disable=missing-function-docstring
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from batcontrol.evopt import app as app_module
from batcontrol.evopt.app import create_app
from batcontrol.evopt.models import OptimizationResult

from .helpers import minimal, post_json

PATH = '/optimize/charge-schedule'


def _echo(request):
    n_steps = len(request.time_series.dt)
    return OptimizationResult(status='Feasible', objective_value=0,
                              grid_import=[0] * n_steps)


@pytest.fixture(name='client')
def fixture_client():
    return TestClient(create_app(_echo), raise_server_exceptions=False)


def _assert_json(resp, status):
    assert resp.status_code == status
    assert resp.headers['content-type'] == 'application/json'
    return resp.json()


class TestErrorKeyOrder:
    """ flask_restx abort() puts the keyword fields before message """

    def test_lengths_before_message(self, client):
        body = minimal()
        body['time_series']['gt'] = [1, 2, 3]
        resp = post_json(client, PATH, body)
        assert list(resp.json()) == ['lengths', 'message']
        assert resp.text.startswith('{"lengths": {"dt": 2, "gt": 3,')

    def test_details_before_message(self, client):
        body = minimal()
        body['batteries'][0].update(c_min=6000, c_max=5000)
        assert list(post_json(client, PATH, body).json()) == \
            ['details', 'message']
        body = minimal()
        body['batteries'][0].update(s_initial=5001, s_capacity=5000)
        assert list(post_json(client, PATH, body).json()) == \
            ['details', 'message']

    def test_schema_errors_keep_message_first(self, client):
        assert list(post_json(client, PATH, {}).json()) == \
            ['message', 'details']


class TestNestedJson:
    """ Deeply nested JSON gets a JSON 400 """

    @pytest.mark.parametrize('path', [PATH, '/optimize/explain',
                                      '/optimize/explain/feedback'])
    def test_deeply_nested_json_is_a_json_400(self, client, path):
        raw = '[' * 100000 + ']' * 100000
        resp = client.post(path, content=raw,
                           headers={'Content-Type': 'application/json'})
        body = _assert_json(resp, 400)
        assert body == {'message': app_module.MALFORMED_JSON}

    @pytest.mark.parametrize('depth, status', [
        (app_module.MAX_JSON_DEPTH - 1, 400),   # parsed, fails validation
        (app_module.MAX_JSON_DEPTH + 1, 400),
    ])
    def test_depth_limit_does_not_depend_on_the_stack(self, depth, status,
                                                      client):
        """ With a large thread stack the parser accepts 100000 levels
        (seen in CI), so the limit must not rely on a RecursionError. """
        raw = '{"a":' * depth + '1' + '}' * depth
        resp = client.post(PATH, content=raw,
                           headers={'Content-Type': 'application/json'})
        body = _assert_json(resp, status)
        too_deep = depth > app_module.MAX_JSON_DEPTH
        assert (body == {'message': app_module.MALFORMED_JSON}) is too_deep

    def test_too_deep_is_found_without_recursion(self):
        nested = []
        for _ in range(200000):
            nested = [nested]
        assert app_module._too_deep(nested)  # pylint: disable=protected-access
        assert not app_module._too_deep({'a': [{'b': [1, 2]}]})  # pylint: disable=protected-access

    def test_unexpected_exception_is_a_json_500(self, client, monkeypatch):
        def boom(_req):
            raise RuntimeError('unexpected')
        monkeypatch.setattr(app_module, 'check_request', boom)
        body = _assert_json(post_json(client, PATH, minimal()), 500)
        assert body == {'message': 'Internal server error'}


class TestBodySize:
    """ oversized bodies are refused before they are buffered """

    def test_announced_size(self, client):
        raw = b' ' * (app_module.MAX_BODY_BYTES + 1)
        resp = client.post(PATH, content=raw,
                           headers={'Content-Type': 'application/json'})
        body = _assert_json(resp, 413)
        assert 'must not exceed' in body['message']

    def test_streamed_size_without_content_length(self, client):
        chunk = b' ' * 65536
        count = app_module.MAX_BODY_BYTES // len(chunk) + 2
        resp = client.post(PATH, content=iter([chunk] * count),
                           headers={'Content-Type': 'application/json'})
        _assert_json(resp, 413)

    def test_explain_is_limited_too(self, client):
        raw = b' ' * (app_module.MAX_BODY_BYTES + 1)
        resp = client.post('/optimize/explain', content=raw,
                           headers={'Content-Type': 'application/json'})
        _assert_json(resp, 413)

    def test_a_large_evcc_request_fits(self, client):
        n_steps = 600
        series = {'dt': [900] * n_steps, 'gt': [312.5] * n_steps,
                  'ft': [1234.5678] * n_steps, 'p_N': [0.000312] * n_steps,
                  'p_E': [0.0000812] * n_steps}
        body = minimal(time_series=series)
        assert len(json.dumps(body)) < app_module.MAX_BODY_BYTES
        assert post_json(client, PATH, body).status_code == 200


class TestRequestSize:
    """ slot, horizon, battery and circuit limits """

    @staticmethod
    def _series(dt):
        n_steps = len(dt)
        return {'dt': dt, 'gt': [0] * n_steps, 'ft': [0] * n_steps,
                'p_N': [0.0003] * n_steps, 'p_E': [0.0001] * n_steps}

    def test_too_many_slots(self, client):
        body = minimal(time_series=self._series(
            [900] * (app_module.MAX_SLOTS + 1)))
        resp = _assert_json(post_json(client, PATH, body), 400)
        assert resp == {'message': 'Time series must not have more than'
                                   f' {app_module.MAX_SLOTS} slots'}

    @pytest.mark.parametrize('dt', [[1e9], [3.6e6], [900, 1.8e7]])
    def test_a_huge_dt_is_rejected_fast(self, client, dt):
        started = time.perf_counter()
        resp = _assert_json(post_json(client, PATH, minimal(
            time_series=self._series(dt))), 400)
        assert time.perf_counter() - started < 2
        assert resp['message'].startswith(
            'Time series must not cover more than 1500 slots of 15 minutes')

    def test_the_horizon_limit_itself_is_accepted(self, client):
        body = minimal(time_series=self._series([900] * 1500))
        assert post_json(client, PATH, body).status_code == 200

    def test_too_many_batteries(self, client):
        battery = minimal()['batteries'][0]
        body = minimal(batteries=[battery] * (app_module.MAX_BATTERIES + 1))
        resp = _assert_json(post_json(client, PATH, body), 400)
        assert 'batteries' in resp['message']

    def test_too_many_circuits(self, client):
        circuit = {'p_max': 1000, 'batteries': [0]}
        body = minimal(circuits=[circuit] * (app_module.MAX_CIRCUITS + 1))
        resp = _assert_json(post_json(client, PATH, body), 400)
        assert 'circuits' in resp['message']


class TestValidationAmplification:
    """ the 400 answer stays small for a huge invalid request """

    def test_details_are_capped(self, client):
        n_steps = 200000
        body = minimal(time_series={
            'dt': [-1] * n_steps, 'gt': [0], 'ft': [0], 'p_N': [0],
            'p_E': [0]})
        resp = post_json(client, PATH, body)
        details = _assert_json(resp, 400)['details']
        assert len(details) == app_module.MAX_DETAILS + 1
        assert details['...'] == f'{n_steps - app_module.MAX_DETAILS} more errors'
        assert len(resp.content) < 5000

    def test_echoed_values_are_truncated(self, client):
        body = minimal()
        body['batteries'][0]['s_max'] = 'x' * 10000
        resp = post_json(client, PATH, body)
        message = _assert_json(resp, 400)['details']['batteries.0.s_max']
        assert message == \
            repr('x' * 10000)[:100] + "... is not of type 'number'"
        assert len(resp.content) < 1000

    def test_short_values_are_echoed_unchanged(self, client):
        body = minimal()
        body['batteries'][0]['s_max'] = 'abc'
        details = post_json(client, PATH, body).json()['details']
        assert details == {
            'batteries.0.s_max': "'abc' is not of type 'number'"}


class TestOneSolveAtATime:
    """ a second request waits briefly, then gets a JSON 503 """

    def test_busy(self, monkeypatch):
        monkeypatch.setattr(app_module, 'BUSY_WAIT_SECONDS', 0.2)
        started = threading.Event()
        release = threading.Event()

        def slow(request):
            started.set()
            release.wait(10)
            return _echo(request)
        client = TestClient(create_app(slow), raise_server_exceptions=False)
        first = {}
        thread = threading.Thread(target=lambda: first.update(
            resp=post_json(client, PATH, minimal())))
        thread.start()
        try:
            assert started.wait(10)
            body = _assert_json(post_json(client, PATH, minimal()), 503)
            assert body == {'message': app_module.BUSY}
        finally:
            release.set()
            thread.join(10)
        assert first['resp'].status_code == 200
        # free again afterwards
        assert post_json(client, PATH, minimal()).status_code == 200

    def test_lock_is_released_after_a_solver_error(self):
        calls = []

        def failing(_request):
            calls.append(1)
            raise RuntimeError('broken')
        client = TestClient(create_app(failing),
                            raise_server_exceptions=False)
        for _ in range(3):
            assert post_json(client, PATH, minimal()).status_code == 500
        assert len(calls) == 3
