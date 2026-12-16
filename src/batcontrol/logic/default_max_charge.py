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
        slots before the next high price slot.

        Leaves the settings of DefaultLogic as they are if there is no
        charge event, if the battery is already at the limit, if the
        energy is below the minimum charge amount, if the current slot is
        not one of the cheapest ones or if DefaultLogic already charges
        at a higher rate.
        """
        charge_limit_capacity = self._grid_charge_limit_energy()
        fill_energy = min(charge_limit_capacity - calc_input.stored_energy,
                          calc_input.free_capacity)
        if fill_energy <= 0:
            return settings

        window = self._first_high_price_window(prices, net_consumption)
        if window is None:
            return settings
        high_price_slot, window_start, window_average = window

        if not self.common.is_charging_above_minimum(fill_energy):
            return settings

        remaining_time = self._remaining_interval_hours(calc_timestamp)
        allocation = self._allocate_fill_energy(
            prices, high_price_slot, fill_energy, remaining_time)
        charge_slots = sorted(allocation)
        recharge_energy = allocation.get(0, 0.0)

        inputs = {
            'current_price': prices[0],
            'stored_energy': calc_input.stored_energy,
            'charge_limit_capacity': charge_limit_capacity,
            'fill_energy': fill_energy,
            'high_price_slot': high_price_slot,
            'high_price_window': [window_start,
                                  window_start + self._window_slots() - 1],
            'high_price_window_average': window_average,
            'charge_slots': charge_slots,
            'max_grid_charge_rate': (
                self.calculation_parameters.max_grid_charge_rate),
            'interval_minutes': self.interval_minutes,
        }

        if recharge_energy <= 0:
            # The cheaper slots before the high price slot do it.
            self.decision_trace.step(
                Decision.GRID_RECHARGE, Outcome.NO_CHARGE,
                Reason.FILL_UP_IN_CHEAPER_SLOTS, **inputs)
            return settings

        charge_rate = self.common.calculate_charge_rate(
            recharge_energy / remaining_time)
        if settings.charge_from_grid and settings.charge_rate >= charge_rate:
            # DefaultLogic needs more right now; keep its decision.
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

    def _window_slots(self) -> int:
        """Slots of one hour: 4 at 15-minute, 1 at 60-minute resolution."""
        return max(1, 60 // self.interval_minutes)

    def _first_high_price_window(
            self, prices: Union[np.ndarray, dict],
            net_consumption: np.ndarray) -> Optional[Tuple[int, int, float]]:
        """First hour that is more expensive than the current slot by the
        minimum (dynamic) price difference and whose slots above that
        threshold have a demand left after production.

        The hour is a sliding window of consecutive slots starting at
        slot 1, 2, ...: its average price is compared, so a single
        expensive 15-minute slot does not start a charge event, while a
        peak across a full hour is found whatever minute it starts at.
        Only full windows count, unless the whole horizon after the
        current slot is shorter than one hour.

        return: (high_price_slot, window_start, window_average) or None
        if there is no such hour: charging from the grid does not pay
        off, there is no charge event. ``high_price_slot`` is the first
        slot of the window above the threshold; the energy is planned in
        the slots before it, so a cheap slot at the start of the window
        can still charge.
        """
        current_price = prices[0]
        high_price = (current_price
                      + self._calculate_min_dynamic_price_difference(
                          current_price))
        horizon = len(net_consumption)
        width = min(self._window_slots(), horizon - 1)
        for start in range(1, horizon - width + 1):
            slots = range(start, start + width)
            average = sum(prices[slot] for slot in slots) / width
            if average <= high_price:
                continue
            # Demand counts only in the slots above the threshold: the
            # battery would cover them, the cheaper ones are bought anyway.
            expensive = [slot for slot in slots if prices[slot] > high_price]
            if sum(net_consumption[slot] for slot in expensive) > 0:
                return expensive[0], start, average
        return None

    def _allocate_fill_energy(self, prices: Union[np.ndarray, dict],
                              high_price_slot: int, fill_energy: float,
                              remaining_time: float) -> Dict[int, float]:
        """Plan ``fill_energy`` (Wh) over the cheapest slots before
        ``high_price_slot``.

        Cheapest slot first, the earlier one on equal prices. Each slot
        takes what it can charge at ``max_grid_charge_rate`` (divided by
        the charge rate multiplier, see ``_deferrable_energy_per_slot``);
        the current slot only for ``remaining_time``. Without a known
        maximum rate the cheapest slot takes everything.

        return: slot index -> planned energy in Wh, only slots with
        energy. Less than ``fill_energy`` in total if the slots are too
        short.
        """
        slot_capacity = self._deferrable_energy_per_slot()
        interval_h = self.interval_minutes / 60.0
        order: List[int] = sorted(range(high_price_slot),
                                  key=lambda slot: (prices[slot], slot))
        allocation: Dict[int, float] = {}
        remaining = fill_energy
        for slot in order:
            if remaining <= 0:
                break
            if slot_capacity <= 0:
                capacity = remaining
            elif slot == 0:
                capacity = slot_capacity * remaining_time / interval_h
            else:
                capacity = slot_capacity
            energy = min(capacity, remaining)
            allocation[slot] = energy
            remaining -= energy
        return allocation
