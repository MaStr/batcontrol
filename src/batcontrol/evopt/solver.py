""" Solver of the evcc optimizer API: request in, schedule out

``solve(request, context, now)`` answers POST /optimize/charge-schedule:

1. split the request slots onto the internal 15-minute grid (grid.py),
2. plan the vehicles (ev_planner.py): every entry without ``s_capacity > 0``,
3. simulate the home batteries (``s_capacity > 0``) with the real batcontrol
   logic, the vehicle load added to the demand (simulate.py),
4. merge everything back onto the request slots and compute the objective
   value like upstream (without penalties).

The status is always ``Feasible``: a heuristic makes no optimality claim.
"""
import datetime
import logging
import time
from typing import List, Optional, Tuple

import numpy as np

from .context import LogicContext
from .ev_planner import (
    MIN_EFFICIENCY, CircuitSpec, VehicleSpec, plan_vehicles, soc_trajectory)
from .grid import TimeGrid
from .models import (
    BatteryConfig,
    BatteryResult,
    LimitViolations,
    OptimizationInput,
    OptimizationResult,
)
from .simulate import (
    GridLimits,
    HomeBattery,
    HomeCircuit,
    SimulationInput,
    SimulationResult,
    simulate,
    suppress_logic_logging,
)

logger = logging.getLogger(__name__)

STATUS = 'Feasible'
_NOISE = 1e-9


def is_home_battery(battery: BatteryConfig) -> bool:
    """ An entry with s_capacity > 0 is a home battery, else a vehicle.

    This is evcc's own rule (batteryForecastSocExtremes); evcc never sends
    s_capacity for a vehicle.
    """
    return ('s_capacity' in battery.model_fields_set
            and battery.s_capacity is not None and battery.s_capacity > 0)


def _optional(grid: TimeGrid, values: Optional[List[float]], kind: str,
              skip_first: bool = False) -> Optional[np.ndarray]:
    if values is None:
        return None
    arr = np.asarray(values, dtype=float)
    if skip_first:
        # upstream ignores a goal in slot 0
        arr = arr.copy()
        arr[0] = 0.0
    if kind == 'energy':
        return grid.split_energy(arr)
    if kind == 'cap':
        return grid.split_end_value(arr, strictest='min')
    return grid.split_end_value(arr)


def _vehicle_spec(grid: TimeGrid, bat: BatteryConfig) -> VehicleSpec:
    """ Vehicle entry on the internal grid. d_max is ignored (no V2G). """
    return VehicleSpec(
        s_min=bat.s_min, s_max=bat.s_max, s_initial=bat.s_initial,
        c_min=bat.c_min, c_max=bat.c_max,
        p_demand=_optional(grid, bat.p_demand, 'energy'),
        s_goal=_optional(grid, bat.s_goal, 'end', skip_first=True),
        s_cap=_optional(grid, bat.s_cap, 'cap'),
        c_priority=bat.c_priority,
        charge_from_grid=bat.charge_from_grid,
    )


def _home_battery(grid: TimeGrid, bat: BatteryConfig) -> HomeBattery:
    return HomeBattery(
        s_min=bat.s_min, s_max=bat.s_max, s_initial=bat.s_initial,
        s_capacity=bat.s_capacity, c_max=bat.c_max, d_max=bat.d_max,
        charge_from_grid=bat.charge_from_grid,
        p_demand=_optional(grid, bat.p_demand, 'energy'),
        s_goal=_optional(grid, bat.s_goal, 'end', skip_first=True),
        s_cap=_optional(grid, bat.s_cap, 'cap'),
    )


def _vehicle_circuits(request: OptimizationInput,
                      vehicle_pos: dict) -> List[CircuitSpec]:
    """ Circuits for the planner, members index the vehicle list. """
    circuits = []
    for circuit in request.circuits:
        members = tuple(vehicle_pos[i] for i in circuit.batteries
                        if i in vehicle_pos)
        if members:
            circuits.append(CircuitSpec(circuit.p_max, members))
    return circuits


def _home_circuits(request: OptimizationInput, grid: TimeGrid,
                   vehicle_pos: dict, home_pos: dict,
                   ev_plans: List[np.ndarray]) -> Tuple[HomeCircuit, ...]:
    """ Charge headroom (Wh per internal slot) the circuits leave for
    their home battery members after the planned vehicle charge. """
    circuits = []
    for circuit in request.circuits:
        homes = tuple(home_pos[i] for i in circuit.batteries if i in home_pos)
        if not homes:
            continue
        headroom = circuit.p_max * grid.dt_h
        for index in circuit.batteries:
            if index in vehicle_pos:
                headroom = headroom - ev_plans[vehicle_pos[index]]
        circuits.append(HomeCircuit(homes, np.maximum(headroom, 0.0)))
    return tuple(circuits)


def _clean(values) -> List[float]:
    """ Plain floats without numerical noise. """
    arr = np.asarray(values, dtype=float)
    arr = np.where(np.abs(arr) < _NOISE, 0.0, arr)
    return [float(x) for x in arr]


def solve(request: OptimizationInput, context: LogicContext,
          now: datetime.datetime) -> OptimizationResult:
    """ Charge schedule for an evcc optimizer request.

    Args:
        request: the validated request.
        context: logic context, built from evcc_optimizer.yaml.
        now: tz-aware time of the request; slot 0 contains it.
    """
    return solve_with_details(request, context, now)[0]


