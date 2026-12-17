""" Where the energy in the battery came from, and what it cost

Two separate books, advanced together once per control cycle:

BatteryAccounts answers "what did the content of my battery cost?". The energy
between MIN_SOC and MAX_SOC is split into a grid and a PV account, each with
its energy and its cost. Discharging takes from the grid account first, so a
rest of grid energy does not stay in the books for days in spring.

ReferenceState answers "what does batcontrol save?". It is the same battery
without batcontrol: it always takes PV surplus and always covers the deficit.
What the real battery holds on top is owed to batcontrol, at the grid price of
the moment it was charged or held back. The estimated savings
(schedule_simulation.py) start from it. The accounts cannot replace it: PV
energy costs nothing there, but holding it back does - the house buys from the
grid meanwhile - and a battery without batcontrol stores PV energy as well.

There is no power measurement, only the SoC. A step uses the SoC change where
it shows the flow, and the forecast where the inverter mode hides it.

Reporting only: nothing here may influence the battery control.
"""
import dataclasses
import json
import logging
import math
import os
from pathlib import Path
from typing import Optional, Tuple

from .modes import (
    MODE_AVOID_DISCHARGING,
    MODE_FORCE_CHARGING,
    MODE_LIMIT_BATTERY_CHARGE_RATE,
)

logger = logging.getLogger(__name__)

# What a kWh of PV energy costs. The books support any price; a lost feed-in
# tariff would go here.
PV_PRICE = 0.0

# After a longer gap nobody knows what the house consumed: the reference
# battery starts equal to the real one again. The accounts go on.
MAX_GAP_SECONDS = 3600
# Control cycles were skipped (normal are 3 minutes): the mode may have
# changed in between and counts as unknown.
MAX_STEP_SECONDS = 600
# Data quality: the share of this window that was tracked without a gap, and
# from which share on the estimates count as accurate. A gap that resets the
# reference battery (MAX_GAP_SECONDS) is always below it.
QUALITY_WINDOW_SECONDS = 24 * 3600
ACCURATE_SHARE = 0.97
# The state is written at most this often, to spare SD cards.
SAVE_INTERVAL_SECONDS = 900
# Relative change of the gross capacity that counts as a different battery
CAPACITY_TOLERANCE = 0.05
# At this distance to MIN_SOC or MAX_SOC (share of the gross capacity) the
# battery counts as empty or full: the SoC no longer shows deficit or surplus.
LIMIT_TOLERANCE = 0.01
# While the real battery is full, only the forecast tells how much PV the
# reference battery takes. Assume more than that: a forecast that is too low
# would report savings where a grid charge pushed PV out of the battery.
FULL_SURPLUS_FACTOR = 2.0
# A change against the last direction counts from this share of the gross
# capacity on. Many inverters report whole percents and flip between two of
# them; without this every flip would be charged and discharged energy.
REVERSAL_TOLERANCE = 0.015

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
class Reading:  # pylint: disable=too-many-instance-attributes
    """ What one control cycle knows. Energies in Wh, powers in W. """
    timestamp: float       # epoch seconds
    gross_capacity: float
    stored: float
    min_wh: float          # energy at MIN_SOC
    max_wh: float          # energy at MAX_SOC
    price: float           # grid, currency/kWh, from timestamp on
    production_w: float    # forecast, from timestamp on
    consumption_w: float   # forecast, from timestamp on


