""" Tests for evcc_optimizer.yaml, the optimizer's own configuration """
# pylint: disable=missing-function-docstring
import logging
import pathlib
import re

import pytest
import pytz
import yaml

from batcontrol.evopt.config import (
    DEFAULT_CONFIG_FILE,
    DEFAULT_TIMEZONE,
    SECTION_KEYS,
    TOP_LEVEL_KEYS,
    EvoptConfig,
    load_evopt_config,
    parse_evopt_config,
)
from batcontrol.logic.common import CommonLogic
from batcontrol.logic.default import DefaultLogic
from batcontrol.logic.parameters import parse_logic_settings

# pylint: disable=protected-access

TEMPLATE = (pathlib.Path(__file__).parents[3] / 'config'
            / 'evcc_optimizer_dummy.yaml')
# A commented-out key in the template: '# key: value # comment', at top
# level or indented by two spaces inside a section.
COMMENTED_KEY = re.compile(r'^(?P<indent>(?:  )?)# (?P<key>[a-z_]+): ')
TZ = {'timezone': 'Europe/Berlin'}


@pytest.fixture(autouse=True)
def reset_common_logic():
    CommonLogic._instance = None
    yield
    CommonLogic._instance = None


def parse(**content):
    return parse_evopt_config({**TZ, **content}, 'x.yaml')


# --- defaults and required keys --------------------------------------------

def test_timezone_only_runs_on_defaults():
    cfg = parse()
    assert cfg.timezone == pytz.timezone('Europe/Berlin')
    assert (cfg.host, cfg.port, cfg.loglevel) == ('0.0.0.0', 7050, 'info')
    assert cfg.max_grid_charge_rate == 0.0
    assert cfg.block_battery_while_charging is True
    assert cfg.ignore_charge_from_grid is False
    assert cfg.logic == parse_logic_settings({})


@pytest.mark.parametrize('content', [None, {}, {'timezone': None},
                                     {'timezone': ' '}])
def test_empty_file_runs_on_defaults(content, caplog):
    """ A file containing nothing runs on defaults; the
    missing time zone is only a warning. """
    with caplog.at_level(logging.WARNING):
        cfg = parse_evopt_config(content, 'x.yaml')
    assert cfg == parse()
    assert cfg.timezone == pytz.timezone(DEFAULT_TIMEZONE)
    assert 'timezone is not set' in caplog.text


def test_set_timezone_logs_no_warning(caplog):
    with caplog.at_level(logging.WARNING):
        cfg = parse_evopt_config({'timezone': 'America/New_York'}, 'x.yaml')
    assert cfg.timezone == pytz.timezone('America/New_York')
    assert 'timezone' not in caplog.text


def test_invalid_timezone():
    with pytest.raises(ValueError, match=r"'timezone' is not valid"):
        parse_evopt_config({'timezone': 'Mars/Olympus'}, 'x.yaml')


def test_empty_sections_are_defaults():
    cfg = parse(battery_control=None, battery_control_expert=None,
                peak_shaving=None)
    assert cfg == parse()


# --- server keys ------------------------------------------------------------

def test_server_keys():
    cfg = parse(host='127.0.0.1', port='7051', loglevel='DEBUG')
    assert (cfg.host, cfg.port, cfg.loglevel) == ('127.0.0.1', 7051, 'debug')


def test_blank_values_use_defaults():
    assert parse(host=' ', port='', loglevel=None) == parse()


def test_ipv6_brackets_are_stripped():
    cfg = parse(host='[::1]')
    assert cfg.host == '::1'
    assert cfg.describe() == 'http://[::1]:7050'


def test_describe():
    assert parse(host='10.0.0.1', port=1).describe() == 'http://10.0.0.1:1'


