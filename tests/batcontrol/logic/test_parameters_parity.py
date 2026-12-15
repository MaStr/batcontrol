""" Parity of the control loop and the evcc optimizer (issue #554)

Both read battery_control, battery_control_expert and peak_shaving. The
control loop (core.py) and the optimizer context (evopt/) built from the
same config must hand the logic the same CalculationParameters and the
same CommonLogic values, so the optimizer simulates what the loop decides.

Uses the real dummy inverter behind the resilient wrapper; only the
network providers are mocked.
"""
import copy
import dataclasses
import logging

import pytest

from batcontrol.core import Batcontrol
from batcontrol.evopt.context import LogicContext, make_isolated_logic
from batcontrol.inverter.inverter import Inverter
from batcontrol.logic import Logic as LogicFactory
from batcontrol.logic.common import CommonLogic
from batcontrol.logic.parameters import parse_logic_settings
from batcontrol.config import parse_timezone

MAX_GRID_CHARGE_RATE = 5000  # W, the dummy inverter's configured value
COMMON_LOGIC_VALUES = ('charge_rate_multiplier',
                       'always_allow_discharge_limit',
                       'max_capacity', 'min_charge_energy')
# Attributes the expert section sets on the logic instance
EXPERT_LOGIC_VALUES = ('soften_price_difference_on_charging',
                       'soften_price_difference_on_charging_factor',
                       'spread_grid_charge_over_charge_window',
                       'round_price_digits')


@pytest.fixture(autouse=True)
def isolated_core(mocker):
    """ Mock the network providers, reset the singletons. """
    for target in (
            'batcontrol.core.tariff_factory.create_tarif_provider',
            'batcontrol.core.solar_factory.create_solar_provider',
            'batcontrol.core.consumption_factory.create_consumption'):
        mocker.patch(target, autospec=True, return_value=mocker.MagicMock())
    original_num = Inverter.num_inverters
    Inverter.num_inverters = 0
    CommonLogic._instance = None  # pylint: disable=protected-access
    yield
    CommonLogic._instance = None  # pylint: disable=protected-access
    Inverter.num_inverters = original_num


def _config(battery_control=None, expert=None, peak_shaving=None):
    config = {
        'timezone': 'Europe/Berlin',
        'time_resolution_minutes': 15,
        'inverter': {'type': 'dummy',
                     'max_grid_charge_rate': MAX_GRID_CHARGE_RATE},
        'utility': {'type': 'tibber', 'apikey': 'test_token'},
        'pvinstallations': [],
        'consumption_forecast': {'type': 'csv'},
        'battery_control': battery_control or {},
        'mqtt': {'enabled': False},
    }
    if expert is not None:
        config['battery_control_expert'] = expert
    if peak_shaving is not None:
        config['peak_shaving'] = peak_shaving
    return config


CONFIGS = {
    'missing_keys': _config(),
    'legacy_charge_rate_multiplier': _config({'charge_rate_multiplier': 1.3}),
    'expert_wins_over_legacy': _config(
        {'charge_rate_multiplier': 1.3},
        expert={'charge_rate_multiplier': 1.25}),
    'discharge_limit_below_grid_limit': _config({
        'always_allow_discharge_limit': 0.5,
        'max_charging_from_grid_limit': 0.8,
    }),
    'discharge_limit_near_zero': _config({
        'always_allow_discharge_limit': 0.005,
        'max_charging_from_grid_limit': 0.8,
    }),
    'everything_set': _config(
        {
            'type': 'next',
            'max_charging_from_grid_limit': 0.7,
            'min_price_difference': 0.03,
            'min_price_difference_rel': 0.1,
            'always_allow_discharge_limit': 0.85,
            'min_recharge_amount': 250,
            'min_grid_charge_soc': 0.3,
            'grid_charge_target_strategy': 'forecast',
        },
        expert={
            'charge_rate_multiplier': 1.2,
            'preserve_min_grid_charge_soc': True,
            'round_price_digits': 3,
            'max_forecast_hours': 36,
            'soften_price_difference_on_charging': True,
            'soften_price_difference_on_charging_factor': 3,
            'spread_grid_charge_over_charge_window': True,
        },
        peak_shaving={'enabled': True, 'time_active': True,
                      'price_active': True,
                      'allow_full_battery_after': 15,
                      'price_limit': 0.05}),
}


def _expert_values(logic):
    return {name: getattr(logic, name) for name in EXPERT_LOGIC_VALUES}


