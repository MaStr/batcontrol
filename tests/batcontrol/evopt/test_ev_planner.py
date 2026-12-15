""" Tests for the vehicle planner """
# pylint: disable=missing-function-docstring,too-many-locals,use-dict-literal
# pylint: disable=too-many-positional-arguments,too-many-arguments
import numpy as np
import pytest

from batcontrol.evopt.ev_planner import (
    CircuitSpec, VehicleSpec, plan_vehicles, soc_trajectory)


def _plan(n, vehicles, circuits=(), dt=900.0, eta=0.9, p_n=0.3e-3,
          p_e=0.1e-3, surplus=None):
    dts = np.full(n, dt) if np.isscalar(dt) else np.asarray(dt, float)
    pn = np.full(n, p_n) if np.isscalar(p_n) else np.asarray(p_n, float)
    pe = np.full(n, p_e) if np.isscalar(p_e) else np.asarray(p_e, float)
    sur = np.zeros(n) if surplus is None else np.asarray(surplus, float)
    return plan_vehicles(dts, pn, pe, sur, list(vehicles), list(circuits), eta)


def _veh(**kw):
    base = dict(s_min=0, s_max=50000, s_initial=0, c_min=0, c_max=3680)
    base.update(kw)
    return VehicleSpec(**base)


def test_obs4_p_demand_clipped_to_slot_capacity():
    dem = np.array([1022.22] * 5 + [355.56])
    veh = _veh(p_demand=dem)
    out = _plan(6, [veh])[0]
    assert out[:5] == pytest.approx([920.0] * 5)
    assert out[5] == pytest.approx(355.56)
    soc = soc_trajectory(veh, out, 0.9)
    assert np.diff(np.concatenate(([0], soc))) == pytest.approx(
        [828.0] * 5 + [320.004])


def test_obs5_stops_at_s_max():
    dem = np.zeros(60)
    dem[41] = 50.11
    dem[50] = 2505.45
    veh = _veh(s_initial=39100, s_max=41400, c_max=11040, p_demand=dem)
    out = _plan(60, [veh], dt=900)[0]
    soc = soc_trajectory(veh, out, 0.9)
    assert out[41] == pytest.approx(50.11)
    assert soc[-1] == pytest.approx(41400)
    assert soc.max() <= 41400 + 1e-6


def test_obs2_staggered_goals_cheapest_slots():
    n = 52
    goal = np.zeros(n)
    goal[49] = 23000
    goal[51] = 41400
    price = np.full(n, 0.3e-3)
    price[10:14] = 0.1e-3     # cheap before first deadline
    price[50] = 0.05e-3       # cheapest, only usable for second goal
    veh = _veh(s_initial=20000, s_max=41400, c_max=11040, s_goal=goal)
    out = _plan(n, [veh], p_n=price)[0]
    soc = soc_trajectory(veh, out, 0.9)
    assert soc[49] >= 23000 - 1e-6
    assert soc[51] == pytest.approx(41400)
    assert out[10:14].sum() > 0
    assert out[50] > 0
    assert out[14:49].sum() == pytest.approx(0)


def test_goal_slot_zero_ignored():
    goal = np.zeros(3)
    goal[0] = 5000
    out = _plan(3, [_veh(s_goal=goal)])[0]
    assert out.sum() == 0


def test_surplus_valued_at_export_price():
    goal = np.zeros(4)
    goal[3] = 1800  # needs 2000 source Wh
    price = np.array([0.1e-3, 0.1e-3, 0.3e-3, 0.3e-3])
    sur = np.array([0, 0, 920, 920])
    veh = _veh(s_goal=goal)
    out = _plan(4, [veh], p_n=price, p_e=0.05e-3, surplus=sur)[0]
    assert out[:2].sum() == pytest.approx(160)  # only the remainder from grid
    assert out[2] == pytest.approx(920)
    assert out[3] == pytest.approx(920)
    assert out.sum() == pytest.approx(2000)


def test_surplus_not_shared_between_vehicles():
    goal = np.zeros(2)
    goal[1] = 900
    a = _veh(s_goal=goal, c_priority=1)
    b = _veh(s_goal=goal)
    price = np.array([0.3e-3, 0.2e-3])
    out = _plan(2, [b, a], dt=1800, p_n=price, p_e=0.0, surplus=[1000, 0])
    # a (higher priority) takes the surplus slot 0, b falls back to slot 1
    assert out[1][0] > out[0][0]
    assert out[0][1] > 0


def test_circuit_caps_sum():
    dem = np.full(4, 3000.0)
    veh = [_veh(p_demand=dem) for _ in range(2)]
    circ = CircuitSpec(p_max=1600, members=(0, 1))
    out = _plan(4, veh, [circ])
    cap = 1600 * 900 / 3600
    for t in range(4):
        assert out[0][t] + out[1][t] <= cap + 1e-6
    assert out[0][0] + out[1][0] == pytest.approx(cap)


def test_priority_planned_first_under_circuit():
    dem = np.full(2, 3000.0)
    lo = _veh(p_demand=dem)
    hi = _veh(p_demand=dem, c_priority=2)
    circ = CircuitSpec(p_max=4000, members=(0, 1))
    out = _plan(2, [lo, hi], [circ])
    assert out[1][0] == pytest.approx(920)
    assert out[0][0] == pytest.approx(80)


