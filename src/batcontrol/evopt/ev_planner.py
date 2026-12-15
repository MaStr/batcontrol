""" Vehicle charge planner of the evcc optimizer API

Pure numpy module (no batcontrol imports). It plans the charge energy of
the vehicles of an evcc optimizer request, mirroring the semantics of the
upstream model for entries that are not a home battery:

- `p_demand[t]`: soft per-slot minimum, clipped to what the slot can charge
  (`c_max * dt / 3600`), relaxed once the vehicle is full, never shifted.
- `s_goal[t]` (t >= 1): SoC at the END of slot t should be at least the goal.
  Every entry is its own deadline; the missing energy goes into the cheapest
  slots up to that deadline. Soft: a goal that cannot be met is missed.
- `s_cap[t]`: soft upper SoC for that slot (a value of 0 means none).
- `c_min`: the charge of a slot is 0 or at least `c_min * dt / 3600`,
  unless the remaining room is smaller.
- circuits: hard cap on the summed charge of their members per slot.
- `charge_from_grid` false: the vehicle only charges from PV surplus.
- grid import limit (`grid.p_max_imp`): the goal planning keeps the grid
  part of the vehicle charge within what the household leaves of it. Only
  a goal that cannot be met that way is completed above the limit (soft,
  like upstream's overshoot).

Vehicles never discharge. All charge values are source-side Wh per slot
(before eta_c); the SoC rises by `eta_c * charge`.
"""
# pylint: disable=too-many-instance-attributes,too-many-arguments
# pylint: disable=too-many-positional-arguments
import heapq
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np

_EPS = 1e-9
# Lowest charging efficiency used: the request schema has no lower bound
# for eta_c, and the SoC math divides by it (same floor as simulate.py)
MIN_EFFICIENCY = 1e-9


@dataclass(frozen=True)
class VehicleSpec:
    """ One vehicle. Energies in Wh, powers in W, arrays one entry per slot. """
    s_min: float
    s_max: float
    s_initial: float
    c_min: float
    c_max: float
    p_demand: Optional[np.ndarray] = None   # Wh per slot, source side
    s_goal: Optional[np.ndarray] = None     # Wh
    s_cap: Optional[np.ndarray] = None      # Wh
    c_priority: int = 0
    charge_from_grid: bool = True           # False: PV surplus only


@dataclass(frozen=True)
class CircuitSpec:
    """ Shared supply limit: p_max in W, members index the vehicle list. """
    p_max: float
    members: Tuple[int, ...]


def soc_trajectory(vehicle: VehicleSpec, charge: np.ndarray,
                   eta_c: float) -> np.ndarray:
    """ SoC (Wh) at the end of every slot for the given charge plan. """
    return vehicle.s_initial + eta_c * np.cumsum(np.asarray(charge, float))


def _positive(arr: Optional[np.ndarray], n: int) -> Optional[np.ndarray]:
    if arr is None:
        return None
    out = np.asarray(arr, dtype=float)
    if out.shape != (n,):
        raise ValueError('vehicle array length does not match the slots')
    return out