@pytest.mark.parametrize('content, key', [
    ({'port': True}, 'port'),
    ({'port': False}, 'port'),
    ({'port': 7050.9}, 'port'),
    ({'port': [7050]}, 'port'),
    ({'port': 'abc'}, 'port'),
    ({'port': 0}, 'port'),
    ({'port': 70000}, 'port'),
    ({'host': ['a']}, 'host'),
    ({'host': 123}, 'host'),
    ({'loglevel': 'verbose'}, 'loglevel'),
    ({'max_grid_charge_rate': -1}, 'max_grid_charge_rate'),
    ({'max_grid_charge_rate': 'fast'}, 'max_grid_charge_rate'),
    ({'block_battery_while_charging': 'maybe'},
     'block_battery_while_charging'),
    ({'ignore_charge_from_grid': 2}, 'ignore_charge_from_grid'),
    ({'battery_control': {'min_price_difference': '0,05'}},
     'battery_control.min_price_difference'),
    ({'battery_control': {'min_price_difference_rel': '0,1'}},
     'battery_control.min_price_difference_rel'),
    ({'battery_control': {'min_recharge_amount': 'lots'}},
     'battery_control.min_recharge_amount'),
    ({'battery_control': {'always_allow_discharge_limit': '0,9'}},
     'battery_control.always_allow_discharge_limit'),
    ({'battery_control': {'max_charging_from_grid_limit': 'x'}},
     'battery_control.max_charging_from_grid_limit'),
    ({'battery_control': {'max_charging_from_grid_limit': 'x',
                          'min_grid_charge_soc': 0.5}},
     'battery_control.max_charging_from_grid_limit'),
    ({'battery_control': {'type': 'magic'}}, None),
    ({'battery_control': ['x']}, 'battery_control'),
    ({'battery_control_expert': {'round_price_digits': 'x'}},
     'round_price_digits'),
    ({'peak_shaving': {'mode': 'time'}}, 'peak_shaving.mode was removed'),
    ({'peak_shaving': {'enabled': 'nope'}}, 'peak_shaving.enabled'),
    ({'peak_shaving': {'feed_in_limit_headroom': float('inf')}},
     'peak_shaving.feed_in_limit_headroom'),
    ({'peak_shaving': {'price_limit': float('nan')}},
     'peak_shaving.price_limit'),
    ({'battery_control_expert': {'round_price_digits': 1e30}},
     'round_price_digits'),
    ({'battery_control_expert': {'round_price_digits': -1}},
     'round_price_digits'),
    ({'battery_control_expert': {'max_forecast_hours': 1e308}},
     'max_forecast_hours'),
    ({'battery_control_expert': {'charge_rate_multiplier': 1e308}},
     'battery_control_expert.charge_rate_multiplier'),
    ({'peak_shaving': {'feed_in_limit_headroom': 1e308}},
     'peak_shaving.feed_in_limit_headroom'),
    ({'peak_shaving': {'price_limit': 'nan'}}, 'peak_shaving.price_limit'),
    ({'peak_shaving': {'price_limit': 'inf'}}, 'peak_shaving.price_limit'),
])
def test_invalid_values_name_file_and_key(content, key):
    """ No silent conversion (True -> port 1, 7050.9 -> 7050). A key that
    has no effect (battery_control.type) is dropped, not an error; the
    removed peak_shaving.mode stops the start like in batcontrol. """
    if key is None:
        assert parse(**content) == parse()
        return
    with pytest.raises(ValueError, match=rf'x\.yaml.*{re.escape(key)}'):
        parse(**content)


@pytest.mark.parametrize('section, key', [
    ({'min_price_difference': -0.01}, 'min_price_difference'),
    ({'min_recharge_amount': True}, 'min_recharge_amount'),
    ({'always_allow_discharge_limit': 90}, 'always_allow_discharge_limit'),
    ({'max_charging_from_grid_limit': 1.5}, 'max_charging_from_grid_limit'),
])
def test_implausible_values_warn_like_batcontrol(section, key, caplog):
    """ The sections go through batcontrol's own startup validation: what
    only warns in batcontrol_config.yaml only warns here. """
    with caplog.at_level(logging.WARNING):
        parse(battery_control=section)
    assert any('x.yaml' in record.getMessage()
               and f'battery_control.{key}' in record.getMessage()
               for record in caplog.records)


