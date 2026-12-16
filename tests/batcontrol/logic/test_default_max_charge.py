"""battery_control.type default_max_charge (issue #112).

DefaultMaxChargeLogic behaves like DefaultLogic, except that a grid charge
event fills the battery up to max_charging_from_grid_limit. The energy is
planned over the cheapest slots before the first high price slot, each at
most at max_grid_charge_rate, so with 15-minute slots several slots charge.
"""
import datetime

import pytest

from batcontrol.logic import Logic
from batcontrol.logic.decision_trace import Decision, Outcome, Reason
from batcontrol.logic.default import DefaultLogic
from batcontrol.logic.default_max_charge import DefaultMaxChargeLogic

from .helpers import (
    CAPACITY_WH,
    MAX_CHARGING_FROM_GRID_LIMIT,
    make_calc_input,
    make_logic,
)

CHEAP = 0.20
MEDIUM = 0.25
EXPENSIVE = 0.40
CONSUMPTION = 500  # Wh per slot
MAX_RATE = 5000  # W
MULTIPLIER = 1.1
SLOT_CAPACITY_15 = MAX_RATE / MULTIPLIER * 0.25  # Wh one 15-min slot charges
EMPTY_SOC = 10  # equals MIN_SOC
LIMIT_WH = CAPACITY_WH * MAX_CHARGING_FROM_GRID_LIMIT
SLOT_START = datetime.datetime(2026, 1, 15, 2, 0, tzinfo=datetime.timezone.utc)


def _logic(logic_cls, *, interval_minutes=15, max_grid_charge_rate=MAX_RATE,
           **kwargs):
    kwargs.setdefault('min_grid_charge_soc', None)
    return make_logic(
        logic_cls,
        interval_minutes=interval_minutes,
        preserve_min_grid_charge_soc=False,
        min_price_difference=0.05,
        min_price_difference_rel=0,
        charge_rate_multiplier=MULTIPLIER,
        max_grid_charge_rate=max_grid_charge_rate,
        **kwargs)


def _run(logic, prices, *, soc=EMPTY_SOC, consumption=None, production=None,
         timestamp=SLOT_START):
    slots = len(prices)
    calc_input = make_calc_input(
        production=production or [0] * slots,
        consumption=consumption or [CONSUMPTION] * slots,
        prices=prices,
        soc=soc)
    assert logic.calculate(calc_input, timestamp)
    return logic.get_inverter_control_settings()


def _records(logic, reason):
    return [record for record in logic.get_decision_trace().records
            if record.reason == reason]


def _fill_energy(soc=EMPTY_SOC):
    return LIMIT_WH - CAPACITY_WH * soc / 100


