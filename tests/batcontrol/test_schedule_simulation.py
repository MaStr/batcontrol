"""Schedule preview (F-01): the simulation and its wiring into the core.

The simulation runs the real default logic once per slot. These tests check
the plan it produces (window, energy balance, SoC limits, grid charge) and,
above all, that it stays isolated from the control loop: no write to the
CommonLogic singleton, no decision journal entry, no log output, no
inverter access.
"""
import dataclasses
import datetime
import logging
from types import SimpleNamespace

import numpy as np
import pytest
import pytz

from batcontrol.core import Batcontrol, MODE_ALLOW_DISCHARGING
from batcontrol.inverter.resilient_wrapper import ResilientInverterWrapper
from batcontrol.logic import CalculationParameters, PeakShavingConfig
from batcontrol.logic.common import CommonLogic
from batcontrol.modes import (
    MODE_AVOID_DISCHARGING,
    MODE_FORCE_CHARGING,
    MODE_LIMIT_BATTERY_CHARGE_RATE,
)
from batcontrol.runtime_state import UNKNOWN, BatteryState
from batcontrol.battery_accounting import BatteryAccounting, ReferenceState
from batcontrol.schedule_simulation import (
    OVERRIDE_API_MODE,
    OVERRIDE_GRID_CHARGE_LOCK,
    PLAN_HOURS,
    ScheduleInputs,
    ScheduleSlot,
    _estimate_savings,
    _mode_of,
    simulate,
)
from batcontrol.web.snapshot import ForecastSnapshot

TZ = pytz.timezone('Europe/Berlin')
QUARTER = 900


def local(*args):
    """Epoch seconds of a local Berlin time."""
    return TZ.localize(datetime.datetime(*args)).timestamp()


NOW = local(2026, 12, 3, 14, 20)          # slot 14:15-14:30, 5 min elapsed
SLOT0 = local(2026, 12, 3, 14, 15)
HOUR0 = local(2026, 12, 3, 14, 0)
SLOTS = 30 * 4                            # 30 h of 15-minute slots


def _forecast():
    """Cheap night, expensive evening, PV around noon (Wh per 15 min)."""
    hours = np.array([
        datetime.datetime.fromtimestamp(SLOT0 + i * QUARTER, TZ).hour
        for i in range(SLOTS)])
    prices = np.where((hours >= 1) & (hours < 5), 0.15,
                      np.where((hours >= 17) & (hours < 21), 0.45, 0.30))
    production = np.where((hours >= 9) & (hours < 15), 600.0, 0.0)
    consumption = np.where((hours >= 17) & (hours < 21), 400.0, 120.0)
    return prices, production, consumption


@pytest.fixture(autouse=True)
def common_logic():
    """A fresh CommonLogic singleton per test."""
    CommonLogic._instance = None  # pylint: disable=protected-access
    common = CommonLogic.get_instance(
        charge_rate_multiplier=1.1, always_allow_discharge_limit=0.9,
        max_capacity=10000)
    yield common
    CommonLogic._instance = None  # pylint: disable=protected-access


def make_inputs(stored=2500.0, max_grid_charge_rate=5000, slots=SLOTS,
                run_time=NOW - 120, **params):
    """ScheduleInputs for a 10 kWh battery, MIN 10 %, MAX 100 %."""
    prices, production, consumption = _forecast()
    snapshot = ForecastSnapshot.build(
        run_time=run_time, interval_minutes=15,
        prices=prices[:slots], production=production[:slots],
        consumption=consumption[:slots],
        net_consumption=(consumption - production)[:slots])
    battery = BatteryState(
        soc=stored / 100, max_capacity=10000, stored_energy=stored,
        stored_usable_energy=max(0, stored - 1000), free_capacity=10000 - stored,
        min_soc=10, max_soc=100)
    parameters = CalculationParameters(
        params.pop('max_charging_from_grid_limit', 0.8), 0.05, 0.1, 10000,
        max_grid_charge_rate=max_grid_charge_rate, gross_capacity=10000,
        peak_shaving=params.pop('peak_shaving', PeakShavingConfig(enabled=False)))
    return ScheduleInputs(
        snapshot=snapshot, battery=battery, parameters=parameters,
        logic_config={'battery_control': {'type': 'default'}}, timezone=TZ,
        max_grid_charge_rate=max_grid_charge_rate, min_pv_charge_rate=0,
        max_pv_charge_rate=0, overrides=params.pop('overrides', ()))