@pytest.mark.parametrize('value, expected', [
    ('false', False), ('no', False), ('true', True), (0, False)])
def test_peak_shaving_switches_are_parsed(value, expected):
    """ A quoted "false" must not count as a truthy string. """
    cfg = parse(peak_shaving={'enabled': value, 'time_active': value,
                              'price_active': value,
                              'solar_cap_active': value})
    peak_shaving = cfg.logic.peak_shaving
    assert (peak_shaving.enabled, peak_shaving.time_active,
            peak_shaving.price_active, peak_shaving.solar_cap_active) == \
        (expected,) * 4


def test_legacy_charge_rate_multiplier_names_the_new_key(caplog):
    """ batcontrol still reads the deprecated location; here it is ignored
    and the warning says where the value belongs. """
    with caplog.at_level(logging.WARNING):
        cfg = parse(battery_control={'charge_rate_multiplier': 1.5})
    assert cfg.logic.charge_rate_multiplier == 1.1
    assert any('battery_control_expert.charge_rate_multiplier' in message
               for message in caplog.messages)


@pytest.mark.parametrize('limit', [0, -0.1])
def test_always_allow_discharge_limit_off_stops_the_start(limit):
    """ Fatal in batcontrol (it switches the control off), fatal here. """
    with pytest.raises(ValueError,
                       match=r'x\.yaml.*always_allow_discharge_limit'):
        parse(battery_control={'always_allow_discharge_limit': limit})


@pytest.mark.parametrize('content', ['text', ['a'], 5])
def test_content_must_be_a_mapping(content):
    with pytest.raises(ValueError, match='mapping'):
        parse_evopt_config(content, 'x.yaml')


def test_optimizer_keys():
    cfg = parse(max_grid_charge_rate='4000', block_battery_while_charging='no',
                ignore_charge_from_grid=True)
    context = cfg.logic_context()
    assert context.max_grid_charge_rate_w == 4000
    assert context.calculation_parameters.max_grid_charge_rate == 4000
    assert context.block_battery_while_charging is False
    assert context.ignore_charge_from_grid is True


def test_logic_sections_use_the_shared_parser():
    content = {
        'battery_control': {'min_price_difference': 0.02,
                            'always_allow_discharge_limit': 0.7},
        'battery_control_expert': {'charge_rate_multiplier': 1.3,
                                   'max_forecast_hours': 24},
        'peak_shaving': {'enabled': True, 'price_limit': 0.1},
    }
    cfg = parse(**content)
    assert cfg.logic == parse_logic_settings(content)
    context = cfg.logic_context()
    assert context.logic_type == 'default'
    assert context.always_allow_discharge_limit == 0.7
    assert context.charge_rate_multiplier == 1.3
    assert context.max_forecast_hours == 24
    assert context.calculation_parameters.peak_shaving.price_limit == 0.1


def test_battery_control_numbers_are_parsed_at_load_time():
    """ Regression: the five battery_control numbers used to reach
    the logic unchecked, so '0,05' failed every request with HTTP 500. A
    number given as a string is converted, a blank value is the default. """
    cfg = parse(battery_control={
        'min_price_difference': '0.03', 'min_price_difference_rel': '0.1',
        'min_recharge_amount': '250', 'always_allow_discharge_limit': '0.85',
        'max_charging_from_grid_limit': 1})
    assert cfg.logic.min_price_difference == 0.03
    assert cfg.logic.min_price_difference_rel == 0.1
    assert cfg.logic.min_charge_energy == 250.0
    assert cfg.logic.always_allow_discharge_limit == 0.85
    assert cfg.logic.max_charging_from_grid_limit == 1.0
    blank = parse(battery_control={key: None for key in (
        'min_price_difference', 'min_price_difference_rel',
        'min_recharge_amount', 'always_allow_discharge_limit',
        'max_charging_from_grid_limit')})
    assert blank == parse()


