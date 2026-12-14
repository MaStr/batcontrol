""" Tests for evopt/simulate.py - rolling simulation with the real logic """
# pylint: disable=missing-function-docstring,too-few-public-methods
import dataclasses
import datetime
import logging
import threading

import numpy as np
import pytest
import pytz

from batcontrol.evopt.context import LogicContext
from batcontrol.evopt.grid import TimeGrid
from batcontrol.evopt.simulate import (
    GridLimits,
    HomeBattery,
    HomeCircuit,
    SimulationInput,
    _allocate,
    lookahead_slots,
    simulate,
    suppress_logic_logging,
    translate_settings,
)
from batcontrol.logic.common import CommonLogic
from batcontrol.logic.logic_interface import InverterControlSettings
from batcontrol.logic.parameters import parse_logic_settings
from batcontrol.modes import (
    MODE_ALLOW_DISCHARGING,
    MODE_AVOID_DISCHARGING,
    MODE_FORCE_CHARGING,
    MODE_LIMIT_BATTERY_CHARGE_RATE,
)

# pylint: disable=protected-access,too-many-arguments

BERLIN = pytz.timezone('Europe/Berlin')
NOW = BERLIN.localize(datetime.datetime(2026, 12, 14, 16, 52, 43))
CHEAP, DEAR = 0.0002, 0.0005   # currency per Wh


@pytest.fixture(autouse=True)
def reset_common_logic():
    """ Keep the CommonLogic singleton from leaking between tests. """
    CommonLogic._instance = None
    yield
    CommonLogic._instance = None


def _context(ignore=True, *, rate=0.0, block=False, peak_shaving=None,
             **battery_control):
    """ ignore: ignore_charge_from_grid (the helper batteries send
    charge_from_grid false). """
    config = {'timezone': 'Europe/Berlin', 'battery_control': battery_control}
    if peak_shaving is not None:
        config['peak_shaving'] = peak_shaving
    return LogicContext.from_settings(
        parse_logic_settings(config), BERLIN, ignore_charge_from_grid=ignore,
        max_grid_charge_rate_w=rate, block_battery_while_charging=block)


def _home(**changes):
    values = {'s_min': 500.0, 's_max': 10000.0, 's_initial': 500.0,
              's_capacity': 10000.0, 'c_max': 4000.0, 'd_max': 4000.0,
              'charge_from_grid': False}
    values.update(changes)
    return HomeBattery(**values)


def _sim(gt, ft, p_n, homes, *, ev=None, limits=GridLimits(), dt=None,
         circuits=(), eta=0.9):
    size = len(gt)
    grid = TimeGrid.build(dt or [900] * size, NOW, BERLIN)
    return SimulationInput(
        grid=grid, gt=np.asarray(gt, float), ft=np.asarray(ft, float),
        p_n=np.asarray(p_n, float), p_e=np.full(size, 0.0001),
        ev_load=np.zeros(size) if ev is None else np.asarray(ev, float),
        homes=tuple(homes), eta_c=eta, eta_d=eta, limits=limits,
        circuits=tuple(circuits))


def _run(sim, context):
    with suppress_logic_logging():
        return simulate(sim, context)


def _night_then_evening(size=16):
    """ Cheap first 4 slots, expensive afterwards, no PV. """
    p_n = [CHEAP] * 4 + [DEAR] * (size - 4)
    return [400.0] * size, [0.0] * size, p_n


def _balance(sim, res):
    lhs = sim.ft + res.grid_import + res.import_overshoot \
        + res.discharge.sum(axis=0)
    rhs = sim.gt + sim.ev_load + res.charge.sum(axis=0) + res.grid_export \
        + res.export_overshoot
    return np.max(np.abs(lhs - rhs))


def _soc_recursion(sim, res):
    start = np.array([h.s_initial for h in sim.homes])
    prev = np.column_stack([start, res.soc[:, :-1]])
    expected = prev + sim.eta_c * res.charge - res.discharge / sim.eta_d
    return np.max(np.abs(expected - res.soc))