# --------------------------------------------------------------------------
# The plan
# --------------------------------------------------------------------------

def test_plan_covers_the_current_hour_plus_24():
    plan = simulate(make_inputs(), NOW)
    assert plan.slots[0].start == SLOT0          # the slot containing now
    assert plan.slots[-1].end == HOUR0 + PLAN_HOURS * 3600
    assert len(plan.slots) == (PLAN_HOURS * 3600 - (SLOT0 - HOUR0)) // QUARTER
    assert plan.computed_at == NOW
    assert plan.horizon_end == SLOT0 + SLOTS * QUARTER


def test_starts_at_the_current_soc_and_is_continuous():
    plan = simulate(make_inputs(stored=2500), NOW)
    assert plan.slots[0].soc_start_percent == 25.0
    for before, after in zip(plan.slots, plan.slots[1:]):
        assert after.soc_start_percent == before.soc_percent


def test_energy_balance_per_slot_and_soc_limits():
    plan = simulate(make_inputs(), NOW)
    for slot in plan.slots:
        moved = (slot.soc_percent - slot.soc_start_percent) * 100   # Wh
        assert slot.battery_energy == pytest.approx(moved, abs=10)
        assert 10.0 <= slot.soc_percent <= 100.0
        surplus = slot.production - slot.consumption
        if slot.mode == MODE_ALLOW_DISCHARGING:
            # takes the surplus or covers the deficit, unless at a limit
            if 10.0 < slot.soc_percent < 100.0:
                assert slot.battery_energy == pytest.approx(surplus)
        elif slot.mode == MODE_AVOID_DISCHARGING:
            assert slot.battery_energy >= 0
        elif slot.mode == MODE_FORCE_CHARGING:
            assert slot.grid_charge_energy > 0
            assert slot.grid_charge_energy <= slot.battery_energy + 1e-6
        if slot.mode != MODE_FORCE_CHARGING:
            assert slot.grid_charge_energy == 0
            assert slot.charge_rate_w is None


def test_charges_from_the_grid_before_the_expensive_evening():
    plan = simulate(make_inputs(stored=2500), NOW)
    charging = [s for s in plan.slots if s.mode == MODE_FORCE_CHARGING]
    evening = local(2026, 12, 3, 17, 0)
    assert any(s.start < evening for s in charging)
    # the evening is then covered from the battery
    assert all(s.mode == MODE_ALLOW_DISCHARGING for s in plan.slots
               if evening <= s.start < evening + 3600)


def test_grid_charge_rate_is_clamped_like_the_core_does():
    plan = simulate(make_inputs(max_grid_charge_rate=2000), NOW)
    rates = [s.charge_rate_w for s in plan.slots if s.mode == MODE_FORCE_CHARGING]
    assert rates and max(rates) <= 2000
    for slot in plan.slots:
        if slot.mode == MODE_FORCE_CHARGING and slot.start >= SLOT0 + QUARTER:
            assert slot.grid_charge_energy <= 2000 / 4 + 1e-6


def test_the_current_slot_counts_only_its_remaining_part():
    plan = simulate(make_inputs(), NOW)
    # 14:20 in 14:15-14:30: 10 of 15 minutes left; 600 Wh PV per slot
    assert plan.slots[0].production == pytest.approx(400)
    assert plan.slots[1].production == pytest.approx(600)


def test_lookahead_shrinks_towards_the_forecast_end():
    plan = simulate(make_inputs(slots=14 * 4), NOW)    # forecast ends 04:15
    assert plan.slots[-1].end == plan.horizon_end
    assert plan.slots[-1].lookahead_hours == 0
    assert plan.slots[0].lookahead_hours == pytest.approx(13.75)