class _State:
    """ Mutable planning state shared by all vehicles. """

    def __init__(self, dt_s, p_n, p_e, surplus_wh, vehicles, circuits, eta_c,
                 import_room_wh=None):
        self.n = len(dt_s)
        self.dt_h = np.asarray(dt_s, dtype=float) / 3600.0
        self.p_n = np.asarray(p_n, dtype=float)
        self.p_e = np.asarray(p_e, dtype=float)
        self.surplus = np.maximum(np.asarray(surplus_wh, dtype=float), 0.0)
        self.vehicles = vehicles
        self.eta = max(float(eta_c), MIN_EFFICIENCY)
        self.charge = [np.zeros(self.n) for _ in vehicles]
        self.circuits = []
        for circ in circuits:
            members = tuple(m for m in circ.members
                            if 0 <= m < len(vehicles))
            self.circuits.append((circ.p_max * self.dt_h, members))
        self.used = [np.zeros(self.n) for _ in self.circuits]
        self.demand = [_positive(v.p_demand, self.n) for v in vehicles]
        self.goal = [_positive(v.s_goal, self.n) for v in vehicles]
        self.cap = [_positive(v.s_cap, self.n) for v in vehicles]
        # grid energy the vehicles may still import per slot; inf: no limit
        self.import_room = (np.full(self.n, np.inf) if import_room_wh is None
                            else np.maximum(np.asarray(import_room_wh,
                                                       dtype=float), 0.0))
        self.respect_import = False

    def soc_slack(self, i: int, use_cap: bool) -> np.ndarray:
        """ Charge (source Wh) that may still be added in slot u alone
        before the SoC exceeds its limit there (may be negative). """
        veh = self.vehicles[i]
        limit = np.full(self.n, float(veh.s_max))
        if use_cap and self.cap[i] is not None:
            cap = self.cap[i]
            limit = np.where(cap > 0, np.minimum(limit, cap), limit)
        soc = soc_trajectory(veh, self.charge[i], self.eta)
        return (limit - soc) / self.eta

    def soc_head(self, i: int, use_cap: bool) -> np.ndarray:
        """ Charge (source Wh) that may still be added at slot j without the
        SoC exceeding its limit in any slot u >= j. """
        head = _suffix_min(self.soc_slack(i, use_cap))
        return np.maximum(head, 0.0)

    def circuit_head(self, i: int, j: int) -> float:
        """ Remaining circuit capacity at slot j for vehicle i. """
        head = np.inf
        for k, (cap, members) in enumerate(self.circuits):
            if i in members:
                head = min(head, cap[j] - self.used[k][j])
        return max(head, 0.0)

    def slot_room(self, i: int, j: int, heads) -> float:
        """ Largest charge that fits into slot j. """
        veh = self.vehicles[i]
        room = veh.c_max * self.dt_h[j] - self.charge[i][j]
        room = min(room, self.circuit_head(i, j), heads[0][j])
        if not veh.charge_from_grid:
            room = min(room, self.surplus[j])
        elif self.respect_import:
            room = min(room, self.surplus[j] + self.import_room[j])
        return max(room, 0.0)

    def place(self, i: int, j: int, want: float, heads) -> float:
        """ Charge up to `want` in slot j honouring every limit; returns the
        amount added (source Wh). `heads` = (cap-limited, s_max-limited)
        headroom arrays. """
        veh = self.vehicles[i]
        room = self.slot_room(i, j, heads)
        amount = min(want, room)
        if amount <= _EPS:
            return 0.0
        if self.charge[i][j] <= _EPS and veh.c_min > 0:
            lower = min(veh.c_min * self.dt_h[j], heads[1][j])
            if amount < lower - _EPS:
                if room < lower - _EPS:
                    return 0.0
                amount = lower
        self.charge[i][j] += amount
        for k, (_, members) in enumerate(self.circuits):
            if i in members:
                self.used[k][j] += amount
        from_grid = max(amount - self.surplus[j], 0.0)
        self.import_room[j] = max(self.import_room[j] - from_grid, 0.0)
        self.surplus[j] = max(self.surplus[j] - amount, 0.0)
        return amount

    def heads(self, i: int):
        """ (soft cap headroom, s_max-only headroom) of vehicle i. """
        return self.soc_head(i, True), self.soc_head(i, False)


def _suffix_min(arr: np.ndarray) -> np.ndarray:
    return np.minimum.accumulate(arr[::-1])[::-1]


