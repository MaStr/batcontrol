""" Rolling simulation of the home battery with the batcontrol logic

For every internal 15-minute slot the simulation does what the control
loop does once per cycle: it builds a CalculationInput from the remaining
horizon and the simulated state of charge, runs the real batcontrol logic
with the slot timestamp, translates the InverterControlSettings into an
inverter mode exactly like core.py and then applies the physics of that
mode for the slot.

All home batteries of a request are simulated as one aggregate for the
logic; the physics keeps one state of charge per battery and respects the
bounds of each battery.

Units: energies Wh per internal slot, powers W, prices currency per Wh
(converted to currency per kWh for the logic), SoC Wh at the END of a slot.
Charge energies are source side (before eta_c), discharge energies are load
side (after eta_d).
"""
# pylint: disable=too-many-instance-attributes,too-many-arguments
# pylint: disable=too-many-locals
import contextlib
import dataclasses
import logging
import math
import threading
from dataclasses import dataclass
from typing import Iterator, List, Optional, Sequence, Tuple

import numpy as np

from ..logic.logic_interface import (
    CalculationInput,
    CalculationParameters,
    InverterControlSettings,
)
from ..modes import (
    MODE_ALLOW_DISCHARGING,
    MODE_AVOID_DISCHARGING,
    MODE_FORCE_CHARGING,
    MODE_LIMIT_BATTERY_CHARGE_RATE,
)
from .context import LogicContext, make_isolated_logic
from .grid import TimeGrid

_EPS = 1e-9

# ---------------------------------------------------------------------- #
#  Thread-scoped suppression of the logic's log output                    #
# ---------------------------------------------------------------------- #

_SUPPRESS = threading.local()

_LOGIC_LOGGERS = (
    'batcontrol.logic',
    'batcontrol.logic.cheaper_slot_shortfall',
    'batcontrol.logic.common',
    'batcontrol.logic.decision_records',
    'batcontrol.logic.decision_trace',
    'batcontrol.logic.default',
    'batcontrol.logic.grid_charge_target',
    'batcontrol.logic.logic',
    'batcontrol.logic.logic_interface',
    'batcontrol.logic.next',
    'batcontrol.logic.parameters',
    'batcontrol.logic.solar_limit',
)


class _SimulationLogFilter(logging.Filter):  # pylint: disable=too-few-public-methods
    """ Drops records below WARNING that the simulation thread emits. """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        return not getattr(_SUPPRESS, 'active', False)


_FILTER = _SimulationLogFilter()
_FILTER_LOCK = threading.Lock()


def _install_filter() -> None:
    with _FILTER_LOCK:
        for name in _LOGIC_LOGGERS:
            log = logging.getLogger(name)
            if _FILTER not in log.filters:
                log.addFilter(_FILTER)


@contextlib.contextmanager
def suppress_logic_logging() -> Iterator[None]:
    """ Silence INFO/DEBUG output of the logic in the current thread only.

    Other threads (e.g. a test or a future caller) keep their log lines.
    """
    _install_filter()
    previous = getattr(_SUPPRESS, 'active', False)
    _SUPPRESS.active = True
    try:
        yield
    finally:
        _SUPPRESS.active = previous


# ---------------------------------------------------------------------- #
#  Inputs and results                                                     #
# ---------------------------------------------------------------------- #

@dataclass(frozen=True)
class HomeBattery:
    """ One home battery on the internal grid (request values). """
    s_min: float          # Wh
    s_max: float          # Wh
    s_initial: float      # Wh
    s_capacity: float     # Wh at 100 % SoC
    c_max: float          # W
    d_max: float          # W
    charge_from_grid: bool
    p_demand: Optional[np.ndarray] = None   # Wh per internal slot
    s_goal: Optional[np.ndarray] = None     # Wh, 0 = none
    s_cap: Optional[np.ndarray] = None      # Wh, 0 = none


