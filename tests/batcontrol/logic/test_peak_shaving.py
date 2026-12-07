"""Tests for the DefaultLogic peak shaving feature.

Tests cover:
- _calculate_peak_shaving_charge_limit algorithm
- _apply_peak_shaving decision logic
- Full calculate() integration with peak shaving
- Logic factory type selection
"""
import dataclasses
import logging
import unittest
import datetime
import numpy as np

from batcontrol.logic.next import NextLogic
from batcontrol.logic.default import DefaultLogic
from batcontrol.logic.logic import Logic
from batcontrol.logic.logic_interface import (
    CalculationInput,
    CalculationParameters,
    InverterControlSettings,
    PeakShavingConfig,
)
from batcontrol.logic.common import CommonLogic
from batcontrol.logic.decision_trace import Decision
from .helpers import make_logic

# Start of a slot: slot 0 has its full interval left.
_TS = datetime.datetime(2025, 6, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _scale_slot0(values, remaining_fraction):
    """Forecast as core.py hands it to the logic: slot 0 scaled by the
    fraction of the current slot that is still left."""
    return [values[0] * remaining_fraction] + list(values[1:])


logging.basicConfig(level=logging.DEBUG)


class TestPeakShavingAlgorithm(unittest.TestCase):
    """Tests for _calculate_peak_shaving_charge_limit."""

    def setUp(self):
        self.max_capacity = 10000  # 10 kWh
        self.logic = DefaultLogic(timezone=datetime.timezone.utc,
                                  interval_minutes=60)
        self.common = CommonLogic.get_instance(
            charge_rate_multiplier=1.1,
            always_allow_discharge_limit=0.90,
            max_capacity=self.max_capacity,
        )
        self.params = CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            peak_shaving=PeakShavingConfig(
                enabled=True, allow_full_battery_after=14),
        )
        self.logic.set_calculation_parameters(self.params)

    def _make_input(self, production, consumption, stored_energy,
                    free_capacity):
        """Helper to build a CalculationInput."""
        prices = np.zeros(len(production))
        return CalculationInput(
            production=np.array(production, dtype=float),
            consumption=np.array(consumption, dtype=float),
            prices=prices,
            stored_energy=stored_energy,
            stored_usable_energy=stored_energy - self.max_capacity * 0.05,
            free_capacity=free_capacity,
        )

    def test_high_surplus_small_free_capacity(self):
        """High PV surplus, small free capacity -> low charge limit (counter-linear ramp)."""
        # 8 hours until 14:00 starting from 06:00
        # 5000 W PV per slot, 500 W consumption -> 4500 W surplus per slot
        # 8 slots * 4500 Wh = 36000 Wh surplus total
        # free_capacity = 2000 Wh
        # counter-linear ramp: current slot weight=1, total weight=8*9/2=36
        # wh_current = 2 * 2000 / (8 * 9) = 55.5 Wh -> 55 W (60 min intervals)
        production = [5000] * 8 + [0] * 4
        consumption = [500] * 8 + [0] * 4
        calc_input = self._make_input(production, consumption,
                                      stored_energy=8000,
                                      free_capacity=2000)
        ts = datetime.datetime(2025, 6, 20, 6, 0, 0,
                               tzinfo=datetime.timezone.utc)
        limit = self.logic._calculate_peak_shaving_charge_limit(
            calc_input, ts)
        self.assertEqual(limit, 55)

    def test_low_surplus_large_free_capacity(self):
        """Low PV surplus, large free capacity -> no limit (-1)."""
        # 1000 W PV, 800 W consumption -> 200 W surplus
        # 8 slots * 200 Wh = 1600 Wh surplus
        # free_capacity = 5000 Wh -> surplus < free -> no limit
        production = [1000] * 8 + [0] * 4
        consumption = [800] * 8 + [0] * 4
        calc_input = self._make_input(production, consumption,
                                      stored_energy=5000,
                                      free_capacity=5000)
        ts = datetime.datetime(2025, 6, 20, 6, 0, 0,
                               tzinfo=datetime.timezone.utc)
        limit = self.logic._calculate_peak_shaving_charge_limit(
            calc_input, ts)
        self.assertEqual(limit, -1)

    def test_surplus_equals_free_capacity(self):
        """PV surplus exactly matches free capacity -> no limit (-1)."""
        production = [3000] * 8 + [0] * 4
        consumption = [1000] * 8 + [0] * 4
        # surplus per slot = 2000 W, 8 slots = 16000 Wh
        calc_input = self._make_input(production, consumption,
                                      stored_energy=0,
                                      free_capacity=16000)
        ts = datetime.datetime(2025, 6, 20, 6, 0, 0,
                               tzinfo=datetime.timezone.utc)
        limit = self.logic._calculate_peak_shaving_charge_limit(
            calc_input, ts)
        self.assertEqual(limit, -1)

    def test_battery_full(self):
        """Battery full (free_capacity = 0) -> charge limit = 0."""
        production = [5000] * 8 + [0] * 4
        consumption = [500] * 8 + [0] * 4
        calc_input = self._make_input(production, consumption,
                                      stored_energy=10000,
                                      free_capacity=0)
        ts = datetime.datetime(2025, 6, 20, 6, 0, 0,
                               tzinfo=datetime.timezone.utc)
        limit = self.logic._calculate_peak_shaving_charge_limit(
            calc_input, ts)
        self.assertEqual(limit, 0)

    def test_past_target_hour(self):
        """Past target hour -> no limit (-1)."""
        production = [5000] * 8
        consumption = [500] * 8
        calc_input = self._make_input(production, consumption,
                                      stored_energy=5000,
                                      free_capacity=5000)
        ts = datetime.datetime(2025, 6, 20, 15, 0, 0,
                               tzinfo=datetime.timezone.utc)
        limit = self.logic._calculate_peak_shaving_charge_limit(
            calc_input, ts)
        self.assertEqual(limit, -1)

    def test_one_slot_remaining(self):
        """1 slot remaining -> rate for that single slot."""
        # Target is 14:00, current time is 13:00 -> 1 slot
        # PV surplus: 5000 - 500 = 4500 W -> 4500 Wh > free_cap 1000
        # limit = 1000 / 1 = 1000 Wh/slot -> 1000 W
        production = [5000] * 2
        consumption = [500] * 2
        calc_input = self._make_input(production, consumption,
                                      stored_energy=9000,
                                      free_capacity=1000)
        ts = datetime.datetime(2025, 6, 20, 13, 0, 0,
                               tzinfo=datetime.timezone.utc)
        limit = self.logic._calculate_peak_shaving_charge_limit(
            calc_input, ts)
        self.assertEqual(limit, 1000)

    def test_consumption_reduces_surplus(self):
        """High consumption reduces effective PV surplus."""
        # 3000 W PV, 2000 W consumption -> 1000 W surplus
        # 8 slots * 1000 Wh = 8000 Wh surplus
        # free_capacity = 4000 Wh -> surplus > free
        # counter-linear ramp: wh_current = 2*4000/(8*9) = 111.1 Wh -> 111 W
        production = [3000] * 8 + [0] * 4
        consumption = [2000] * 8 + [0] * 4
        calc_input = self._make_input(production, consumption,
                                      stored_energy=6000,
                                      free_capacity=4000)
        ts = datetime.datetime(2025, 6, 20, 6, 0, 0,
                               tzinfo=datetime.timezone.utc)
        limit = self.logic._calculate_peak_shaving_charge_limit(
            calc_input, ts)
        self.assertEqual(limit, 111)

    def test_15min_intervals(self):
        """Test counter-linear ramp with 15-minute intervals.

        production/consumption are Wh ENERGY per slot (already scaled to
        the 15-min slot length by the forecast providers), not average
        power -- see forecastsolar/baseclass.py. They must not be
        multiplied by interval_hours again when summed.
        """
        logic_15 = DefaultLogic(timezone=datetime.timezone.utc,
                                interval_minutes=15)
        logic_15.set_calculation_parameters(self.params)

        # Target 14:00, current 13:00 -> 4 slots of 15 min
        # surplus = 4000 Wh per slot (already energy, no *0.25 needed)
        # total surplus = 4 * 4000 = 16000 Wh > free_capacity = 1000 Wh
        # counter-linear ramp (n=4, ih=0.25):
        #   wh_current = 2*1000/(4*5) = 100 Wh
        #   charge_rate = 100 / 0.25 = 400 W
        production = [4500] * 4
        consumption = [500] * 4
        calc_input = self._make_input(production, consumption,
                                      stored_energy=9000,
                                      free_capacity=1000)
        ts = datetime.datetime(2025, 6, 20, 13, 0, 0,
                               tzinfo=datetime.timezone.utc)
        limit = logic_15._calculate_peak_shaving_charge_limit(
            calc_input, ts)
        self.assertEqual(limit, 400)

    def test_15min_intervals_surplus_unit_regression(self):
        """Regression: 15-min surplus energy must not be scaled by
        interval_hours a second time.

        production/consumption values are Wh per 15-min slot already.
        With the double-scaling bug, a 4-slot window summed to only
        1/4 of the real surplus, so a genuinely capacity-exceeding
        surplus (3200 Wh) was seen as only 800 Wh -- at or under the
        1000 Wh free capacity -- and the function incorrectly skipped
        the cap (-1) instead of applying the counter-linear ramp.
        """
        logic_15 = DefaultLogic(timezone=datetime.timezone.utc,
                                interval_minutes=15)
        logic_15.set_calculation_parameters(self.params)

        # Target 14:00, current 13:00 -> 4 slots of 15 min.
        # surplus = 800 Wh per slot (already energy) -> total = 3200 Wh.
        # free_capacity = 1000 Wh -> surplus (3200) > free (1000):
        # the cap MUST be applied.
        # counter-linear ramp: wh_current = 2*1000/(4*5) = 100 Wh
        #   charge_rate = 100 / 0.25 = 400 W
        production = [800] * 4
        consumption = [0] * 4
        calc_input = self._make_input(production, consumption,
                                      stored_energy=9000,
                                      free_capacity=1000)
        ts = datetime.datetime(2025, 6, 20, 13, 0, 0,
                               tzinfo=datetime.timezone.utc)
        limit = logic_15._calculate_peak_shaving_charge_limit(
            calc_input, ts)
        self.assertEqual(limit, 400)


