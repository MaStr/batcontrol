""" Tests for evopt/solver.py - request in, schedule out """
# pylint: disable=missing-function-docstring,too-few-public-methods
import copy
import dataclasses
import datetime
import json
import logging
import pathlib
import threading
import time

import numpy as np
import pytest
import pytz

from batcontrol.evopt.context import LogicContext, make_isolated_logic
from batcontrol.evopt.models import OptimizationInput
from batcontrol.evopt.solver import is_home_battery, solve, solve_with_details
from batcontrol.logic.common import CommonLogic
from batcontrol.logic.logic_interface import CalculationInput
from batcontrol.logic.parameters import parse_logic_settings
from batcontrol.modes import MODE_FORCE_CHARGING

# pylint: disable=protected-access,redefined-outer-name,too-many-locals

BERLIN = pytz.timezone('Europe/Berlin')
# slot 0 of the evcc fixtures is 437 s and ends at 17:00 local time
NOW = BERLIN.localize(datetime.datetime(2026, 12, 14, 16, 52, 43))
FIXTURES = pathlib.Path(__file__).parent / 'fixtures'
UPSTREAM = sorted((FIXTURES / 'upstream').glob('*.json'))
EVCC = sorted((FIXTURES / 'evcc').glob('*.json'))
TOL = 1e-6


@pytest.fixture(autouse=True)
def reset_common_logic():
    """ Keep the CommonLogic singleton from leaking between tests. """
    CommonLogic._instance = None
    yield
    CommonLogic._instance = None


def _config(**battery_control):
    return {'timezone': 'Europe/Berlin', 'battery_control': battery_control}


def overriding(**battery_control):
    """ Context with ignore_charge_from_grid: grid charging is planned
    although the evcc fixtures send charge_from_grid false. """
    return LogicContext.from_settings(
        parse_logic_settings(_config(**battery_control)), BERLIN,
        ignore_charge_from_grid=True)


def plain(**battery_control):
    """ Context with every optimizer key at its LogicContext default. """
    return LogicContext.from_settings(
        parse_logic_settings(_config(**battery_control)), BERLIN)


def load(path):
    """ Request body of a fixture (upstream cases wrap it). """
    body = json.loads(pathlib.Path(path).read_text(encoding='utf-8'))
    return body.get('request', body)


def request(body):
    """ Validated request model. """
    return OptimizationInput.model_validate(body)