@dataclass(frozen=True)
class GridLimits:
    """ Grid connection limits of the request; None = unlimited. """
    p_max_imp: Optional[float] = None       # W
    p_max_exp: Optional[float] = None       # W
    prc_p_exc_imp: Optional[float] = None   # currency per W


@dataclass(frozen=True)
class HomeCircuit:
    """ Charge headroom (Wh per internal slot) a circuit leaves for the
    listed home batteries after the vehicles on it are planned. """
    members: Tuple[int, ...]
    headroom: np.ndarray


@dataclass(frozen=True)
class SimulationInput:
    """ Everything one simulation run needs, on the internal grid. """
    grid: TimeGrid
    gt: np.ndarray          # Wh, household demand
    ft: np.ndarray          # Wh, PV
    p_n: np.ndarray         # currency per Wh, import
    p_e: np.ndarray         # currency per Wh, export
    ev_load: np.ndarray     # Wh, planned vehicle charge (source side)
    homes: Tuple[HomeBattery, ...]
    eta_c: float
    eta_d: float
    limits: GridLimits = GridLimits()
    circuits: Tuple[HomeCircuit, ...] = ()


@dataclass
class SimulationResult:
    """ Result per internal slot. Battery arrays have shape (homes, slots).

    grid_import / grid_export hold the energy within the limits;
    import_overshoot is imported above p_max_imp, export_overshoot is
    surplus that could not be exported (curtailed).
    """
    charge: np.ndarray
    discharge: np.ndarray
    soc: np.ndarray
    grid_import: np.ndarray
    grid_export: np.ndarray
    import_overshoot: np.ndarray
    export_overshoot: np.ndarray
    modes: List[Optional[int]]
    settings: List[Optional[InverterControlSettings]]
    calls: int = 0


# ---------------------------------------------------------------------- #
#  Translation of the logic output (mirrors core.py)                      #
# ---------------------------------------------------------------------- #

def translate_settings(settings: InverterControlSettings, *,
                       discharge_blocked: bool, soc_percent: float,
                       always_allow_discharge_limit: float,
                       max_grid_charge_rate_w: float
                       ) -> Tuple[int, float]:
    """ Inverter mode and its value, as core.py derives them.

    Returns (mode, value): the PV charge limit in W for mode 8, the grid
    charge rate in W for mode -1, otherwise 0.
    discharge_blocked: an external block (evcc charging a vehicle) that
    applies unless the SoC (in %) reaches the always-allow limit.
    """
    allow_discharge = settings.allow_discharge
    if discharge_blocked and \
            not soc_percent / 100 >= always_allow_discharge_limit:
        allow_discharge = False
    if allow_discharge:
        if settings.limit_battery_charge_rate >= 0:
            return (MODE_LIMIT_BATTERY_CHARGE_RATE,
                    max(0.0, float(settings.limit_battery_charge_rate)))
        return MODE_ALLOW_DISCHARGING, 0.0
    if settings.charge_from_grid:
        return (MODE_FORCE_CHARGING,
                float(int(min(settings.charge_rate, max_grid_charge_rate_w))))
    return MODE_AVOID_DISCHARGING, 0.0


# ---------------------------------------------------------------------- #
#  Helpers                                                                #
# ---------------------------------------------------------------------- #

def _allocate(total: float, caps: np.ndarray, weights: np.ndarray,
              base: Optional[np.ndarray] = None) -> np.ndarray:
    """ Split `total` over the batteries proportionally to `weights`
    without exceeding `caps` (water filling). `base` is given first. """
    total = max(float(total), 0.0)
    alloc = np.zeros(len(caps))
    if base is not None:
        alloc = np.minimum(np.maximum(base, 0.0), caps)
        if alloc.sum() > total:
            alloc = alloc * (total / alloc.sum())
    rest = total - alloc.sum()
    for _ in range(len(caps) + 1):
        if rest <= _EPS:
            break
        active = caps - alloc > _EPS
        if not active.any():
            break
        wgt = np.where(active, weights, 0.0)
        if wgt.sum() <= _EPS:
            wgt = active.astype(float)
        share = rest * wgt / wgt.sum()
        take = np.minimum(share, caps - alloc)
        alloc += take
        rest -= take.sum()
    return alloc


