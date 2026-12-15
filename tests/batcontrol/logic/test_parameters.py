""" Tests for logic/parameters.py - the logic configuration for runs outside the loop """
import dataclasses
import logging
import math

import pytest

from batcontrol.config.battery_control import BatteryControlSection
from batcontrol.logic.common import CommonLogic
from batcontrol.logic.grid_charge_target import GridChargeTargetConfig
from batcontrol.logic.logic_interface import (
    CalculationParameters, PeakShavingConfig,
)
from batcontrol.logic.parameters import (
    LogicSettings,
    build_calculation_parameters,
    calculation_parameters_from_settings,
    effective_grid_charge_limit,
    known_rate,
    new_common_logic,
    parse_logic_settings,
)


def _config(battery_control=None, expert=None, **extra):
    config = {'battery_control': battery_control or {}}
    if expert is not None:
        config['battery_control_expert'] = expert
    config.update(extra)
    return config


class TestParseLogicSettings:
    """ parse_logic_settings reads the logic keys for the loop and evopt """

    def test_defaults_equal_the_core_defaults(self):
        settings = parse_logic_settings(_config())
        assert isinstance(settings, LogicSettings)
        assert settings.logic_type == 'default'
        assert settings.max_charging_from_grid_limit == 0.8
        assert settings.min_price_difference == 0.05
        assert settings.min_price_difference_rel == 0
        assert settings.min_grid_charge_soc is None
        assert settings.grid_charge_target == GridChargeTargetConfig()
        assert settings.preserve_min_grid_charge_soc is False
        assert settings.peak_shaving == PeakShavingConfig()
        assert settings.charge_rate_multiplier == 1.1
        assert settings.always_allow_discharge_limit == 0.9
        assert settings.min_charge_energy == 100.0
        assert settings.round_price_digits == 4
        assert settings.max_forecast_hours == 0.0
        assert dict(settings.expert_attributes) == {}

    def test_defaults_match_the_config_models(self):
        """ The Pydantic model repeats the defaults of parse_logic_settings;
        a default changed in one has to change in the other. The expert
        defaults are not in the model, max_forecast_hours is a parameter
        (0 by default, 24 h passed by the control loop). """
        model = BatteryControlSection()
        settings = parse_logic_settings(_config())
        assert settings.logic_type == model.type
        assert settings.min_price_difference == model.min_price_difference
        assert settings.min_price_difference_rel == \
            model.min_price_difference_rel
        assert settings.always_allow_discharge_limit == \
            model.always_allow_discharge_limit
        assert settings.max_charging_from_grid_limit == \
            model.max_charging_from_grid_limit
        assert settings.min_charge_energy == model.min_recharge_amount
        assert settings.min_grid_charge_soc == model.min_grid_charge_soc
        assert settings.grid_charge_target.strategy == \
            model.grid_charge_target_strategy

    def test_missing_battery_control_section_counts_as_empty(self):
        settings = parse_logic_settings({})
        assert settings.min_price_difference == 0.05

    def test_configured_values(self):
        settings = parse_logic_settings(_config(
            {
                'type': 'NEXT',
                'max_charging_from_grid_limit': 0.7,
                'min_price_difference': 0.03,
                'min_price_difference_rel': 0.1,
                'min_grid_charge_soc': 0.4,
                'grid_charge_target_strategy': 'forecast',
                'always_allow_discharge_limit': 0.85,
                'min_recharge_amount': 250,
            },
            {
                'charge_rate_multiplier': 1.3,
                'round_price_digits': 3,
                'preserve_min_grid_charge_soc': True,
                'max_forecast_hours': '48',
                'soften_price_difference_on_charging': True,
                'soften_price_difference_on_charging_factor': 4,
            },
            peak_shaving={'enabled': True, 'allow_full_battery_after': 15,
                          'price_limit': 0.1},
        ))
        assert settings.logic_type == 'next'
        assert settings.max_charging_from_grid_limit == 0.7
        assert settings.min_price_difference == 0.03
        assert settings.min_price_difference_rel == 0.1
        assert settings.min_grid_charge_soc == 0.4
        assert settings.grid_charge_target.strategy == 'forecast'
        assert settings.always_allow_discharge_limit == 0.85
        assert settings.min_charge_energy == 250
        assert settings.charge_rate_multiplier == 1.3
        assert settings.round_price_digits == 3
        assert settings.preserve_min_grid_charge_soc is True
        assert settings.max_forecast_hours == 48
        assert settings.peak_shaving.enabled is True
        assert settings.peak_shaving.allow_full_battery_after == 15
        assert dict(settings.expert_attributes) == {
            'round_price_digits': 3,
            'soften_price_difference_on_charging': True,
            'soften_price_difference_on_charging_factor': 4.0,
        }

    def test_settings_are_immutable(self):
        settings = parse_logic_settings(
            _config(expert={'round_price_digits': 2}))
        with pytest.raises(dataclasses.FrozenInstanceError):
            settings.min_price_difference = 1.0  # type: ignore[misc]
        with pytest.raises(TypeError):
            settings.expert_attributes['round_price_digits'] = 5  # type: ignore[index]

    def test_legacy_charge_rate_multiplier_warns(self, caplog):
        with caplog.at_level(logging.WARNING):
            settings = parse_logic_settings(
                _config({'charge_rate_multiplier': 1.4}))
        assert settings.charge_rate_multiplier == 1.4
        assert any('battery_control.charge_rate_multiplier is deprecated'
                   in msg and 'fallback' in msg for msg in caplog.messages)

    def test_expert_multiplier_wins_over_invalid_legacy_value(self, caplog):
        with caplog.at_level(logging.WARNING):
            settings = parse_logic_settings(_config(
                {'charge_rate_multiplier': 'fast'},
                {'charge_rate_multiplier': 1.25}))
        assert settings.charge_rate_multiplier == 1.25
        assert any('ignored' in msg for msg in caplog.messages)

    def test_default_max_forecast_hours_is_a_parameter(self):
        """ The control loop passes its own default (#554); a configured
        value wins over either default. """
        assert parse_logic_settings(
            _config(), default_max_forecast_hours=24).max_forecast_hours == 24
        assert parse_logic_settings(
            _config(expert={'max_forecast_hours': 6}),
            default_max_forecast_hours=24).max_forecast_hours == 6

    def test_warnings_go_to_the_given_logger(self, caplog):
        """ The control loop keeps the origin of its startup warnings. """
        with caplog.at_level(logging.WARNING):
            parse_logic_settings(
                _config({'charge_rate_multiplier': 1.3,
                         'min_grid_charge_soc': 0.85}),
                log=logging.getLogger('batcontrol.core'))
        assert [record.name for record in caplog.records] == [
            'batcontrol.core', 'batcontrol.core']

    def test_warns_when_min_grid_charge_soc_exceeds_limit(self, caplog):
        with caplog.at_level(logging.WARNING):
            parse_logic_settings(_config({'min_grid_charge_soc': 0.85}))
        assert any('grid charging cannot reach' in msg
                   for msg in caplog.messages)

    @pytest.mark.parametrize('config, key', [
        (_config(expert=['a']), 'battery_control_expert must be a mapping'),
        (_config({'min_grid_charge_soc': 1.5}),
         'battery_control.min_grid_charge_soc'),
        (_config(expert={'soften_price_difference_on_charging_factor': 0}),
         'soften_price_difference_on_charging_factor'),
        (_config(expert={'max_forecast_hours': 'x'}), 'max_forecast_hours'),
        (_config(expert={'charge_rate_multiplier': 0}),
         'battery_control_expert.charge_rate_multiplier'),
        (_config({'grid_charge_target_strategy': 'nope'}),
         'grid_charge_target_strategy'),
    ])
    def test_invalid_values_name_the_key(self, config, key):
        with pytest.raises(ValueError, match=key):
            parse_logic_settings(config)


