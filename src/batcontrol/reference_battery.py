""" Reference battery: the same battery without batcontrol, tracked over time

The estimated savings (schedule_simulation.py) compare the plan with a battery
that always takes PV surplus and always covers the deficit. Started at today's
real content, that battery would also own the energy batcontrol charged or held
back hours ago, and the savings from it would be lost: in the morning a battery
without batcontrol is empty, the real one is not.

So the reference battery runs along with the real one, one step per control
cycle. What the real battery holds on top is the energy owed to batcontrol, at
the grid price of the moment it was charged or held back.

There is no power measurement, only the SoC. A step therefore uses the SoC
change where it shows the surplus or deficit of the house, and the forecast
where the inverter mode hides it (see _house_surplus).

Reporting only: nothing here may influence the battery control.
"""
import dataclasses
import json
import logging
import math
import os
from pathlib import Path
from typing import Optional

from .modes import (
    MODE_AVOID_DISCHARGING,
    MODE_FORCE_CHARGING,
    MODE_LIMIT_BATTERY_CHARGE_RATE,
)

logger = logging.getLogger(__name__)

# After a longer gap (batcontrol was off, forecasts kept failing) nobody knows
# what happened to the energy: both batteries start equal again.
MAX_GAP_SECONDS = 3600
# The state is written at most this often, to spare SD cards.
SAVE_INTERVAL_SECONDS = 900
# Relative change of the gross capacity that counts as a different battery
CAPACITY_TOLERANCE = 0.05
# At this distance to max_wh (share of the gross capacity) the battery counts
# as full: the SoC no longer shows the surplus.
FULL_TOLERANCE = 0.01

FILE_VERSION = 1


def clamp_energy(stored, delta, min_wh, max_wh):
    """ Apply delta within MIN/MAX SoC. A battery already outside the window
    is not pushed back into it, it only stops moving further out. """
    target = stored + delta
    if delta < 0:
        return max(target, min(stored, min_wh))
    return min(target, max(stored, max_wh))


def extra_energy_cost(extra: float, extra_cost: float, extra_after: float,
                      price: float) -> float:
    """ What the energy above the reference battery cost after a step.

    Growth is bought at the price of the step: only imports can lift the real
    battery above the reference one, which never leaves out solar it has room
    for. Use takes out energy at the mean price.
    """
    if extra_after > extra:
        return extra_cost + (extra_after - extra) * price
    if extra > 0:
        return extra_cost * extra_after / extra
    return 0.0


@dataclasses.dataclass(frozen=True)
class ReferenceState:
    """ Both batteries at one moment, and what holds until the next step. """
    timestamp: float       # epoch seconds
    gross_capacity: float  # Wh
    stored: float          # Wh in the real battery
    reference: float       # Wh in the battery without batcontrol
    extra_cost: float      # price * Wh of the energy above the reference
    price: float           # currency/kWh from timestamp on
    surplus_w: float       # forecast PV minus consumption from timestamp on

    @property
    def extra(self) -> float:
        """ Wh the real battery holds above the reference battery. """
        return max(0.0, self.stored - self.reference)


def _house_surplus(mode: Optional[int], delta: float, forecast: float,
                   full: bool) -> float:
    """ PV surplus (+) or deficit (-) of the house in a step, in Wh.

    delta: measured change of the real battery, forecast: forecast surplus.
    """
    if mode == MODE_FORCE_CHARGING:
        # The change is mostly grid energy
        return forecast
    if mode == MODE_AVOID_DISCHARGING:
        # PV surplus shows in the SoC, the deficit is covered by the grid
        return forecast if forecast < 0 and delta <= 0 else delta
    if (full or mode == MODE_LIMIT_BATTERY_CHARGE_RATE) and forecast > 0:
        # The battery takes less than there is
        return forecast
    return delta


def step(state: ReferenceState, mode: Optional[int], now: float,  # pylint: disable=too-many-arguments,too-many-positional-arguments
         stored: float, min_wh: float, max_wh: float,
         price: float, surplus_w: float) -> ReferenceState:
    """ Advance to now. mode: the inverter mode since state.timestamp;
    price and surplus_w hold from now on. """
    forecast = state.surplus_w * (now - state.timestamp) / 3600
    full = stored >= max_wh - FULL_TOLERANCE * state.gross_capacity
    surplus = _house_surplus(mode, stored - state.stored, forecast, full)
    reference = clamp_energy(state.reference, surplus, min_wh, max_wh)
    return dataclasses.replace(
        state, timestamp=now, stored=stored, reference=reference,
        extra_cost=extra_energy_cost(
            state.extra, state.extra_cost, max(0.0, stored - reference),
            state.price),
        price=price, surplus_w=surplus_w)


class ReferenceBattery:  # pylint: disable=too-few-public-methods
    """ Keeps the state over the cycles and over restarts.

    path: where the state is stored, None keeps it in memory only.
    """

    def __init__(self, path: Optional[Path] = None):
        self._path = path
        self._saved_at = 0.0
        self.state = self._load()

    def update(self, now: float, mode: Optional[int],  # pylint: disable=too-many-arguments,too-many-positional-arguments
               gross: float, stored: float, min_wh: float, max_wh: float,
               price: float, surplus_w: float) -> ReferenceState:
        """ One control cycle. Returns the new state. """
        state = self.state
        if (state is None
                or not 0 <= now - state.timestamp <= MAX_GAP_SECONDS
                or abs(gross - state.gross_capacity)
                > CAPACITY_TOLERANCE * gross):
            self.state = ReferenceState(
                timestamp=now, gross_capacity=gross, stored=stored,
                reference=stored, extra_cost=0.0, price=price,
                surplus_w=surplus_w)
        else:
            self.state = step(state, mode, now, stored, min_wh, max_wh,
                              price, surplus_w)
        self._save(now)
        return self.state

    def _load(self) -> Optional[ReferenceState]:
        if self._path is None:
            return None
        try:
            document = json.loads(self._path.read_text(encoding='utf-8'))
            if document['version'] != FILE_VERSION:
                raise ValueError('unknown version')
            values = {field.name: float(document[field.name])
                      for field in dataclasses.fields(ReferenceState)}
            if not all(math.isfinite(value) for value in values.values()):
                raise ValueError('value is not finite')
            return ReferenceState(**values)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as error:
            logger.warning('Ignoring unusable reference battery state: %s',
                           error)
            return None

    def _save(self, now: float) -> None:
        if (self._path is None
                or 0 <= now - self._saved_at < SAVE_INTERVAL_SECONDS):
            return
        # Also after a failure: one warning per interval, not per cycle
        self._saved_at = now
        temporary = self._path.with_name(self._path.name + '.tmp')
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(
                {'version': FILE_VERSION, **dataclasses.asdict(self.state)}),
                encoding='utf-8')
            os.replace(temporary, self._path)
        except OSError as error:
            logger.warning('Cannot store the reference battery state: %s',
                           error)
