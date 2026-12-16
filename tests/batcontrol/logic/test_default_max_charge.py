"""battery_control.type default_max_charge (issue #112).

DefaultMaxChargeLogic behaves like DefaultLogic, except that a grid charge
event fills the battery up to max_charging_from_grid_limit. The energy is
planned over the cheapest slots before the first high price slot, each at
most at max_grid_charge_rate, so with 15-minute slots several slots charge.
"""
import datetime

import numpy as np
import pytest

from batcontrol.logic import Logic
from batcontrol.logic.decision_trace import Decision, Outcome, Reason
from batcontrol.logic.default import DefaultLogic
from batcontrol.logic.default_max_charge import DefaultMaxChargeLogic
from batcontrol.logic.logic_interface import PeakShavingConfig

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
        assert 'filling the battery to the 9114 Wh grid charge limit' in text
        assert '8090 Wh planned in the cheapest slots' in text
        assert '1136 Wh in this one' in text
        # fits the Home Assistant state limit of 255 characters together
        # with the mode label and a charge rate clamp note
        assert len(logic.get_decision_trace().status_text()) < 200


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

    def test_one_slot_horizon(self):
        """Regression: a single slot left (end of the price horizon, last
        slot of the schedule preview) raised ZeroDivisionError."""
        default_settings = _run(_logic(DefaultLogic), [CHEAP], soc=30)
        settings = _run(_logic(DefaultMaxChargeLogic), [CHEAP], soc=30)
        assert settings == default_settings


class TestForecastIgnored:
    """Only the prices decide about a charge event (issue #112)."""

    @pytest.mark.parametrize('expensive_consumption', [0, 10])
    def test_full_charge_without_demand_in_expensive_hour(
            self, expensive_consumption):
        """Solar covers the expensive hour or it has hardly any demand:
        DefaultLogic does not charge, the full charge still happens."""
        prices = [CHEAP] * 4 + [EXPENSIVE] * 4
        consumption = [CONSUMPTION] * 4 + [expensive_consumption] * 4
        production = [0] * 4 + [CONSUMPTION + 100] * 4

        default = _run(_logic(DefaultLogic), prices,
                       consumption=consumption, production=production)
        assert not default.charge_from_grid

        logic = _logic(DefaultMaxChargeLogic)
        settings = _run(logic, prices, consumption=consumption,
                        production=production)
        assert settings.charge_from_grid
        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        assert record.inputs['fill_energy'] == pytest.approx(_fill_energy())


class TestHoldAtLimit:
    """At the grid charge limit the battery is held during a charge event
    instead of discharging at the cheap price and being recharged."""

    PRICES = [CHEAP] * 8 + [EXPENSIVE] * 4
    CONSUMPTION_100 = [100] * 12

    def _soc_below_limit(self, wh):
        return 100 * (LIMIT_WH - wh) / CAPACITY_WH

    @pytest.mark.parametrize('missing_wh', [0, 50])
    def test_held_below_minimum(self, missing_wh):
        soc = self._soc_below_limit(missing_wh)
        default = _run(_logic(DefaultLogic), self.PRICES, soc=soc,
                       consumption=self.CONSUMPTION_100)
        assert default.allow_discharge

        logic = _logic(DefaultMaxChargeLogic)
        settings = _run(logic, self.PRICES, soc=soc,
                        consumption=self.CONSUMPTION_100)

        assert not settings.allow_discharge
        assert not settings.charge_from_grid
        assert settings.limit_battery_charge_rate == -1
        [record] = _records(logic, Reason.FILL_UP_LIMIT_HOLD)
        assert record.decisive
        assert record.outcome == Outcome.NO_CHARGE
        assert 'held for more expensive hours' in \
            logic.get_decision_trace().explanation()

    def test_charges_above_minimum(self):
        settings = _run(_logic(DefaultMaxChargeLogic), self.PRICES,
                        soc=self._soc_below_limit(150),
                        consumption=self.CONSUMPTION_100)
        assert settings.charge_from_grid

    def test_always_allow_discharge_level_wins(self):
        """Above always_allow_discharge_limit discharging stays allowed."""
        prices = self.PRICES
        default_settings = _run(_logic(DefaultLogic), prices, soc=95,
                                consumption=self.CONSUMPTION_100)
        settings = _run(_logic(DefaultMaxChargeLogic), prices, soc=95,
                        consumption=self.CONSUMPTION_100)
        assert settings == default_settings
        assert settings.allow_discharge

    def test_no_hold_without_event(self):
        prices = [CHEAP] * 12
        soc = self._soc_below_limit(0)
        default_settings = _run(_logic(DefaultLogic), prices, soc=soc)
        settings = _run(_logic(DefaultMaxChargeLogic), prices, soc=soc)
        assert settings == default_settings


