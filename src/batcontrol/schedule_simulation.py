""" Schedule preview: what batcontrol is expected to do over the next 24 h

The dashboard tile "Schedule 24h" (feature F-01) shows the inverter mode the
logic will choose in each upcoming slot and the SoC that results from it.
This module computes that plan.

How it works: starting from the current SoC, every slot of the forecast runs
through the real logic - a fresh instance per slot, fed with the remaining
forecast from that slot on, exactly as the control loop would see it then.
The mode it returns decides how the slot's energy moves:

    ALLOW DISCHARGE (10)     the battery takes PV surplus and covers the deficit
    AVOID DISCHARGE (0)      the battery only takes PV surplus
    LIMIT CHARGE RATE (8)    PV surplus up to the limit, the deficit is covered
    FORCE CHARGE (-1)        grid charge at the charge rate plus PV surplus

The battery is ideal (no losses, no power limit besides the modes) and stays
within MIN_SOC/MAX_SOC. The result is a forecast, not a promise: consumption
and PV deviate, and prices beyond the day-ahead auction are not known.

Isolation from the control loop - the simulation must not change anything
the loop decides with or reports:

  - Inputs are one frozen ScheduleInputs the loop captures per cycle. The
    simulation never reads the core, never talks to the inverter and never
    takes the control lock.
  - Each logic instance gets a private copy of CommonLogic; the instance
    would otherwise write the capacities into the loop's singleton.
  - The logic's DecisionTrace is discarded: nothing reaches the decision
    journal, its listeners or MQTT.
  - The logic's log output is suppressed while the simulation runs, on the
    simulating thread only (96 runs per plan would flood the log).
  - Active interventions (API mode, evcc block or peak shaving suspension,
    grid charge lock) are ignored: the preview shows what the logic would
    decide on its own. ScheduleInputs.overrides names the active ones so the
    dashboard can say so.
"""
import copy
import dataclasses
import datetime
import logging
import pkgutil
import threading
from typing import Optional, Tuple

import numpy as np

from . import logic as logic_package
from .logic import CalculationInput, CalculationParameters, CommonLogic
from .logic import Logic as LogicFactory
from .modes import (
    MODE_ALLOW_DISCHARGING,
    MODE_AVOID_DISCHARGING,
    MODE_FORCE_CHARGING,
    MODE_LIMIT_BATTERY_CHARGE_RATE,
)
from .battery_accounting import (
    ReferenceState, clamp_energy, extra_energy_cost,
)
from .runtime_state import UNKNOWN, BatteryState
from .web.snapshot import ForecastSnapshot

logger = logging.getLogger(__name__)

# The plan covers the current hour plus the next 24 (the dashboard shows 25
# hour boxes, up to the full hour after now + 24 h).
PLAN_HOURS = 25

# Override codes, see ScheduleInputs.overrides
OVERRIDE_API_MODE = 'api_mode'
OVERRIDE_DISCHARGE_BLOCK = 'discharge_block'
OVERRIDE_GRID_CHARGE_LOCK = 'grid_charge_lock'
OVERRIDE_EVCC_PEAK_SHAVING = 'evcc_peak_shaving'


@dataclasses.dataclass(frozen=True)
class ScheduleInputs:  # pylint: disable=too-many-instance-attributes
    """ Everything the simulation needs, captured by the control loop.

    One frozen object per cycle, published with a single assignment like
    ForecastSnapshot, so the simulation thread never mixes two cycles.
    The parameters are built like the loop's, but without the active
    interventions (see core.py).
    """
    snapshot: ForecastSnapshot
    battery: BatteryState
    parameters: CalculationParameters
    logic_config: dict             # the config the logic factory reads
    timezone: datetime.tzinfo
    max_grid_charge_rate: float    # W, 0 = unknown (no clamp)
    min_pv_charge_rate: float      # W, 0 = none
    max_pv_charge_rate: float      # W, 0 = none
    overrides: Tuple[str, ...] = ()
    # The battery without batcontrol, for the savings only. None: starts
    # with the same content as the real one.
    reference: Optional[ReferenceState] = None


