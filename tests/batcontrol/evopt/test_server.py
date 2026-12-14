""" The uvicorn thread that hosts the evcc optimizer API (real socket) """
import socket
import threading
import time

import pytest

from batcontrol.evopt.models import OptimizationResult
from batcontrol.evopt.server import EvoptServer

from .helpers import minimal, server_config

STARTUP_TIMEOUT = 20.0
THREAD = 'batcontrol-evopt'


def free_port() -> int:
    """ An ephemeral port the OS just confirmed is free. """
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def wait_for(predicate, timeout=STARTUP_TIMEOUT):
    """ Poll until predicate() is truthy, or give up. """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def solver(_request):
    return OptimizationResult(status='Feasible', objective_value=0.5)


def names():
    return [t.name for t in threading.enumerate()]


@pytest.fixture(name='running')
def fixture_running():
    config = server_config(host='127.0.0.1', port=free_port())
    server = EvoptServer(solver, config)
    assert server.start() is True
    try:
        yield server, config
    finally:
        server.shutdown()


def test_it_serves_requests(running):
    import httpx  # pylint: disable=import-outside-toplevel

    _server, config = running
    base = f'http://{config.host}:{config.port}'
    assert httpx.get(f'{base}/optimize/health', timeout=5).status_code == 200
    resp = httpx.post(f'{base}/optimize/charge-schedule', json=minimal(),
                      timeout=10)
    assert resp.status_code == 200
    assert resp.json()['objective_value'] == 0.5
    resp = httpx.post(f'{base}/optimize/charge-schedule', content=b'{',
                      headers={'Content-Type': 'application/json'},
                      timeout=10)
    assert resp.status_code == 400


def test_it_runs_as_a_named_daemon_thread(running):
    server, _config = running
    thread = next(t for t in threading.enumerate() if t.name == THREAD)
    assert thread.daemon is True
    assert server.app is not None


def test_shutdown_stops_the_thread():
    server = EvoptServer(solver, server_config(
        host='127.0.0.1', port=free_port()))
    assert server.start() is True
    assert THREAD in names()
    server.shutdown()
    assert wait_for(lambda: THREAD not in names())


def test_shutdown_without_start_is_a_no_op():
    EvoptServer(solver, server_config()).shutdown()


def test_starting_twice_is_refused_not_duplicated(caplog):
    server = EvoptServer(solver, server_config(
        host='127.0.0.1', port=free_port()))
    server.start()
    try:
        with caplog.at_level('WARNING'):
            assert server.start() is True
        assert 'already started' in caplog.text
        assert names().count(THREAD) == 1
    finally:
        server.shutdown()


def test_an_occupied_port_is_reported_not_hidden(caplog):
    """ uvicorn sys.exit()s on a bind error: SystemExit must be caught. """
    with socket.socket() as blocker:
        blocker.bind(('127.0.0.1', 0))
        blocker.listen()
        port = blocker.getsockname()[1]
        server = EvoptServer(solver, server_config(
            host='127.0.0.1', port=port))
        with caplog.at_level('INFO'):
            assert server.start() is False
    assert 'could not be started' in caplog.text
    assert 'listening' not in caplog.text
    assert THREAD not in names()


def test_is_alive_and_restart_after_a_dead_thread():
    """ HT-5: start() must not report success for a thread that died. """
    server = EvoptServer(solver, server_config(
        host='127.0.0.1', port=free_port()))
    assert server.is_alive() is False
    assert server.start() is True
    try:
        assert server.is_alive() is True
        # simulate a crash after startup: the old thread is gone
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        server.shutdown()
        server._thread = dead  # pylint: disable=protected-access
        assert server.is_alive() is False
        assert server.start() is True
        assert server.is_alive() is True
        assert names().count(THREAD) == 1
    finally:
        server.shutdown()
    assert server.is_alive() is False