def lookahead_slots(context: LogicContext, size: int) -> int:
    """ Internal slots each logic call sees, the current one included.

    Like the control loop: max_forecast_hours caps the horizon, 0 means
    the whole request.
    """
    hours = context.max_forecast_hours
    if hours <= 0:
        return size
    return max(1, min(size, math.ceil(hours * 60 / context.interval_minutes)))


def home_parameters(context: LogicContext, homes: Sequence[HomeBattery],
                    max_grid_charge_rate_w: float) -> CalculationParameters:
    """ The context's parameter template with the request's capacities. """
    return dataclasses.replace(
        context.calculation_parameters,
        max_capacity=float(sum(h.s_max for h in homes)),
        gross_capacity=float(sum(h.s_capacity for h in homes)),
        max_grid_charge_rate=float(max_grid_charge_rate_w),
    )


def grid_charge_rate_w(context: LogicContext,
                       homes: Sequence[HomeBattery]) -> float:
    """ Grid charge power limit (W) of the aggregate.

    c_max of the batteries that may charge from the grid (all of them with
    ignore_charge_from_grid), capped by max_grid_charge_rate when set.
    """
    rate = float(sum(h.c_max for h in homes
                     if context.ignore_charge_from_grid or h.charge_from_grid))
    if context.max_grid_charge_rate_w > 0:
        rate = min(rate, context.max_grid_charge_rate_w)
    return rate


def logic_prices(p_n: np.ndarray, digits: int) -> np.ndarray:
    """ currency/Wh -> currency/kWh, rounded like the control loop. """
    return np.round(np.asarray(p_n, dtype=float) * 1000.0, digits)


# ---------------------------------------------------------------------- #
#  Simulation                                                             #
# ---------------------------------------------------------------------- #

class _Homes:
    """ Per-battery state and limits of the home batteries. """

    def __init__(self, sim: SimulationInput, grid_capable: np.ndarray):
        homes = sim.homes
        self.sim = sim
        self.s_min = np.array([h.s_min for h in homes], dtype=float)
        self.s_max = np.array([h.s_max for h in homes], dtype=float)
        self.c_max = np.array([h.c_max for h in homes], dtype=float)
        self.d_max = np.array([h.d_max for h in homes], dtype=float)
        self.soc = np.array([h.s_initial for h in homes], dtype=float)
        self.weights = np.maximum(self.s_max - self.s_min, 0.0)
        self.grid_capable = grid_capable
        self.eta_c = max(float(sim.eta_c), _EPS)
        self.eta_d = max(float(sim.eta_d), _EPS)
        # SoC gain (Wh) a battery can make from slot j to the end
        dt_h = sim.grid.dt_h
        gain = np.outer(self.c_max * self.eta_c, dt_h)
        self.gain_after = np.cumsum(gain[:, ::-1], axis=1)[:, ::-1]
        self.goal_slots = [
            np.flatnonzero(h.s_goal > 0) if h.s_goal is not None
            else np.array([], dtype=int) for h in homes]
        # lowest SoC cap of slot k or any later slot: charge stored now is
        # still there when a later cap applies (no discharge is assumed)
        self.cap_after = np.full((len(homes), sim.grid.size), np.inf)
        for i, home in enumerate(homes):
            if home.s_cap is not None:
                caps = np.where(home.s_cap > 0, home.s_cap, np.inf)
                self.cap_after[i] = np.minimum.accumulate(caps[::-1])[::-1]

    def limits(self, k: int):
        """ (charge caps source Wh, discharge caps load Wh, required charge
        source Wh) per battery for slot k. """
        sim = self.sim
        dt_h = sim.grid.dt_h[k]
        n = len(self.soc)
        top = np.minimum(self.s_max, self.cap_after[:, k])
        floor = self.s_min.copy()
        need = np.zeros(n)
        for i, home in enumerate(sim.homes):
            if home.p_demand is not None and home.p_demand[k] > 0:
                need[i] = min(home.p_demand[k], self.c_max[i] * dt_h)
            for t in self.goal_slots[i]:
                if t < k or t == 0:
                    continue
                target = min(home.s_goal[t], self.s_max[i])
                later = 0.0
                if k < t:
                    later = self.gain_after[i, k + 1]
                    if t + 1 < sim.grid.size:
                        later -= self.gain_after[i, t + 1]
                # SoC must stay above what the slots after k can refill
                floor[i] = max(floor[i], target - later)
                need[i] = max(need[i], (target - later - self.soc[i])
                              / self.eta_c)
        ccap = np.minimum(self.c_max * dt_h,
                          np.maximum(top - self.soc, 0.0) / self.eta_c)
        for circuit in sim.circuits:
            members = list(circuit.members)
            head = max(float(circuit.headroom[k]), 0.0)
            used = ccap[members].sum()
            if used > head:
                ccap[members] *= head / used if used > 0 else 0.0
        dcap = np.minimum(self.d_max * dt_h,
                          np.maximum(self.soc - floor, 0.0) * self.eta_d)
        need = np.minimum(np.maximum(need, 0.0), ccap)
        return ccap, dcap, need

    def apply(self, charge: np.ndarray, discharge: np.ndarray) -> None:
        """ Advance the state of charge by one slot. """
        self.soc = self.soc + self.eta_c * charge - discharge / self.eta_d