@dataclasses.dataclass(frozen=True)
class ScheduleSlot:  # pylint: disable=too-many-instance-attributes
    """ One planned slot. Times in epoch seconds, energy in Wh, power in W. """
    start: float
    end: float
    mode: int
    soc_start_percent: float   # SoC at the start of the slot (now for the current one)
    soc_percent: float         # SoC at the end of the slot
    stored_energy: float       # Wh at the end of the slot
    battery_energy: float      # Wh into (+) or out of (-) the battery in the slot
    grid_charge_energy: float  # Wh charged from the grid in the slot
    production: float          # Wh PV in the (remaining) slot
    consumption: float         # Wh consumption in the (remaining) slot
    charge_rate_w: Optional[int]   # FORCE CHARGE only
    charge_limit_w: Optional[int]  # LIMIT CHARGE RATE only
    lookahead_hours: float     # forecast left after the end of the slot


@dataclasses.dataclass(frozen=True)
class SchedulePlan:  # pylint: disable=too-many-instance-attributes
    """ The plan of one simulation run. Times in epoch seconds. """
    computed_at: float
    interval_minutes: int
    horizon_end: float          # end of the forecast the plan is based on
    gross_capacity: float       # Wh at 100 % SoC
    min_soc: Optional[float]    # percent, None when unknown
    max_soc: Optional[float]    # percent, None when unknown
    overrides: Tuple[str, ...]
    slots: Tuple[ScheduleSlot, ...]
    estimated_savings: float    # currency units, see _estimate_savings


# --------------------------------------------------------------------------
# Log suppression for the simulating thread
# --------------------------------------------------------------------------

_SIMULATING = threading.local()


class _SimulationLogFilter(logging.Filter):  # pylint: disable=too-few-public-methods
    """ Drops records logged on a thread that is running the simulation. """

    def filter(self, record):
        return not getattr(_SIMULATING, 'active', False)


_LOG_FILTER = _SimulationLogFilter()
_filter_installed = threading.Lock()
_FILTERED_LOGGERS = []


def _install_log_filter() -> None:
    """ Attach the filter to every logger of the logic package, once.

    A filter on a logger applies to the records logged through that logger,
    not to its children, so each module logger gets it.
    """
    with _filter_installed:
        if _FILTERED_LOGGERS:
            return
        names = [logic_package.__name__] + [
            f'{logic_package.__name__}.{module.name}'
            for module in pkgutil.iter_modules(logic_package.__path__)]
        for name in names:
            target = logging.getLogger(name)
            target.addFilter(_LOG_FILTER)
            _FILTERED_LOGGERS.append(target)


# --------------------------------------------------------------------------
# Simulation
# --------------------------------------------------------------------------

def _local_hour_start(ts: float, timezone) -> float:
    """ Start of the local hour containing ts, from the instant (DST-safe). """
    local = datetime.datetime.fromtimestamp(ts, timezone)
    return ts - (local.minute * 60 + local.second + local.microsecond / 1e6)


def _mode_of(settings, inputs: ScheduleInputs):
    """ Mode, charge rate and limit as core.py would apply them. """
    if settings.allow_discharge:
        limit = settings.limit_battery_charge_rate
        if limit < 0:
            return MODE_ALLOW_DISCHARGING, None, None
        # Same clamps as core.limit_battery_charge_rate
        limit = max(0, limit)
        if inputs.max_pv_charge_rate > 0:
            limit = min(limit, inputs.max_pv_charge_rate)
        if inputs.min_pv_charge_rate > 0 and limit > 0:
            limit = max(limit, inputs.min_pv_charge_rate)
        return MODE_LIMIT_BATTERY_CHARGE_RATE, None, int(limit)
    if settings.charge_from_grid:
        rate = settings.charge_rate
        # Same clamp as core.force_charge
        if inputs.max_grid_charge_rate > 0:
            rate = min(rate, inputs.max_grid_charge_rate)
        return MODE_FORCE_CHARGING, int(rate), None
    return MODE_AVOID_DISCHARGING, None, None