class TestPeakShavingTimeRuleFollowsForecast(unittest.TestCase):
    """The ramp of the time rule only gives a slot what its PV surplus can
    deliver; what a slot cannot take is moved to the other slots.

    Regression: the ramp was spread by time alone and gives the last slot
    before the target hour the largest share. With PV already declining
    there, the battery was not full at the target hour.
    """

    def setUp(self):
        self.max_capacity = 10000
        self.logic = DefaultLogic(timezone=datetime.timezone.utc,
                                  interval_minutes=60)
        self.common = CommonLogic.get_instance(
            charge_rate_multiplier=1.1,
            always_allow_discharge_limit=0.90,
            max_capacity=self.max_capacity,
        )
        self.logic.set_calculation_parameters(CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            peak_shaving=PeakShavingConfig(
                enabled=True, allow_full_battery_after=14),
        ))

    def _limit(self, surplus, free_capacity, hour, minute=0):
        """Time-rule limit for a surplus forecast (Wh per slot)."""
        calc_input = CalculationInput(
            production=np.array(surplus, dtype=float),
            consumption=np.zeros(len(surplus)),
            prices=np.zeros(len(surplus)),
            stored_energy=self.max_capacity - free_capacity,
            stored_usable_energy=self.max_capacity - free_capacity,
            free_capacity=free_capacity,
        )
        ts = datetime.datetime(2025, 6, 20, hour, minute, 0,
                               tzinfo=datetime.timezone.utc)
        return self.logic._calculate_peak_shaving_charge_limit(calc_input, ts)

    def test_declining_pv_before_target_raises_the_limit(self):
        """12:00, two slots left: 3000 Wh surplus now, 500 Wh in the last
        slot. The plain ramp allows 666 W now and 1333 W later - but the
        last slot only delivers 500 Wh, so 1166 of 2000 Wh would be
        charged. The last slot is planned with its 500 Wh, the other
        1500 Wh have to be charged now."""
        self.assertEqual(self._limit([3000, 500], 2000, hour=12), 1500)

    def test_slot_without_surplus_gets_no_share(self):
        """11:00, three slots, the middle one has no surplus. The 2000 Wh
        are spread over the outer slots with weights 1 and 3."""
        self.assertEqual(self._limit([3000, 0, 3000], 2000, hour=11), 500)

    def test_enough_surplus_everywhere_is_the_plain_ramp(self):
        """Every slot has more surplus than the ramp gives it: unchanged,
        2 * 2000 / (4 * 5) = 200 W."""
        self.assertEqual(
            self._limit([3000, 3000, 3000, 3000], 2000, hour=10), 200)

    def test_low_surplus_in_the_current_slot_moves_energy_later(self):
        """12:00, the current slot delivers only 100 Wh. The remaining
        1900 Wh go to the last slot (weight 2): 950 W now. The limit is
        above this slot's surplus and therefore does not hold PV back."""
        self.assertEqual(self._limit([100, 3000], 2000, hour=12), 950)

    def test_slot_0_counts_with_its_remaining_time(self):
        """12:30: half of slot 0 is left, core.py hands over half of its
        forecast. At R W the battery gets R * 0.5 h now and 2 * R * 1 h in
        the last slot: R = 2000 / 2.5 = 800 W."""
        self.assertEqual(
            self._limit(_scale_slot0([3000, 3000], 0.5), 2000,
                        hour=12, minute=30), 800)

    def test_following_the_limit_fills_the_battery_by_the_target_hour(self):
        """Charge slot by slot with the limit of each cycle, forecast equal
        to reality. PV declines towards the target hour."""
        surplus = [4000, 3500, 2500, 1200, 400, 100]
        free_capacity = 6000.0
        for slot, hour in enumerate(range(8, 14)):
            limit = self._limit(surplus[slot:], free_capacity, hour=hour)
            charged = surplus[slot]
            if limit >= 0:
                charged = min(charged, limit)  # 60-minute slots: W == Wh
            free_capacity -= min(charged, free_capacity)
        # int() truncation of the limit: below 1 Wh per slot
        self.assertLess(free_capacity, len(surplus))

    def test_lowest_rate_filling_capacity(self):
        """Spread evenly, 1500 Wh over the weights 1+2+3 would be 250 W.
        Slot 1 cannot take that (400 Wh / 2 = 200 W), so it is planned
        with its 400 Wh and the other 1100 Wh are spread over the weights
        1 and 3."""
        rate = DefaultLogic._lowest_rate_filling_capacity(
            np.array([1000.0, 400.0, 3000.0]),
            np.array([1.0, 2.0, 3.0]), 1500.0)
        self.assertAlmostEqual(rate, 275.0)


class TestPeakShavingDecision(unittest.TestCase):
    """Tests for _apply_peak_shaving decision logic."""

    def setUp(self):
        self.max_capacity = 10000
        self.logic = DefaultLogic(timezone=datetime.timezone.utc,
                                  interval_minutes=60)
        self.common = CommonLogic.get_instance(
            charge_rate_multiplier=1.1,
            always_allow_discharge_limit=0.90,
            max_capacity=self.max_capacity,
        )
        self.params = CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            peak_shaving=PeakShavingConfig(
                enabled=True, allow_full_battery_after=14,
                time_active=True, price_active=True,
                # required; tests use high prices so no cheap slots
                price_limit=0.05),
        )
        self.logic.set_calculation_parameters(self.params)

    def _make_settings(self, allow_discharge=True, charge_from_grid=False,
                       charge_rate=0, limit_battery_charge_rate=-1):
        return InverterControlSettings(
            allow_discharge=allow_discharge,
            charge_from_grid=charge_from_grid,
            charge_rate=charge_rate,
            limit_battery_charge_rate=limit_battery_charge_rate,
        )

    def _make_input(self, production, consumption, stored_energy,
                    free_capacity):
        # Use high prices (10.0) so no slot is "cheap" - only time-based limit applies.
        prices = np.ones(len(production)) * 10.0
        return CalculationInput(
            production=np.array(production, dtype=float),
            consumption=np.array(consumption, dtype=float),
            prices=prices,
            stored_energy=stored_energy,
            stored_usable_energy=stored_energy - self.max_capacity * 0.05,
            free_capacity=free_capacity,
        )

    def test_nighttime_no_production(self):
        """No production (nighttime) -> peak shaving skipped."""
        settings = self._make_settings()
        calc_input = self._make_input(
            [0, 0, 0, 0], [500, 500, 500, 500],
            stored_energy=5000, free_capacity=5000)
        ts = datetime.datetime(2025, 6, 20, 2, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, -1)

    def test_after_target_hour(self):
        """After target hour -> no change."""
        settings = self._make_settings()
        calc_input = self._make_input(
            [5000, 5000], [500, 500],
            stored_energy=5000, free_capacity=5000)
        ts = datetime.datetime(2025, 6, 20, 15, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, -1)

    def test_force_charge_takes_priority(self):
        """Force charge (MODE -1) -> peak shaving skipped."""
        settings = self._make_settings(
            allow_discharge=False, charge_from_grid=True, charge_rate=3000)
        calc_input = self._make_input(
            [5000] * 8, [500] * 8,
            stored_energy=5000, free_capacity=5000)
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertTrue(result.charge_from_grid)
        self.assertEqual(result.limit_battery_charge_rate, -1)

    def test_always_allow_discharge_region(self):
        """Battery in always_allow_discharge region -> skip peak shaving."""
        settings = self._make_settings()
        # stored_energy=9500 > 10000 * 0.9 = 9000
        calc_input = self._make_input(
            [5000] * 8, [500] * 8,
            stored_energy=9500, free_capacity=500)
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, -1)

    def test_peak_shaving_applies_limit(self):
        """Before target hour, limit calculated -> limit set."""
        settings = self._make_settings()
        # 6 slots (08..14), 5000W PV, 500W consumption -> 4500W surplus
        # surplus Wh = 6 * 4500 = 27000 > free 3000
        # counter-linear ramp: wh_current = 2*3000/(6*7) = 142.8 Wh -> 142 W
        # 142 W < MIN_CHARGE_RATE (500 W) -> PV charging blocked (0 W)
        calc_input = self._make_input(
            [5000] * 8, [500] * 8,
            stored_energy=7000, free_capacity=3000)
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, 0)
        self.assertTrue(result.allow_discharge)

    def test_existing_tighter_limit_kept(self):
        """Existing limit is tighter than a computed limit >= 500 W -> keep existing."""
        # 2 slots left (12:00 -> 14:00), 2000 Wh free -> computed 666 W.
        settings = self._make_settings(limit_battery_charge_rate=600)
        calc_input = self._make_input(
            [5000] * 2 + [0] * 6, [500] * 2 + [0] * 6,
            stored_energy=8000, free_capacity=2000)
        ts = datetime.datetime(2025, 6, 20, 12, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, 600)

    def test_peak_shaving_limit_tighter(self):
        """Peak shaving limit is tighter than existing -> peak shaving limit applied."""
        settings = self._make_settings(limit_battery_charge_rate=5000)
        calc_input = self._make_input(
            [5000] * 8, [500] * 8,
            stored_energy=7000, free_capacity=3000)
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, 0)

    def test_discharge_not_allowed_skips_peak_shaving(self):
        """Discharge not allowed (battery preserved for high-price hours) -> skip."""
        settings = self._make_settings(allow_discharge=False)
        calc_input = self._make_input(
            [5000] * 8, [500] * 8,
            stored_energy=5000, free_capacity=5000)
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, -1)
        self.assertFalse(result.allow_discharge)

    def test_price_limit_none_combined_falls_back_to_time_only(self):
        """price_limit=None with time_active=True, price_active=True -> falls back to time-only.

        The time component does not need price_limit, so combined mode
        remains active with only the time-based limiter. At 08:00 with
        target hour 14 (6 slots remaining) and production 5000 W,
        consumption 500 W, free_capacity 5000 Wh, the counter-linear ramp
        yields 2*5000/(6*7) ~= 238 W, below the 500 W minimum -> 0 W.
        """
        params = CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            peak_shaving=PeakShavingConfig(
                enabled=True, allow_full_battery_after=14,
                time_active=True, price_active=True, price_limit=None),
        )
        self.logic.set_calculation_parameters(params)
        settings = self._make_settings()
        calc_input = self._make_input([5000] * 8, [500] * 8,
                                      stored_energy=5000, free_capacity=5000)
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, 0)

    def test_price_limit_none_price_mode_disables_peak_shaving(self):
        """price_limit=None with time_active=False, price_active=True -> peak shaving disabled.

        'price' mode has no fallback: without a price_limit, there is no
        component to apply, so the entire peak shaving is skipped.
        """
        params = CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            peak_shaving=PeakShavingConfig(
                enabled=True, allow_full_battery_after=14,
                time_active=False, price_active=True, price_limit=None),
        )
        self.logic.set_calculation_parameters(params)
        settings = self._make_settings()
        calc_input = self._make_input([5000] * 8, [500] * 8,
                                      stored_energy=5000, free_capacity=5000)
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, -1)

    def test_currently_in_cheap_slot_no_limit(self):
        """In cheap slot, surplus fits in battery -> no limit applied."""
        settings = self._make_settings()
        prices = np.zeros(8)  # all slots cheap (price=0 <= 0.05)
        # production=200W, surplus=1600 Wh total < free=5000 Wh -> no limit
        calc_input = CalculationInput(
            production=np.array([200] * 8, dtype=float),
            consumption=np.zeros(8, dtype=float),
            prices=prices,
            stored_energy=5000,
            stored_usable_energy=4500,
            free_capacity=5000,
        )
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, -1)

    def test_currently_in_cheap_slot_surplus_overflow(self):
        """In cheap slot, surplus > free capacity -> spread evenly over cheap slots.

        prices all 0 (cheap), production=3000W, consumption=0, 8 slots.
        Total surplus = 8 * 3000 = 24000 Wh > free=5000 Wh.
        Price-based: spread 5000 / 8 slots = 625 W.
        Time-based (mode=combined): counter-linear ramp over 6 slots to
        target hour, current-slot weight 2*5000/(6*7) ~= 238 W.
        min(625, 238) = 238 W < 500 W minimum -> 0 W (blocked).
        """
        settings = self._make_settings()
        prices = np.zeros(8)
        calc_input = CalculationInput(
            production=np.array([3000] * 8, dtype=float),
            consumption=np.zeros(8, dtype=float),
            prices=prices,
            stored_energy=5000,
            stored_usable_energy=4500,
            free_capacity=5000,
        )
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, 0)

    def test_mode_time_only_ignores_price_limit(self):
        """Mode 'time': price_limit=None does not disable peak shaving."""
        params = CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            peak_shaving=PeakShavingConfig(
                enabled=True, allow_full_battery_after=14,
                # price_limit not needed for 'time' mode
                time_active=True, price_active=False, price_limit=None),
        )
        self.logic.set_calculation_parameters(params)
        settings = self._make_settings()
        calc_input = self._make_input([5000] * 8, [500] * 8,
                                      stored_energy=7000, free_capacity=3000)
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        # time-based (n=6): raw = 2*3000/(6*7) = 142 W < MIN_CHARGE_RATE -> blocked (0 W)
        self.assertEqual(result.limit_battery_charge_rate, 0)

    def test_mode_price_only_no_time_limit(self):
        """Mode 'price': only price-based component fires.

        With no cheap slots ahead (prices all 10 > 0.05), price-based
        returns -1 and no limit is applied even if time-based would fire.
        """
        params = CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            peak_shaving=PeakShavingConfig(
                enabled=True, allow_full_battery_after=14,
                time_active=False, price_active=True, price_limit=0.05),
        )
        self.logic.set_calculation_parameters(params)
        settings = self._make_settings()
        # High prices -> no cheap slots -> price-based returns -1 -> no limit
        calc_input = self._make_input([5000] * 8, [500] * 8,
                                      stored_energy=7000, free_capacity=3000)
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        result = self.logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, -1)