def check_invariants(req: OptimizationInput, res):  # pylint: disable=too-many-statements
    """ Physics and shape of a response, see the module docstring of
    evopt.simulate. Returns the per-slot balance error. """
    series = req.time_series
    size = len(series.dt)
    dt_h = np.asarray(series.dt) / 3600
    assert res.status == 'Feasible'
    assert len(res.batteries) == len(req.batteries)
    for key in ('grid_import', 'grid_export', 'flow_direction'):
        assert len(getattr(res, key)) == size, key
    eta_c, eta_d = req.eta_c, req.eta_d
    charge_sum = np.zeros(size)
    discharge_sum = np.zeros(size)
    for bat, out in zip(req.batteries, res.batteries):
        c = np.asarray(out.charging_power)
        d = np.asarray(out.discharging_power)
        s = np.asarray(out.state_of_charge)
        assert len(c) == len(d) == len(s) == size
        assert c.min() >= 0 and d.min() >= 0
        assert np.all(c <= bat.c_max * dt_h + TOL)
        prev = np.concatenate(([bat.s_initial], s[:-1]))
        assert np.max(np.abs(prev + eta_c * c - d / eta_d - s)) < TOL
        # hard bounds, and never pushed outside the soft ones
        assert s.min() >= -TOL
        assert s.max() <= max(bat.s_capacity, bat.s_initial) + TOL
        assert s.max() <= max(bat.s_max, bat.s_initial) + TOL
        if is_home_battery(bat):
            assert s.min() >= min(bat.s_min, bat.s_initial) - TOL
            assert np.all(d <= bat.d_max * dt_h + TOL)
        else:
            assert np.all(d == 0)
            assert np.all(np.diff(np.concatenate(([bat.s_initial], s)))
                          >= -TOL)
        charge_sum += c
        discharge_sum += d
    for circuit in req.circuits:
        total = sum(np.asarray(res.batteries[i].charging_power)
                    for i in circuit.batteries)
        assert np.all(total <= circuit.p_max * dt_h + TOL)

    grid = req.grid
    imp = np.asarray(res.grid_import)
    exp = np.asarray(res.grid_export)
    demand_rate = grid.p_max_imp is not None and grid.prc_p_exc_imp is not None
    imp_over = np.asarray(res.grid_import_overshoot or np.zeros(size))
    exp_over = np.asarray(res.grid_export_overshoot or np.zeros(size))
    assert (res.grid_import_overshoot == []) == (grid.p_max_imp is None)
    assert (res.grid_export_overshoot == []) == (grid.p_max_exp is None)
    assert imp.min() >= 0 and exp.min() >= 0
    assert np.all(np.minimum(imp, exp) == 0)
    assert res.flow_direction == [1 if e > 0 else 0 for e in exp]
    assert all(isinstance(f, int) for f in res.flow_direction)
    if grid.p_max_exp is not None:
        assert np.all(exp <= grid.p_max_exp * dt_h + TOL)
    assert res.limit_violations.grid_export_limit_hit == bool(
        grid.p_max_exp is not None and exp_over.max() > 0)
    assert res.limit_violations.grid_import_limit_exceeded == bool(
        grid.p_max_imp is not None and imp_over.max() > 0)

    total_import = imp if demand_rate else imp + imp_over
    lhs = np.asarray(series.ft) + total_import + discharge_sum
    rhs = np.asarray(series.gt) + charge_sum + exp + exp_over
    error = np.max(np.abs(lhs - rhs))
    assert error < TOL

    # objective as upstream: money plus the change of the stored value
    objective = -np.sum(total_import * np.asarray(series.p_N)) \
        + np.sum(exp * np.asarray(series.p_E))
    for bat, out in zip(req.batteries, res.batteries):
        objective += (out.state_of_charge[-1] - bat.s_initial) * bat.p_a
    if demand_rate:
        objective -= grid.prc_p_exc_imp * float(
            np.max(imp_over * 3600 / np.asarray(series.dt)))
    assert res.objective_value == pytest.approx(objective, abs=1e-9)
    return error


class TestFixtures:
    """ Every fixture solves and keeps the physics """

    @pytest.mark.parametrize('path', UPSTREAM + EVCC, ids=lambda p: p.stem)
    @pytest.mark.parametrize('mode', ['overriding', 'plain'])
    def test_invariants(self, path, mode):
        req = request(load(path))
        context = overriding() if mode == 'overriding' else plain()
        res = solve(req, context, NOW)
        check_invariants(req, res)
        assert CommonLogic._instance is None

    def test_fixtures_present(self):
        assert len(UPSTREAM) == 22
        assert len(EVCC) == 6

    def test_response_serializes_like_upstream(self):
        req = request(load(FIXTURES / 'evcc' / 'obs3_home_battery.json'))
        body = json.loads(solve(req, overriding(), NOW).model_dump_json())
        assert list(body) == [
            'status', 'objective_value', 'limit_violations', 'batteries',
            'grid_import', 'grid_export', 'flow_direction',
            'grid_import_overshoot', 'grid_export_overshoot']
        assert body['limit_violations'] == {
            'grid_import_limit_exceeded': False,
            'grid_export_limit_hit': False}
        assert set(body['flow_direction']) <= {0, 1}