@dataclasses.dataclass(frozen=True)
class BatteryAccounts:
    """ The content between MIN_SOC and MAX_SOC. Costs are price * Wh. """
    grid_wh: float = 0.0
    grid_cost: float = 0.0
    pv_wh: float = 0.0
    pv_cost: float = 0.0

    @property
    def energy(self) -> float:
        """ Wh in both accounts. """
        return self.grid_wh + self.pv_wh

    @property
    def average_price(self) -> Optional[float]:
        """ Mean price per kWh, None for an empty battery. """
        if self.energy < 1:
            return None
        return (self.grid_cost + self.pv_cost) / self.energy

    def charge(self, grid: float, pv: float, price: float,
               pv_price: float = PV_PRICE) -> 'BatteryAccounts':
        """ Add energy to the accounts. """
        return BatteryAccounts(
            grid_wh=self.grid_wh + grid,
            grid_cost=self.grid_cost + grid * price,
            pv_wh=self.pv_wh + pv,
            pv_cost=self.pv_cost + pv * pv_price)

    def discharge(self, energy: float) -> 'BatteryAccounts':
        """ Take energy out: grid first, each account at its mean price. """
        grid = min(energy, self.grid_wh)
        pv = min(energy - grid, self.pv_wh)
        grid_left = 1 - grid / self.grid_wh if self.grid_wh > 0 else 0.0
        pv_left = 1 - pv / self.pv_wh if self.pv_wh > 0 else 0.0
        return BatteryAccounts(
            grid_wh=self.grid_wh * grid_left,
            grid_cost=self.grid_cost * grid_left,
            pv_wh=self.pv_wh * pv_left,
            pv_cost=self.pv_cost * pv_left)


@dataclasses.dataclass(frozen=True)
class ReferenceState:
    """ The real battery and the one without batcontrol at one moment. """
    stored: float          # Wh in the real battery
    reference: float       # Wh in the battery without batcontrol
    extra_cost: float      # price * Wh of the energy above the reference

    @property
    def extra(self) -> float:
        """ Wh the real battery holds above the reference battery. """
        return max(0.0, self.stored - self.reference)


@dataclasses.dataclass(frozen=True)
class AccountingState:
    """ Both books after a cycle, and what holds until the next one. """
    reading: Reading            # stored is the booked content, see _book
    direction: int              # last booked change: 1 up, -1 down, 0 none
    # PV surplus during a grid charge that no SoC step has shown yet, Wh
    pending_pv: float
    # Forecast surplus the reference battery got while the charge rate was
    # limited and no SoC step has shown yet, Wh
    credited_pv: float
    accounts: BatteryAccounts
    reference: ReferenceState
    # (start, end) in epoch seconds of the times nobody watched the battery,
    # within the quality window
    gaps: Tuple[Tuple[float, float], ...] = ()

    @property
    def tracked_share(self) -> float:
        """ Share (0-1) of the last 24 h that was tracked. """
        window_start = self.reading.timestamp - QUALITY_WINDOW_SECONDS
        missing = sum(end - max(start, window_start)
                      for start, end in self.gaps if end > window_start)
        return 1 - missing / QUALITY_WINDOW_SECONDS

    @property
    def accurate(self) -> bool:
        """ False while too much of the last 24 h is missing. """
        return self.tracked_share >= ACCURATE_SHARE


def _content(reading: Reading) -> float:
    """ Energy between MIN_SOC and MAX_SOC. Below MIN_SOC an inverter
    charges for its backup reserve on its own: not part of the books. """
    return max(0.0, min(reading.stored, reading.max_wh) - reading.min_wh)


def _book(state: AccountingState, reading: Reading) -> float:
    """ The content to book: the reading, or the last one for a flicker. """
    change = reading.stored - state.reading.stored
    if (change * state.direction < 0
            and abs(change) < REVERSAL_TOLERANCE * reading.gross_capacity):
        return state.reading.stored
    return reading.stored