class TestPeakShavingDisabled(unittest.TestCase):
    """Test that peak shaving does nothing when disabled."""

    def setUp(self):
        self.max_capacity = 10000
        self.logic = DefaultLogic(timezone=datetime.timezone.utc,
                                  interval_minutes=60)
        self.common = CommonLogic.get_instance(
            charge_rate_multiplier=1.1,
            always_allow_discharge_limit=0.90,
            max_capacity=self.max_capacity,
        )
        self.params = CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            peak_shaving=PeakShavingConfig(
                enabled=False, allow_full_battery_after=14),
        )
        self.logic.set_calculation_parameters(self.params)

    def test_disabled_no_limit(self):
        """peak_shaving_enabled=False -> no change to settings."""
        production = np.array([5000] * 8, dtype=float)
        consumption = np.array([500] * 8, dtype=float)
        prices = np.zeros(8)
        calc_input = CalculationInput(
            production=production,
            consumption=consumption,
            prices=prices,
            stored_energy=5000,
            stored_usable_energy=4500,
            free_capacity=5000,
        )
        ts = datetime.datetime(2025, 6, 20, 8, 0, 0,
                               tzinfo=datetime.timezone.utc)
        self.logic.calculate(calc_input, ts)
        result = self.logic.get_inverter_control_settings()
        # With disabled peak shaving, no limit should be applied
        self.assertEqual(result.limit_battery_charge_rate, -1)


class TestPeakShavingEndToEndViaDefaultLogic(unittest.TestCase):
    """Regression: peak shaving runs end-to-end through DefaultLogic.

    Peak shaving used to live in NextLogic only, so a plain DefaultLogic
    instance never applied a PV charge limit at all.  The feature is now
    part of DefaultLogic, so calculate() must put the limit on the
    inverter control settings without any NextLogic involved.
    """

    MAX_CAPACITY = 10000
    # 08:00 is before allow_full_battery_after=14 -> time limiter active
    TS = datetime.datetime(2025, 6, 20, 8, 0, 0,
                           tzinfo=datetime.timezone.utc)

    def _make_logic(self, peak_shaving_enabled):
        """Build a DefaultLogic via the shared scenario helper."""
        return make_logic(
            DefaultLogic,
            capacity_wh=self.MAX_CAPACITY,
            max_charging_from_grid_limit=0.79,
            always_allow_discharge_limit=0.90,
            min_grid_charge_soc=None,
            preserve_min_grid_charge_soc=False,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            peak_shaving=PeakShavingConfig(
                enabled=peak_shaving_enabled,
                allow_full_battery_after=14,
                time_active=True, price_active=False),
        )

    def _make_calc_input(self):
        """PV surplus that does not fit into the remaining free capacity.

        stored_energy=7000 Wh of 10000 Wh is below the 90%
        always_allow_discharge gate, so discharge stays allowed and peak
        shaving is not skipped.  Flat high prices mean no cheap slot ahead
        and therefore no grid recharge override.
        8 slots * (5000 - 500) Wh = 36000 Wh surplus > 3000 Wh free.
        """
        stored_energy = 7000
        return CalculationInput(
            production=np.array([5000] * 8, dtype=float),
            consumption=np.array([500] * 8, dtype=float),
            prices={slot: 10.0 for slot in range(8)},
            stored_energy=stored_energy,
            stored_usable_energy=stored_energy - self.MAX_CAPACITY * 0.05,
            free_capacity=self.MAX_CAPACITY - stored_energy,
        )

    def test_enabled_peak_shaving_limits_charge_rate(self):
        """peak_shaving.enabled=True -> calculate() sets a charge limit."""
        logic = self._make_logic(peak_shaving_enabled=True)

        self.assertTrue(logic.calculate(self._make_calc_input(), self.TS))

        result = logic.get_inverter_control_settings()
        self.assertTrue(result.allow_discharge)
        self.assertGreaterEqual(result.limit_battery_charge_rate, 0)

    def test_disabled_peak_shaving_leaves_charge_rate_unlimited(self):
        """peak_shaving.enabled=False -> calculate() leaves the limit at -1."""
        logic = self._make_logic(peak_shaving_enabled=False)

        self.assertTrue(logic.calculate(self._make_calc_input(), self.TS))

        result = logic.get_inverter_control_settings()
        self.assertEqual(result.limit_battery_charge_rate, -1)


class TestLogicFactory(unittest.TestCase):
    """Test logic factory type selection."""

    def setUp(self):
        CommonLogic.get_instance(
            charge_rate_multiplier=1.1,
            always_allow_discharge_limit=0.90,
            max_capacity=10000,
        )

    def test_default_type(self):
        """type: default -> DefaultLogic, and never the NextLogic alias.

        NextLogic is only a backwards-compatible subclass alias.  A config
        asking for 'default' must not silently end up on it.
        """
        config = {'battery_control': {'type': 'default'}}
        logic = Logic.create_logic(60, config, datetime.timezone.utc)
        self.assertIsInstance(logic, DefaultLogic)
        self.assertNotIsInstance(logic, NextLogic)

    def test_next_type(self):
        """type: next -> NextLogic."""
        config = {'battery_control': {'type': 'next'}}
        logic = Logic.create_logic(60, config, datetime.timezone.utc)
        self.assertIsInstance(logic, NextLogic)

    def test_next_logic_is_default_logic_subclass(self):
        """NextLogic is kept as a silent alias of DefaultLogic.

        'type: next' in existing configs must keep working and behave
        exactly like 'type: default'.
        """
        self.assertTrue(issubclass(NextLogic, DefaultLogic))

    def test_missing_type_defaults_to_default(self):
        """No type key -> DefaultLogic."""
        config = {}
        logic = Logic.create_logic(60, config, datetime.timezone.utc)
        self.assertIsInstance(logic, DefaultLogic)

    def test_unknown_type_raises(self):
        """Unknown type -> RuntimeError."""
        config = {'battery_control': {'type': 'unknown'}}
        with self.assertRaises(RuntimeError):
            Logic.create_logic(60, config, datetime.timezone.utc)

    def test_expert_tuning_applied_to_next(self):
        """Expert tuning attributes applied to NextLogic."""
        config = {
            'battery_control': {'type': 'next'},
            'battery_control_expert': {
                'round_price_digits': 2,
                'charge_rate_multiplier': 1.5,
            },
        }
        logic = Logic.create_logic(60, config, datetime.timezone.utc)
        self.assertIsInstance(logic, NextLogic)
        self.assertEqual(logic.round_price_digits, 2)