class TestObservations:
    """ The evcc observations of the plan """

    @staticmethod
    def _hours(req):
        """ Local hour at the start of every request slot. """
        stamps = []
        start = NOW
        for step in req.time_series.dt:
            stamps.append(start.astimezone(BERLIN).hour)
            start = start + datetime.timedelta(seconds=step)
        return np.array(stamps)

    def test_obs3_override_charges_at_night_and_discharges_in_the_evening(self):
        req = request(load(FIXTURES / 'evcc' / 'obs3_home_battery.json'))
        res = solve(req, overriding(), NOW)
        series = req.time_series
        bat = res.batteries[0]
        charge = np.asarray(bat.charging_power)
        surplus = np.maximum(np.asarray(series.ft) - series.gt, 0)
        grid_charge = charge - np.minimum(charge, surplus)
        hours = self._hours(req)
        night = hours < 7
        evening = (hours >= 17) & (hours < 23)
        assert grid_charge[night].sum() > 3000
        assert grid_charge[~night].sum() < 1e-6
        cheapest = set(np.argsort(series.p_N)[:5].tolist())
        assert set(np.flatnonzero(grid_charge > 1).tolist()) <= cheapest
        discharge = np.asarray(bat.discharging_power)
        assert discharge[evening].sum() > 2000
        # better than the upstream plan, which may not grid charge
        assert res.objective_value > -8.1645

    def test_obs3_without_override_does_not_grid_charge(self):
        req = request(load(FIXTURES / 'evcc' / 'obs3_home_battery.json'))
        res = solve(req, plain(), NOW)
        series = req.time_series
        charge = np.asarray(res.batteries[0].charging_power)
        surplus = np.maximum(np.asarray(series.ft) - series.gt, 0)
        assert np.all(charge <= surplus + TOL)
        imp = np.asarray(res.grid_import)
        assert np.all(imp <= np.maximum(
            np.asarray(series.gt) - series.ft, 0) + TOL)

    def test_obs4_vehicle_schedule(self):
        req = request(load(FIXTURES / 'evcc' / 'obs4_vehicle_and_home.json'))
        res = solve(req, overriding(), NOW)
        vehicle = res.batteries[0]
        charge = np.asarray(vehicle.charging_power)
        expected = np.zeros(len(charge))
        expected[[41, 43, 46, 50]] = 920.0
        expected[55] = 355.56
        assert charge == pytest.approx(expected)
        assert vehicle.state_of_charge[41] == pytest.approx(828)
        assert vehicle.state_of_charge[-1] == pytest.approx(
            0.9 * expected.sum())
        assert res.grid_import[41] >= 920 + req.time_series.gt[41] \
            - req.time_series.ft[41] - TOL
        upstream = json.loads(
            (FIXTURES / 'upstream_responses'
             / 'evcc_obs4_vehicle_and_home.json').read_text())
        assert charge == pytest.approx(
            upstream['batteries'][0]['charging_power'], abs=1e-3)

    def test_obs5_vehicle_schedule(self):
        req = request(load(FIXTURES / 'evcc'
                           / 'obs5_vehicle_capacity_and_home.json'))
        res = solve(req, overriding(), NOW)
        vehicle = res.batteries[0]
        charge = np.asarray(vehicle.charging_power)
        assert set(np.flatnonzero(charge > 0).tolist()) == {41, 50}
        assert charge.sum() == pytest.approx(2555.56, abs=0.01)
        assert vehicle.state_of_charge[-1] == pytest.approx(41400, abs=0.01)
        assert vehicle.state_of_charge[50] == pytest.approx(41400, abs=0.01)

    def test_vehicles_without_home_battery(self):
        body = load(FIXTURES / 'evcc' / 'obs4_vehicle_and_home.json')
        body['batteries'] = body['batteries'][:1]
        req = request(body)
        res, details = solve_with_details(req, overriding(), NOW)
        assert details.calls == 0
        check_invariants(req, res)
        assert res.batteries[0].charging_power[41] == pytest.approx(920)