def _battery_delta(mode, surplus, hours, charge_rate, charge_limit):
    """ Energy into (+) or out of (-) the battery and the grid part of it,
    before the SoC limits. surplus = production - consumption in Wh. """
    if mode == MODE_ALLOW_DISCHARGING:
        return surplus, 0.0
    if mode == MODE_AVOID_DISCHARGING:
        return max(0.0, surplus), 0.0
    if mode == MODE_LIMIT_BATTERY_CHARGE_RATE:
        if surplus > 0:
            return min(surplus, charge_limit * hours), 0.0
        return surplus, 0.0
    # FORCE CHARGE: household from the grid, the battery charges at the
    # rate, PV surplus on top
    grid = charge_rate * hours
    return grid + max(0.0, surplus), grid


@dataclasses.dataclass(frozen=True)
class _Forecast:  # pylint: disable=too-many-instance-attributes
    """ The snapshot as arrays, plus the battery window, for one run. """
    prices: np.ndarray
    production: np.ndarray
    consumption: np.ndarray
    slot_count: int
    horizon_end: float
    gross: float
    min_wh: float
    max_wh: float


def _plan_slot(inputs: ScheduleInputs, forecast: _Forecast,  # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
               common: CommonLogic, index: int, now: float,
               stored: float) -> Optional[ScheduleSlot]:
    """ Run the logic for one slot and move the slot's energy.

    Returns None when the logic cannot calculate; the plan ends there.
    """
    snapshot = inputs.snapshot
    interval_s = snapshot.interval_seconds
    slot_start = snapshot.base_time + index * interval_s
    slot_end = slot_start + interval_s
    # The current slot only has its remaining part ahead, scaled the way
    # the control loop scales slot 0.
    begin = max(now, slot_start)
    remaining = (slot_end - begin) / interval_s

    end = forecast.slot_count
    production = forecast.production[index:end].copy()
    consumption = forecast.consumption[index:end].copy()
    production[0] *= remaining
    consumption[0] *= remaining

    logic = LogicFactory.create_logic(
        snapshot.interval_minutes, inputs.logic_config, inputs.timezone,
        common=common)
    logic.set_calculation_parameters(inputs.parameters)
    calculated = logic.calculate(
        CalculationInput(
            production, consumption, forecast.prices[index:end].copy(),
            stored, max(0.0, stored - forecast.min_wh),
            forecast.max_wh - stored),
        datetime.datetime.fromtimestamp(begin, inputs.timezone))
    if not calculated:
        return None
    mode, charge_rate, charge_limit = _mode_of(
        logic.get_inverter_control_settings(), inputs)

    delta, grid = _battery_delta(
        mode, float(production[0] - consumption[0]),
        (slot_end - begin) / 3600, charge_rate, charge_limit)
    after = clamp_energy(stored, delta, forecast.min_wh, forecast.max_wh)
    moved = after - stored
    gross = forecast.gross
    return ScheduleSlot(
        start=slot_start,
        end=slot_end,
        mode=mode,
        soc_start_percent=round(stored / gross * 100, 1),
        soc_percent=round(after / gross * 100, 1),
        stored_energy=round(after, 1),
        battery_energy=round(moved, 1),
        grid_charge_energy=round(max(0.0, min(grid, moved)), 1) if grid else 0.0,
        production=round(float(production[0]), 1),
        consumption=round(float(consumption[0]), 1),
        charge_rate_w=charge_rate,
        charge_limit_w=charge_limit,
        lookahead_hours=round((forecast.horizon_end - slot_end) / 3600, 2),
    )


