"""DefaultMaxChargeLogic - DefaultLogic that fills the battery on a charge event.

DefaultLogic charges from the grid only the energy the upcoming high price
slots need (issue #112). This variant behaves exactly like DefaultLogic,
except for grid charging: as soon as a later hour is more expensive than
the current slot by the minimum price difference (and has a demand), the
battery is filled up to ``max_charging_from_grid_limit``, whatever the
consumption forecast says.

A single expensive 15-minute slot does not start a charge event: the
price is compared with the average price of an hour (four slots at
15-minute resolution), see
:py:meth:`DefaultMaxChargeLogic._first_high_price_window`.

The cheap phase before that hour usually consists of several slots (four
per hour at 15-minute resolution) that one slot cannot fill alone at the
maximum grid charge rate. The energy is therefore planned over the cheapest
slots before the high price slot, each charging at most what
``max_grid_charge_rate`` allows in it; the current slot charges only if it
is one of them, and only its share. The plan is made again every cycle, so
energy used in between is planned again in the slots that are left.

Usage:
    Select via ``type: default_max_charge`` in the battery_control config
    section.
"""
import datetime
import logging
from typing import Dict, List, Optional, Tuple, Union

import numpy as np

from .default import DefaultLogic
from .decision_trace import Decision, DecisionRecord, Outcome, Reason
from .logic_interface import CalculationInput, InverterControlSettings

logger = logging.getLogger(__name__)