class TestSlotZero:
    """ Slot 0 is exactly what the logic decides for the same input """

    @staticmethod
    def _direct(req, context):
        """ Call the logic like the control loop, without the solver. """
        bat = req.batteries[0]
        series = req.time_series
        params = dataclasses.replace(
            context.calculation_parameters, max_capacity=bat.s_max,
            gross_capacity=bat.s_capacity, max_grid_charge_rate=bat.c_max)
        logic = make_isolated_logic(context, params)
        calc_input = CalculationInput(
            production=np.asarray(series.ft, float),
            consumption=np.asarray(series.gt, float),
            prices=np.round(np.asarray(series.p_N) * 1000, 4),
            stored_energy=bat.s_initial,
            stored_usable_energy=max(bat.s_initial - bat.s_min, 0),
            free_capacity=bat.s_max - bat.s_initial)
        logic.calculate(calc_input, NOW)
        return logic.get_inverter_control_settings()

    def test_obs3(self):
        req = request(load(FIXTURES / 'evcc' / 'obs3_home_battery.json'))
        context = overriding()
        _, details = solve_with_details(req, context, NOW)
        assert details.settings[0] == self._direct(req, context)

    def test_grid_charge_now(self):
        size = 40
        body = {
            'batteries': [{
                's_min': 500, 's_max': 9000, 's_capacity': 10000,
                's_initial': 600, 'c_min': 0, 'c_max': 5000, 'd_max': 5000,
                'p_a': 0.0002}],
            'time_series': {
                'dt': [437] + [900] * (size - 1),
                'gt': [150] + [400] * (size - 1), 'ft': [0] * size,
                'p_N': [0.0002] * 4 + [0.0005] * (size - 4),
                'p_E': [0.0001] * size},
            'eta_c': 0.9, 'eta_d': 0.9}
        req = request(body)
        context = overriding(min_price_difference=0.02)
        res, details = solve_with_details(req, context, NOW)
        direct = self._direct(req, context)
        assert direct.charge_from_grid
        assert details.settings[0] == direct
        assert details.modes[0] == MODE_FORCE_CHARGING
        expected = min(direct.charge_rate, 5000) * 437 / 3600
        assert res.batteries[0].charging_power[0] == pytest.approx(expected)


class TestRequestShapes:
    """ Edge cases of the request """

    BASE = {
        'batteries': [{
            's_min': 1000, 's_max': 9000, 's_capacity': 10000,
            's_initial': 5000, 'c_min': 0, 'c_max': 4000, 'd_max': 4000,
            'p_a': 0.0002}],
        'time_series': {
            'dt': [300, 900, 3600, 2700, 1000],
            'gt': [100, 300, 1200, 900, 300], 'ft': [0, 600, 2400, 100, 0],
            'p_N': [0.0003, 0.0003, 0.0002, 0.0004, 0.0005],
            'p_E': [0.0001] * 5},
        'eta_c': 0.9, 'eta_d': 0.9}

    def _body(self, **changes):
        body = copy.deepcopy(self.BASE)
        body.update(changes)
        return body

    @pytest.mark.parametrize('context', [overriding, plain])
    def test_irregular_dt(self, context):
        req = request(self._body())
        res, details = solve_with_details(req, context(), NOW)
        check_invariants(req, res)
        assert details.calls == 1 + 1 + 4 + 3 + 1

    def test_no_batteries(self):
        req = request(self._body(batteries=[]))
        res = solve(req, overriding(), NOW)
        check_invariants(req, res)
        assert res.batteries == []
        assert res.grid_import == [100, 0, 0, 800, 300]
        assert res.grid_export == [0, 300, 1200, 0, 0]
        assert res.flow_direction == [0, 1, 1, 0, 0]

    @pytest.mark.parametrize('s_initial', [9800, 200])
    def test_s_initial_outside_bounds(self, s_initial):
        body = self._body()
        body['batteries'][0]['s_initial'] = s_initial
        req = request(body)
        check_invariants(req, solve(req, overriding(), NOW))
        check_invariants(req, solve(req, plain(), NOW))

    def test_several_home_batteries_and_a_vehicle(self):
        body = self._body()
        body['batteries'] = [
            {'s_min': 0, 's_max': 20000, 's_initial': 5000, 'c_min': 1400,
             'c_max': 11000, 'd_max': 0, 'p_a': 0.0002,
             'charge_from_grid': True,
             'p_demand': [0, 0, 4000, 0, 0]},
            body['batteries'][0],
            {'s_min': 0, 's_max': 3000, 's_capacity': 3000,
             's_initial': 2900, 'c_min': 0, 'c_max': 1000, 'd_max': 1000,
             'p_a': 0.0002}]
        body['circuits'] = [{'p_max': 11000, 'batteries': [0, 2]}]
        req = request(body)
        res = solve(req, overriding(), NOW)
        check_invariants(req, res)
        assert res.batteries[0].charging_power[2] == pytest.approx(4000)

    def test_home_battery_soft_targets(self):
        body = self._body()
        body['batteries'][0].update({
            'charge_from_grid': True,
            'p_demand': [0, 0, 0, 0, 250],
            's_goal': [9000, 0, 0, 8000, 0],
            's_cap': [0, 0, 6000, 0, 0]})
        req = request(body)
        res = solve(req, plain(), NOW)
        check_invariants(req, res)
        soc = res.batteries[0].state_of_charge
        assert soc[2] <= 6000 + TOL
        assert soc[3] >= 8000 - TOL
        assert res.batteries[0].charging_power[4] >= 250 - TOL

    def test_grid_limits(self):
        body = self._body(grid={'p_max_imp': 1000, 'p_max_exp': 500})
        body['batteries'][0]['s_initial'] = 1000
        body['batteries'][0]['s_max'] = 1500
        req = request(body)
        res = solve(req, overriding(), NOW)
        check_invariants(req, res)
        assert res.limit_violations.grid_export_limit_hit
        assert res.limit_violations.grid_import_limit_exceeded
        assert max(res.grid_import_overshoot) > 0

    def test_demand_rate(self):
        body = self._body(grid={'p_max_imp': 1000, 'prc_p_exc_imp': 0.01})
        body['batteries'] = []
        req = request(body)
        res = solve(req, overriding(), NOW)
        check_invariants(req, res)
        # the import above the limit stays part of grid_import
        assert res.grid_import[3] == pytest.approx(800)
        assert res.grid_import_overshoot[3] == pytest.approx(50)

    def test_is_home_battery(self):
        req = request(load(FIXTURES / 'evcc' / 'obs4_vehicle_and_home.json'))
        assert [is_home_battery(b) for b in req.batteries] == [False, True]
        body = self._body()
        body['batteries'][0]['s_capacity'] = 0
        assert not is_home_battery(request(body).batteries[0])