def test_past_quarters_of_the_current_hour_are_kept_as_planned():
    first = simulate(make_inputs(), NOW)
    later = NOW + 30 * 60                                  # 14:50
    second = simulate(make_inputs(run_time=later - 60), later, previous=first)
    assert second.slots[0] is first.slots[0]               # 14:15, as planned
    assert second.slots[1].start == SLOT0 + QUARTER        # 14:30
    assert second.slots[2].start == SLOT0 + 2 * QUARTER    # 14:45, new
    assert second.slots[2] is not first.slots[2]
    # nothing older than the current hour is kept
    next_hour = simulate(make_inputs(run_time=NOW + 3600), NOW + 3600,
                         previous=second)
    assert next_hour.slots[0].start >= HOUR0 + 3600


def test_no_plan_without_battery_values_or_forecast():
    inputs = make_inputs()
    unknown = ScheduleInputs(**{**inputs.__dict__, 'battery': BatteryState()})
    assert simulate(unknown, NOW) is None
    # the forecast has run out
    assert simulate(inputs, inputs.snapshot.base_time + SLOTS * QUARTER) is None


def test_overrides_are_passed_through():
    plan = simulate(make_inputs(overrides=(OVERRIDE_API_MODE,)), NOW)
    assert plan.overrides == (OVERRIDE_API_MODE,)


@pytest.mark.parametrize('settings,expected', [
    (dict(allow_discharge=True, charge_from_grid=False, charge_rate=0,
          limit_battery_charge_rate=-1), (MODE_ALLOW_DISCHARGING, None, None)),
    (dict(allow_discharge=True, charge_from_grid=False, charge_rate=0,
          limit_battery_charge_rate=4000), (MODE_LIMIT_BATTERY_CHARGE_RATE, None, 3000)),
    (dict(allow_discharge=True, charge_from_grid=False, charge_rate=0,
          limit_battery_charge_rate=100), (MODE_LIMIT_BATTERY_CHARGE_RATE, None, 500)),
    (dict(allow_discharge=False, charge_from_grid=True, charge_rate=7000,
          limit_battery_charge_rate=-1), (MODE_FORCE_CHARGING, 5000, None)),
    (dict(allow_discharge=False, charge_from_grid=False, charge_rate=0,
          limit_battery_charge_rate=-1), (MODE_AVOID_DISCHARGING, None, None)),
])
def test_mode_mapping_and_clamps_follow_the_core(settings, expected):
    inputs = SimpleNamespace(max_grid_charge_rate=5000, min_pv_charge_rate=500,
                             max_pv_charge_rate=3000)
    assert _mode_of(SimpleNamespace(**settings), inputs) == expected


# --------------------------------------------------------------------------
# Isolation
# --------------------------------------------------------------------------

def test_does_not_write_the_common_logic_singleton(common_logic):
    common_logic.max_capacity = 12345
    common_logic.gross_capacity = 23456
    simulate(make_inputs(), NOW)
    assert CommonLogic.get_instance() is common_logic
    assert common_logic.max_capacity == 12345
    assert common_logic.gross_capacity == 23456


def test_logs_nothing_from_the_logic_but_leaves_its_logger_working(caplog):
    caplog.set_level(logging.DEBUG, logger='batcontrol')
    simulate(make_inputs(), NOW)
    assert not [r for r in caplog.records if r.name.startswith('batcontrol.logic')]
    # outside the simulation the logic logs as before
    logging.getLogger('batcontrol.logic.default').warning('still here')
    assert [r for r in caplog.records if r.message == 'still here']


# --------------------------------------------------------------------------
# Core wiring
# --------------------------------------------------------------------------