class _Heads:  # pylint: disable=too-few-public-methods
    """ SoC headroom arrays of one vehicle, kept up to date incrementally
    while charge is placed (O(j) numpy per placement instead of a full
    recomputation). heads[0]: with the soft caps, heads[1]: s_max only. """

    def __init__(self, st: _State, i: int):
        self.slack = [st.soc_slack(i, True), st.soc_slack(i, False)]
        self.raw = [_suffix_min(s) for s in self.slack]
        self.heads = tuple(np.maximum(r, 0.0) for r in self.raw)

    def added(self, j: int, amount: float) -> None:
        """ amount (source Wh) was placed in slot j. """
        for slack, raw, head in zip(self.slack, self.raw, self.heads):
            slack[j:] -= amount
            raw[j:] -= amount
            if j > 0:
                raw[:j] = np.minimum(_suffix_min(slack[:j]), raw[j])
            np.maximum(raw, 0.0, out=head)


def _plan_demand(st: _State, i: int) -> None:
    demand = st.demand[i]
    if demand is None:
        return
    veh = st.vehicles[i]
    for j in range(st.n):
        if demand[j] <= 0:
            continue
        want = min(demand[j], veh.c_max * st.dt_h[j])
        st.place(i, j, want, st.heads(i))


def _marginal_price(st: _State, j: int) -> float:
    return st.p_e[j] if st.surplus[j] > _EPS else st.p_n[j]


def _plan_goals(st: _State, i: int) -> None:
    """ Meet every goal of vehicle i, deadline by deadline, in the cheapest
    slots up to the deadline.

    One price heap per vehicle: going to a later deadline only adds slots.
    The room of a slot never grows while charge is placed, so a slot
    without room (or too little for c_min) is dropped for good, and a
    price that changed (PV surplus used up) is re-queued lazily.
    """
    goal = st.goal[i]
    if goal is None:
        return
    veh = st.vehicles[i]
    heads = _Heads(st, i)
    queue: list = []
    pushed = 0
    for t in range(1, st.n):
        if goal[t] <= 0:
            continue
        while pushed <= t:
            heapq.heappush(queue, (_marginal_price(st, pushed), pushed))
            pushed += 1
        target = min(goal[t], veh.s_max)
        need = (target - veh.s_initial
                - st.eta * float(np.sum(st.charge[i][:t + 1]))) / st.eta
        while need > _EPS and queue:
            price, j = queue[0]
            if st.slot_room(i, j, heads.heads) <= _EPS:
                heapq.heappop(queue)
                continue
            current = _marginal_price(st, j)
            if current != price:
                heapq.heapreplace(queue, (current, j))
                continue
            added = st.place(i, j, need, heads.heads)
            if added <= _EPS:
                heapq.heappop(queue)
                continue
            heads.added(j, added)
            need -= added
            if _marginal_price(st, j) != price:
                heapq.heapreplace(queue, (_marginal_price(st, j), j))


def plan_vehicles(dt_s, p_n, p_e, surplus_wh, vehicles: List[VehicleSpec],
                  circuits: List[CircuitSpec], eta_c: float,
                  import_room_wh=None) -> List[np.ndarray]:
    """ Plan the charge energy (source-side Wh per slot) of every vehicle.

    dt_s: slot lengths in s; p_n / p_e: grid import / export price per Wh;
    surplus_wh: PV surplus per slot (ft - gt, floored at 0), valued at p_e
    when a vehicle takes it. import_room_wh: grid energy per slot the
    household leaves below grid.p_max_imp (None: no limit); the goals stay
    within it where they can. Returns one array per vehicle, input order.
    """
    st = _State(dt_s, p_n, p_e, surplus_wh, vehicles, circuits, eta_c,
                import_room_wh)
    order = sorted(range(len(vehicles)),
                   key=lambda k: -vehicles[k].c_priority)
    for i in order:
        _plan_demand(st, i)
    # first within the import limit, then (soft) whatever is still missing
    passes = (True, False) if import_room_wh is not None else (False,)
    for respect_import in passes:
        st.respect_import = respect_import
        for i in order:
            _plan_goals(st, i)
    return st.charge