class TestTranslate:
    """ InverterControlSettings -> mode exactly as core.py """

    @staticmethod
    def _t(settings, blocked=False, soc=50.0, aadl=0.9, rate=5000.0):
        return translate_settings(
            InverterControlSettings(*settings), discharge_blocked=blocked,
            soc_percent=soc, always_allow_discharge_limit=aadl,
            max_grid_charge_rate_w=rate)

    def test_table(self):
        assert self._t((True, False, 0, -1)) == (MODE_ALLOW_DISCHARGING, 0)
        assert self._t((True, False, 0, 1200)) == \
            (MODE_LIMIT_BATTERY_CHARGE_RATE, 1200)
        assert self._t((True, False, 0, 0)) == \
            (MODE_LIMIT_BATTERY_CHARGE_RATE, 0)
        assert self._t((False, True, 3000, -1)) == (MODE_FORCE_CHARGING, 3000)
        assert self._t((False, True, 7000, -1)) == (MODE_FORCE_CHARGING, 5000)
        assert self._t((False, True, 3000, -1), rate=2500.7) == \
            (MODE_FORCE_CHARGING, 2500)
        assert self._t((False, False, 0, -1)) == (MODE_AVOID_DISCHARGING, 0)

    def test_external_block(self):
        # below the always-allow limit: no discharge, PV limit dropped
        assert self._t((True, False, 0, 800), blocked=True, soc=80) == \
            (MODE_AVOID_DISCHARGING, 0)
        assert self._t((True, False, 0, -1), blocked=True, soc=80) == \
            (MODE_AVOID_DISCHARGING, 0)
        # at / above it the logic's decision stands
        assert self._t((True, False, 0, -1), blocked=True, soc=90) == \
            (MODE_ALLOW_DISCHARGING, 0)
        # a grid charge is not affected by the block
        assert self._t((False, True, 900, -1), blocked=True) == \
            (MODE_FORCE_CHARGING, 900)


class TestAllocate:
    """ Water filling over the batteries """

    def test_proportional_within_caps(self):
        alloc = _allocate(300, np.array([1000.0, 1000.0]),
                          np.array([1.0, 2.0]))
        assert alloc.tolist() == pytest.approx([100, 200])

    def test_cap_overflow_goes_to_the_others(self):
        alloc = _allocate(900, np.array([100.0, 1000.0]),
                          np.array([1.0, 1.0]))
        assert alloc.tolist() == pytest.approx([100, 800])

    def test_base_first_and_scaled_down(self):
        alloc = _allocate(300, np.array([1000.0, 1000.0]),
                          np.array([1.0, 1.0]), base=np.array([250.0, 0]))
        assert alloc.tolist() == pytest.approx([275, 25])
        alloc = _allocate(100, np.array([1000.0, 1000.0]),
                          np.array([1.0, 1.0]), base=np.array([150.0, 50]))
        assert alloc.sum() == pytest.approx(100)
        assert alloc.tolist() == pytest.approx([75, 25])

    def test_zero_weights(self):
        alloc = _allocate(10, np.array([100.0, 100.0]), np.zeros(2))
        assert alloc.tolist() == pytest.approx([5, 5])