# pylint: disable-next=too-many-locals,too-many-arguments,too-many-positional-arguments
def _estimate_savings(slots, prices, stored: float, min_wh: float,
                      max_wh: float,
                      reference: Optional[ReferenceState] = None) -> float:
    """ What the plan saves against a battery without batcontrol, in
    currency units.

    The plain battery starts at the content of the reference battery
    (battery_accounting.py), without one at the same content. What the real
    battery holds on top was charged or held back earlier; using it in the
    plan saves the price difference to what it cost then. It sees the same
    forecast, but always takes the PV surplus and always covers the deficit
    (mode ALLOW DISCHARGE in every slot). The savings are the difference in
    the cost of the grid energy: from grid charging in cheap slots and from
    holding the battery for expensive ones. Exported solar is worth
    nothing here, a feed-in tariff is not known.

    Energy the plan holds on top of the plain battery at its end is not
    valued: what it cost (mean price of that extra energy) is taken out
    again. No losses, like the rest of the plan.

    slots: the simulated slots (no past ones), prices: one per slot.
    """
    planned = plain = stored
    extra = 0.0         # Wh the planned battery holds above the plain one
    extra_cost = 0.0    # what that energy cost (price * Wh)
    if reference is not None:
        # The difference counts: the accounting may lag the content by a step
        plain = stored - (reference.stored - reference.reference)
        extra, extra_cost = reference.extra, reference.extra_cost
    # Energy taken over from earlier was not paid for in this plan
    savings = -extra_cost
    for slot, price in zip(slots, prices):
        surplus = slot.production - slot.consumption
        plain_after = clamp_energy(plain, surplus, min_wh, max_wh)
        plain_import = max(0.0, plain_after - plain - surplus)
        planned_import = max(0.0, slot.stored_energy - planned - surplus)
        savings += (plain_import - planned_import) * price
        plain, planned = plain_after, slot.stored_energy

        extra_after = max(0.0, planned - plain)
        extra_cost = extra_energy_cost(extra, extra_cost, extra_after, price)
        extra = extra_after
    # Cents are enough for an estimate; + 0.0 turns -0.0 into 0.0
    return round((savings + extra_cost) / 1000, 2) + 0.0


def simulate(inputs: ScheduleInputs, now: float,  # pylint: disable=too-many-locals
             previous: Optional[SchedulePlan] = None) -> Optional[SchedulePlan]:
    """ The plan from the slot containing now on.

    Returns None when there is nothing to plan with: no forecast left at
    now, or the battery values have not been read yet.

    previous: the last plan. Its slots of the current hour that are already
    over are kept, so the dashboard shows what was planned for them.
    """
    snapshot = inputs.snapshot
    battery = inputs.battery
    gross = battery.gross_capacity
    if (not snapshot.has_data() or gross == UNKNOWN or gross <= 0
            or battery.stored_energy == UNKNOWN):
        return None

    slot_count = min(len(snapshot.prices), len(snapshot.production),
                     len(snapshot.consumption))
    first = snapshot.current_index(now)
    if first >= slot_count:
        return None

    min_soc = battery.min_soc if battery.min_soc != UNKNOWN else None
    max_soc = battery.max_soc if battery.max_soc != UNKNOWN else None
    forecast = _Forecast(
        prices=np.asarray(snapshot.prices, dtype=float),
        production=np.asarray(snapshot.production, dtype=float),
        consumption=np.asarray(snapshot.consumption, dtype=float),
        slot_count=slot_count,
        horizon_end=snapshot.base_time + slot_count * snapshot.interval_seconds,
        gross=gross,
        min_wh=gross * (min_soc or 0) / 100,
        max_wh=gross * max_soc / 100 if max_soc is not None else gross,
    )
    hour_start = _local_hour_start(now, inputs.timezone)
    window_end = hour_start + PLAN_HOURS * 3600

    # A private CommonLogic: same settings as the loop's, own capacities.
    common = copy.copy(CommonLogic.get_instance())
    stored = float(battery.stored_energy)

    _install_log_filter()
    _SIMULATING.active = True
    slots = []
    try:
        for index in range(first, slot_count):
            if snapshot.base_time + index * snapshot.interval_seconds >= window_end:
                break
            slot = _plan_slot(inputs, forecast, common, index, now, stored)
            if slot is None:
                break
            slots.append(slot)
            stored = slot.stored_energy
    finally:
        _SIMULATING.active = False

    if not slots:
        return None

    # Quarters of the current hour that are already over: as planned.
    kept = ()
    if previous is not None:
        kept = tuple(
            slot for slot in previous.slots
            if slot.start >= hour_start and slot.end <= slots[0].start)

    return SchedulePlan(
        computed_at=now,
        interval_minutes=snapshot.interval_minutes,
        horizon_end=forecast.horizon_end,
        gross_capacity=gross,
        min_soc=min_soc,
        max_soc=max_soc,
        overrides=inputs.overrides,
        slots=kept + tuple(slots),
        estimated_savings=_estimate_savings(
            slots, forecast.prices[first:], float(battery.stored_energy),
            forecast.min_wh, forecast.max_wh, inputs.reference),
    )