class TestPlanIsKept:
    """Review findings: the plan has to hold when its slots are reached."""

    def test_slot_too_close_to_the_hour_is_not_planned(self):
        """Slots at 0.22 are not 0.05 below the 0.26 hour: they would see
        no charge event of their own, so they are not planned."""
        prices = [CHEAP] + [0.22] * 3 + [0.26] * 4 + [CHEAP] * 4
        logic = _logic(DefaultMaxChargeLogic)

        _run(logic, prices, soc=40)

        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        assert record.inputs['charge_slots'] == [0]

    def test_planned_slot_sees_the_event_itself(self):
        """Every planned slot starts a charge event when it is reached."""
        prices = [MEDIUM] + [CHEAP] * 3 + [EXPENSIVE] * 4 + [CHEAP] * 4
        logic = _logic(DefaultMaxChargeLogic)
        _run(logic, prices)
        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        for slot in record.inputs['charge_slots'][1:]:
            later = _logic(DefaultMaxChargeLogic)
            settings = _run(later, prices[slot:])
            assert settings.charge_from_grid, slot

    def test_unknown_max_rate_near_slot_end(self):
        """Without max_grid_charge_rate the rate stays the fill energy per
        slot length, not the whole energy in the last minute."""
        prices = [CHEAP] * 4 + [EXPENSIVE] * 4
        logic = _logic(DefaultMaxChargeLogic, max_grid_charge_rate=0)

        settings = _run(logic, prices,
                        timestamp=SLOT_START + datetime.timedelta(
                            minutes=14, seconds=50))

        fill = _fill_energy()
        assert settings.charge_from_grid
        assert settings.charge_rate == pytest.approx(
            fill / 0.25 * MULTIPLIER, abs=1)

    def test_window_end_within_horizon(self):
        """A shortened window at the end of the horizon is reported as
        it is, not with the nominal width."""
        logic = _logic(DefaultMaxChargeLogic)
        _run(logic, [CHEAP, EXPENSIVE, EXPENSIVE])
        [record] = _records(logic, Reason.GRID_RECHARGE_FILL_UP)
        assert record.inputs['high_price_window'] == [1, 2]


class TestInteraction:

    def test_keeps_higher_default_rate(self):
        """One cheap slot before 4000 Wh of expensive demand: DefaultLogic
        asks for more than one slot at the maximum rate, the fill-up plan
        for the current slot is 5000 W, so the default decision stays."""
        prices = [CHEAP] + [EXPENSIVE] * 8
        logic = _logic(DefaultMaxChargeLogic)
        settings = _run(logic, prices)
        default_settings = _run(_logic(DefaultLogic), prices)
        assert default_settings.charge_from_grid
        assert default_settings.charge_rate > MAX_RATE
        assert settings == default_settings
        assert not _records(logic, Reason.GRID_RECHARGE_FILL_UP)

    def test_ndarray_prices(self):
        prices = [CHEAP] * 12 + [EXPENSIVE] * 8
        logic = _logic(DefaultMaxChargeLogic)
        calc_input = make_calc_input(
            production=[0] * 20, consumption=[CONSUMPTION] * 20,
            prices=prices, soc=EMPTY_SOC)
        calc_input.prices = np.array(prices)
        assert logic.calculate(calc_input, SLOT_START)
        assert logic.get_inverter_control_settings().charge_rate == MAX_RATE

    def test_negative_prices_are_cheapest(self):
        """911 Wh missing fit into the first negative slot."""
        prices = [0.10, -0.05, -0.05, 0.10] + [EXPENSIVE] * 4
        logic = _logic(DefaultMaxChargeLogic)
        _run(logic, prices, soc=80)
        [record] = _records(logic, Reason.FILL_UP_IN_CHEAPER_SLOTS)
        assert record.inputs['charge_slots'] == [1]

    def test_peak_shaving_skipped_while_charging(self):
        """Grid charging takes priority over peak shaving."""
        peak_shaving = PeakShavingConfig(
            enabled=True, time_active=True, allow_full_battery_after=14)
        prices = [CHEAP] * 12 + [EXPENSIVE] * 8
        logic = _logic(DefaultMaxChargeLogic, peak_shaving=peak_shaving)
        settings = _run(logic, prices, production=[3000] * 12 + [0] * 8,
                        timestamp=SLOT_START.replace(hour=9))
        assert settings.charge_from_grid
        assert settings.limit_battery_charge_rate == -1
        [skip] = [r for r in logic.get_decision_trace().records
                  if r.decision == Decision.PEAK_SHAVING]
        assert skip.reason == Reason.FORCE_CHARGE_ACTIVE


class TestFactory:

    def test_create_logic(self):
        Logic.print_class_message = True
        logic = Logic.create_logic(
            15, {'battery_control': {'type': 'Default_Max_Charge'}},
            datetime.timezone.utc)
        assert isinstance(logic, DefaultMaxChargeLogic)
        assert isinstance(logic, DefaultLogic)