@dataclass
class _SlotPlan:
    """ Aggregate decision of one slot before it is split per battery. """
    pv_charge: float = 0.0
    grid_charge: float = 0.0
    discharge: float = 0.0


def _slot_energy(sim: SimulationInput, k: int, caps, *, mode: int,
                 value: float, block_ev: bool,
                 grid_cap_wh: float) -> _SlotPlan:
    """ Aggregate charge/discharge of slot k for the given inverter mode. """
    ccap, dcap, need = caps
    gt, ft, ev = sim.gt[k], sim.ft[k], sim.ev_load[k]
    dt_h = sim.grid.dt_h[k]
    surplus = max(ft - gt - ev, 0.0)
    deficit = max(gt + ev - ft, 0.0)
    if block_ev:
        # the battery never feeds a vehicle while evcc blocks it
        deficit = min(deficit, max(gt - ft, 0.0))
    c_all = float(ccap.sum())
    plan = _SlotPlan()
    if mode in (MODE_ALLOW_DISCHARGING, MODE_LIMIT_BATTERY_CHARGE_RATE):
        pv_cap = c_all
        if mode == MODE_LIMIT_BATTERY_CHARGE_RATE:
            pv_cap = min(pv_cap, value * dt_h)
        plan.pv_charge = min(surplus, pv_cap)
        plan.discharge = min(deficit, float(dcap.sum()))
    elif mode == MODE_FORCE_CHARGING and grid_cap_wh > 0:
        total = min(c_all, max(value * dt_h, surplus))
        plan.pv_charge = min(surplus, total)
        plan.grid_charge = min(total - plan.pv_charge, grid_cap_wh)
    else:
        plan.pv_charge = min(surplus, c_all)

    # soft minimum charge of p_demand / s_goal on a home battery
    required = float(need.sum())
    if required > plan.pv_charge + plan.grid_charge + _EPS:
        plan.discharge = 0.0
        plan.pv_charge = min(max(plan.pv_charge, min(surplus, required)),
                             c_all)
        missing = required - plan.pv_charge - plan.grid_charge
        if missing > 0:
            plan.grid_charge = min(plan.grid_charge + missing, grid_cap_wh,
                                   c_all - plan.pv_charge)
    return plan