def solve_with_details(request: OptimizationInput, context: LogicContext,
                       now: datetime.datetime
                       ) -> Tuple[OptimizationResult, SimulationResult]:
    """ solve() plus the internal simulation result (per 15-minute slot:
    inverter modes, logic settings, flows), for tests and diagnostics. """
    # pylint: disable=too-many-locals
    started = time.perf_counter()
    series = request.time_series
    grid = TimeGrid.build(series.dt, now, context.timezone)
    gt = grid.split_energy(series.gt)
    ft = grid.split_energy(series.ft)
    p_n = grid.split_value(series.p_N)
    p_e = grid.split_value(series.p_E)
    eta_c = max(float(request.eta_c), MIN_EFFICIENCY)

    vehicle_pos, home_pos = {}, {}
    vehicles, homes = [], []
    for index, bat in enumerate(request.batteries):
        if is_home_battery(bat):
            home_pos[index] = len(homes)
            homes.append(_home_battery(grid, bat))
        else:
            vehicle_pos[index] = len(vehicles)
            vehicles.append(_vehicle_spec(grid, bat))

    ev_plans: List[np.ndarray] = []
    if vehicles:
        import_room = None
        if request.grid.p_max_imp is not None:
            # what the household leaves of the import limit
            import_room = np.maximum(
                max(request.grid.p_max_imp, 0.0) * grid.dt_h
                - np.maximum(gt - ft, 0.0), 0.0)
        ev_plans = plan_vehicles(grid.dt_s, p_n, p_e,
                                 np.maximum(ft - gt, 0.0), vehicles,
                                 _vehicle_circuits(request, vehicle_pos),
                                 eta_c, import_room_wh=import_room)
    home_circuits = _home_circuits(request, grid, vehicle_pos, home_pos,
                                   ev_plans)
    ev_load = np.sum(ev_plans, axis=0) if ev_plans else np.zeros(grid.size)

    limits = GridLimits(request.grid.p_max_imp, request.grid.p_max_exp,
                        request.grid.prc_p_exc_imp)
    sim = SimulationInput(
        grid=grid, gt=gt, ft=ft, p_n=p_n, p_e=p_e, ev_load=ev_load,
        homes=tuple(homes), eta_c=eta_c, eta_d=float(request.eta_d),
        limits=limits, circuits=home_circuits)
    with suppress_logic_logging():
        sim_result = simulate(sim, context)

    result = _build_result(request, grid, sim_result, vehicles, ev_plans,
                           vehicle_pos, home_pos)
    logger.info(
        'evcc optimizer: %d slots (%d internal, %d logic calls), '
        '%d home batteries, %d vehicles, objective %.4f, %.0f ms',
        grid.request_size, grid.size, sim_result.calls, len(homes),
        len(vehicles),
        result.objective_value, (time.perf_counter() - started) * 1000)
    return result, sim_result


def _build_result(request: OptimizationInput, grid: TimeGrid,
                  sim: SimulationResult, vehicles: List[VehicleSpec],
                  ev_plans: List[np.ndarray], vehicle_pos: dict,
                  home_pos: dict) -> OptimizationResult:
    """ Merge the internal result back onto the request slots. """
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    # pylint: disable=too-many-locals
    eta_c = max(float(request.eta_c), MIN_EFFICIENCY)
    batteries = []
    objective = 0.0
    for index, bat in enumerate(request.batteries):
        if index in vehicle_pos:
            pos = vehicle_pos[index]
            charge = ev_plans[pos]
            soc = soc_trajectory(vehicles[pos], charge, eta_c)
            discharge = np.zeros(grid.size)
        else:
            pos = home_pos[index]
            charge = sim.charge[pos]
            discharge = sim.discharge[pos]
            soc = sim.soc[pos]
        soc_req = grid.merge_state(soc)
        objective += (soc_req[-1] - bat.s_initial) * bat.p_a
        batteries.append(BatteryResult(
            charging_power=_clean(grid.merge_energy(charge)),
            discharging_power=_clean(grid.merge_energy(discharge)),
            state_of_charge=_clean(soc_req)))

    imp = grid.merge_energy(sim.grid_import)
    exp = grid.merge_energy(sim.grid_export)
    # a coarse request slot is one balance, like upstream's: net it
    both = np.minimum(imp, exp)
    imp, exp = imp - both, exp - both
    imp_over = grid.merge_energy(sim.import_overshoot)
    exp_over = grid.merge_energy(sim.export_overshoot)

    limits = request.grid
    series = request.time_series
    p_n = np.asarray(series.p_N, dtype=float)
    p_e = np.asarray(series.p_E, dtype=float)
    demand_rate = (limits.p_max_imp is not None
                   and limits.prc_p_exc_imp is not None)
    objective += float(-np.sum((imp + imp_over) * p_n) + np.sum(exp * p_e))
    if demand_rate:
        peak_w = float(np.max(imp_over * 3600.0 / grid.request_dt))
        objective -= limits.prc_p_exc_imp * peak_w
    grid_import = imp + imp_over if demand_rate else imp

    exp_clean = _clean(exp)
    return OptimizationResult(
        status=STATUS,
        objective_value=float(objective),
        limit_violations=LimitViolations(
            grid_import_limit_exceeded=bool(
                limits.p_max_imp is not None
                and np.max(imp_over) > _NOISE),
            grid_export_limit_hit=bool(
                limits.p_max_exp is not None
                and np.max(exp_over) > _NOISE)),
        batteries=batteries,
        grid_import=_clean(grid_import),
        grid_export=exp_clean,
        flow_direction=[1 if e > 0 else 0 for e in exp_clean],
        grid_import_overshoot=(_clean(imp_over)
                               if limits.p_max_imp is not None else []),
        grid_export_overshoot=(_clean(exp_over)
                               if limits.p_max_exp is not None else []),
    )