class TestIsolation:
    """ The control loop's state stays untouched """

    def test_singleton_untouched(self):
        common = CommonLogic.get_instance(
            charge_rate_multiplier=1.3, always_allow_discharge_limit=0.7,
            max_capacity=5000, min_charge_energy=150)
        common.gross_capacity = 6000
        before = dict(vars(common))
        req = request(load(FIXTURES / 'evcc' / 'obs4_vehicle_and_home.json'))
        solve(req, overriding(), NOW)
        assert CommonLogic._instance is common
        assert vars(common) == before

    def test_no_singleton_is_created(self):
        req = request(load(FIXTURES / 'evcc' / 'obs3_home_battery.json'))
        solve(req, plain(), NOW)
        assert CommonLogic._instance is None

    def test_parallel_threads(self):
        paths = [FIXTURES / 'evcc' / 'obs3_home_battery.json',
                 FIXTURES / 'evcc' / 'obs5_vehicle_capacity_and_home.json']
        contexts = [overriding(always_allow_discharge_limit=0.5),
                    overriding(always_allow_discharge_limit=0.95,
                             min_price_difference=0.01)]
        reqs = [request(load(p)) for p in paths]
        expected = [solve(r, c, NOW).model_dump()
                    for r, c in zip(reqs, contexts)]
        results = {}
        errors = []

        def worker(index, rounds):
            try:
                for _ in range(rounds):
                    out = solve(reqs[index], contexts[index], NOW)
                    if out.model_dump() != expected[index]:
                        results[index] = out.model_dump()
                        return
                results.setdefault(index, 'ok')
            except Exception as exc:  # pylint: disable=broad-exception-caught
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i % 2, 3))
                   for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors
        assert results == {0: 'ok', 1: 'ok'}


class TestLogging:
    """ One summary line per request, nothing from the logic """

    def test_summary_line(self, caplog):
        caplog.set_level(logging.DEBUG)
        req = request(load(FIXTURES / 'evcc' / 'obs3_home_battery.json'))
        solve(req, overriding(), NOW)
        lines = [r for r in caplog.records if r.name.startswith('batcontrol')]
        assert [r.name for r in lines] == ['batcontrol.evopt.solver']
        assert lines[0].levelno == logging.INFO
        assert '142 slots' in lines[0].getMessage()