class TestPeakShavingPriceBased(unittest.TestCase):
    """Tests for _calculate_peak_shaving_charge_limit_price_based."""

    def setUp(self):
        self.max_capacity = 10000
        self.interval_minutes = 60
        self.logic = DefaultLogic(timezone=datetime.timezone.utc,
                                  interval_minutes=self.interval_minutes)
        self.common = CommonLogic.get_instance(
            charge_rate_multiplier=1.1,
            always_allow_discharge_limit=0.90,
            max_capacity=self.max_capacity,
        )
        self.params = CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            peak_shaving=PeakShavingConfig(
                enabled=True, allow_full_battery_after=14,
                time_active=False, price_active=True, price_limit=0.05),
        )
        self.logic.set_calculation_parameters(self.params)

    def _make_input(self, production, prices, free_capacity, consumption=None):
        """Helper to build CalculationInput for price-based tests."""
        n = len(production)
        if consumption is None:
            consumption = [0.0] * n
        return CalculationInput(
            production=np.array(production, dtype=float),
            consumption=np.array(consumption, dtype=float),
            prices=np.array(prices, dtype=float),
            stored_energy=self.max_capacity - free_capacity,
            stored_usable_energy=(self.max_capacity - free_capacity) * 0.95,
            free_capacity=free_capacity,
        )

    def test_surplus_exceeds_free_capacity_blocks_charging(self):
        """
        Cheap slots at index 5 and 6 (price=0 <= 0.05).
        Surplus in cheap slots: 3000+3000 = 6000 Wh (interval=1h, consumption=0).
        target_reserve = min(6000, 10000) = 6000 Wh.
        free_capacity = 4000 Wh.
        additional_allowed = 4000 - 6000 = -2000 -> block charging (return 0).
        """
        prices = [10, 10, 10, 8, 3, 0, 0, 1]
        production = [500, 500, 500, 500, 500, 3000, 3000, 500]
        calc_input = self._make_input(production, prices, free_capacity=4000)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, 0)

    def test_partial_reserve_spread_over_slots(self):
        """
        2 cheap slots with 3000 Wh PV surplus each = 6000 Wh total.
        Battery has 8000 Wh free, target_reserve = min(6000, 10000) = 6000 Wh.
        additional_allowed = 8000 - 6000 = 2000 Wh.
        first_cheap_slot = 4 (4 slots before cheap window).
        wh_per_slot = 2000 / 4 = 500 Wh -> rate = 500 W (60 min intervals).
        """
        prices = [10, 10, 10, 10, 0, 0, 1, 2]
        # cheap surplus slots 4,5: 3000W each, interval=1h -> 3000 Wh each
        production = [500, 500, 500, 500, 3000, 3000, 500, 500]
        calc_input = self._make_input(production, prices, free_capacity=8000)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, 500)

    def test_no_cheap_slots_returns_minus_one(self):
        """No cheap slots in prices -> -1."""
        prices = [10, 10, 10, 10, 10, 10]
        production = [3000] * 6
        calc_input = self._make_input(production, prices, free_capacity=5000)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, -1)

    def test_minus_one_is_a_real_threshold(self):
        """price_limit -1 is no off-value (R-K03).

        In SEK/NOK prices below -1 occur. A limit of -1 has to reserve
        room for those slots like any other threshold; it was documented
        as "disables the price rule", which only held in EUR.
        """
        self.logic.set_calculation_parameters(dataclasses.replace(
            self.params, peak_shaving=dataclasses.replace(
                self.params.peak_shaving, price_limit=-1.0)))
        prices = [0.5, 0.4, 0.2, -0.5, -1.2, -1.5, 0.1, 0.3]
        production = [500, 500, 500, 500, 3000, 3000, 500, 500]
        calc_input = self._make_input(production, prices, free_capacity=4000)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        # Same as test_surplus_exceeds_free_capacity_blocks_charging: the
        # slots at -1.2 and -1.5 are cheap and need the free capacity.
        self.assertEqual(result, 0)

    def test_minus_one_without_slots_below_has_no_effect(self):
        """The other side: -1 only matches slots priced at or below -1."""
        self.logic.set_calculation_parameters(dataclasses.replace(
            self.params, peak_shaving=dataclasses.replace(
                self.params.peak_shaving, price_limit=-1.0)))
        prices = [0.5, 0.4, 0.2, -0.5, -0.9, -0.99, 0.1, 0.3]
        production = [500, 500, 500, 500, 3000, 3000, 500, 500]
        calc_input = self._make_input(production, prices, free_capacity=4000)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, -1)

    def test_dict_prices_without_cheap_slot_returns_minus_one(self):
        """Dict prices must be compared by value, not by slot key (regression).

        enumerate(dict) yields the keys, so key 0 <= price_limit used to
        look like a cheap slot.
        """
        prices = {i: 10.0 for i in range(6)}
        calc_input = self._make_input([3000] * 6, [0] * 6, free_capacity=5000)
        calc_input.prices = prices
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, -1)

    def test_dict_prices_behave_like_array(self):
        """A dict with a cheap slot gives the same limit as the numpy array."""
        price_list = [10, 10, 10, 10, 0, 0, 1, 2]
        production = [500, 500, 500, 500, 3000, 3000, 500, 500]
        array_input = self._make_input(production, price_list, free_capacity=8000)
        dict_input = self._make_input(production, price_list, free_capacity=8000)
        dict_input.prices = dict(enumerate(price_list))
        expected = self.logic._calculate_peak_shaving_charge_limit_price_based(array_input, _TS)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(dict_input, _TS)
        self.assertEqual(expected, 500)
        self.assertEqual(result, expected)

    def test_currently_in_cheap_slot_fits_no_limit(self):
        """first_cheap_slot = 0, surplus fits in battery -> -1 (no limit)."""
        prices = [0, 0, 10, 10]
        # surplus per cheap slot = 200W * 1h = 200 Wh each; total = 400 Wh < free 5000
        production = [200, 200, 500, 500]
        calc_input = self._make_input(production, prices, free_capacity=5000)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, -1)

    def test_currently_in_cheap_slot_surplus_overflow_spreads(self):
        """first_cheap_slot = 0, surplus > free capacity -> spread over cheap slots.

        cheap slots: [0, 1], production=4000W each, consumption=0, interval=1h.
        total_surplus = 2 * 4000 = 8000 Wh > free = 5000 Wh.
        _TS is at the slot start, so both slots count 1 h:
        charge_rate = 5000 / 2 h = 2500 W.
        """
        prices = [0, 0, 10, 10]
        production = [4000, 4000, 500, 500]
        calc_input = self._make_input(production, prices, free_capacity=5000)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, 2500)

    def test_zero_pv_surplus_in_cheap_slots_returns_minus_one(self):
        """Cheap slots have no PV surplus (consumption >= production) -> -1."""
        prices = [10, 10, 0, 0]
        production = [500, 500, 200, 200]
        consumption = [500, 500, 300, 300]  # net = 0 or negative in cheap slots
        calc_input = self._make_input(production, prices, free_capacity=5000,
                                      consumption=consumption)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, -1)

    def test_free_capacity_well_above_reserve_gives_rate(self):
        """
        cheap surplus = 1000 Wh, target_reserve = 1000 Wh.
        free_capacity = 6000 Wh -> additional_allowed = 5000 Wh.
        first_cheap_slot = 5 -> wh_per_slot = 1000 W.
        """
        prices = [10, 10, 10, 10, 10, 0, 10]
        production = [500, 500, 500, 500, 500, 1000, 500]
        calc_input = self._make_input(production, prices, free_capacity=6000)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, 1000)

    def test_consumption_reduces_cheap_surplus(self):
        """
        Cheap slot: production=5000W, consumption=3000W -> surplus=2000 Wh.
        target_reserve = 2000, free=5000 -> additional=3000 Wh.
        first_cheap_slot=2 -> rate = 3000/2 = 1500 W.
        """
        prices = [10, 10, 0, 10]
        production = [500, 500, 5000, 500]
        consumption = [200, 200, 3000, 200]
        calc_input = self._make_input(production, prices, free_capacity=5000,
                                      consumption=consumption)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, 1500)

    def test_combine_price_and_time_limits_stricter_wins(self):
        """
        Both limits active (time_active=True, price_active=True): stricter limit wins.
        Setup at 08:00, target 14:00 (6 slots remaining).
        High prices except slot 4 (cheap).
        """
        params_combined = CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            peak_shaving=PeakShavingConfig(
                enabled=True, allow_full_battery_after=14,
                time_active=True, price_active=True, price_limit=0.05),
        )
        logic = DefaultLogic(timezone=datetime.timezone.utc, interval_minutes=60)
        logic.set_calculation_parameters(params_combined)

        ts = datetime.datetime(2025, 6, 20, 8, 0, 0, tzinfo=datetime.timezone.utc)
        prices = np.array([10, 10, 10, 10, 0, 10, 10, 10], dtype=float)
        production = np.array([500, 500, 500, 500, 5000, 5000, 500, 500], dtype=float)
        calc_input = CalculationInput(
            production=production,
            consumption=np.ones(8) * 500,
            prices=prices,
            stored_energy=7000,
            stored_usable_energy=6500,
            free_capacity=3000,
        )
        settings = InverterControlSettings(
            allow_discharge=True, charge_from_grid=False,
            charge_rate=0, limit_battery_charge_rate=-1)
        result = logic._apply_peak_shaving(settings, calc_input, ts)

        # Both limits should be considered; combined must be <= each individually
        price_lim = logic._calculate_peak_shaving_charge_limit_price_based(calc_input, ts)
        time_lim = logic._calculate_peak_shaving_charge_limit(calc_input, ts)
        expected = min(x for x in [price_lim, time_lim] if x >= 0)
        self.assertEqual(result.limit_battery_charge_rate, expected)

    def test_cheap_slot_beyond_production_window_ignored(self):
        """Regression: cheap slots with zero production must NOT trigger a reserve.

        Scenario mirrors the real-world bug message:
          [PeakShaving] Price-based: cheap window at slot 27, reserve=4376 Wh ...

        Slot 27 is nighttime (after the production window ends).  The prices
        array has a cheap slot there, but production is 0 from slot 8 onwards.
        The algorithm must ignore all slots at or beyond the first zero-production
        slot and therefore find no cheap window -> return -1 (no limit).
        """
        # 8 slots with production, then 24 night slots with production=0
        n_day = 8
        n_night = 24
        production = [2000.0] * n_day + [0.0] * n_night
        # Make ONLY the night slots cheap; day slots have high prices
        prices = [10.0] * n_day + [0.0] * n_night
        n = n_day + n_night
        calc_input = CalculationInput(
            production=np.array(production, dtype=float),
            consumption=np.zeros(n, dtype=float),
            prices=np.array(prices, dtype=float),
            stored_energy=self.max_capacity - 5000,
            stored_usable_energy=(self.max_capacity - 5000) * 0.95,
            free_capacity=5000,
        )
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, -1,
                         "Cheap slots after production window end must be ignored")

    def test_cheap_slot_within_production_window_still_triggers_reserve(self):
        """After the bug-fix the production-window limit must not suppress legitimate
        cheap windows that fall inside the production window.

        Cheap slot 4 has production=3000 W (within the window that ends at slot 8).
        The algorithm must still compute a reserve for that slot.
        """
        n_day = 8
        n_night = 16
        production = [500.0] * n_day + [0.0] * n_night
        prices = [10.0] * 4 + [0.0] + [10.0] * (n_day - 5) + [10.0] * n_night
        production[4] = 3000.0  # cheap slot inside production window
        n = n_day + n_night
        calc_input = CalculationInput(
            production=np.array(production, dtype=float),
            consumption=np.zeros(n, dtype=float),
            prices=np.array(prices, dtype=float),
            stored_energy=self.max_capacity - 8000,
            stored_usable_energy=(self.max_capacity - 8000) * 0.95,
            free_capacity=8000,
        )
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        # A limit > 0 must be produced (not -1 and not some invalid value)
        self.assertGreater(result, 0,
                           "Cheap slot inside production window must still trigger a limit")

    def test_15min_currently_in_cheap_slot_surplus_unit_regression(self):
        """Regression: at 15-min resolution, cheap-window surplus must not be
        scaled by interval_hours a second time (production/consumption are
        already Wh energy per slot).

        cheap slots [0, 1], 600 Wh surplus each (real total 1200 Wh) >
        free_capacity 1000 Wh -> a cap MUST be applied. With the
        double-scaling bug the surplus was seen as only 300 Wh (<= free),
        so the function incorrectly returned -1 (no cap).
        """
        logic_15 = DefaultLogic(timezone=datetime.timezone.utc, interval_minutes=15)
        logic_15.set_calculation_parameters(self.params)
        prices = [0, 0, 10, 10]
        production = [600, 600, 500, 500]
        calc_input = self._make_input(production, prices, free_capacity=1000)
        result = logic_15._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        # _TS is at the slot start: slot 0 counts 0.25 h, slot 1 0.25 h.
        # charge_rate = free_capacity / covered_hours = 1000 / 0.5 = 2000 W
        self.assertEqual(result, 2000)

    def test_in_cheap_window_slots_without_surplus_not_counted(self):
        """Cheap slots without PV surplus must not dilute the limit.

        cheap slots [0, 1, 2]; surplus only in 0 and 2 (4000 Wh each) = 8000
        Wh > free 5000 Wh. Slot 1 has none (consumption >= production).
        Covered hours = 1 (slot 0 at slot start) + 1 (slot 2) = 2 h
        -> 5000 / 2 = 2500 W (old formula: 5000 / 3 = 1666 W).
        """
        prices = [0, 0, 0, 10]
        production = [4000, 500, 4000, 500]
        consumption = [0, 500, 0, 0]
        calc_input = self._make_input(production, prices, free_capacity=5000,
                                      consumption=consumption)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(
            calc_input, _TS)
        self.assertEqual(result, 2500)

    def test_in_cheap_window_slot0_without_surplus_not_counted(self):
        """Slot 0 without surplus does not count, not even partly.

        cheap slots [0, 1, 2]; surplus 4000 Wh in slots 1 and 2 = 8000 Wh
        > free 6000 Wh. Covered hours = 1 + 1 = 2 -> 6000 / 2 = 3000 W.
        """
        prices = [0, 0, 0, 10]
        production = [100, 4000, 4000, 500]
        consumption = [500, 0, 0, 0]
        calc_input = self._make_input(production, prices, free_capacity=6000,
                                      consumption=consumption)
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(
            calc_input, _TS)
        self.assertEqual(result, 3000)

    def test_in_cheap_window_slot0_weighted_by_remaining_time_60min(self):
        """Slot 0 counts with the remaining fraction of the hour.

        core.py scales the forecast of slot 0 by the remaining time before
        the logic runs, so the input late in the slot carries the scaled
        value (4000 Wh for the hour -> 1000 Wh for the last quarter).

        cheap slots [0, 1], forecast 4000 and 6000 Wh, free 5000 Wh.
        At 12:00: surplus 10000 Wh > free, 5000 / (1 + 1) = 2500 W.
        At 12:45: surplus 1000 + 6000 Wh > free, 5000 / (0.25 + 1) = 4000 W.
        """
        prices = [0, 0, 10, 10]
        full_slot = [4000, 6000, 500, 500]
        self.assertEqual(
            self.logic._calculate_peak_shaving_charge_limit_price_based(
                self._make_input(full_slot, prices, free_capacity=5000),
                _TS), 2500)
        late_input = self._make_input(
            _scale_slot0(full_slot, 0.25), prices, free_capacity=5000)
        self.assertEqual(
            self.logic._calculate_peak_shaving_charge_limit_price_based(
                late_input, _TS.replace(minute=45)), 4000)

    def test_in_cheap_window_late_slot_surplus_fits_no_limit(self):
        """Late in the slot the scaled surplus of slot 0 is small: if the
        rest fits into the free capacity no limit is needed any more."""
        prices = [0, 0, 10, 10]
        full_slot = [4000, 4000, 500, 500]
        late_input = self._make_input(
            _scale_slot0(full_slot, 0.25), prices, free_capacity=5000)
        self.assertEqual(
            self.logic._calculate_peak_shaving_charge_limit_price_based(
                late_input, _TS.replace(minute=45)), -1)

    def test_in_cheap_window_slot0_weighted_by_remaining_time_15min(self):
        """Same at 15 minute resolution (interval 0.25 h).

        cheap slots [0, 1], forecast 600 and 900 Wh, free 1000 Wh.
        At 12:00: surplus 1500 Wh > free, 1000 / (0.25 + 0.25) = 2000 W.
        At 12:10 slot 0 has 5 min = 1/12 h left and its forecast is scaled
        to a third (200 Wh): surplus 1100 Wh > free,
        1000 / (1/12 + 0.25) = 1000 / (1/3) = 3000 W.
        """
        logic_15 = DefaultLogic(timezone=datetime.timezone.utc, interval_minutes=15)
        logic_15.set_calculation_parameters(self.params)
        prices = [0, 0, 10, 10]
        full_slot = [600, 900, 500, 500]
        self.assertEqual(
            logic_15._calculate_peak_shaving_charge_limit_price_based(
                self._make_input(full_slot, prices, free_capacity=1000),
                _TS), 2000)
        late_input = self._make_input(
            _scale_slot0(full_slot, 1 / 3), prices, free_capacity=1000)
        self.assertEqual(
            logic_15._calculate_peak_shaving_charge_limit_price_based(
                late_input, _TS.replace(minute=10)), 3000)

    def test_before_cheap_window_slot0_weighted_by_remaining_time_60min(self):
        """Before the window slot 0 counts with its remaining time, too.

        Reserve 6000 Wh (slots 2 and 3), free 8000 Wh -> 2000 Wh allowed.
        At 12:00: 2000 / (1 + 1) = 1000 W.
        At 12:45: 2000 / (0.25 + 1) = 1600 W (slot 0 as a full slot: 1000 W,
        the allowed energy would not be used up).
        """
        prices = [10, 10, 0, 0, 10]
        full_slot = [2000, 2000, 3000, 3000, 500]
        self.assertEqual(
            self.logic._calculate_peak_shaving_charge_limit_price_based(
                self._make_input(full_slot, prices, free_capacity=8000),
                _TS), 1000)
        late_input = self._make_input(
            _scale_slot0(full_slot, 0.25), prices, free_capacity=8000)
        self.assertEqual(
            self.logic._calculate_peak_shaving_charge_limit_price_based(
                late_input, _TS.replace(minute=45)), 1600)

    def test_before_cheap_window_slot0_weighted_by_remaining_time_15min(self):
        """Same at 15 minute resolution, the window starts in the next slot.

        Reserve 1500 Wh (slots 1 and 2), free 1750 Wh -> 250 Wh allowed.
        At 12:00: 250 / 0.25 = 1000 W.
        At 12:07:30 half of slot 0 is left: 250 / 0.125 = 2000 W.
        """
        logic_15 = DefaultLogic(timezone=datetime.timezone.utc, interval_minutes=15)
        logic_15.set_calculation_parameters(self.params)
        prices = [10, 0, 0, 10]
        full_slot = [600, 750, 750, 500]
        self.assertEqual(
            logic_15._calculate_peak_shaving_charge_limit_price_based(
                self._make_input(full_slot, prices, free_capacity=1750),
                _TS), 1000)
        late_input = self._make_input(
            _scale_slot0(full_slot, 0.5), prices, free_capacity=1750)
        self.assertEqual(
            logic_15._calculate_peak_shaving_charge_limit_price_based(
                late_input, _TS.replace(minute=7, second=30)), 2000)

    def test_negative_free_capacity_with_surplus_blocks_charging(self):
        """The inverter can report a SoC above max_soc, so the free capacity
        is negative. It counts as a full battery: inside the cheap window
        with a PV surplus the rule blocks PV charging (0 W), it must not
        return a negative value that the caller drops as "no limit"."""
        prices = [0, 0, 10]
        production = [3000, 3000, 0]
        for free_capacity in (-50, 0):
            calc_input = self._make_input(production, prices,
                                          free_capacity=free_capacity)
            self.assertEqual(
                self.logic._calculate_peak_shaving_charge_limit_price_based(
                    calc_input, _TS), 0)

    def test_negative_free_capacity_before_cheap_window_blocks_charging(self):
        prices = [10, 0, 0]
        production = [3000, 3000, 3000]
        calc_input = self._make_input(production, prices, free_capacity=-50)
        self.assertEqual(
            self.logic._calculate_peak_shaving_charge_limit_price_based(
                calc_input, _TS), 0)

    def test_negative_free_capacity_without_surplus_slot_no_limit(self):
        """Regression: free capacity < 0 and no cheap slot with surplus must
        not divide by zero (slot 0 cheap, PV below consumption)."""
        prices = [0, 10, 10]
        production = [100, 0, 0]
        consumption = [500, 0, 0]
        calc_input = self._make_input(production, prices, free_capacity=-50,
                                      consumption=consumption)
        self.assertEqual(
            self.logic._calculate_peak_shaving_charge_limit_price_based(
                calc_input, _TS), -1)

    def test_apply_peak_shaving_late_in_cheap_slot(self):
        """Through _apply_peak_shaving: slot 0 weighted by remaining time;
        the record carries the price limit. Slot 0 is given as core.py
        passes it at 12:45: the hourly 4000 Wh scaled to the last quarter."""
        prices = [0, 0, 10, 10]
        production = _scale_slot0([4000, 6000, 500, 500], 0.25)
        late = _TS.replace(minute=45)

        def run(free_capacity):
            logic = DefaultLogic(timezone=datetime.timezone.utc,
                                 interval_minutes=60)
            logic.set_calculation_parameters(self.params)
            calc_input = self._make_input(production, prices, free_capacity)
            settings = InverterControlSettings(
                allow_discharge=True, charge_from_grid=False,
                charge_rate=0, limit_battery_charge_rate=-1)
            result = logic._apply_peak_shaving(settings, calc_input, late)
            record = [r for r in logic.get_decision_trace().records
                      if r.decision == Decision.PEAK_SHAVING][-1]
            return result, record

        result, record = run(5000)  # 5000 / (0.25 + 1) = 4000 W
        self.assertEqual(result.limit_battery_charge_rate, 4000)
        self.assertEqual(record.inputs['price_limit_w'], 4000)

        # 1100 / 1.25 = 880 W; above the 500 W minimum, so not blocked
        # (less free capacity would be the always-allow-discharge region)
        result, record = run(1100)
        self.assertEqual(result.limit_battery_charge_rate, 880)
        self.assertEqual(record.inputs['price_limit_w'], 880)
        self.assertFalse(record.inputs['blocked_below_min_rate'])

    def test_15min_before_cheap_window_reserve_unit_regression(self):
        """Regression: the pre-cheap-window reserve must use the real (not
        interval_hours-scaled) surplus energy, otherwise it under-reserves
        capacity and lets too much PV through before the cheap window.

        cheap slots [2, 3], 600 Wh surplus each (real total 1200 Wh).
        free_capacity = 1500 Wh -> additional_allowed = 1500 - 1200 = 300 Wh,
        spread over 2 pre-window slots -> 150 Wh/slot -> 600 W.
        With the double-scaling bug the reserve was seen as only 300 Wh,
        giving additional_allowed = 1200 Wh -> 2400 W (4x too loose).
        """
        logic_15 = DefaultLogic(timezone=datetime.timezone.utc, interval_minutes=15)
        logic_15.set_calculation_parameters(self.params)
        prices = [10, 10, 0, 0]
        production = [300, 300, 600, 600]
        calc_input = self._make_input(production, prices, free_capacity=1500)
        result = logic_15._calculate_peak_shaving_charge_limit_price_based(calc_input, _TS)
        self.assertEqual(result, 600)