class TestLogging:
    """ The logic's INFO lines are dropped in the simulation thread only """

    def test_thread_scoped(self, caplog):
        caplog.set_level(logging.DEBUG)
        log = logging.getLogger('batcontrol.logic.default')
        seen = []

        def other_thread():
            log.info('from the control loop')
            seen.append(True)

        with suppress_logic_logging():
            log.info('from the simulation')
            log.debug('debug from the simulation')
            log.warning('warning from the simulation')
            thread = threading.Thread(target=other_thread)
            thread.start()
            thread.join()
        log.info('after the simulation')
        messages = [r.getMessage() for r in caplog.records]
        assert 'from the simulation' not in messages
        assert 'debug from the simulation' not in messages
        assert 'warning from the simulation' in messages
        assert 'from the control loop' in messages
        assert 'after the simulation' in messages
        assert seen

    def test_nested(self, caplog):
        caplog.set_level(logging.INFO)
        log = logging.getLogger('batcontrol.logic.common')
        with suppress_logic_logging():
            with suppress_logic_logging():
                pass
            log.info('still suppressed')
        assert 'still suppressed' not in caplog.text

    def test_simulation_logs_nothing_from_the_logic(self, caplog):
        caplog.set_level(logging.DEBUG)
        gt, ft, p_n = _night_then_evening()
        _run(_sim(gt, ft, p_n, [_home()]), _context())
        assert not [r for r in caplog.records
                    if r.name.startswith('batcontrol.logic')]


class TestWithoutBattery:
    """ Grid flows only """

    def test_flows(self):
        sim = _sim([100, 100, 100], [0, 300, 100], [CHEAP] * 3, [],
                   ev=[50, 0, 0])
        res = _run(sim, _context())
        assert res.grid_import.tolist() == [150, 0, 0]
        assert res.grid_export.tolist() == [0, 200, 0]
        assert res.calls == 0
        assert res.modes == [None] * 3

    def test_limits(self):
        sim = _sim([2000, 0], [0, 2000], [CHEAP] * 2, [],
                   limits=GridLimits(p_max_imp=4000, p_max_exp=2000))
        res = _run(sim, _context())
        assert res.grid_import.tolist() == [1000, 0]
        assert res.import_overshoot.tolist() == [1000, 0]
        assert res.grid_export.tolist() == [0, 500]
        assert res.export_overshoot.tolist() == [0, 1500]
        assert _balance(sim, res) < 1e-9


class TestGridCharging:
    """ Night charge for the expensive evening """

    def test_ignore_charge_from_grid_charges_from_the_grid(self):
        gt, ft, p_n = _night_then_evening()
        sim = _sim(gt, ft, p_n, [_home()])
        res = _run(sim, _context())
        assert res.modes[0] == MODE_FORCE_CHARGING
        assert res.charge[0, :4].sum() > 1000
        assert res.grid_import[0] > 400
        assert res.discharge[0, 4:].sum() > 1000
        assert _balance(sim, res) < 1e-9
        assert _soc_recursion(sim, res) < 1e-9

    def test_without_charge_from_grid_holds(self):
        gt, ft, p_n = _night_then_evening()
        sim = _sim(gt, ft, p_n, [_home()])
        res = _run(sim, _context(ignore=False))
        assert res.modes[0] == MODE_FORCE_CHARGING   # the logic asks
        assert res.charge.sum() == 0                 # the physics holds
        assert res.grid_import[:4].tolist() == [400] * 4

    def test_with_charge_from_grid(self):
        gt, ft, p_n = _night_then_evening()
        sim = _sim(gt, ft, p_n, [_home(charge_from_grid=True)])
        res = _run(sim, _context(ignore=False))
        assert res.charge[0, :4].sum() > 1000

    def test_known_inverter_rate_caps_the_grid_charge(self):
        gt, ft, p_n = _night_then_evening()
        sim = _sim(gt, ft, p_n, [_home(s_initial=500)])
        res = _run(sim, _context(rate=1000))
        assert res.charge.max() <= 250 + 1e-9
        assert res.charge[0, 0] == pytest.approx(250)

    def test_import_limit_cuts_the_grid_charge(self):
        gt, ft, p_n = _night_then_evening()
        sim = _sim(gt, ft, p_n, [_home()],
                   limits=GridLimits(p_max_imp=2400))
        res = _run(sim, _context())
        assert res.grid_import.max() <= 600 + 1e-9
        assert res.charge[0, 0] == pytest.approx(200)
        assert res.import_overshoot.sum() == 0
        assert _balance(sim, res) < 1e-9