def test_c_min_gate():
    dem = np.array([100.0, 0, 0])
    veh = _veh(c_min=1400, p_demand=dem)
    out = _plan(3, [veh])[0]
    assert out[0] == pytest.approx(350)  # raised to c_min*dt


def test_c_min_relaxed_when_room_smaller():
    dem = np.array([100.0])
    veh = _veh(c_min=1400, p_demand=dem, s_initial=49950)
    out = _plan(1, [veh])[0]
    assert out[0] == pytest.approx(50 / 0.9)


def test_c_min_goal_slots_are_zero_or_ge_min():
    goal = np.zeros(6)
    goal[5] = 700
    veh = _veh(c_min=1400, s_goal=goal)
    out = _plan(6, [veh])[0]
    for x in out:
        assert x == pytest.approx(0) or x >= 350 - 1e-6
    assert soc_trajectory(veh, out, 0.9)[5] >= 700


def test_s_cap_limits_soc():
    dem = np.full(4, 920.0)
    cap = np.zeros(4)
    cap[2] = 1500
    veh = _veh(p_demand=dem, s_cap=cap)
    soc = soc_trajectory(veh, _plan(4, [veh])[0], 0.9)
    assert soc[2] <= 1500 + 1e-6


def test_partial_slot_zero():
    dem = np.array([500.0, 500.0])
    veh = _veh(p_demand=dem)
    out = _plan(2, [veh], dt=[300, 900])[0]
    assert out[0] == pytest.approx(3680 * 300 / 3600)
    assert out[1] == pytest.approx(500)


def test_infeasible_goal_is_soft():
    goal = np.zeros(3)
    goal[2] = 40000
    veh = _veh(s_goal=goal)
    out = _plan(3, [veh])[0]
    assert out == pytest.approx([920] * 3)


def test_no_demand_no_goal_no_charge():
    assert _plan(3, [_veh()])[0].sum() == 0


def test_goal_above_s_max_capped():
    goal = np.zeros(5)
    goal[4] = 99999
    veh = _veh(s_max=2000, s_goal=goal)
    soc = soc_trajectory(veh, _plan(5, [veh])[0], 0.9)
    assert soc[-1] == pytest.approx(2000)


def test_demand_then_goal():
    dem = np.array([920.0, 0, 0, 0])
    goal = np.zeros(4)
    goal[3] = 2000
    veh = _veh(p_demand=dem, s_goal=goal)
    out = _plan(4, [veh], p_n=[0.1e-3, 0.5e-3, 0.2e-3, 0.3e-3])[0]
    assert out[0] == pytest.approx(920)
    assert soc_trajectory(veh, out, 0.9)[3] >= 2000 - 1e-6


@pytest.mark.parametrize('seed', range(40))
def test_random_invariants(seed):
    rng = np.random.default_rng(seed)
    n = int(rng.integers(2, 30))
    dt = rng.choice([300.0, 900.0, 1800.0], n)
    nveh = int(rng.integers(1, 4))
    vehs = []
    for _ in range(nveh):
        s_max = float(rng.uniform(5000, 60000))
        kw = dict(s_min=0, s_max=s_max,
                  s_initial=float(rng.uniform(0, s_max * 1.1)),
                  c_min=float(rng.choice([0, 1400])),
                  c_max=float(rng.uniform(1500, 11000)),
                  c_priority=int(rng.integers(0, 3)))
        if rng.random() < .7:
            kw['p_demand'] = rng.uniform(-100, 3000, n) * (rng.random(n) < .5)
        if rng.random() < .7:
            kw['s_goal'] = rng.uniform(0, s_max * 1.2, n) * (rng.random(n) < .3)
        if rng.random() < .5:
            kw['s_cap'] = rng.uniform(0, s_max, n) * (rng.random(n) < .5)
        vehs.append(VehicleSpec(**kw))
    circuits = []
    if nveh > 1 and rng.random() < .7:
        circuits.append(CircuitSpec(float(rng.uniform(2000, 9000)),
                                    tuple(range(nveh))))
    eta = float(rng.uniform(0.7, 1.0))
    sur = rng.uniform(0, 3000, n) * (rng.random(n) < .5)
    out = plan_vehicles(dt, rng.uniform(0, 5e-4, n), rng.uniform(0, 3e-4, n),
                        sur, vehs, circuits, eta)
    for v, ch in zip(vehs, out):
        assert (ch >= -1e-9).all()
        assert (ch <= v.c_max * dt / 3600 + 1e-6).all()
        soc = soc_trajectory(v, ch, eta)
        assert soc.max() <= max(v.s_max, v.s_initial) + 1e-6
        assert (soc >= v.s_initial - 1e-9).all()
    for c in circuits:
        tot = sum(out[m] for m in c.members)
        assert (tot <= c.p_max * dt / 3600 + 1e-6).all()


@pytest.mark.parametrize('eta', [0, 1e-300, -0.5])
def test_efficiency_of_zero_or_below_plans_without_a_division_by_zero(eta):
    # eta_c has no lower bound in the request schema
    goal = np.zeros(8)
    goal[6] = 4000.0
    veh = _veh(s_goal=goal, p_demand=np.full(8, 100.0))
    with np.errstate(all='raise'):
        out = _plan(8, [veh], eta=eta)[0]
    assert np.all(np.isfinite(out))
    assert np.all(out >= 0)
    assert np.all(out <= 3680 * 0.25 + 1e-6)