def _apply_grid_limits(plan: _SlotPlan, k: int, sim: SimulationInput,
                       caps, block_ev: bool):
    """ Keep the grid flows within the request limits where the battery
    can help. Returns (import, export, import overshoot, curtailed). """
    ccap, dcap, _ = caps
    gt, ft, ev = sim.gt[k], sim.ft[k], sim.ev_load[k]
    dt_h = sim.grid.dt_h[k]
    limits = sim.limits

    def net():
        return (gt + ev + plan.pv_charge + plan.grid_charge
                - plan.discharge - ft)

    imp_over = 0.0
    if limits.p_max_imp is not None:
        limit = max(limits.p_max_imp, 0.0) * dt_h
        excess = net() - limit
        if excess > 0 and plan.grid_charge > 0:
            cut = min(plan.grid_charge, excess)
            plan.grid_charge -= cut
            excess -= cut
        if excess > 0 and not block_ev and \
                plan.pv_charge + plan.grid_charge <= _EPS:
            extra = min(excess, max(float(dcap.sum()) - plan.discharge, 0.0))
            plan.discharge += extra
            excess -= extra
        imp_over = max(excess, 0.0)

    curtailed = 0.0
    if limits.p_max_exp is not None:
        limit = max(limits.p_max_exp, 0.0) * dt_h
        excess = -net() - limit
        if excess > 0 and plan.discharge <= _EPS:
            extra = min(excess, max(float(ccap.sum()) - plan.pv_charge
                                    - plan.grid_charge, 0.0))
            plan.pv_charge += extra
            excess -= extra
        curtailed = max(excess, 0.0)

    flow = net()
    grid_import = max(flow, 0.0) - imp_over
    grid_export = max(-flow, 0.0) - curtailed
    return max(grid_import, 0.0), max(grid_export, 0.0), imp_over, curtailed


def simulate(sim: SimulationInput, context: LogicContext) -> SimulationResult:
    """ Run the rolling simulation. Never touches the CommonLogic singleton.

    The caller is expected to run it inside suppress_logic_logging().
    """
    size = sim.grid.size
    n_homes = len(sim.homes)
    result = SimulationResult(
        charge=np.zeros((n_homes, size)),
        discharge=np.zeros((n_homes, size)),
        soc=np.zeros((n_homes, size)),
        grid_import=np.zeros(size), grid_export=np.zeros(size),
        import_overshoot=np.zeros(size), export_overshoot=np.zeros(size),
        modes=[None] * size, settings=[None] * size)
    if n_homes == 0:
        _simulate_without_battery(sim, result)
    else:
        _Simulation(sim, context).run(result)
    return result