class DefaultMaxChargeLogic(DefaultLogic):
    """DefaultLogic that fills the battery to the grid charge limit
    whenever charging from the grid pays off."""

    def _apply_grid_charge_strategy(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
            self, settings: InverterControlSettings,
            calc_input: CalculationInput,
            net_consumption: np.ndarray,
            prices: Union[np.ndarray, dict],
            calc_timestamp: datetime.datetime) -> InverterControlSettings:
        """Fill the battery up to the grid charge limit in the cheapest
        slots before the next high price hour.

        Leaves the settings of DefaultLogic as they are if there is no
        charge event, if the current slot is not one of the planned ones
        or if DefaultLogic already charges at a higher rate. At the limit
        (less than the minimum charge amount missing) the battery is held
        instead of discharged, see :py:meth:`_hold_at_limit`.
        """
        window = self._first_high_price_window(prices, net_consumption)
        if window is None:
            return settings
        high_price_slot, window_start, window_end, window_average = window

        charge_limit_capacity = self._grid_charge_limit_energy()
        fill_energy = max(0.0, min(
            charge_limit_capacity - calc_input.stored_energy,
            calc_input.free_capacity))
        inputs = {
            'current_price': prices[0],
            'stored_energy': calc_input.stored_energy,
            'charge_limit_capacity': charge_limit_capacity,
            'fill_energy': fill_energy,
            'high_price_slot': high_price_slot,
            'high_price_window': [window_start, window_end],
            'high_price_window_average': window_average,
        }

        if fill_energy <= 0 or not self.common.is_charging_above_minimum(
                fill_energy):
            return self._hold_at_limit(settings, calc_input, inputs)

        remaining_time = self._remaining_interval_hours(calc_timestamp)
        allocation = self._allocate_fill_energy(
            prices, high_price_slot, window_average, fill_energy,
            remaining_time)
        recharge_energy = allocation.get(0, 0.0)
        inputs.update({
            'charge_slots': sorted(allocation),
            'max_grid_charge_rate': (
                self.calculation_parameters.max_grid_charge_rate),
            'interval_minutes': self.interval_minutes,
        })

        if recharge_energy <= 0:
            # The cheaper slots before the high price hour do it.
            self.decision_trace.step(
                Decision.GRID_RECHARGE, Outcome.NO_CHARGE,
                Reason.FILL_UP_IN_CHEAPER_SLOTS, **inputs)
            return settings

        charge_rate = self.common.calculate_charge_rate(
            recharge_energy / remaining_time)
        if settings.charge_from_grid and settings.charge_rate >= charge_rate:
            # DefaultLogic needs more right now; keep its decision.
            logger.debug('[MaxCharge] Keeping the default grid charge rate '
                         '%d W (fill-up plan: %d W)',
                         settings.charge_rate, charge_rate)
            return settings

        settings.allow_discharge = False
        settings.charge_from_grid = True
        settings.charge_rate = charge_rate
        settings.limit_battery_charge_rate = -1
        self.calculation_output.required_recharge_energy = fill_energy

        self.decision_trace.add(DecisionRecord(
            decision=Decision.GRID_RECHARGE,
            outcome=Outcome.CHARGE,
            reason=Reason.GRID_RECHARGE_FILL_UP,
            inputs={
                **inputs,
                'recharge_energy': recharge_energy,
                'remaining_time': remaining_time,
                'charge_rate': charge_rate,
            },
            decisive=True,
        ), logger)
        return settings

    def _hold_at_limit(self, settings: InverterControlSettings,
                       calc_input: CalculationInput,
                       inputs: dict) -> InverterControlSettings:
        """Charge event, but the battery is at the grid charge limit (less
        than the minimum charge amount missing).

        DefaultLogic may allow discharging here because the stored energy
        covers the reserve. The battery would then cover the house at the
        cheap price now and be recharged from the grid at the same price
        a few cycles later. During a charge event it is held instead (the
        house uses the cheap grid price), unless it is above the always
        allow discharge level, which always wins.
        """
        if (not settings.allow_discharge or settings.charge_from_grid
                or self.common.is_discharge_always_allowed_capacity(
                    calc_input.stored_energy)):
            return settings
        settings.allow_discharge = False
        settings.limit_battery_charge_rate = -1
        self.decision_trace.add(DecisionRecord(
            decision=Decision.GRID_RECHARGE,
            outcome=Outcome.NO_CHARGE,
            reason=Reason.FILL_UP_LIMIT_HOLD,
            inputs=inputs,
            decisive=True,
        ), logger)
        return settings

    def _window_slots(self) -> int:
        """Slots of one hour: 4 at 15-minute, 1 at 60-minute resolution."""
        return max(1, 60 // self.interval_minutes)

    def _first_high_price_window(
            self, prices: Union[np.ndarray, dict],
            net_consumption: np.ndarray
    ) -> Optional[Tuple[int, int, int, float]]:
        """First hour that is more expensive than the current slot by the
        minimum (dynamic) price difference and whose slots above that
        threshold have a demand of at least the minimum charge amount
        left after production.

        The hour is a sliding window of consecutive slots starting at
        slot 1, 2, ...: its average price is compared, so a single
        expensive 15-minute slot does not start a charge event, while a
        peak across a full hour is found whatever minute it starts at.
        Only full windows count, unless the whole horizon after the
        current slot is shorter than one hour.

        return: (high_price_slot, window_start, window_end,
        window_average) or None if there is no such hour: charging from
        the grid does not pay off, there is no charge event.
        ``window_end`` is the last slot of the window (inclusive).
        ``high_price_slot`` is the first slot of the window above the
        threshold; the energy is planned in the slots before it, so a
        cheap slot at the start of the window can still charge.
        """
        horizon = len(net_consumption)
        if horizon < 2:
            return None
        current_price = prices[0]
        high_price = (current_price
                      + self._calculate_min_dynamic_price_difference(
                          current_price))
        min_demand = max(0.0, self.common.min_charge_energy)
        width = min(self._window_slots(), horizon - 1)
        for start in range(1, horizon - width + 1):
            slots = range(start, start + width)
            average = sum(prices[slot] for slot in slots) / width
            if average <= high_price:
                continue
            # Demand counts only in the slots above the threshold: the
            # battery would cover them, the cheaper ones are bought anyway.
            expensive = [slot for slot in slots if prices[slot] > high_price]
            demand = sum(net_consumption[slot] for slot in expensive)
            if demand > 0 and demand >= min_demand:
                return expensive[0], start, start + width - 1, average
        return None

    def _allocate_fill_energy(self, prices: Union[np.ndarray, dict],  # pylint: disable=too-many-arguments,too-many-positional-arguments
                              high_price_slot: int, window_average: float,
                              fill_energy: float,
                              remaining_time: float) -> Dict[int, float]:
        """Plan ``fill_energy`` (Wh) over the cheapest slots before
        ``high_price_slot``.

        Only slots that are themselves cheaper than the high price hour
        by the minimum price difference of their own price are planned:
        a slot more expensive than the current one would otherwise see no
        charge event when it is reached, and the plan would not be kept.
        The current slot always qualifies (that is the charge event).

        Cheapest slot first, the earlier one on equal prices. Each slot
        takes what it can charge at ``max_grid_charge_rate`` (divided by
        the charge rate multiplier, see ``_deferrable_energy_per_slot``);
        the current slot only for ``remaining_time``. Without a known
        maximum rate a full slot is assumed to charge the whole energy,
        the current slot its share of it, so the requested rate stays
        ``fill_energy`` per slot length.

        return: slot index -> planned energy in Wh, only slots with
        energy. Less than ``fill_energy`` in total if the slots are too
        short.
        """
        slot_capacity = self._deferrable_energy_per_slot()
        if slot_capacity <= 0:
            slot_capacity = fill_energy
        interval_h = self.interval_minutes / 60.0
        candidates = [
            slot for slot in range(high_price_slot)
            if slot == 0 or prices[slot]
            + self._calculate_min_dynamic_price_difference(prices[slot])
            < window_average]
        order: List[int] = sorted(candidates,
                                  key=lambda slot: (prices[slot], slot))
        allocation: Dict[int, float] = {}
        remaining = fill_energy
        for slot in order:
            if remaining <= 0:
                break
            capacity = slot_capacity
            if slot == 0:
                capacity *= remaining_time / interval_h
            energy = min(capacity, remaining)
            if energy > 0:
                allocation[slot] = energy
                remaining -= energy
        return allocation
