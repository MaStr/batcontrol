""" Tests for evopt/context.py - LogicContext and the isolated logic """
import dataclasses
import datetime

import numpy as np
import pytest
import pytz

from batcontrol.evopt.context import (
    EVOPT_INTERVAL_MINUTES,
    LogicContext,
    make_isolated_logic,
)
from batcontrol.logic import Logic as LogicFactory
from batcontrol.logic.common import CommonLogic
from batcontrol.logic.default import DefaultLogic
from batcontrol.logic.logic_interface import CalculationInput
from batcontrol.logic.next import NextLogic
from batcontrol.logic.parameters import parse_logic_settings

# pylint: disable=protected-access,redefined-outer-name

BERLIN = pytz.timezone('Europe/Berlin')


@pytest.fixture(autouse=True)
def reset_common_logic():
    """ Keep the CommonLogic singleton from leaking between tests. """
    CommonLogic._instance = None
    yield
    CommonLogic._instance = None


def _standalone_config(**battery_control):
    return {
        'timezone': 'Europe/Berlin',
        'battery_control': {
            'max_charging_from_grid_limit': 0.8,
            'always_allow_discharge_limit': 0.85,
            'min_recharge_amount': 200,
            'min_price_difference': 0.03,
            **battery_control,
        },
        'battery_control_expert': {
            'charge_rate_multiplier': 1.2,
            'max_forecast_hours': 36,
            'soften_price_difference_on_charging': True,
        },
        'peak_shaving': {'enabled': True, 'allow_full_battery_after': 15,
                         'price_active': False},
    }


def _from_config(config, **keys):
    return LogicContext.from_settings(
        parse_logic_settings(config), BERLIN, **keys)


class TestFromSettings:
    """ The context needs nothing but the parsed settings """

    def test_values_come_from_the_settings(self):
        context = _from_config(_standalone_config())
        assert context.logic_type == 'default'
        assert context.timezone == BERLIN
        assert context.interval_minutes == EVOPT_INTERVAL_MINUTES == 15
        assert context.always_allow_discharge_limit == 0.85
        assert context.charge_rate_multiplier == 1.2
        assert context.min_charge_energy == 200
        assert context.max_forecast_hours == 36
        assert context.max_grid_charge_rate_w == 0.0
        assert context.block_battery_while_charging is False
        assert context.ignore_charge_from_grid is False
        assert dict(context.expert_attributes) == {
            'soften_price_difference_on_charging': True}
        params = context.calculation_parameters
        assert params.max_charging_from_grid_limit == 0.8
        assert params.min_price_difference == 0.03
        assert params.max_capacity == 0.0
        assert params.gross_capacity is None
        assert params.max_grid_charge_rate == 0.0
        assert params.peak_shaving.enabled is True
        assert params.peak_shaving.allow_full_battery_after == 15

    def test_optimizer_keys(self):
        context = _from_config(
            _standalone_config(), max_grid_charge_rate_w=4000,
            block_battery_while_charging=True, ignore_charge_from_grid=True)
        assert context.max_grid_charge_rate_w == 4000
        assert context.calculation_parameters.max_grid_charge_rate == 4000
        assert context.block_battery_while_charging is True
        assert context.ignore_charge_from_grid is True

    @pytest.mark.parametrize('rate', [-5, 0, True, 'x', None])
    def test_unknown_rate_is_zero(self, rate):
        context = _from_config(_standalone_config(),
                               max_grid_charge_rate_w=rate)
        assert context.max_grid_charge_rate_w == 0.0

    def test_needs_no_singleton_and_ignores_an_existing_one(self):
        context = _from_config(_standalone_config())
        assert CommonLogic._instance is None
        CommonLogic.get_instance(charge_rate_multiplier=3.0,
                                 always_allow_discharge_limit=0.1)
        context = _from_config(_standalone_config())
        assert context.charge_rate_multiplier == 1.2
        assert context.always_allow_discharge_limit == 0.85

    def test_grid_limit_follows_the_discharge_limit(self):
        context = _from_config(
            _standalone_config(max_charging_from_grid_limit=0.95))
        assert context.calculation_parameters.max_charging_from_grid_limit \
            == pytest.approx(0.84)

    def test_is_frozen(self):
        context = _from_config(_standalone_config())
        with pytest.raises(dataclasses.FrozenInstanceError):
            context.ignore_charge_from_grid = True  # type: ignore[misc]