class TestPerformance:
    """ evcc waits 90 s; the plan asks for 2 s / 10 s """

    @staticmethod
    def _body(size):
        k = np.arange(size)
        hour = (17 + k / 4) % 24
        p_n = 0.0003 + 0.00015 * np.sin((hour - 6) / 24 * 2 * np.pi) ** 2 \
            + 0.00002 * np.cos(k * 1.7)
        ft = np.maximum(0, np.sin((hour - 7) / 10 * np.pi)) * 800 \
            * (hour > 7) * (hour < 17)
        goal = [0.0] * size
        goal[size - 10] = 30000.0
        return {
            'batteries': [
                {'s_min': 500, 's_max': 10000, 's_initial': 600,
                 's_capacity': 10000, 'c_min': 0, 'c_max': 5000,
                 'd_max': 5000, 'p_a': 0.0003},
                {'s_min': 0, 's_max': 40000, 's_initial': 10000,
                 'c_min': 1380, 'c_max': 11000, 'd_max': 0, 'p_a': 0.0003,
                 'charge_from_grid': True, 's_goal': goal}],
            'time_series': {
                'dt': [437] + [900] * (size - 1),
                'gt': (250 + 100 * np.cos(k * 0.3)).tolist(),
                'ft': ft.tolist(), 'p_N': p_n.tolist(),
                'p_E': [0.00008] * size},
            'eta_c': 0.9, 'eta_d': 0.9}

    @pytest.mark.parametrize('size, limit', [(200, 2.0), (600, 10.0)])
    def test_runtime(self, size, limit):
        req = request(self._body(size))
        context = LogicContext.from_settings(
            parse_logic_settings({
                'timezone': 'Europe/Berlin',
                'battery_control': {'always_allow_discharge_limit': 1.0},
                'battery_control_expert': {
                    'soften_price_difference_on_charging': True},
                'peak_shaving': {'enabled': True, 'price_limit': 0.05,
                                 'solar_cap_active': True,
                                 'feed_in_limit_w': 3000}}),
            BERLIN, ignore_charge_from_grid=True, max_grid_charge_rate_w=5000)
        started = time.perf_counter()
        res = solve(req, context, NOW)
        elapsed = time.perf_counter() - started
        check_invariants(req, res)
        assert elapsed < limit


