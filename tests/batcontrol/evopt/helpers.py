""" Shared helpers of the evopt tests """
import copy
import json
import pathlib

HERE = pathlib.Path(__file__).parent
FIXTURE_DIR = HERE / 'fixtures' / 'upstream'


def case_files():
    """ The committed upstream test cases (fixtures/upstream). """
    return sorted(FIXTURE_DIR.glob('*.json')) if FIXTURE_DIR.is_dir() else []


MINIMAL = {
    'batteries': [{
        's_min': 500, 's_max': 5000, 's_initial': 1000, 'c_min': 0,
        'c_max': 3000, 'd_max': 3000, 'p_a': 0.0002, 's_capacity': 5000}],
    'time_series': {
        'dt': [900, 900], 'gt': [100, 120], 'ft': [0, 50],
        'p_N': [0.0003, 0.0004], 'p_E': [0.0001, 0.0001]},
}


def minimal(**changes):
    """ A valid request body with top-level keys replaced. """
    body = copy.deepcopy(MINIMAL)
    body.update(changes)
    return body


def post_json(client, path, body):
    """ POST a dict as application/json. """
    return client.post(path, content=json.dumps(body),
                       headers={'Content-Type': 'application/json'})


def server_config(**keys):
    """ A valid EvoptConfig with the given top-level keys (time zone UTC
    unless given). """
    # imported here: helpers stays importable without the package's deps
    from batcontrol.evopt.config import parse_evopt_config  # pylint: disable=import-outside-toplevel
    content = {'timezone': 'UTC', **keys}
    return parse_evopt_config(content, 'test.yaml')