class TestPeakShavingMinChargeRate(unittest.TestCase):
    """Tests for the minimum charge rate enforcement in _apply_peak_shaving.

    The enforcement uses CommonLogic.enforce_min_pv_charge_rate() which applies
    the module-level MIN_CHARGE_RATE constant from common.py.
    A computed limit of 0 (block charging entirely) must never be raised.
    """

    _MAX_CAPACITY = 10000  # Wh

    def _make_logic(self):
        CommonLogic.get_instance(
            charge_rate_multiplier=1.1,
            always_allow_discharge_limit=0.90,
            max_capacity=self._MAX_CAPACITY,
        )
        logic = DefaultLogic(timezone=datetime.timezone.utc, interval_minutes=60)
        params = CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self._MAX_CAPACITY,
            peak_shaving=PeakShavingConfig(
                enabled=True, allow_full_battery_after=14, time_active=True, price_active=False),
        )
        logic.set_calculation_parameters(params)
        return logic

    def _make_input(self, production, consumption, free_capacity,
                    stored_energy=None):
        """Helper - prices unused for time-mode tests.

        stored_energy defaults to half of max_capacity so it stays well below
        the always_allow_discharge threshold (90% * 10 000 = 9 000 Wh),
        allowing _apply_peak_shaving to proceed without being skipped.
        free_capacity and stored_energy are intentionally decoupled here
        to isolate the charge-limit computation from the guard check.
        """
        if stored_energy is None:
            stored_energy = self._MAX_CAPACITY * 0.5  # 5 000 Wh - below gate
        n = len(production)
        return CalculationInput(
            production=np.array(production, dtype=float),
            consumption=np.array(consumption, dtype=float),
            prices=np.zeros(n),
            stored_energy=float(stored_energy),
            stored_usable_energy=float(stored_energy),
            free_capacity=float(free_capacity),
        )

    def test_low_positive_limit_blocked_below_min_charge_rate(self):
        """A computed limit below MIN_CHARGE_RATE blocks PV charging (0 W)."""
        logic = self._make_logic()
        # 8 slots until 14:00 from 06:00, small free capacity (200 Wh)
        # -> raw limit = 200 / 8 = 25 W, well below MIN_CHARGE_RATE (500 W)
        production = [5000] * 8 + [0] * 4
        consumption = [500] * 8 + [0] * 4
        calc_input = self._make_input(production, consumption, free_capacity=200)
        ts = datetime.datetime(2025, 6, 20, 6, 0, 0, tzinfo=datetime.timezone.utc)
        settings = InverterControlSettings(
            allow_discharge=True, charge_from_grid=False,
            charge_rate=0, limit_battery_charge_rate=-1)

        result = logic._apply_peak_shaving(settings, calc_input, ts)

        self.assertEqual(result.limit_battery_charge_rate, 0)

    def test_limit_released_at_min_charge_rate(self):
        """A computed limit of exactly MIN_CHARGE_RATE is applied, not blocked.

        n=2 (12:00->14:00), free 1500 Wh: raw = 2*1500/(2*3) = 500 W.
        """
        from batcontrol.logic.common import MIN_CHARGE_RATE
        logic = self._make_logic()
        production = [5000] * 2 + [0] * 4
        consumption = [500] * 2 + [0] * 4
        calc_input = self._make_input(production, consumption, free_capacity=1500)
        ts = datetime.datetime(2025, 6, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)
        settings = InverterControlSettings(
            allow_discharge=True, charge_from_grid=False,
            charge_rate=0, limit_battery_charge_rate=-1)

        result = logic._apply_peak_shaving(settings, calc_input, ts)

        self.assertEqual(result.limit_battery_charge_rate, MIN_CHARGE_RATE)

    def test_trace_records_computed_limit_when_blocked(self):
        """The PEAK_SHAVING record shows computed limit and the block."""
        logic = self._make_logic()
        production = [5000] * 8 + [0] * 4
        consumption = [500] * 8 + [0] * 4
        calc_input = self._make_input(production, consumption, free_capacity=200)
        ts = datetime.datetime(2025, 6, 20, 6, 0, 0, tzinfo=datetime.timezone.utc)
        settings = InverterControlSettings(
            allow_discharge=True, charge_from_grid=False,
            charge_rate=0, limit_battery_charge_rate=-1)

        logic._apply_peak_shaving(settings, calc_input, ts)

        record = [r for r in logic.get_decision_trace().records
                  if r.decision == Decision.PEAK_SHAVING][-1]
        self.assertEqual(record.inputs['final_limit_w'], 0)
        self.assertGreater(record.inputs['computed_limit_w'], 0)
        self.assertLess(record.inputs['computed_limit_w'], 500)
        self.assertTrue(record.inputs['blocked_below_min_rate'])

    def test_limit_above_min_charge_rate_kept_unchanged(self):
        """A computed limit already above MIN_CHARGE_RATE must not be altered.

        Use n=2 (12:00->14:00) with 2000 Wh free:
          raw = 2*2000/(2*3) / 1h = 4000/6 = 666.6 -> 666 W > MIN_CHARGE_RATE (500 W).
        """
        from batcontrol.logic.common import MIN_CHARGE_RATE
        logic = self._make_logic()
        # 2 slots remaining (12:00 -> 14:00), free_capacity=2000 Wh
        # raw counter-linear limit = 2*2000/(2*3) = 666 W > MIN_CHARGE_RATE
        production = [5000] * 2 + [0] * 4
        consumption = [500] * 2 + [0] * 4
        calc_input = self._make_input(production, consumption, free_capacity=2000)
        ts = datetime.datetime(2025, 6, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)
        settings = InverterControlSettings(
            allow_discharge=True, charge_from_grid=False,
            charge_rate=0, limit_battery_charge_rate=-1)

        result = logic._apply_peak_shaving(settings, calc_input, ts)

        self.assertGreater(result.limit_battery_charge_rate, MIN_CHARGE_RATE)
        self.assertEqual(result.limit_battery_charge_rate, 666)

    def test_zero_limit_not_raised(self):
        """A computed limit of 0 (block charging) must stay 0."""
        logic = self._make_logic()
        production = [5000] * 8 + [0] * 4
        consumption = [500] * 8 + [0] * 4
        # free_capacity = 0 -> battery full -> raw limit = 0
        calc_input = self._make_input(production, consumption, free_capacity=0)
        ts = datetime.datetime(2025, 6, 20, 6, 0, 0, tzinfo=datetime.timezone.utc)
        settings = InverterControlSettings(
            allow_discharge=True, charge_from_grid=False,
            charge_rate=0, limit_battery_charge_rate=-1)

        result = logic._apply_peak_shaving(settings, calc_input, ts)

        self.assertEqual(result.limit_battery_charge_rate, 0)