def _calc_input(stored=3000.0, capacity=10000.0, slots=16):
    prices = np.array([0.10] * 4 + [0.40] * (slots - 4))
    return CalculationInput(
        production=np.zeros(slots),
        consumption=np.full(slots, 400.0),
        prices=prices,
        stored_energy=stored,
        stored_usable_energy=max(0.0, stored - 0.1 * capacity),
        free_capacity=capacity - stored,
    )


def _context(**params_overrides):
    context = _from_config(_standalone_config())
    params = dataclasses.replace(
        context.calculation_parameters,
        max_capacity=10000.0, gross_capacity=10000.0, **params_overrides)
    return context, params


NOW = BERLIN.localize(datetime.datetime(2026, 3, 2, 3, 0, 0))


class TestMakeIsolatedLogic:
    """ A simulation logic never touches the process-wide CommonLogic """

    def test_running_it_leaves_the_singleton_alone(self):
        singleton = CommonLogic.get_instance(
            charge_rate_multiplier=1.1, always_allow_discharge_limit=0.9,
            max_capacity=5000, min_charge_energy=100)
        singleton.gross_capacity = 6000
        before = dict(vars(singleton))

        context, params = _context()
        logic = make_isolated_logic(context, params,
                                    always_allow_discharge_limit=0.3)
        assert logic.common is not singleton
        assert logic.calculate(_calc_input(), NOW) is True
        logic.common.set_always_allow_discharge_limit(0.2)

        assert CommonLogic.get_instance() is singleton
        assert vars(singleton) == before
        assert logic.common.max_capacity == 10000.0
        assert logic.common.gross_capacity == 10000.0
        assert logic.common.always_allow_discharge_limit == 0.2

    def test_does_not_create_the_singleton(self):
        context, params = _context()
        logic = make_isolated_logic(context, params)
        logic.calculate(_calc_input(), NOW)
        assert CommonLogic._instance is None
        # A later control loop still gets its own values
        assert CommonLogic.get_instance(
            charge_rate_multiplier=1.9).charge_rate_multiplier == 1.9

    def test_common_values_come_from_the_context(self):
        context, params = _context()
        logic = make_isolated_logic(context, params)
        assert logic.common.charge_rate_multiplier == 1.2
        assert logic.common.always_allow_discharge_limit == 0.85
        assert logic.common.min_charge_energy == 200
        assert logic.calculation_parameters is params

    def test_template_parameters_by_default(self):
        context = _from_config(_standalone_config())
        logic = make_isolated_logic(context)
        assert logic.calculation_parameters is context.calculation_parameters

    def test_expert_attributes_and_logic_type(self):
        context, params = _context()
        logic = make_isolated_logic(context, params)
        assert type(logic) is DefaultLogic  # pylint: disable=unidiomatic-typecheck
        assert logic.soften_price_difference_on_charging is True
        assert logic.interval_minutes == 15
        assert logic.timezone == BERLIN

        next_context = dataclasses.replace(context, logic_type='next')
        assert isinstance(make_isolated_logic(next_context, params), NextLogic)

    def test_unknown_logic_type(self):
        context, params = _context()
        with pytest.raises(RuntimeError, match='Unknown logic type'):
            make_isolated_logic(
                dataclasses.replace(context, logic_type='magic'), params)

    def test_same_decision_as_the_factory_logic(self):
        """ Isolation changes nothing about the result. """
        config = _standalone_config()
        context, params = _context()
        CommonLogic.get_instance(
            charge_rate_multiplier=context.charge_rate_multiplier,
            always_allow_discharge_limit=context.always_allow_discharge_limit,
            max_capacity=10000, min_charge_energy=context.min_charge_energy)
        reference = LogicFactory.create_logic(15, config, BERLIN)
        reference.set_calculation_parameters(params)
        reference.calculate(_calc_input(), NOW)

        isolated = make_isolated_logic(context, params)
        isolated.calculate(_calc_input(), NOW)

        assert isolated.get_inverter_control_settings() == \
            reference.get_inverter_control_settings()
        assert isolated.get_calculation_output() == \
            reference.get_calculation_output()

    def test_reusable_for_successive_slots(self):
        context, params = _context()
        logic = make_isolated_logic(context, params)
        for slot in range(4):
            timestamp = NOW + datetime.timedelta(minutes=15 * slot)
            assert logic.calculate(_calc_input(), timestamp) is True
            assert logic.get_inverter_control_settings() is not None