def _control_loop(config):
    """ The loop's CalculationParameters at its first cycle, the
    CommonLogic singleton and the logic instance it would run. """
    bc = Batcontrol(config)
    try:
        # What the cycle does before it builds the parameters
        bc._Batcontrol__update_effective_grid_charge_limit()  # pylint: disable=protected-access
        parameters = bc._Batcontrol__calculation_parameters(  # pylint: disable=protected-access
            bc.peak_shaving_config, bc.max_charging_from_grid_limit)
        common = {name: getattr(bc.general_logic, name)
                  for name in COMMON_LOGIC_VALUES}
        # As the cycle creates it: from the config, on the singleton
        logic = LogicFactory.create_logic(
            bc.time_resolution, bc.config, bc.timezone)
        return bc, parameters, common, logic
    finally:
        bc.shutdown()


def _optimizer(config, max_capacity, gross_capacity):
    """ The optimizer's parameters, private CommonLogic and logic instance
    for a request with the loop's capacities.

    The capacities come from the request in the optimizer and from the
    inverter in the loop, so they are taken over, not compared. """
    settings = parse_logic_settings(config)
    context = LogicContext.from_settings(
        settings, parse_timezone(config['timezone']),
        max_grid_charge_rate_w=MAX_GRID_CHARGE_RATE)
    parameters = dataclasses.replace(
        context.calculation_parameters,
        max_capacity=max_capacity, gross_capacity=gross_capacity)
    logic = make_isolated_logic(context, parameters)
    common = {name: getattr(logic.common, name)
              for name in COMMON_LOGIC_VALUES}
    return settings, parameters, common, logic


@pytest.mark.parametrize('name', list(CONFIGS))
def test_loop_and_optimizer_build_the_same_logic_inputs(name):
    """ Same CalculationParameters, CommonLogic values, logic class and
    expert attributes from the same config. """
    loop_config = copy.deepcopy(CONFIGS[name])
    bc, loop_parameters, loop_common, loop_logic = _control_loop(loop_config)

    settings, parameters, common, logic = _optimizer(
        copy.deepcopy(CONFIGS[name]),
        loop_parameters.max_capacity, loop_parameters.gross_capacity)

    assert parameters == loop_parameters
    assert common == loop_common
    assert type(logic) is type(loop_logic)  # pylint: disable=unidiomatic-typecheck
    assert _expert_values(logic) == _expert_values(loop_logic)
    # The loop rounds the prices it hands the logic with its own value
    assert settings.round_price_digits == bc.round_price_digits


@pytest.mark.parametrize('name', list(CONFIGS))
def test_max_forecast_hours_differs_only_in_the_default(name):
    """ The one intended difference: 24 h in the loop, unlimited (0) in
    the optimizer, unless the config sets it. """
    config = CONFIGS[name]
    bc = _control_loop(copy.deepcopy(config))[0]
    settings = parse_logic_settings(copy.deepcopy(config))
    if 'max_forecast_hours' in config.get('battery_control_expert', {}):
        assert settings.max_forecast_hours == bc.max_forecast_hours
    else:
        assert bc.max_forecast_hours == 24
        assert settings.max_forecast_hours == 0


@pytest.mark.parametrize('battery_control, expert, expected', [
    ({'charge_rate_multiplier': 1.3}, None,
     'battery_control.charge_rate_multiplier is deprecated and will be '
     'removed in a future release; use '
     'battery_control_expert.charge_rate_multiplier instead. Using it as a '
     'fallback for now.'),
    ({'charge_rate_multiplier': 1.3}, {'charge_rate_multiplier': 1.25},
     'battery_control.charge_rate_multiplier is deprecated and will be '
     'removed in a future release; use '
     'battery_control_expert.charge_rate_multiplier instead. It is ignored '
     'because battery_control_expert.charge_rate_multiplier is also set.'),
    ({'min_grid_charge_soc': 0.85, 'max_charging_from_grid_limit': 0.8}, None,
     'min_grid_charge_soc (0.85) is above max_charging_from_grid_limit '
     '(0.80); grid charging cannot reach the minimum SoC target. Increase '
     'max_charging_from_grid_limit or lower min_grid_charge_soc.'),
])
def test_control_loop_startup_warnings_are_unchanged(
        caplog, battery_control, expert, expected):
    """ Wording and logger of the startup warnings the loop logs for a
    deprecated or contradicting key, each logged once. """
    with caplog.at_level(logging.WARNING):
        Batcontrol(_config(battery_control, expert)).shutdown()
    matching = [(record.name, record.levelno) for record in caplog.records
                if record.getMessage() == expected]
    assert matching == [('batcontrol.core', logging.WARNING)]