@pytest.fixture
def core(mocker):
    """Batcontrol with mocked providers and inverter, 15-minute resolution."""
    backend = mocker.MagicMock()
    backend.max_pv_charge_rate = 3000
    backend.max_grid_charge_rate = 5000
    backend.min_soc = 10
    backend.max_soc = 100
    backend.get_max_capacity.return_value = 10000
    backend.get_SOC.return_value = 50
    backend.get_stored_energy.return_value = 5000
    backend.get_stored_usable_energy.return_value = 4000
    backend.get_free_capacity.return_value = 5000
    inverter = ResilientInverterWrapper(backend)

    slots = range(40)
    tariff = mocker.MagicMock()
    tariff.get_prices.return_value = {i: 0.20 if i < 8 else 0.40 for i in slots}
    solar = mocker.MagicMock()
    solar.get_forecast.return_value = {i: 0 for i in slots}
    consumption = mocker.MagicMock()
    consumption.get_forecast.return_value = {i: 150 for i in slots}

    core_module = 'batcontrol.core'
    mocker.patch(f'{core_module}.tariff_factory.create_tarif_provider',
                 autospec=True, return_value=tariff)
    mocker.patch(f'{core_module}.inverter_factory.create_inverter',
                 autospec=True, return_value=inverter)
    mocker.patch(f'{core_module}.solar_factory.create_solar_provider',
                 autospec=True, return_value=solar)
    mocker.patch(f'{core_module}.consumption_factory.create_consumption',
                 autospec=True, return_value=consumption)

    config = {
        'timezone': 'Europe/Berlin',
        'time_resolution_minutes': 15,
        'inverter': {'type': 'dummy', 'max_grid_charge_rate': 5000,
                     'max_pv_charge_rate': 3000, 'min_pv_charge_rate': 0},
        'utility': {'type': 'tibber', 'apikey': 'test_token'},
        'pvinstallations': [],
        'consumption_forecast': {'type': 'simple', 'value': 500},
        'battery_control': {'type': 'default',
                            'max_charging_from_grid_limit': 0.8,
                            'min_price_difference': 0.05},
        'mqtt': {'enabled': False},
    }
    CommonLogic._instance = None  # pylint: disable=protected-access
    bc = Batcontrol(config)
    yield bc, backend
    bc.shutdown()


def test_cycle_publishes_inputs_and_the_scheduler_computes_the_plan(core):
    bc, _backend = core
    assert bc.schedule_inputs is None
    bc.refresh_schedule_plan()               # nothing to plan with yet
    assert bc.schedule_plan is None

    bc.run()
    assert bc.schedule_inputs.snapshot is bc.forecast_snapshot
    bc.refresh_schedule_plan()
    plan = bc.schedule_plan
    assert plan is not None and plan.slots
    assert plan.slots[0].soc_start_percent == 50.0


def test_plan_is_recomputed_once_per_quarter_hour(core, mocker):
    bc, _backend = core
    bc.run()
    now = bc.last_run_time
    quarter_start = now - now % QUARTER
    spy = mocker.spy(__import__('batcontrol.core', fromlist=['x']),
                     'simulate_schedule')
    bc.refresh_schedule_plan(now=quarter_start + 10)
    bc.refresh_schedule_plan(now=quarter_start + 600)
    assert spy.call_count == 1
    bc.refresh_schedule_plan(now=quarter_start + QUARTER + 1)
    assert spy.call_count == 2


def test_simulation_leaves_journal_and_inverter_alone(core):
    bc, backend = core
    bc.run()
    latest = bc.decision_journal.latest()
    event = bc.decision_journal.last_status_change()
    calls = list(backend.method_calls)
    bc.refresh_schedule_plan(force=True)
    assert bc.schedule_plan is not None
    assert bc.decision_journal.latest() is latest
    assert bc.decision_journal.last_status_change() is event
    assert list(backend.method_calls) == calls


def test_a_failing_simulation_keeps_the_last_plan(core, mocker, caplog):
    bc, _backend = core
    bc.run()
    bc.refresh_schedule_plan(force=True)
    plan = bc.schedule_plan
    mocker.patch('batcontrol.core.simulate_schedule', side_effect=RuntimeError('boom'))
    with caplog.at_level(logging.WARNING, logger='batcontrol.core'):
        bc.refresh_schedule_plan(force=True)
    assert bc.schedule_plan is plan
    assert 'Schedule preview failed' in caplog.text