class TestProductionWindowEnd(unittest.TestCase):
    """A7: production window ends below 50 W, not only at exactly 0."""

    def setUp(self):
        self.logic = DefaultLogic(timezone=datetime.timezone.utc,
                                  interval_minutes=60)
        CommonLogic.get_instance(
            charge_rate_multiplier=1.1, always_allow_discharge_limit=0.90,
            max_capacity=10000)
        self.logic.set_calculation_parameters(CalculationParameters(
            max_charging_from_grid_limit=0.79, min_price_difference=0.05,
            min_price_difference_rel=0.2, max_capacity=10000,
            peak_shaving=PeakShavingConfig(
                enabled=True, allow_full_battery_after=14,
                time_active=False, price_active=True, price_limit=0.05)))

    def _input(self, production, prices, free_capacity=1000):
        return CalculationInput(
            production=np.array(production, dtype=float),
            consumption=np.zeros(len(production)),
            prices=np.array(prices, dtype=float),
            stored_energy=10000 - free_capacity,
            stored_usable_energy=10000 - free_capacity,
            free_capacity=free_capacity)

    def test_tiny_night_values_do_not_extend_window(self):
        production = [3000] * 6 + [0.5] * 14 + [3000] * 6
        prices = [0.30] * 20 + [0.01] * 6
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(
            self._input(production, prices), _TS)
        self.assertEqual(result, -1)

    def test_window_with_exact_zero_still_ends(self):
        production = [3000] * 6 + [0] * 14 + [3000] * 6
        prices = [0.30] * 20 + [0.01] * 6
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(
            self._input(production, prices), _TS)
        self.assertEqual(result, -1)

    def test_cheap_slot_inside_window_still_limits(self):
        production = [3000] * 6 + [0.5] * 14
        prices = [0.30] * 3 + [0.01] * 3 + [0.30] * 14
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(
            self._input(production, prices, free_capacity=1000), _TS)
        self.assertEqual(result, 0)

    def test_small_slot0_does_not_close_window(self):
        """Slot 0 is scaled by the remaining slot time and may be tiny."""
        production = [5.0] + [3000] * 5 + [0] * 4
        prices = [0.30] * 3 + [0.01] * 2 + [0.30] * 5
        result = self.logic._calculate_peak_shaving_charge_limit_price_based(
            self._input(production, prices, free_capacity=1000), _TS)
        self.assertEqual(result, 0)


