"""Every error of the REST API answers in the documented error envelope.

{"ok": false, "timestamp", "error", "detail"} is the contract in
docs/integrations/rest-api.md. It used to hold only for the errors the
service layer raises; FastAPI's own 401, 404, 405 and 422 answered as a bare
{"detail": ...}, so a client had to handle two shapes (R-W01).
"""
import pytest
from fastapi.testclient import TestClient

from batcontrol.web import app as app_module
from batcontrol.web.app import create_app
from batcontrol.web.config import ApiConfig

from .conftest import API_PATHS, MCP_HEADERS, MCP_INIT

TOKEN = 'a-very-secret-token'
PROTECTED = [url for url in API_PATHS.values() if url != '/api/v1/health']

# One invalid request per endpoint that takes parameters. The contract test
# below makes sure a new parameterised endpoint is added here.
INVALID_REQUESTS = {
    '/api/v1/forecast': '/api/v1/forecast?limit=0',
    '/api/v1/forecast/{series}': '/api/v1/forecast/price?offset=-1',
    '/api/v1/inverter/{inverter_id}': '/api/v1/inverter/abc',
    '/api/v1/decision/history': '/api/v1/decision/history?limit=0',
}


def assert_error_envelope(response, status, code):
    assert response.status_code == status, response.text
    assert response.headers['content-type'] == 'application/json'
    body = response.json()
    assert set(body) == {'ok', 'timestamp', 'error', 'detail'}, body
    assert body['ok'] is False
    assert isinstance(body['timestamp'], int)
    assert body['error'] == code
    assert isinstance(body['detail'], str) and body['detail']
    return body


@pytest.fixture(name='secured')
def fixture_secured(fake_bc):
    config = ApiConfig(enabled=True, auth_token=TOKEN, mcp_enabled=True)
    with TestClient(create_app(fake_bc, config),
                    base_url='http://127.0.0.1') as client:
        yield client


@pytest.fixture(name='api', params=['built', 'unbuilt', 'disabled'])
def fixture_api(request, fake_bc, tmp_path, monkeypatch):
    """The application with a built dashboard, the hint page, or neither.

    With a built dashboard, StaticFiles is mounted at / and answers unknown
    paths and wrong methods instead of the router, so every variant has to
    produce the same envelope.
    """
    static = tmp_path / 'static'
    if request.param == 'built':
        static.mkdir()
        (static / 'index.html').write_text('<!doctype html>')
    monkeypatch.setattr(app_module, 'STATIC_DIR', static)
    config = ApiConfig(dashboard_enabled=request.param != 'disabled')
    with TestClient(create_app(fake_bc, config),
                    base_url='http://127.0.0.1') as client:
        yield client


@pytest.mark.parametrize('path', PROTECTED)
def test_401_is_an_envelope(secured, path):
    response = secured.get(path)
    assert_error_envelope(response, 401, 'unauthorized')
    assert response.headers['www-authenticate'] == 'Bearer'


def test_mcp_401_is_the_same_envelope(secured):
    response = secured.post('/mcp', json=MCP_INIT, headers=MCP_HEADERS)
    assert_error_envelope(response, 401, 'unauthorized')
    assert response.headers['www-authenticate'] == 'Bearer'


@pytest.mark.parametrize('path', list(API_PATHS.values()))
def test_unknown_subpath_is_a_404_envelope(api, path):
    body = assert_error_envelope(api.get(path + '/nope'), 404, 'not_found')
    assert 'nope' in body['detail']


@pytest.mark.parametrize('path', list(API_PATHS.values()))
def test_write_methods_are_a_405_envelope(api, path):
    for method in ('post', 'put', 'patch', 'delete'):
        response = getattr(api, method)(path)
        body = assert_error_envelope(response, 405, 'method_not_allowed')
        assert 'read-only' in body['detail']


@pytest.mark.parametrize('path', list(INVALID_REQUESTS.values()))
def test_invalid_parameters_are_a_422_envelope(api, path):
    assert_error_envelope(api.get(path), 422, 'invalid_query')


def test_422_detail_names_the_parameter(client):
    body = client.get('/api/v1/decision/history?limit=0').json()
    assert body['detail'].startswith('limit: ')


def test_every_parameterised_endpoint_has_an_invalid_request(client):
    schema = client.get('/openapi.json').json()
    with_params = {path for path, ops in schema['paths'].items()
                   if ops['get'].get('parameters')}
    assert with_params == set(INVALID_REQUESTS)


def test_service_errors_keep_their_codes(client, empty_bc):
    assert_error_envelope(client.get('/api/v1/forecast/nope'), 404,
                          'not_found')
    with TestClient(create_app(empty_bc), base_url='http://127.0.0.1') as c:
        assert_error_envelope(c.get('/api/v1/current'), 503, 'no_data_yet')


def test_unhandled_error_is_a_500_envelope(fake_bc, monkeypatch):
    """A bug in the service layer must not break the error contract."""
    from batcontrol.web.service import BatcontrolService

    def broken(_self):
        raise RuntimeError('secret internals')
    monkeypatch.setattr(BatcontrolService, 'status', broken)
    # raise_server_exceptions=False: Starlette re-raises after the handler
    # answered, so the traceback reaches the log; the client gets the body.
    with TestClient(create_app(fake_bc), base_url='http://127.0.0.1',
                    raise_server_exceptions=False) as client:
        response = client.get('/api/v1/status')
    body = assert_error_envelope(response, 500, 'internal_error')
    assert 'secret' not in body['detail']


def test_paths_outside_the_api_keep_plain_errors(api):
    """The envelope is the REST API's contract, not the dashboard's."""
    response = api.get('/nope.js')
    assert response.status_code == 404
    assert 'error' not in response.text


def test_openapi_declares_the_error_envelope(client):
    """Clients generated from the schema must know the error shape."""
    schema = client.get('/openapi.json').json()
    components = schema['components']['schemas']
    assert set(components['ErrorEnvelope']['properties']) == {
        'ok', 'timestamp', 'error', 'detail'}
    # FastAPI's own validation error model would describe a shape the API
    # no longer sends.
    assert 'HTTPValidationError' not in components
    for path, operations in schema['paths'].items():
        responses = operations['get']['responses']
        if path != '/api/v1/health':
            assert '401' in responses, path
        for status, spec in responses.items():
            if status.startswith('2'):
                continue
            ref = spec['content']['application/json']['schema']['$ref']
            assert ref.endswith('/ErrorEnvelope'), (path, status)
        if path in INVALID_REQUESTS:
            assert '422' in responses, path