def test_preview_ignores_the_grid_charge_lock_and_names_it(core):
    bc, _backend = core
    bc.api_set_grid_charge_lock(True)
    bc.run()
    inputs = bc.schedule_inputs
    assert bc.max_charging_from_grid_limit == 0.0          # the loop is locked
    assert inputs.parameters.max_charging_from_grid_limit == pytest.approx(0.8)
    assert OVERRIDE_GRID_CHARGE_LOCK in inputs.overrides


def test_preview_is_computed_during_an_api_override(core):
    bc, _backend = core
    bc.run()
    bc.api_set_mode(MODE_FORCE_CHARGING)
    bc.run()                         # skips the logic because of the override
    assert OVERRIDE_API_MODE in bc.schedule_inputs.overrides
    bc.refresh_schedule_plan(force=True)
    assert bc.schedule_plan.overrides == (OVERRIDE_API_MODE,)


def test_nothing_to_plan_keeps_the_last_plan(core, mocker):
    """Copilot review #528: a run without anything to plan with (forecast
    run out) must not replace the last plan with None - the API then
    reports it as forecast_expired instead of no_data_yet."""
    bc, _backend = core
    bc.run()
    bc.refresh_schedule_plan(force=True)
    plan = bc.schedule_plan
    assert plan is not None
    mocker.patch('batcontrol.core.simulate_schedule', return_value=None)
    bc.refresh_schedule_plan(force=True)
    assert bc.schedule_plan is plan


def test_scheduler_runs_the_preview_on_the_quarter_hours(core):
    """Four hourly jobs at :00/:15/:30/:45 plus one startup job - not a
    job every minute (log noise)."""
    from batcontrol import scheduler as scheduler_module  # pylint: disable=import-outside-toplevel
    jobs = [job for job in scheduler_module.get_jobs()
            if job.job_func.__name__.startswith('schedule-plan')]
    hourly = sorted(job.at_time.minute for job in jobs if job.unit == 'hours')
    assert hourly == [0, 15, 30, 45]
    assert [job.unit for job in jobs if job.unit != 'hours'] == ['seconds']


def test_startup_job_computes_the_first_plan_and_then_stops(core):
    bc, _backend = core
    assert bc._first_schedule_plan() is False   # no cycle yet  # pylint: disable=protected-access
    bc.run()
    assert bc._first_schedule_plan() is True    # pylint: disable=protected-access
    assert bc.schedule_plan is not None