class TestDefaultLogicGridRechargeLogging(unittest.TestCase):
    """Tests recharge decision logging for DefaultLogic."""

    def setUp(self):
        self.max_capacity = 10000
        self.logic = DefaultLogic(timezone=datetime.timezone.utc,
                                  interval_minutes=60)
        CommonLogic.get_instance(
            charge_rate_multiplier=1.1,
            always_allow_discharge_limit=0.80,
            max_capacity=self.max_capacity,
        )
        self.logic.set_calculation_parameters(CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            peak_shaving=PeakShavingConfig(enabled=False),
        ))

    def _make_grid_charge_input(self):
        """Build an input that triggers grid charging."""
        stored_energy = 2000
        stored_usable_energy = stored_energy - self.max_capacity * 0.05
        return CalculationInput(
            consumption=np.array([1000, 2000, 1500]),
            production=np.array([0, 0, 0]),
            prices={0: 0.20, 1: 0.35, 2: 0.30},
            stored_energy=stored_energy,
            stored_usable_energy=stored_usable_energy,
            free_capacity=self.max_capacity - stored_energy,
        )

    def test_grid_recharge_decision_is_logged(self):
        """DefaultLogic logs the shared grid recharge decision summary."""
        calc_input = self._make_grid_charge_input()

        calc_timestamp = datetime.datetime(2025, 6, 20, 12, 30, 0,
                                           tzinfo=datetime.timezone.utc)
        with self.assertLogs('batcontrol.logic.default', level='INFO') as logs:
            self.assertTrue(self.logic.calculate(calc_input, calc_timestamp))

        result = self.logic.get_inverter_control_settings()
        self.assertTrue(result.charge_from_grid)
        log_output = '\n'.join(logs.output)
        expected_stored_usable_energy = (
            f'stored_usable_energy={calc_input.stored_usable_energy:.1f} Wh'
        )
        self.assertIn('[Rule] Grid recharge decision:', log_output)
        self.assertIn('current_price=0.200', log_output)
        self.assertIn(expected_stored_usable_energy, log_output)
        self.assertIn('charge_rate=', log_output)

    def test_min_grid_charge_soc_increases_recharge_energy(self):
        """DefaultLogic applies the optional minimum grid-charge SoC target."""
        self.logic.set_calculation_parameters(CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            min_grid_charge_soc=0.55,
            peak_shaving=PeakShavingConfig(enabled=False),
        ))
        calc_input = self._make_grid_charge_input()
        calc_timestamp = datetime.datetime(2025, 6, 20, 12, 0, 0,
                                           tzinfo=datetime.timezone.utc)

        self.assertTrue(self.logic.calculate(calc_input, calc_timestamp))
        calc_output = self.logic.get_calculation_output()

        self.assertAlmostEqual(calc_output.required_recharge_energy, 3600.0)

    def test_min_grid_charge_soc_blocks_discharge_during_cheap_window(self):
        """DefaultLogic expert option preserves battery before expensive demand."""
        self.logic.set_calculation_parameters(CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            min_grid_charge_soc=0.55,
            preserve_min_grid_charge_soc=True,
            peak_shaving=PeakShavingConfig(enabled=False),
        ))
        stored_energy = 5000
        stored_usable_energy = stored_energy - self.max_capacity * 0.05
        calc_input = CalculationInput(
            consumption=np.array([1000, 1000, 2000]),
            production=np.array([0, 0, 0]),
            prices={0: 0.10, 1: 0.11, 2: 0.30},
            stored_energy=stored_energy,
            stored_usable_energy=stored_usable_energy,
            free_capacity=self.max_capacity - stored_energy,
        )
        calc_timestamp = datetime.datetime(2025, 6, 20, 22, 0, 0,
                                           tzinfo=datetime.timezone.utc)

        self.assertTrue(self.logic.calculate(calc_input, calc_timestamp))
        result = self.logic.get_inverter_control_settings()
        calc_output = self.logic.get_calculation_output()

        self.assertFalse(result.allow_discharge)
        self.assertTrue(result.charge_from_grid)
        self.assertGreater(calc_output.required_recharge_energy, 0)
        self.assertGreater(calc_output.reserved_energy, 2000)

    def test_min_grid_charge_soc_does_not_block_discharge_at_high_price(self):
        """DefaultLogic does not preserve battery when current price is high."""
        self.logic.set_calculation_parameters(CalculationParameters(
            max_charging_from_grid_limit=0.79,
            min_price_difference=0.05,
            min_price_difference_rel=0.2,
            max_capacity=self.max_capacity,
            min_grid_charge_soc=0.55,
            preserve_min_grid_charge_soc=True,
            peak_shaving=PeakShavingConfig(enabled=False),
        ))
        stored_energy = 5000
        stored_usable_energy = stored_energy - self.max_capacity * 0.05
        calc_input = CalculationInput(
            consumption=np.array([1000, 1000, 2000]),
            production=np.array([0, 0, 0]),
            prices={0: 0.30, 1: 0.10, 2: 0.10},
            stored_energy=stored_energy,
            stored_usable_energy=stored_usable_energy,
            free_capacity=self.max_capacity - stored_energy,
        )
        calc_timestamp = datetime.datetime(2025, 6, 20, 6, 0, 0,
                                           tzinfo=datetime.timezone.utc)

        self.assertTrue(self.logic.calculate(calc_input, calc_timestamp))
        result = self.logic.get_inverter_control_settings()

        self.assertTrue(result.allow_discharge)
        self.assertFalse(result.charge_from_grid)