class TestFillUp:
    """A charge event fills the battery to the grid charge limit."""

    def test_default_waits_on_plateau_max_charge_starts(self):
        """Twelve equally cheap slots: DefaultLogic leaves the demand to the
        later slots, the max charge variant starts filling in the first."""
        prices = [CHEAP] * 12 + [EXPENSIVE] * 8

        default = _run(_logic(DefaultLogic), prices)
        assert not default.charge_from_grid

        logic = _logic(DefaultMaxChargeLogic)
        settings = _run(logic, prices)

        assert settings.charge_from_grid
        assert not settings.allow_discharge
        assert settings.limit_battery_charge_rate == -1
        # a full slot at the maximum rate
        assert settings.charge_rate == MAX_RATE
        assert logic.get_calculation_output().required_recharge_energy == \
            pytest.approx(_fill_energy())

        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        assert record.decision == Decision.GRID_RECHARGE
        assert record.outcome == Outcome.CHARGE
        assert record.decisive
        assert record.inputs['high_price_slot'] == 12
        assert record.inputs['fill_energy'] == pytest.approx(_fill_energy())
        assert record.inputs['recharge_energy'] == pytest.approx(
            SLOT_CAPACITY_15)
        # 8089.6 Wh need eight slots of 1136 Wh, the earliest on equal prices
        assert record.inputs['charge_slots'] == list(range(8))
        assert logic.get_decision_trace().decisive_record() is record

    def test_fill_energy_spread_over_cheapest_slots(self):
        """The current slot is more expensive than eight following slots,
        which can charge the whole energy: nothing is charged now."""
        prices = [MEDIUM] + [CHEAP] * 8 + [EXPENSIVE] * 8

        default_settings = _run(_logic(DefaultLogic), prices)
        logic = _logic(DefaultMaxChargeLogic)
        settings = _run(logic, prices)

        assert settings == default_settings
        assert not settings.charge_from_grid
        [record] = _records(logic, Reason.FILL_UP_IN_CHEAPER_SLOTS)
        assert record.outcome == Outcome.NO_CHARGE
        assert not record.decisive
        assert record.inputs['charge_slots'] == list(range(1, 9))

    def test_current_slot_charges_when_cheaper_slots_are_too_short(self):
        """Four cheaper slots charge 4545 Wh of 8090 Wh; the current slot is
        the next cheapest and charges at the maximum rate."""
        prices = [MEDIUM] + [CHEAP] * 4 + [EXPENSIVE] * 8
        logic = _logic(DefaultMaxChargeLogic)

        settings = _run(logic, prices)

        assert settings.charge_from_grid
        assert settings.charge_rate == MAX_RATE
        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        assert record.inputs['charge_slots'] == [0, 1, 2, 3, 4]

    def test_last_planned_slot_charges_only_its_share(self):
        """At 80 % SoC 911 Wh are missing: one slot, below its capacity."""
        prices = [CHEAP] * 4 + [EXPENSIVE] * 4
        logic = _logic(DefaultMaxChargeLogic)

        settings = _run(logic, prices, soc=80)

        fill = _fill_energy(80)
        assert settings.charge_from_grid
        assert settings.charge_rate == round(fill / 0.25 * MULTIPLIER)
        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        assert record.inputs['charge_slots'] == [0]
        assert record.inputs['recharge_energy'] == pytest.approx(fill)

    def test_partial_current_slot(self):
        """One minute before the slot ends, the current slot can charge only
        1/15 of a full slot; the plan takes a ninth slot for the rest."""
        prices = [CHEAP] * 12 + [EXPENSIVE] * 8
        logic = _logic(DefaultMaxChargeLogic)

        settings = _run(logic, prices,
                        timestamp=SLOT_START + datetime.timedelta(minutes=14))

        assert settings.charge_rate == MAX_RATE
        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        assert record.inputs['recharge_energy'] == pytest.approx(
            SLOT_CAPACITY_15 / 15)
        assert record.inputs['charge_slots'] == list(range(9))

    def test_fills_even_when_stored_energy_covers_demand(self):
        """Discharging is allowed by DefaultLogic (the reserve is covered);
        the charge event still fills the battery."""
        prices = [CHEAP] * 4 + [EXPENSIVE] * 4
        consumption = [100] * 8

        default = _run(_logic(DefaultLogic), prices, soc=50,
                       consumption=consumption)
        assert default.allow_discharge
        assert not default.charge_from_grid

        logic = _logic(DefaultMaxChargeLogic)
        settings = _run(logic, prices, soc=50, consumption=consumption)

        assert settings.charge_from_grid
        assert not settings.allow_discharge
        assert settings.charge_rate == MAX_RATE

    def test_hourly_resolution(self):
        """60-minute slots charge 4545 Wh each: two slots fill the battery,
        the cheapest ones first."""
        prices = [MEDIUM, CHEAP, MEDIUM, CHEAP, EXPENSIVE, EXPENSIVE]
        logic = _logic(DefaultMaxChargeLogic, interval_minutes=60)

        settings = _run(logic, prices)

        assert not settings.charge_from_grid
        [record] = _records(logic, Reason.FILL_UP_IN_CHEAPER_SLOTS)
        assert record.inputs['charge_slots'] == [1, 3]

    def test_unknown_max_rate_plans_cheapest_slot_only(self):
        """Without a maximum grid charge rate the cheapest slot takes all."""
        prices = [MEDIUM, CHEAP, MEDIUM] + [EXPENSIVE] * 4
        logic = _logic(DefaultMaxChargeLogic, max_grid_charge_rate=0)

        _run(logic, prices)

        [record] = _records(logic, Reason.FILL_UP_IN_CHEAPER_SLOTS)
        assert record.inputs['charge_slots'] == [1]

    def test_explanation(self):
        prices = [CHEAP] * 12 + [EXPENSIVE] * 8
        logic = _logic(DefaultMaxChargeLogic)

        _run(logic, prices)

        text = logic.get_decision_trace().explanation()
        assert 'filled to the 9114 Wh grid charge limit' in text
        assert '8090 Wh are planned in the cheapest slots' in text
        assert '1136 Wh in this one' in text