class TestReviewRegressions:
    """ Import limit, short slots, s_cap and planner run time """

    def test_vehicle_goal_stays_within_the_import_limit(self):
        """ a plan within p_max_imp exists, so no overshoot. """
        n_steps = 8
        body = {'batteries': [{
            's_min': 0, 's_max': 30000, 's_initial': 10000, 'c_min': 4140,
            'c_max': 11000, 'd_max': 0, 'p_a': 0.0001,
            'charge_from_grid': True, 's_goal': [0] * 7 + [20000]}],
            'grid': {'p_max_imp': 11000},
            'time_series': {'dt': [900] * n_steps, 'gt': [500] * n_steps,
                            'ft': [0] * n_steps, 'p_N': [0.0003] * n_steps,
                            'p_E': [0.0001] * n_steps},
            'eta_c': 0.9, 'eta_d': 0.9}
        res = solve(request(body), overriding(), NOW)
        assert res.limit_violations.grid_import_limit_exceeded is False
        assert max(res.grid_import_overshoot) == 0
        assert max(res.grid_import) <= 2750 + TOL
        assert res.batteries[0].state_of_charge[-1] == pytest.approx(20000)
        check_invariants(request(body), res)

    def test_vehicle_goal_above_the_import_limit_is_still_met(self):
        """ soft, a goal that needs more is met with an overshoot. """
        n_steps = 4
        body = {'batteries': [{
            's_min': 0, 's_max': 30000, 's_initial': 10000, 'c_min': 0,
            'c_max': 11000, 'd_max': 0, 'p_a': 0.0001,
            'charge_from_grid': True, 's_goal': [0] * 3 + [20000]}],
            'grid': {'p_max_imp': 11000},
            'time_series': {'dt': [900] * n_steps, 'gt': [500] * n_steps,
                            'ft': [0] * n_steps, 'p_N': [0.0003] * n_steps,
                            'p_E': [0.0001] * n_steps},
            'eta_c': 1.0, 'eta_d': 1.0}
        res = solve(request(body), overriding(), NOW)
        assert res.batteries[0].state_of_charge[-1] == pytest.approx(20000)
        assert sum(res.grid_import_overshoot) == pytest.approx(1000)
        assert res.limit_violations.grid_import_limit_exceeded is True

    def test_five_minute_slots_charge_like_fifteen_minute_slots(self):
        """ same energies and timeline, same grid charge. """
        results = {}
        for step in (900, 300):
            factor = 900 // step
            n_steps = 16 * factor
            cheap = 2 * factor
            body = {'batteries': [{
                's_min': 500, 's_max': 10000, 's_initial': 1000,
                's_capacity': 10000, 'c_min': 0, 'c_max': 10000,
                'd_max': 5000, 'p_a': 0.0001, 'charge_from_grid': True}],
                'time_series': {
                    'dt': [step] * n_steps, 'gt': [1500.0 / factor] * n_steps,
                    'ft': [0.0] * n_steps,
                    'p_N': [0.0001] * cheap + [0.0005] * (n_steps - cheap),
                    'p_E': [0.0] * n_steps}}
            res = solve(request(body), overriding(), NOW)
            check_invariants(request(body), res)
            results[step] = (sum(res.batteries[0].charging_power[:cheap]),
                             res.batteries[0].state_of_charge[cheap - 1])
        assert results[300][0] == pytest.approx(results[900][0], rel=0.02)
        assert results[300][1] == pytest.approx(results[900][1], rel=0.02)
        assert results[900][1] > 5000

    def test_home_battery_soc_cap_is_respected_ahead(self):
        """ charging before the capped slot must not overshoot it. """
        n_steps = 8
        body = {'batteries': [{
            's_min': 500, 's_max': 10000, 's_initial': 2000,
            's_capacity': 10000, 'c_min': 0, 'c_max': 5000, 'd_max': 5000,
            'p_a': 0.0001, 's_cap': [0] * 5 + [3000, 0, 0]}],
            'time_series': {'dt': [900] * n_steps, 'gt': [100] * n_steps,
                            'ft': [1000] * n_steps, 'p_N': [0.0003] * n_steps,
                            'p_E': [0.0001] * n_steps},
            'eta_c': 0.95, 'eta_d': 0.95}
        res = solve(request(body), overriding(), NOW)
        soc = res.batteries[0].state_of_charge
        assert max(soc[:6]) <= 3000 + TOL
        assert soc[-1] > 3000   # the cap applies to slot 5 only

    def test_staggered_goals_are_fast(self):
        """ was cubic (n=400 took 22 s). Budget 10 s for 600. """
        n_steps = 600
        goal = [0.0] + [1000.0 + 50.0 * t for t in range(1, n_steps)]
        vehicle = {'s_min': 0, 's_max': 1e6, 's_initial': 0, 'c_min': 0,
                   'c_max': 11000, 'd_max': 0, 'p_a': 0.0, 's_goal': goal,
                   'charge_from_grid': True}
        body = {'batteries': [vehicle, dict(vehicle, c_min=4140)],
                'circuits': [{'p_max': 3000, 'batteries': [0, 1]}],
                'time_series': {
                    'dt': [900] * n_steps, 'gt': [300] * n_steps,
                    'ft': [0] * n_steps,
                    'p_N': [0.0003 - 1e-7 * (t % 37) for t in range(n_steps)],
                    'p_E': [0.0] * n_steps}}
        started = time.perf_counter()
        res = solve(request(body), overriding(), NOW)
        assert time.perf_counter() - started < 10
        # the circuit (750 Wh per slot) bounds what both can reach
        total = np.array(res.batteries[0].state_of_charge) + \
            np.array(res.batteries[1].state_of_charge)
        assert total[-1] <= 750 * n_steps + TOL
        assert res.batteries[0].state_of_charge[10] >= goal[10] - TOL


@pytest.mark.parametrize('eta_c', [0, -0.5])
def test_reported_vehicle_soc_with_efficiency_at_or_below_zero(eta_c):
    # eta_c has no lower bound in the schema; the reported SoC must use the
    # same floor as the planner and never fall while the vehicle charges
    body = load(FIXTURES / 'evcc' / 'obs4_vehicle_and_home.json')
    body['eta_c'] = eta_c
    res = solve(request(body), overriding(), NOW)
    soc = np.asarray(res.batteries[0].state_of_charge)
    assert np.all(np.isfinite(soc))
    assert np.all(np.diff(soc) >= -TOL)