class TestPhysics:
    """ Slot physics of the modes """

    def test_battery_never_discharges_into_the_grid(self):
        size = 8
        sim = _sim([300] * size, [0] * size, [DEAR] * size,
                   [_home(s_initial=9000)])
        res = _run(sim, _context())
        assert res.discharge[0].tolist() == pytest.approx([300] * size)
        assert res.grid_export.sum() == 0
        assert res.grid_import.sum() == 0

    def test_pv_surplus_charges_first(self):
        sim = _sim([100] * 4, [600] * 4, [CHEAP] * 4, [_home()])
        res = _run(sim, _context())
        assert res.charge[0].tolist() == pytest.approx([500] * 4)
        assert res.grid_export.sum() == 0

    def test_discharge_stops_at_s_min(self):
        sim = _sim([1000] * 4, [0] * 4, [DEAR] * 4,
                   [_home(s_initial=1400, d_max=10000)])
        res = _run(sim, _context(always_allow_discharge_limit=0.0))
        assert res.soc[0].min() == pytest.approx(500)
        assert res.discharge[0, 0] == pytest.approx(900 * 0.9)

    def test_s_initial_outside_bounds(self):
        above = _home(s_initial=10500, s_capacity=11000)
        below = _home(s_initial=200, s_min=500, s_capacity=11000)
        sim = _sim([300] * 4, [600] * 4, [CHEAP] * 4, [above, below])
        res = _run(sim, _context())
        assert res.charge[0].sum() == 0          # already above s_max
        assert res.soc[0].max() <= 10500
        assert res.soc[1].min() >= 200
        assert _balance(sim, res) < 1e-9
        assert _soc_recursion(sim, res) < 1e-9

    def test_export_limit_is_absorbed_then_curtailed(self):
        home = _home(c_max=4000)
        sim = _sim([0] * 2, [1500] * 2, [CHEAP] * 2, [home],
                   limits=GridLimits(p_max_exp=2000))
        res = _run(sim, _context(peak_shaving={
            'enabled': True, 'allow_full_battery_after': 23,
            'price_active': False}))
        # whatever the logic limits, the battery takes what the grid cannot
        assert res.grid_export.max() <= 500 + 1e-9
        assert res.charge[0, 0] >= 1000 - 1e-9
        assert _balance(sim, res) < 1e-9

        full = _home(s_initial=10000)
        sim = _sim([0] * 2, [1500] * 2, [CHEAP] * 2, [full],
                   limits=GridLimits(p_max_exp=2000))
        res = _run(sim, _context())
        assert res.export_overshoot.tolist() == pytest.approx([1000, 1000])
        assert res.grid_export.tolist() == pytest.approx([500, 500])

    def test_import_limit_discharges_the_battery(self):
        sim = _sim([2000] * 2, [0] * 2, [CHEAP] * 2,
                   [_home(s_initial=9000)],
                   limits=GridLimits(p_max_imp=4000))
        res = _run(sim, _context(always_allow_discharge_limit=1.0))
        assert res.grid_import.max() <= 1000 + 1e-9
        assert res.import_overshoot.sum() == 0
        assert _balance(sim, res) < 1e-9

    def test_irregular_slots(self):
        dt = [300, 900, 1800, 2700]
        sim = _sim([100, 300, 600, 900], [0, 0, 0, 0],
                   [DEAR] * 4, [_home(s_initial=5000)], dt=dt)
        assert sim.grid.size == 1 + 1 + 2 + 3
        sim = dataclasses.replace(
            sim, gt=sim.grid.split_energy([100, 300, 600, 900]),
            ft=np.zeros(7), p_n=np.full(7, DEAR), p_e=np.full(7, 0.0001),
            ev_load=np.zeros(7))
        res = _run(sim, _context(always_allow_discharge_limit=0.0))
        assert res.discharge[0].sum() == pytest.approx(1900)
        assert _balance(sim, res) < 1e-9