# pylint: disable-next=too-many-return-statements
def _house_surplus(state: AccountingState, mode: Optional[int],
                   reading: Reading, forecast: float) -> float:
    """ PV surplus (+) or deficit (-) of the house in a step, in Wh.

    forecast: the forecast surplus. Where the SoC cannot tell, the reference
    battery rather gets too much: the savings are then too low, not too high.
    """
    delta = reading.stored - state.reading.stored
    tolerance = LIMIT_TOLERANCE * reading.gross_capacity
    if mode == MODE_FORCE_CHARGING:
        # The change is mostly grid energy
        return forecast
    if forecast > 0 and reading.stored >= reading.max_wh - tolerance:
        # No telling how much PV the full battery turns away
        return max(delta, forecast * FULL_SURPLUS_FACTOR)
    if mode is None and delta > 0:
        # Perhaps a grid charge
        return min(delta, max(0.0, forecast))
    if mode == MODE_AVOID_DISCHARGING and forecast < 0 and delta <= 0:
        # The grid covers the deficit
        return forecast
    if forecast < 0 and reading.stored <= reading.min_wh + tolerance:
        # The empty battery does not show the deficit. The other one covers
        # it with what it has left above the real one.
        left = max(0.0, state.reference.reference - reading.stored)
        return min(delta, max(forecast, -left))
    if mode == MODE_LIMIT_BATTERY_CHARGE_RATE and delta >= 0:
        # The battery takes less than there is
        return max(delta - state.credited_pv, forecast)
    if delta > 0:
        return max(0.0, delta - state.credited_pv)
    return delta


def _step_reference(state: AccountingState, reading: Reading,
                    surplus: float) -> ReferenceState:
    before = state.reference
    reference = clamp_energy(before.reference, surplus, reading.min_wh,
                             reading.max_wh)
    return ReferenceState(
        stored=reading.stored, reference=reference,
        extra_cost=extra_energy_cost(
            before.extra, before.extra_cost,
            max(0.0, reading.stored - reference), state.reading.price))


def _step_accounts(state: AccountingState, mode: Optional[int],
                   reading: Reading, pending_pv: float) -> BatteryAccounts:
    change = _content(reading) - state.accounts.energy
    if change <= 0:
        return state.accounts.discharge(-change)
    if mode is None or mode == MODE_FORCE_CHARGING:
        # Both may flow into the battery: PV as forecast, the rest is grid
        pv = min(change, pending_pv)
    elif state.reading.production_w > 0:
        # No grid charge and the sun is up: all of it counts as PV
        pv = change
    else:
        pv = 0.0
    return state.accounts.charge(grid=change - pv, pv=pv,
                                 price=state.reading.price)


def step(state: AccountingState, mode: Optional[int],
         reading: Reading) -> AccountingState:
    """ Advance to the reading.

    mode: the inverter mode since the last step, None if unknown. Energy is
    booked at the price of the last reading: it was charged before this one,
    and after a slot change the old price is gone from the forecast.
    """
    last = state.reading
    elapsed = reading.timestamp - last.timestamp
    if elapsed > MAX_STEP_SECONDS:
        mode = None
    reading = dataclasses.replace(reading, stored=_book(state, reading))
    forecast = (last.production_w - last.consumption_w) * elapsed / 3600
    pending_pv = state.pending_pv
    if elapsed > MAX_GAP_SECONDS:
        # The forecast of its start says nothing about a long gap
        pending_pv = 0.0
    elif mode is None or mode == MODE_FORCE_CHARGING:
        pending_pv += max(0.0, forecast)
    credited_pv = state.credited_pv
    if mode == MODE_LIMIT_BATTERY_CHARGE_RATE:
        credited_pv += max(0.0, forecast)
    change = reading.stored - last.stored
    gaps = tuple(gap for gap in state.gaps
                 if gap[1] > reading.timestamp - QUALITY_WINDOW_SECONDS)
    if elapsed > MAX_STEP_SECONDS:
        gaps += ((last.timestamp, reading.timestamp),)

    if elapsed > MAX_GAP_SECONDS:
        reference = _equal_batteries(reading)
    else:
        reference = _step_reference(
            state, reading, _house_surplus(state, mode, reading, forecast))
    return AccountingState(
        reading=reading,
        direction=(change > 0) - (change < 0) or state.direction,
        pending_pv=0.0 if change else pending_pv,
        credited_pv=0.0 if change else credited_pv,
        accounts=_step_accounts(state, mode, reading, pending_pv),
        reference=reference,
        gaps=gaps)