class TestSolarLimitIntegration(unittest.TestCase):
    """Integration tests for the solar_cap rule via DefaultLogic.

    Logic instances are built with tests/batcontrol/logic/helpers.py's
    make_logic(), extended to accept a full PeakShavingConfig directly.
    max_capacity=10000 throughout (matches the CommonLogic setup used by
    the rest of this file).

    Shared clip scenario (headroom=1.0, interval=1h, slot0_hours=1.0,
    i.e. calc_timestamp on the hour):
        production = [9000, 9000, 9000, 0], consumption = [400]*4
        surplus    = 8600 W/slot for slots 0..2 (prod_end=3)
        feed_allow = 6000 Wh/slot (feed_in_limit_w=6000)
        clip       = 2600 Wh/slot -> currently clipping (first_clip=0)
        floor      = clip_wh[0] / 1.0 = 2600 W
        total_surplus (raw) = 3 * 8600 = 25800 Wh
        remaining_clip      = 3 * 2600 = 7800 Wh
    """

    PRODUCTION = [9000, 9000, 9000, 0]
    CONSUMPTION = [400, 400, 400, 400]
    FEED_IN_LIMIT_W = 6000
    MAX_CAPACITY = 10000
    TS = datetime.datetime(2025, 6, 20, 11, 0, tzinfo=datetime.timezone.utc)

    def _make_settings(self, allow_discharge=True, charge_from_grid=False,
                       charge_rate=0, limit_battery_charge_rate=-1):
        return InverterControlSettings(
            allow_discharge=allow_discharge,
            charge_from_grid=charge_from_grid,
            charge_rate=charge_rate,
            limit_battery_charge_rate=limit_battery_charge_rate,
        )

    def _make_calc_input(self, free_capacity, production=None,
                         consumption=None, prices=None):
        production = production if production is not None else self.PRODUCTION
        consumption = consumption if consumption is not None else self.CONSUMPTION
        stored_energy = self.MAX_CAPACITY - free_capacity
        if prices is None:
            prices = np.zeros(len(production))
        return CalculationInput(
            production=np.array(production, dtype=float),
            consumption=np.array(consumption, dtype=float),
            prices=np.array(prices, dtype=float),
            stored_energy=stored_energy,
            stored_usable_energy=stored_energy,
            free_capacity=free_capacity,
        )

    def _make_logic(self, peak_shaving):
        return make_logic(DefaultLogic, capacity_wh=self.MAX_CAPACITY,
                          peak_shaving=peak_shaving)

    def test_floor_overrides_time_cap(self):
        """Floor (2600 W) overrides the time-ramp cap while clipping now.

        free_capacity=9500 Wh (battery mostly empty), time_active only
        (price_active off).
        Time ramp: n=3 slots to 14:00 (target hour), free=9500 Wh
          expected_surplus = 3*8600 = 25800 Wh > free -> ramp applies
          wh_current = 2*9500/(3*4) = 1583.3 -> 1583 W
        Solar rule: scarcity (25800 > 9500 free), and free(9500) >
          remaining_clip(7800) -> extra=1700, remaining_prod_h=3
          cap = 2600 + 1700/3 = 3166 W; floor stays 2600 W.
        merge_limits(2600, [1583, 3166]) = max(2600, 1583) = 2600.
        """
        peak_shaving = PeakShavingConfig(
            enabled=True, time_active=True, price_active=False,
            solar_cap_active=True, feed_in_limit_w=self.FEED_IN_LIMIT_W,
            allow_full_battery_after=14)
        logic = self._make_logic(peak_shaving)
        calc_input = self._make_calc_input(free_capacity=9500)
        settings = self._make_settings()

        result = logic._apply_peak_shaving(settings, calc_input, self.TS)
        self.assertEqual(result.limit_battery_charge_rate, 1583)

        result = logic._apply_solar_limit(result, calc_input, self.TS)
        self.assertEqual(result.limit_battery_charge_rate, 2600)
        self.assertGreater(result.limit_battery_charge_rate, 1583)

    def test_floor_overrides_price_cap_zero(self):
        """Floor overrides a blocking (0 W) price cap while clipping now.

        free_capacity=5000 Wh. Price rule (price_active, price_limit=0.05):
        the only cheap slot is index 2 (price 0), first_cheap_slot=2 > 0
        -> reserve = surplus[2] = 8600 Wh, additional_allowed = 5000-8600
        < 0 -> price cap = 0 (block PV charging).
        Solar rule: scarcity, free(5000) <= remaining_clip(7800)
        -> cap == floor == 2600 W.
        merge_limits(2600, [0, 2600]) = max(2600, min(0, 2600)) = 2600.
        """
        peak_shaving = PeakShavingConfig(
            enabled=True, time_active=False, price_active=True,
            price_limit=0.05, solar_cap_active=True,
            feed_in_limit_w=self.FEED_IN_LIMIT_W, allow_full_battery_after=14)
        logic = self._make_logic(peak_shaving)
        prices = [10.0, 10.0, 0.0, 10.0]
        calc_input = self._make_calc_input(free_capacity=5000, prices=prices)
        settings = self._make_settings()

        result = logic._apply_peak_shaving(settings, calc_input, self.TS)
        self.assertEqual(result.limit_battery_charge_rate, 0)

        result = logic._apply_solar_limit(result, calc_input, self.TS)
        self.assertEqual(result.limit_battery_charge_rate, 2600)

    def test_neutral_by_default(self):
        """solar_cap_active=False -> _apply_solar_limit is a no-op.

        Same setup as test_floor_overrides_time_cap, but with the solar
        switch off: the settings after _apply_solar_limit must be
        bit-identical to the settings right after _apply_peak_shaving.
        """
        peak_shaving = PeakShavingConfig(
            enabled=True, time_active=True, price_active=False,
            solar_cap_active=False, feed_in_limit_w=self.FEED_IN_LIMIT_W,
            allow_full_battery_after=14)
        logic = self._make_logic(peak_shaving)
        calc_input = self._make_calc_input(free_capacity=9500)
        settings = self._make_settings()

        before = logic._apply_peak_shaving(settings, calc_input, self.TS)
        before_snapshot = InverterControlSettings(
            allow_discharge=before.allow_discharge,
            charge_from_grid=before.charge_from_grid,
            charge_rate=before.charge_rate,
            limit_battery_charge_rate=before.limit_battery_charge_rate,
        )

        after = logic._apply_solar_limit(before, calc_input, self.TS)
        self.assertEqual(after, before_snapshot)

    def test_high_soc_solar_floor_still_applies(self):
        """always_allow_discharge region: peak shaving skips, solar acts.

        free_capacity=500 Wh -> stored=9500/10000=95% >= 90% threshold
        -> _apply_peak_shaving skips (limit stays -1).
        Solar rule: scarcity, free(500) <= remaining_clip(7800)
        -> cap == floor == 2600 W. merge_limits(2600, [-1, 2600]) = 2600.
        """
        peak_shaving = PeakShavingConfig(
            enabled=True, time_active=True, price_active=False,
            solar_cap_active=True, feed_in_limit_w=self.FEED_IN_LIMIT_W,
            allow_full_battery_after=14)
        logic = self._make_logic(peak_shaving)
        calc_input = self._make_calc_input(free_capacity=500)
        settings = self._make_settings()

        result = logic._apply_peak_shaving(settings, calc_input, self.TS)
        self.assertEqual(result.limit_battery_charge_rate, -1)

        result = logic._apply_solar_limit(result, calc_input, self.TS)
        self.assertEqual(result.limit_battery_charge_rate, 2600)

    def test_past_allow_full_battery_after_solar_floor_still_applies(self):
        """Past the target hour: peak shaving skips, solar floor still acts.

        ts hour=15 >= allow_full_battery_after=14 -> _apply_peak_shaving
        skips (limit stays -1). free_capacity=5000 Wh gives the same
        scarcity math as test_floor_overrides_price_cap_zero: cap == floor
        == 2600 W.
        """
        peak_shaving = PeakShavingConfig(
            enabled=True, time_active=True, price_active=False,
            solar_cap_active=True, feed_in_limit_w=self.FEED_IN_LIMIT_W,
            allow_full_battery_after=14)
        logic = self._make_logic(peak_shaving)
        calc_input = self._make_calc_input(free_capacity=5000)
        settings = self._make_settings()
        ts = datetime.datetime(2025, 6, 20, 15, 0,
                               tzinfo=datetime.timezone.utc)

        result = logic._apply_peak_shaving(settings, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, -1)

        result = logic._apply_solar_limit(result, calc_input, ts)
        self.assertEqual(result.limit_battery_charge_rate, 2600)

    def test_force_charge_skips_solar_limit(self):
        """charge_from_grid active -> _apply_solar_limit leaves settings unchanged."""
        peak_shaving = PeakShavingConfig(
            enabled=True, solar_cap_active=True,
            feed_in_limit_w=self.FEED_IN_LIMIT_W)
        logic = self._make_logic(peak_shaving)
        calc_input = self._make_calc_input(free_capacity=5000)
        settings = self._make_settings(
            allow_discharge=False, charge_from_grid=True, charge_rate=3000)

        result = logic._apply_solar_limit(settings, calc_input, self.TS)

        self.assertEqual(result.limit_battery_charge_rate, -1)
        self.assertTrue(result.charge_from_grid)

    def test_allow_discharge_false_skips_solar_limit(self):
        """allow_discharge=False -> _apply_solar_limit leaves settings unchanged."""
        peak_shaving = PeakShavingConfig(
            enabled=True, solar_cap_active=True,
            feed_in_limit_w=self.FEED_IN_LIMIT_W)
        logic = self._make_logic(peak_shaving)
        calc_input = self._make_calc_input(free_capacity=5000)
        settings = self._make_settings(allow_discharge=False)

        result = logic._apply_solar_limit(settings, calc_input, self.TS)

        self.assertEqual(result.limit_battery_charge_rate, -1)
        self.assertFalse(result.allow_discharge)

    def test_enforce_min_pv_charge_rate_on_solar_limit_still_raises(self):
        """A small positive solar cap (<500 W) is raised to 500 W.

        Case A reservation: production=[3000,3000,9000,9000,0],
        consumption=400/slot, feed_in_limit_w=6000 -> clip slots 2,3,
        clip=2600 Wh each, total=5200 Wh. free_capacity=5400
        -> allowed=200, hours_before=2 -> cap=int(200/2)=100 W, floor=0.
        merge_limits(0, [-1, 100]) = 100 -> enforced up to 500 W.
        """
        peak_shaving = PeakShavingConfig(
            enabled=True, solar_cap_active=True,
            feed_in_limit_w=self.FEED_IN_LIMIT_W)
        logic = self._make_logic(peak_shaving)
        production = [3000, 3000, 9000, 9000, 0]
        consumption = [400] * 5
        calc_input = self._make_calc_input(
            free_capacity=5400, production=production, consumption=consumption)
        settings = self._make_settings()
        ts = datetime.datetime(2025, 6, 20, 8, 0,
                               tzinfo=datetime.timezone.utc)

        result = logic._apply_solar_limit(settings, calc_input, ts)

        self.assertEqual(result.limit_battery_charge_rate, 500)