class TestVehicleInteraction:
    """ Planned vehicle load and evcc's battery block """

    def test_block_keeps_the_battery_from_feeding_the_vehicle(self):
        home = _home(s_initial=5000)
        sim = _sim([300] * 4, [0] * 4, [DEAR] * 4, [home],
                   ev=[0, 2000, 2000, 0])
        res = _run(sim, _context(block=True))
        assert res.modes[1] == MODE_AVOID_DISCHARGING
        assert res.discharge[0, 1:3].sum() == 0
        assert res.discharge[0, 0] == pytest.approx(300)
        assert res.grid_import[1] == pytest.approx(2300)

    def test_above_the_always_allow_limit_the_house_is_still_served(self):
        home = _home(s_initial=9500)
        sim = _sim([300] * 2, [0] * 2, [DEAR] * 2, [home], ev=[2000, 2000])
        res = _run(sim, _context(block=True, always_allow_discharge_limit=0.9))
        assert res.modes[0] == MODE_ALLOW_DISCHARGING
        assert res.discharge[0, 0] == pytest.approx(300)
        assert res.grid_import[0] == pytest.approx(2000)

    def test_without_block_the_battery_feeds_the_vehicle(self):
        home = _home(s_initial=9500)
        sim = _sim([300] * 2, [0] * 2, [DEAR] * 2, [home], ev=[500, 500])
        res = _run(sim, _context(block=False,
                                 always_allow_discharge_limit=0.9))
        assert res.discharge[0, 0] == pytest.approx(800)

    def test_peak_shaving_off_while_a_vehicle_charges(self):
        """ The evcc guard of the control loop, per slot. """
        size = 8
        peak = {'enabled': True, 'allow_full_battery_after': 23,
                'price_active': False}
        sim = _sim([100] * size, [1500] * size, [CHEAP] * size,
                   [_home(s_initial=2000)])
        res = _run(sim, _context(peak_shaving=peak))
        assert res.modes[0] == MODE_LIMIT_BATTERY_CHARGE_RATE
        ev = [0, 300] + [0] * (size - 2)
        sim = dataclasses.replace(sim, ev_load=np.array(ev, float))
        res = _run(sim, _context(peak_shaving=peak))
        assert res.modes[0] == MODE_LIMIT_BATTERY_CHARGE_RATE
        assert res.modes[1] == MODE_ALLOW_DISCHARGING
        assert res.settings[1].limit_battery_charge_rate == -1


class TestSoftTargets:
    """ p_demand, s_goal and s_cap on a home battery """

    def test_p_demand_forces_a_charge(self):
        size = 4
        demand = np.array([0, 800, 800, 0], float)
        sim = _sim([300] * size, [0] * size, [DEAR] * size,
                   [_home(s_initial=5000, p_demand=demand,
                          charge_from_grid=True)])
        res = _run(sim, _context(ignore=False))
        assert res.charge[0].tolist() == pytest.approx([0, 800, 800, 0])
        assert res.discharge[0, 1:3].sum() == 0

    def test_s_goal_is_reached_in_time(self):
        size = 12
        goal = np.zeros(size)
        goal[10] = 6000
        sim = _sim([300] * size, [0] * size, [DEAR] * size,
                   [_home(s_initial=5000, s_goal=goal, c_max=2000,
                          charge_from_grid=True)])
        res = _run(sim, _context(ignore=False,
                                 always_allow_discharge_limit=0.0))
        assert res.soc[0, 10] >= 6000 - 1e-6
        # the battery still serves the house before it must charge
        assert res.discharge[0, 0] > 0
        assert _soc_recursion(sim, res) < 1e-9

    def test_s_goal_is_soft(self):
        size = 4
        goal = np.array([0, 0, 0, 9000], float)
        sim = _sim([300] * size, [0] * size, [DEAR] * size,
                   [_home(s_initial=1000, s_goal=goal)])
        res = _run(sim, _context(ignore=False))
        assert res.charge.sum() == 0          # no grid, no PV: missed
        assert res.soc[0, 3] == pytest.approx(1000)

    def test_s_cap_limits_the_soc(self):
        size = 4
        cap = np.array([0, 2000, 0, 0], float)
        sim = _sim([0] * size, [1000] * size, [CHEAP] * size,
                   [_home(s_initial=1000, s_cap=cap)])
        res = _run(sim, _context())
        assert res.soc[0, 1] <= 2000 + 1e-9
        assert res.soc[0, 3] > 2000

    def test_circuit_headroom_limits_home_charging(self):
        size = 2
        sim = _sim([0] * size, [1000] * size, [CHEAP] * size, [_home()],
                   circuits=[HomeCircuit((0,), np.array([300.0, 0.0]))])
        res = _run(sim, _context())
        assert res.charge[0].tolist() == pytest.approx([300, 0])
        assert res.grid_export.tolist() == pytest.approx([700, 1000])