def test_decimal_comma_stops_the_load(tmp_path):
    """ Regression: YAML reads '0,05' as a string. """
    path = tmp_path / 'evcc_optimizer.yaml'
    path.write_text('battery_control:\n  min_price_difference: 0,05\n',
                    encoding='UTF-8')
    with pytest.raises(ValueError,
                       match=r'evcc_optimizer\.yaml: battery_control\.'
                             r'min_price_difference .*0,05'):
        load_evopt_config(str(path))


# --- keys without an effect -------------------------------------------------

def test_logic_type_is_ignored_with_a_warning(caplog):
    """ 'next' is only an alias of the default logic, so the key
    has no effect in the optimizer. """
    with caplog.at_level(logging.WARNING):
        cfg = parse(battery_control={'type': 'next'})
    assert cfg == parse()
    assert cfg.logic_context().logic_type == 'default'
    assert 'battery_control.type has no effect' in caplog.text


def test_enabled_is_ignored_with_a_warning(caplog):
    with caplog.at_level(logging.WARNING):
        assert parse(enabled=False) == parse()
    assert 'enabled is ignored' in caplog.text


@pytest.mark.parametrize('content, name', [
    ({'inverter': {'type': 'dummy'}}, 'inverter'),
    ({'token': 'x'}, 'token'),
    ({'battery_control_expert': {'production_offset_percent': 0.5}},
     'battery_control_expert.production_offset_percent'),
    ({'battery_control_expert': {'market_price_refresh_time': '13:00'}},
     'battery_control_expert.market_price_refresh_time'),
    ({'battery_control': {'charge_rate_multiplier': 3}},
     'battery_control.charge_rate_multiplier'),
])
def test_keys_without_effect_are_ignored_with_a_warning(content, name, caplog):
    with caplog.at_level(logging.WARNING):
        assert parse(**content) == parse()
    assert name in caplog.text


# --- loading the file -------------------------------------------------------

def test_default_path():
    assert DEFAULT_CONFIG_FILE == 'config/evcc_optimizer.yaml'


def test_load(tmp_path):
    path = tmp_path / 'evcc_optimizer.yaml'
    path.write_text('timezone: Europe/Berlin\nport: 7099\n')
    assert load_evopt_config(str(path)) == parse(port=7099)


@pytest.mark.parametrize('setup', ['missing', 'directory', 'dangling',
                                   'broken', 'non_utf8'])
def test_load_errors_name_the_file(tmp_path, setup):
    """ A directory comes from a Docker bind mount of a missing file. """
    path = tmp_path / 'evcc_optimizer.yaml'
    if setup == 'directory':
        path.mkdir()
    elif setup == 'dangling':
        path.symlink_to(tmp_path / 'missing.yaml')
    elif setup == 'broken':
        path.write_text('a: [1\n')
    elif setup == 'non_utf8':
        path.write_bytes(b'timezone: \xff\n')
    with pytest.raises(ValueError, match='evcc_optimizer.yaml'):
        load_evopt_config(str(path))


def test_empty_file_loads_on_defaults(tmp_path):
    path = tmp_path / 'evcc_optimizer.yaml'
    path.write_text('')
    assert load_evopt_config(str(path)) == parse()


def test_load_symlink_to_a_file_works(tmp_path):
    target = tmp_path / 'real.yaml'
    target.write_text('timezone: Europe/Berlin\n')
    (tmp_path / 'evcc_optimizer.yaml').symlink_to(target)
    assert load_evopt_config(str(tmp_path / 'evcc_optimizer.yaml')) == parse()


# --- the template config/evcc_optimizer_dummy.yaml --------------------------

def _template_lines():
    return TEMPLATE.read_text(encoding='UTF-8').splitlines()