@pytest.mark.parametrize('value, expected', [
    (5000, 5000.0),
    (5000.5, 5000.5),
    (0, 0.0),
    (-1, 0.0),
    (None, 0.0),
    (True, 0.0),
    ('5000', 0.0),
    (math.nan, 0.0),
])
def test_known_rate(value, expected):
    assert known_rate(value) == expected


@pytest.mark.parametrize('requested, discharge_limit, expected', [
    (0.8, 0.9, 0.8),      # below the discharge limit: as requested
    (0.8, 0.8, 0.8),
    (0.8, 0.5, 0.49),     # kept just below the discharge limit
    (0.8, 0.0, 0.0),
])
def test_effective_grid_charge_limit(requested, discharge_limit, expected):
    assert effective_grid_charge_limit(requested, discharge_limit) == \
        pytest.approx(expected)


class TestBuildCalculationParameters:
    """ build_calculation_parameters and the settings variant """

    @staticmethod
    def _kwargs(**overrides):
        kwargs = {
            'max_charging_from_grid_limit': 0.8,
            'min_price_difference': 0.05,
            'min_price_difference_rel': 0.1,
            'max_capacity': 9000.0,
            'max_grid_charge_rate': 5000.0,
            'gross_capacity': 10000.0,
            'min_grid_charge_soc': 0.3,
            'preserve_min_grid_charge_soc': True,
            'peak_shaving': PeakShavingConfig(enabled=True),
            'grid_charge_target': GridChargeTargetConfig(strategy='forecast'),
        }
        kwargs.update(overrides)
        return kwargs

    def test_fields(self):
        kwargs = self._kwargs()
        params = build_calculation_parameters(**kwargs)
        assert params == CalculationParameters(**kwargs)

    def test_no_override_keeps_the_config(self):
        config = PeakShavingConfig(enabled=True)
        params = build_calculation_parameters(
            **self._kwargs(peak_shaving=config))
        assert params.peak_shaving is config

    def test_invalid_min_grid_charge_soc_is_rejected(self):
        with pytest.raises(ValueError):
            build_calculation_parameters(
                **self._kwargs(min_grid_charge_soc=2))

    def test_from_settings_derives_the_effective_grid_limit(self):
        settings = parse_logic_settings(_config({
            'max_charging_from_grid_limit': 0.95,
            'always_allow_discharge_limit': 0.9,
            'min_grid_charge_soc': 0.2,
        }))
        params = calculation_parameters_from_settings(
            settings, max_capacity=8000, gross_capacity=10000,
            max_grid_charge_rate=True)
        assert params.max_charging_from_grid_limit == pytest.approx(0.89)
        assert params.max_capacity == 8000
        assert params.gross_capacity == 10000
        assert params.max_grid_charge_rate == 0.0
        assert params.min_grid_charge_soc == 0.2
        assert params.peak_shaving == settings.peak_shaving
        assert params.grid_charge_target == settings.grid_charge_target


class TestCommonLogic:
    """ new_common_logic """

    def test_new_common_logic_is_not_the_singleton(self):
        singleton = CommonLogic.get_instance(max_capacity=5000)
        private = new_common_logic(
            charge_rate_multiplier=2.0, always_allow_discharge_limit=0.5,
            max_capacity=7000, min_charge_energy=50)
        assert private is not singleton
        assert CommonLogic.get_instance() is singleton
        assert singleton.max_capacity == 5000
        assert private.max_capacity == 7000
        assert private.calculate_charge_rate(1000) == 2000
        assert private.gross_capacity is None

    def test_new_common_logic_does_not_create_the_singleton(self):
        new_common_logic(charge_rate_multiplier=1.0,
                         always_allow_discharge_limit=0.5,
                         max_capacity=1000, min_charge_energy=10)
        assert CommonLogic._instance is None  # pylint: disable=protected-access