class TestSeveralHomeBatteries:
    """ Aggregate for the logic, own bounds in the physics """

    def test_split_respects_each_battery(self):
        small = _home(s_min=100, s_max=1000, s_initial=900, s_capacity=1000,
                      c_max=1000, d_max=1000)
        big = _home(s_min=500, s_max=9000, s_initial=1000, s_capacity=10000,
                    c_max=4000, d_max=4000)
        size = 8
        sim = _sim([0] * size, [2000] * size, [CHEAP] * size, [small, big])
        res = _run(sim, _context())
        assert res.soc[0].max() <= 1000 + 1e-9
        assert res.soc[1].max() <= 9000 + 1e-9
        assert res.charge[1, 0] > res.charge[0, 0]
        assert res.charge[:, 0].sum() == pytest.approx(1000 + 100 / 0.9)
        assert _balance(sim, res) < 1e-9
        assert _soc_recursion(sim, res) < 1e-9

    def test_discharge_split(self):
        one = _home(s_initial=5000)
        two = _home(s_initial=600)
        sim = _sim([1000] * 4, [0] * 4, [DEAR] * 4, [one, two])
        res = _run(sim, _context(always_allow_discharge_limit=0.0))
        assert res.soc[1].min() >= 500 - 1e-9
        assert res.discharge[:, 0].sum() == pytest.approx(1000)


class TestLookahead:
    """ max_forecast_hours caps what each logic call sees """

    def test_values(self):
        context = _context()
        assert lookahead_slots(context, 300) == 300
        capped = dataclasses.replace(context, max_forecast_hours=24)
        assert lookahead_slots(capped, 300) == 96
        assert lookahead_slots(capped, 50) == 50
        tiny = dataclasses.replace(context, max_forecast_hours=0.01)
        assert lookahead_slots(tiny, 50) == 1


class TestPvChargeLimit:
    """ Mode 8 passes the logic's PV charge limit through: the optimizer
    has no inverter-specific PV charge rate limits. """

    @staticmethod
    def _t(limit):
        return translate_settings(
            InverterControlSettings(True, False, 0, limit),
            discharge_blocked=False, soc_percent=50.0,
            always_allow_discharge_limit=0.9, max_grid_charge_rate_w=5000)

    @pytest.mark.parametrize('limit, expected', [
        (600, 600), (5000, 5000),
        (0, 0),          # 0 stays 0 (no PV charging)
        (-1, None),      # no limit: allow discharging
    ])
    def test_limit(self, limit, expected):
        mode, value = self._t(limit)
        if expected is None:
            assert mode == MODE_ALLOW_DISCHARGING
        else:
            assert mode == MODE_LIMIT_BATTERY_CHARGE_RATE
            assert value == expected