def _commented_keys():
    """ (line index, section or None, key) of every commented-out key. """
    found = []
    section = None
    for index, line in enumerate(_template_lines()):
        if re.match(r'^[a-z_]+:\s*$', line):
            section = line.rstrip(':').strip()
            continue
        if line and not line.startswith(' ') and not line.startswith('#'):
            section = None
        match = COMMENTED_KEY.match(line)
        if match:
            in_section = section if match.group('indent') else None
            found.append((index, in_section, match.group('key')))
    return found


def _uncommented(index):
    lines = _template_lines()
    lines[index] = lines[index].replace('# ', '', 1)
    return '\n'.join(lines) + '\n'


def test_template_parses_and_no_key_is_active():
    content = yaml.safe_load(TEMPLATE.read_text(encoding='UTF-8'))
    assert content == {'battery_control': None,
                       'battery_control_expert': None, 'peak_shaving': None}
    assert load_evopt_config(str(TEMPLATE)) == parse()


def test_template_lists_every_accepted_key_and_nothing_else():
    listed = {(section, key) for _, section, key in _commented_keys()}
    listed |= {(None, section) for section in SECTION_KEYS}
    accepted = {(None, key) for key in TOP_LEVEL_KEYS}
    accepted |= {(section, key) for section, keys in SECTION_KEYS.items()
                 for key in keys}
    assert listed == accepted


@pytest.mark.parametrize('index, section, key', _commented_keys(),
                         ids=lambda v: v if isinstance(v, str) else None)
def test_commented_default_equals_the_code_default(tmp_path, index, section,
                                                   key):
    """ Uncommenting a line must change nothing: the value shown is the
    default the code uses. """
    path = tmp_path / 'evcc_optimizer.yaml'
    path.write_text(_uncommented(index), encoding='UTF-8')
    raw = yaml.safe_load(path.read_text(encoding='UTF-8'))
    assert (raw[section] if section else raw)[key] is not None or \
        key in ('min_grid_charge_soc', 'price_limit')
    cfg = load_evopt_config(str(path))
    defaults = parse()
    if section == 'battery_control_expert' and \
            key in cfg.logic.expert_attributes:
        # set on the logic instance: compare with the logic's own default
        logic = DefaultLogic(pytz.utc)
        assert cfg.logic.expert_attributes[key] == getattr(logic, key)
        assert {k: v for k, v in vars(cfg.logic).items()
                if k not in ('expert_attributes', 'round_price_digits')} == \
            {k: v for k, v in vars(defaults.logic).items()
             if k not in ('expert_attributes', 'round_price_digits')}
        assert cfg.logic.round_price_digits == defaults.logic.round_price_digits
    else:
        assert cfg == defaults


def test_every_template_line_has_a_default_note():
    for _, _, key in _commented_keys():
        line = next(l for l in _template_lines() if f'# {key}:' in l)
        assert 'Default:' in line, line


def test_config_is_frozen():
    with pytest.raises(AttributeError):
        parse().port = 1  # type: ignore[misc]
    assert isinstance(parse(), EvoptConfig)


def test_sections_match_the_main_config_template():
    """ Values can be copied 1:1: every accepted key of a logic section is
    a key of the same top-level section of batcontrol_config_dummy.yaml. """
    import re
    from pathlib import Path
    from batcontrol.evopt.config import SECTION_KEYS
    main = (Path(__file__).parents[3] / 'config'
            / 'batcontrol_config_dummy.yaml').read_text(encoding='utf-8')
    for section, keys in SECTION_KEYS.items():
        match = re.search(rf'^{section}:\n((?:[ #].*\n|\n)*)', main, re.M)
        assert match, f'{section} is no top-level section of the main config'
        for key in keys:
            assert re.search(rf'^\s*#?\s*{key}:', match.group(1), re.M), (
                f'{section}.{key} missing in batcontrol_config_dummy.yaml')