def _equal_batteries(reading: Reading) -> ReferenceState:
    return ReferenceState(stored=reading.stored, reference=reading.stored,
                          extra_cost=0.0)


def start(reading: Reading) -> AccountingState:
    """ The first reading. Nobody knows where the content came from: it counts
    as grid energy at the current price, and is used up first. """
    return AccountingState(
        reading=reading, direction=0, pending_pv=0.0,
        credited_pv=0.0,
        accounts=BatteryAccounts().charge(
            grid=_content(reading), pv=0.0, price=reading.price),
        reference=_equal_batteries(reading),
        gaps=((reading.timestamp - QUALITY_WINDOW_SECONDS,
               reading.timestamp),))


class BatteryAccounting:
    """ Keeps the state over the cycles and over restarts.

    path: where the state is stored, None keeps it in memory only.
    """

    def __init__(self, path: Optional[Path] = None):
        self._path = path
        self._saved_at = 0.0
        self.state = self._load()

    def update(self, mode: Optional[int], reading: Reading) -> AccountingState:
        """ One control cycle. Returns the new state. """
        state = self.state
        if (state is None
                or reading.timestamp < state.reading.timestamp
                or abs(reading.gross_capacity - state.reading.gross_capacity)
                > CAPACITY_TOLERANCE * reading.gross_capacity):
            self.state = start(reading)
        else:
            self.state = step(state, mode, reading)
        if not 0 <= reading.timestamp - self._saved_at < SAVE_INTERVAL_SECONDS:
            self.save()
        return self.state

    def _load(self) -> Optional[AccountingState]:
        if self._path is None:
            return None
        try:
            document = json.loads(self._path.read_text(encoding='utf-8'))
            if document['version'] != FILE_VERSION:
                raise ValueError('unknown version')
            state = AccountingState(
                reading=_parse(Reading, document['reading']),
                direction=int(document['direction']),
                pending_pv=_finite(document['pending_pv']),
                credited_pv=_finite(document['credited_pv']),
                accounts=_parse(BatteryAccounts, document['accounts']),
                reference=_parse(ReferenceState, document['reference']),
                gaps=tuple((_finite(begin), _finite(end))
                           for begin, end in document['gaps']))
            _check(state)
            return state
        except FileNotFoundError:
            return None
        except Exception as error:  # pylint: disable=broad-exception-caught
            # Whatever is wrong with the file, it must not stop the startup
            # - the first cycle writes a new one.
            logger.error(
                'Battery accounting file %s is damaged or unreadable (%s: %s).'
                ' Starting again with a new file.',
                self._path, type(error).__name__, error)
            return None

    def save(self) -> None:
        """ Write the state now. A failure is only logged. """
        if self._path is None or self.state is None:
            return
        # Also after a failure: one warning per interval, not per cycle
        self._saved_at = self.state.reading.timestamp
        temporary = self._path.with_name(self._path.name + '.tmp')
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Only for the owner, like the provider caches
            temporary.touch(mode=0o600)
            temporary.write_text(json.dumps(
                {'version': FILE_VERSION, **dataclasses.asdict(self.state)}),
                encoding='utf-8')
            os.replace(temporary, self._path)
        except Exception as error:  # pylint: disable=broad-exception-caught
            logger.warning('Cannot store the battery accounting state: %s',
                           error)


def _finite(value) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError('value is not finite')
    return number


def _check(state: AccountingState) -> None:
    """ Raise ValueError for a state no run can have written. """
    energies = (state.reading.gross_capacity, state.reading.stored,
                state.pending_pv, state.credited_pv,
                state.accounts.grid_wh, state.accounts.pv_wh,
                state.reference.stored, state.reference.reference)
    if min(energies) < 0 or state.direction not in (-1, 0, 1):
        raise ValueError('value out of range')
    if any(begin > end for begin, end in state.gaps):
        raise ValueError('gap ends before it starts')


def _parse(cls, document: dict):
    return cls(**{field.name: _finite(document[field.name])
                  for field in dataclasses.fields(cls)})