def test_default_max_charge_plans_to_the_last_slot():
    """Regression: with battery_control.type default_max_charge the last
    slot of a forecast that ends with the plan has a one-slot horizon,
    which raised ZeroDivisionError and dropped the whole preview."""
    slots = int((PLAN_HOURS * 3600 - (SLOT0 - HOUR0)) // QUARTER)
    inputs = dataclasses.replace(
        make_inputs(stored=1500, slots=slots),
        logic_config={'battery_control': {'type': 'default_max_charge'}})
    plan = simulate(inputs, NOW)
    assert len(plan.slots) == slots
    # at the end of the cheap night the battery is fuller than with the
    # default logic
    default_plan = simulate(make_inputs(stored=1500, slots=slots), NOW)
    morning = local(2026, 12, 4, 5, 0)

    def soc_at(slot_plan):
        return next(s.soc_start_percent for s in slot_plan.slots
                    if s.start == morning)
    assert soc_at(plan) > soc_at(default_plan)


# --------------------------------------------------------------------------
# Estimated savings
# --------------------------------------------------------------------------

def _savings(rows, stored=1000.0, reference=None):
    """_estimate_savings over hourly slots of a 1000..10000 Wh battery.

    rows: (mode, price, surplus Wh, stored Wh at the end, grid Wh)
    """
    slots = [
        ScheduleSlot(
            start=i * 3600, end=(i + 1) * 3600, mode=mode,
            soc_start_percent=0, soc_percent=0, stored_energy=after,
            battery_energy=0, grid_charge_energy=grid,
            production=max(0, surplus), consumption=max(0, -surplus),
            charge_rate_w=None, charge_limit_w=None, lookahead_hours=0)
        for i, (mode, _price, surplus, after, grid) in enumerate(rows)]
    return _estimate_savings(slots, [row[1] for row in rows], stored,
                             1000.0, 10000.0, reference)


def test_savings_value_only_the_energy_used_within_the_plan():
    """3 kWh bought at 0.10, 2 kWh used at 0.40, 1 kWh is left over."""
    assert _savings([
        (MODE_FORCE_CHARGING, 0.10, 0, 4000, 3000),
        (MODE_ALLOW_DISCHARGING, 0.40, -2000, 2000, 0),
    ]) == pytest.approx(2 * 0.30)


def test_savings_do_not_count_energy_already_stored():
    """The stored 2 kWh cover the first hour with or without the charge."""
    assert _savings([
        (MODE_FORCE_CHARGING, 0.10, 0, 5000, 2000),
        (MODE_ALLOW_DISCHARGING, 0.50, -2000, 3000, 0),
        (MODE_ALLOW_DISCHARGING, 0.40, -2000, 1000, 0),
    ], stored=3000.0) == pytest.approx(2 * 0.30)


def test_savings_do_not_count_solar_energy():
    assert _savings([
        (MODE_FORCE_CHARGING, 0.10, 1000, 4000, 2000),
        (MODE_ALLOW_DISCHARGING, 0.40, -3000, 1000, 0),
    ]) == pytest.approx(2 * 0.30)


def test_savings_charge_for_displaced_solar():
    """The grid charge fills the battery, the solar after it finds no room:
    without the charge the battery would be just as full."""
    assert _savings([
        (MODE_FORCE_CHARGING, 0.10, 0, 10000, 9000),
        (MODE_ALLOW_DISCHARGING, 0.20, 9000, 10000, 0),
        (MODE_ALLOW_DISCHARGING, 0.40, -9000, 1000, 0),
    ]) == pytest.approx(-9 * 0.10)


def test_savings_count_holding_the_battery_without_a_grid_charge():
    """2 kWh held at 0.25 instead of used, then used at 0.40."""
    assert _savings([
        (MODE_AVOID_DISCHARGING, 0.25, -2000, 3000, 0),
        (MODE_ALLOW_DISCHARGING, 0.40, -2000, 1000, 0),
    ], stored=3000.0) == pytest.approx(2 * 0.15)


def test_savings_do_not_value_held_energy_that_is_left_over():
    assert _savings([
        (MODE_AVOID_DISCHARGING, 0.25, -2000, 3000, 0),
    ], stored=3000.0) == 0


def test_savings_are_zero_when_the_plan_is_a_plain_battery():
    assert _savings([
        (MODE_ALLOW_DISCHARGING, 0.40, 1000, 2000, 0),
        (MODE_ALLOW_DISCHARGING, 0.40, -3000, 1000, 0),
    ]) == 0


def test_savings_ignore_solar_that_is_only_charged_later():
    """Peak shaving: the battery is behind the plain one, then catches up."""
    assert _savings([
        (MODE_LIMIT_BATTERY_CHARGE_RATE, 0.30, 9000, 5000, 0),
        (MODE_ALLOW_DISCHARGING, 0.30, 5000, 10000, 0),
        (MODE_ALLOW_DISCHARGING, 0.40, -9000, 1000, 0),
    ]) == 0


def test_savings_subtract_solar_that_was_never_caught_up():
    assert _savings([
        (MODE_LIMIT_BATTERY_CHARGE_RATE, 0.30, 9000, 8000, 0),
        (MODE_ALLOW_DISCHARGING, 0.40, -9000, 1000, 0),
    ]) == pytest.approx(-2 * 0.40)


def test_plan_reports_positive_savings():
    """The stored energy is held for the evening, the night charges."""
    plan = simulate(make_inputs(stored=2500), NOW)
    assert plan.estimated_savings > 0


def test_savings_use_the_prices_of_the_planned_slots():
    """An old snapshot (failing cycles) starts in the past: its first hour
    must not shift the prices, and past quarters kept from the previous
    plan must not count."""
    fresh = make_inputs(stored=2500)
    snapshot = fresh.snapshot
    old = dataclasses.replace(fresh, snapshot=ForecastSnapshot.build(
        run_time=snapshot.run_time - 3600, interval_minutes=15,
        prices=(9.99,) * 4 + snapshot.prices,
        production=(0.0,) * 4 + snapshot.production,
        consumption=(500.0,) * 4 + snapshot.consumption,
        net_consumption=(500.0,) * 4 + snapshot.net_consumption))
    expected = simulate(fresh, NOW).estimated_savings
    assert expected > 0

    previous = simulate(old, HOUR0 + 60)
    plan = simulate(old, NOW, previous=previous)
    assert plan.slots[0].start == HOUR0         # the kept past quarter
    assert plan.estimated_savings == expected


def _reference(stored, reference, price):
    """ReferenceState whose extra energy was bought at price."""
    return ReferenceState(stored=stored, reference=reference,
                          extra_cost=(stored - reference) * price)


def test_savings_count_energy_left_over_from_the_night():
    """2 kWh held at 0.30 before the plan, used at 0.39, no grid charge."""
    rows = [(MODE_ALLOW_DISCHARGING, 0.39, -2000, 1000, 0)]
    assert _savings(rows, stored=3000.0) == 0
    assert _savings(rows, 3000.0, _reference(3000.0, 1000.0, 0.30)) \
        == pytest.approx(2 * 0.09)


def test_savings_do_not_value_energy_from_earlier_that_stays():
    rows = [(MODE_AVOID_DISCHARGING, 0.39, 0, 3000, 0)]
    assert _savings(rows, 3000.0, _reference(3000.0, 1000.0, 0.30)) == 0


def test_savings_of_an_empty_plan_are_zero():
    assert _savings([], 3000.0, _reference(3000.0, 1000.0, 0.30)) == 0


def test_savings_at_a_price_of_zero():
    rows = [(MODE_ALLOW_DISCHARGING, 0.0, -2000, 1000, 0)]
    assert _savings(rows, 3000.0, _reference(3000.0, 1000.0, 0.30)) \
        == pytest.approx(-0.60)


@pytest.mark.parametrize('change', [
    {'min_soc': UNKNOWN}, {'stored_energy': UNKNOWN}])
def test_no_accounting_without_the_battery_values(core, change):
    bc, _backend = core
    bc.run()
    assert bc.accounting_state is not None
    bc.battery_state = bc.battery_state.update(**change)
    assert bc._Batcontrol__update_battery_accounting() is None  # pylint: disable=protected-access
    assert bc.accounting_state is None


def test_savings_ignore_an_accounting_that_lags_by_one_step():
    rows = [(MODE_ALLOW_DISCHARGING, 0.39, -2000, 1100, 0)]
    assert _savings(rows, 3100.0, _reference(3000.0, 3000.0, 0.30)) == 0


def test_cycle_updates_the_battery_accounting(core):
    bc, _backend = core
    bc.run()
    reference = bc.schedule_inputs.reference
    assert reference.stored == reference.reference == \
        bc.battery_state.stored_energy
    assert bc.accounting_state.accounts.energy == pytest.approx(
        bc.battery_state.stored_usable_energy)


def test_a_failing_accounting_does_not_affect_the_control(core, mocker):
    bc, _backend = core
    mocker.patch.object(BatteryAccounting, 'update',
                        side_effect=RuntimeError('boom'))
    bc.run()
    assert bc.last_mode is not None
    assert bc.accounting_state is None
    assert bc.schedule_inputs.reference is None
    bc.refresh_schedule_plan(force=True)
    assert bc.schedule_plan is not None


def test_the_accounting_gets_the_mode_since_the_last_cycle(core, mocker):
    bc, _backend = core
    bc.run()
    bc.api_set_mode(MODE_FORCE_CHARGING)
    update = mocker.spy(bc._battery_accounting, 'update')  # pylint: disable=protected-access
    bc.run()
    assert update.call_args.args[0] == MODE_FORCE_CHARGING


def test_shutdown_stores_the_accounting_after_restoring_the_inverter(core, mocker):
    bc, backend = core
    def save():
        backend.shutdown.assert_called_once()
    stored = mocker.patch.object(BatteryAccounting, 'save', side_effect=save)
    bc.shutdown()
    stored.assert_called_once()
