""" python -m batcontrol.evopt - the optimizer's own entry point """
# pylint: disable=missing-function-docstring
import datetime
import json
import pathlib
import socket
import subprocess
import sys
import threading
import urllib.request

import pytest
import pytz

from batcontrol.evopt import __main__ as entry
from batcontrol.evopt.models import OptimizationInput

from .helpers import minimal, server_config
from .test_server import free_port, wait_for

TEMPLATE = (pathlib.Path(__file__).parents[3] / 'config'
            / 'evcc_optimizer_dummy.yaml')


def write_config(tmp_path, text):
    path = tmp_path / 'evcc_optimizer.yaml'
    path.write_text(text)
    return str(path)


def get(port, path):
    url = f'http://127.0.0.1:{port}{path}'
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.status, json.loads(response.read())


def _healthy(port):
    try:
        return get(port, '/optimize/health')[0] == 200
    except OSError:
        return False


def test_default_config_path():
    assert entry.parse_arguments([]).config == 'config/evcc_optimizer.yaml'
    assert entry.parse_arguments(['--config', 'x.yaml']).config == 'x.yaml'
    assert entry.parse_arguments(['-c', 'y.yaml']).config == 'y.yaml'


def test_bind_solver_uses_the_context_and_its_time_zone(monkeypatch):
    context = server_config(timezone='Europe/Berlin').logic_context()
    seen = []

    def fake_solve(_request, ctx, now):
        seen.append((ctx, now))
        return 'result'
    monkeypatch.setattr(entry, 'solve', fake_solve)
    solver = entry.bind_solver(context)
    assert solver(OptimizationInput.model_validate(minimal())) == 'result'
    assert seen[0][0] is context
    assert seen[0][1].utcoffset() == datetime.datetime.now(
        pytz.timezone('Europe/Berlin')).utcoffset()


def test_serves_until_stopped(tmp_path):
    port = free_port()
    path = write_config(
        tmp_path, f'timezone: Europe/Berlin\nhost: 127.0.0.1\nport: {port}\n')
    config = entry.load_evopt_config(path)
    stop = threading.Event()
    result = {}
    thread = threading.Thread(
        target=lambda: result.setdefault('code', entry.serve(config, stop)))
    thread.start()
    try:
        assert wait_for(lambda: _healthy(port))
        request = urllib.request.Request(
            f'http://127.0.0.1:{port}/optimize/charge-schedule',
            data=json.dumps(minimal()).encode(),
            headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.loads(response.read())
        assert body['status'] == 'Feasible'
    finally:
        stop.set()
        thread.join(timeout=15)
    assert not thread.is_alive()
    assert result['code'] == 0
    assert not _healthy(port)


def test_missing_file_exits_1(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(entry, 'setup_logging', lambda **k: None)
    missing = str(tmp_path / 'nope.yaml')
    assert entry.main(['--config', missing]) == 1
    assert 'nope.yaml not found' in caplog.text


def test_invalid_file_exits_1(tmp_path, monkeypatch):
    monkeypatch.setattr(entry, 'setup_logging', lambda **k: None)
    path = write_config(tmp_path, 'timezone: Europe/Berlin\nport: nonsense\n')
    assert entry.main(['--config', path]) == 1


def test_decimal_comma_exits_1_naming_the_key(tmp_path, monkeypatch, caplog):
    """ Regression: used to start and answer every request with
    HTTP 500, or crash with a raw TypeError for the SoC limits. """
    monkeypatch.setattr(entry, 'setup_logging', lambda **k: None)
    monkeypatch.setattr(entry, 'serve', lambda config: pytest.fail('served'))
    for key in ('min_price_difference', 'always_allow_discharge_limit'):
        path = write_config(tmp_path, f'battery_control:\n  {key}: 0,9\n')
        assert entry.main(['--config', path]) == 1
        assert f'battery_control.{key}' in caplog.text


def test_empty_file_serves_on_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(entry, 'setup_logging', lambda **k: None)
    seen = {}

    def fake_serve(config):
        seen['config'] = config
        return 0
    monkeypatch.setattr(entry, 'serve', fake_serve)
    path = write_config(tmp_path, '')
    assert entry.main(['--config', path]) == 0
    assert seen['config'].port == 7050


def test_main_loads_and_serves(tmp_path, monkeypatch):
    monkeypatch.setattr(entry, 'setup_logging', lambda **k: None)
    seen = {}

    def fake_serve(config):
        seen['config'] = config
        return 0
    monkeypatch.setattr(entry, 'serve', fake_serve)
    path = write_config(tmp_path, TEMPLATE.read_text())
    assert entry.main(['--config', path]) == 0
    assert seen['config'].port == 7050


def test_occupied_port_exits_1():
    with socket.socket() as blocker:
        blocker.bind(('127.0.0.1', 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        config = server_config(host='127.0.0.1', port=port)
        assert entry.serve(config, threading.Event()) == 1


class _DeadServer:
    """ An EvoptServer whose thread died after a successful start. """

    def __init__(self, *_args):
        self.shut = False

    def start(self):
        return True

    @staticmethod
    def is_alive():
        return False

    def shutdown(self):
        self.shut = True


def test_exits_when_the_server_thread_dies(monkeypatch):
    """ The process must end (exit 1) so systemd/Docker restart it. """
    servers = []

    def factory(*args):
        servers.append(_DeadServer(*args))
        return servers[-1]
    monkeypatch.setattr(entry, 'EvoptServer', factory)
    monkeypatch.setattr(entry, 'ALIVE_CHECK_SECONDS', 0.01)
    assert entry.serve(server_config(), threading.Event()) == 1
    assert servers[0].shut


def test_usage_hint_names_the_environment_only(caplog):
    """ OPTIMIZER_URI is an environment variable, not evcc.yaml. """
    caplog.set_level('INFO')
    entry.log_usage(server_config(port=7123))
    text = caplog.text
    assert 'OPTIMIZER_URI=http://<this-host>:7123' in text
    assert 'optimizer.uri' not in text


def test_module_runs_as_a_process(tmp_path):
    """ python -m batcontrol.evopt: a missing file is exit code 1. """
    proc = subprocess.run(
        [sys.executable, '-m', 'batcontrol.evopt', '--config',
         str(tmp_path / 'missing.yaml')],
        capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 1
    assert 'missing.yaml not found' in proc.stdout


def test_main_entry_point_knows_nothing_about_the_optimizer():
    """ The battery control entry point has no optimizer flag. """
    from batcontrol import __main__ as batcontrol_main  # pylint: disable=import-outside-toplevel
    source = pathlib.Path(batcontrol_main.__file__).read_text()
    assert 'evopt' not in source and 'optimizer' not in source


def test_never_reads_batcontrol_config(tmp_path, monkeypatch):
    # a broken batcontrol_config.yaml next to the optimizer's own file
    monkeypatch.setattr(entry, 'setup_logging', lambda **k: None)
    seen = {}

    def fake_serve(config):
        seen['config'] = config
        return 0
    monkeypatch.setattr(entry, 'serve', fake_serve)
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config' / 'batcontrol_config.yaml').write_text(
        'port: 9999\nbattery_control: [not, a, mapping\n', encoding='UTF-8')
    assert entry.main([]) == 1      # default path missing: no fallback
    (tmp_path / 'config' / 'evcc_optimizer.yaml').write_text(
        'timezone: UTC\nport: 7051\n', encoding='UTF-8')
    assert entry.main([]) == 0
    assert seen['config'].port == 7051