class TestHourlyAverage:
    """A charge event needs an hour (four 15-minute slots) whose average
    price is above the threshold, not a single expensive slot."""

    def test_single_expensive_slot_is_no_event(self):
        """One slot at 0.40 between cheap ones: the hour averages 0.25,
        not above 0.20 + 0.05. Same result as DefaultLogic."""
        prices = [CHEAP] * 6 + [EXPENSIVE] + [CHEAP] * 9
        default = _logic(DefaultLogic)
        default_settings = _run(default, prices)
        logic = _logic(DefaultMaxChargeLogic)

        settings = _run(logic, prices)

        assert settings == default_settings
        assert not _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        assert not _records(logic, Reason.FILL_UP_IN_CHEAPER_SLOTS)

    def test_two_expensive_slots_start_an_event(self):
        """Two of four slots at 0.40: the hour averages 0.30."""
        prices = [CHEAP] * 6 + [EXPENSIVE] * 2 + [CHEAP] * 8
        logic = _logic(DefaultMaxChargeLogic)

        _run(logic, prices)

        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        # the first window above the threshold: slots 4..7 (0.20, 0.20,
        # 0.40, 0.40); planned before its first expensive slot
        assert record.inputs['high_price_window'] == [4, 7]
        assert record.inputs['high_price_window_average'] == pytest.approx(
            0.30)
        assert record.inputs['high_price_slot'] == 6
        assert record.inputs['charge_slots'] == list(range(6))

    def test_window_is_sliding(self):
        """A peak hour from slot 6 to 9 does not start at a clock hour;
        the sliding window still sees it as one hour at 0.40."""
        prices = [CHEAP] * 6 + [EXPENSIVE] * 4 + [CHEAP] * 6
        logic = _logic(DefaultMaxChargeLogic)

        _run(logic, prices)

        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        assert record.inputs['high_price_slot'] == 6

    def test_hourly_resolution_uses_single_slot(self):
        """At 60-minute resolution one slot is the hour."""
        prices = [CHEAP, CHEAP, EXPENSIVE, CHEAP]
        logic = _logic(DefaultMaxChargeLogic, interval_minutes=60)

        _run(logic, prices)

        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        assert record.inputs['high_price_window'] == [2, 2]
        assert record.inputs['high_price_slot'] == 2

    def test_short_horizon_uses_remaining_slots(self):
        """Two slots after the current one: they form the window."""
        prices = [CHEAP, EXPENSIVE, EXPENSIVE]
        logic = _logic(DefaultMaxChargeLogic)

        _run(logic, prices)

        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        assert record.inputs['high_price_slot'] == 1
        assert record.inputs['charge_slots'] == [0]


class TestSameAsDefault:
    """Without a charge event the result equals DefaultLogic."""

    @pytest.mark.parametrize('prices,soc', [
        # no slot is expensive enough
        ([CHEAP] * 8, EMPTY_SOC),
        ([EXPENSIVE] * 4 + [CHEAP] * 4, 50),
        # already at the grid charge limit
        ([CHEAP] * 4 + [EXPENSIVE] * 4, 90),
        # price falls only
        ([EXPENSIVE, MEDIUM, CHEAP, CHEAP], 30),
    ])
    def test_settings_and_trace_identical(self, prices, soc):
        default = _logic(DefaultLogic)
        default_settings = _run(default, prices, soc=soc)
        logic = _logic(DefaultMaxChargeLogic)
        settings = _run(logic, prices, soc=soc)

        assert settings == default_settings
        assert logic.get_decision_trace().records == \
            default.get_decision_trace().records

    def test_high_price_slot_without_demand_is_no_event(self):
        """Solar covers the expensive slots: nothing to fill for."""
        prices = [CHEAP] * 4 + [EXPENSIVE] * 4
        production = [0] * 4 + [CONSUMPTION + 100] * 4
        default_settings = _run(_logic(DefaultLogic), prices,
                                production=production)
        settings = _run(_logic(DefaultMaxChargeLogic), prices,
                        production=production)
        assert settings == default_settings

    def test_below_minimum_charge_amount(self):
        """Less than min_recharge_amount missing: no charge event."""
        prices = [CHEAP] * 4 + [EXPENSIVE] * 4
        soc = 100 * (LIMIT_WH - 50) / CAPACITY_WH
        default_settings = _run(_logic(DefaultLogic), prices, soc=soc)
        settings = _run(_logic(DefaultMaxChargeLogic), prices, soc=soc)
        assert settings == default_settings


class TestFactory:

    def test_create_logic(self):
        Logic.print_class_message = True
        logic = Logic.create_logic(
            15, {'battery_control': {'type': 'Default_Max_Charge'}},
            datetime.timezone.utc)
        assert isinstance(logic, DefaultMaxChargeLogic)
        assert isinstance(logic, DefaultLogic)