class _Simulation:
    """ Rolling simulation of the home batteries of one request. """

    def __init__(self, sim: SimulationInput, context: LogicContext):
        self.sim = sim
        self.context = context
        self.grid_capable = np.array(
            [context.ignore_charge_from_grid or h.charge_from_grid
             for h in sim.homes])
        self.grid_rate = grid_charge_rate_w(context, sim.homes)
        self.params = home_parameters(
            context, sim.homes,
            self.grid_rate if self.grid_rate > 0
            else sum(h.c_max for h in sim.homes))
        # the evcc guard of the control loop: no peak shaving while a
        # vehicle charges
        self.params_no_ps = dataclasses.replace(
            self.params, peak_shaving=dataclasses.replace(
                self.params.peak_shaving, enabled=False))
        self.logic = make_isolated_logic(context, self.params)
        self.current = self.params
        self.prices = logic_prices(
            sim.p_n, getattr(self.logic, 'round_price_digits', 4))
        self.consumption = sim.gt + sim.ev_load
        self.horizon = lookahead_slots(context, sim.grid.size)
        self.homes = _Homes(sim, self.grid_capable)
        self.s_min_sum = float(self.homes.s_min.sum())
        self.s_max_sum = float(self.homes.s_max.sum())
        self.gross = float(sum(h.s_capacity for h in sim.homes))

    def calculation_input(self, k: int) -> CalculationInput:
        """ What the control loop would pass to the logic in slot k. """
        stored = float(self.homes.soc.sum())
        end = min(self.sim.grid.size, k + self.horizon)
        return CalculationInput(
            production=self.sim.ft[k:end].copy(),
            consumption=self.consumption[k:end].copy(),
            prices=self.prices[k:end].copy(),
            stored_energy=stored,
            stored_usable_energy=max(stored - self.s_min_sum, 0.0),
            free_capacity=self.s_max_sum - stored,
        )

    def decide(self, k: int, result: SimulationResult) -> Tuple[int, float]:
        """ Run the logic for slot k and translate its output. """
        calc_input = self.calculation_input(k)
        ev_charging = self.sim.ev_load[k] > _EPS
        wanted = self.params_no_ps if ev_charging else self.params
        if wanted is not self.current:
            self.logic.set_calculation_parameters(wanted)
            self.current = wanted
        self.logic.calculate(calc_input, self.sim.grid.timestamps[k])
        settings = self.logic.get_inverter_control_settings()
        result.calls += 1
        stored = calc_input.stored_energy
        mode, value = translate_settings(
            settings,
            discharge_blocked=self.blocked(k),
            soc_percent=stored / self.gross * 100 if self.gross > 0 else 0.0,
            always_allow_discharge_limit=(
                self.context.always_allow_discharge_limit),
            max_grid_charge_rate_w=self.grid_rate)
        result.settings[k] = settings
        result.modes[k] = mode
        return mode, value

    def blocked(self, k: int) -> bool:
        """ evcc blocks the battery while a vehicle charges in slot k. """
        return bool(self.context.block_battery_while_charging
                    and self.sim.ev_load[k] > _EPS)

    def run(self, result: SimulationResult) -> None:
        """ Simulate every internal slot into result. """
        homes = self.homes
        for k in range(self.sim.grid.size):
            mode, value = self.decide(k, result)
            caps = homes.limits(k)
            ccap, dcap, need = caps
            grid_caps = np.where(self.grid_capable, ccap, 0.0)
            plan = _slot_energy(
                self.sim, k, caps, mode=mode, value=value,
                block_ev=self.blocked(k),
                grid_cap_wh=min(self.grid_rate * self.sim.grid.dt_h[k],
                                float(grid_caps.sum())))
            flows = _apply_grid_limits(plan, k, self.sim, caps,
                                       self.blocked(k))

            grid_part = _allocate(plan.grid_charge, grid_caps, homes.weights,
                                  base=np.where(self.grid_capable, need, 0.0))
            charge = grid_part + _allocate(
                plan.pv_charge, ccap - grid_part, homes.weights,
                base=need - grid_part)
            discharge = _allocate(plan.discharge, dcap, homes.weights)
            homes.apply(charge, discharge)

            result.charge[:, k] = charge
            result.discharge[:, k] = discharge
            result.soc[:, k] = homes.soc
            (result.grid_import[k], result.grid_export[k],
             result.import_overshoot[k], result.export_overshoot[k]) = flows


def _simulate_without_battery(sim: SimulationInput,
                              result: SimulationResult) -> None:
    """ Grid flows of a request without a home battery. """
    flow = sim.gt + sim.ev_load - sim.ft
    imp = np.maximum(flow, 0.0)
    exp = np.maximum(-flow, 0.0)
    dt_h = sim.grid.dt_h
    if sim.limits.p_max_imp is not None:
        limit = max(sim.limits.p_max_imp, 0.0) * dt_h
        result.import_overshoot[:] = np.maximum(imp - limit, 0.0)
        imp = imp - result.import_overshoot
    if sim.limits.p_max_exp is not None:
        limit = max(sim.limits.p_max_exp, 0.0) * dt_h
        result.export_overshoot[:] = np.maximum(exp - limit, 0.0)
        exp = exp - result.export_overshoot
    result.grid_import[:] = imp
    result.grid_export[:] = exp
