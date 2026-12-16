""" Tests for the origin and cost of the battery content, and for the battery
without batcontrol behind the estimated savings. """
import json
import logging

import pytest

from batcontrol.battery_accounting import (
    FULL_SURPLUS_FACTOR, MAX_GAP_SECONDS, MAX_STEP_SECONDS, BatteryAccounting,
    BatteryAccounts, Reading,
)
from batcontrol.modes import (
    MODE_ALLOW_DISCHARGING,
    MODE_AVOID_DISCHARGING,
    MODE_FORCE_CHARGING,
    MODE_LIMIT_BATTERY_CHARGE_RATE,
)

T0 = 1_780_000_000.0
CYCLE = 180
GROSS = 10000.0


def reading(now, stored, price=0.30, production=0.0, consumption=0.0,
            gross=GROSS):
    """ A battery with MIN_SOC 10 % and MAX_SOC 100 %. """
    return Reading(
        timestamp=now, gross_capacity=gross, stored=stored,
        min_wh=gross / 10, max_wh=gross, price=price,
        production_w=production, consumption_w=consumption)


class House:
    """ Drives the accounting cycle by cycle. """

    def __init__(self, stored, path=None, **now_valid):
        self.accounting = BatteryAccounting(path)
        self.now = T0
        self.stored = stored
        self.accounting.update(None, reading(T0, stored, **now_valid))

    def hour(self, mode, stored, **now_valid):
        """ One hour in 3 minute cycles to stored, at constant power. """
        # The last reading of the hour before already carries these values
        self.accounting.update(mode, reading(self.now, self.stored, **now_valid))
        start = self.stored
        for i in range(1, 21):
            self.now += CYCLE
            self.stored = start + (stored - start) * i / 20
            self.accounting.update(
                mode, reading(self.now, self.stored, **now_valid))
        return self

    @property
    def accounts(self):
        return self.accounting.state.accounts

    @property
    def reference(self):
        return self.accounting.state.reference


# --------------------------------------------------------------------------
# Grid and PV account
# --------------------------------------------------------------------------

def test_content_at_the_first_start_is_grid_energy_above_min_soc():
    accounts = House(3000, price=0.30).accounts
    assert accounts == BatteryAccounts(grid_wh=2000, grid_cost=2000 * 0.30)


def test_discharge_uses_the_grid_energy_first():
    accounts = BatteryAccounts(grid_wh=2000, grid_cost=500, pv_wh=8000)
    after = accounts.discharge(1000)
    assert after == BatteryAccounts(grid_wh=1000, grid_cost=250, pv_wh=8000)
    assert accounts.discharge(3000) == BatteryAccounts(pv_wh=7000)
    assert accounts.discharge(99999).average_price is None


def test_the_pv_account_supports_a_price():
    accounts = BatteryAccounts().charge(
        grid=1000, pv=3000, price=0.30, pv_price=0.08)
    assert accounts.pv_cost == pytest.approx(240)
    assert accounts.average_price == pytest.approx(0.135)
    assert accounts.discharge(2000).pv_cost == pytest.approx(160)


def test_grid_charge_is_booked_at_the_price_of_its_slot():
    """ The new price arrives with the reading that shows the old charge. """
    accounting = BatteryAccounting()
    accounting.update(None, reading(T0, 1000, price=0.20))
    state = accounting.update(
        MODE_FORCE_CHARGING, reading(T0 + CYCLE, 1300, price=0.40))
    assert state.accounts.average_price == pytest.approx(0.20)
    state = accounting.update(
        MODE_FORCE_CHARGING, reading(T0 + 2 * CYCLE, 1600, price=0.10))
    assert state.accounts.average_price == pytest.approx(0.30)


@pytest.mark.parametrize('mode', [
    MODE_ALLOW_DISCHARGING, MODE_AVOID_DISCHARGING,
    MODE_LIMIT_BATTERY_CHARGE_RATE])
def test_a_rise_with_pv_production_is_pv_energy(mode):
    """ Also when the forecast sees no surplus. """
    accounts = House(1000).hour(
        mode, 3000, production=300, consumption=500).accounts
    assert accounts.pv_wh == pytest.approx(2000)
    assert accounts.pv_cost == accounts.grid_wh == 0


def test_a_rise_at_night_is_grid_energy():
    accounts = House(1000).hour(MODE_ALLOW_DISCHARGING, 1500, price=0.25).accounts
    assert accounts.grid_wh == pytest.approx(500)
    assert accounts.average_price == pytest.approx(0.25)


def test_charging_below_min_soc_is_not_booked():
    house = House(500).hour(MODE_ALLOW_DISCHARGING, 1000)
    assert house.accounts.energy == 0
    assert house.hour(MODE_ALLOW_DISCHARGING, 1200).accounts.grid_wh \
        == pytest.approx(200)


def test_grid_charge_at_a_negative_price_with_pv():
    """ 6 kW into the battery, 5 kW of it from the roof, at -5 cent. """
    accounts = House(1000).hour(
        MODE_FORCE_CHARGING, 7000, price=-0.05, production=5000).accounts
    assert accounts.pv_wh == pytest.approx(5000)
    assert accounts.grid_wh == pytest.approx(1000)
    assert accounts.grid_cost == pytest.approx(-50)      # -5 cent


def test_grid_charge_at_a_negative_price_without_pv():
    accounts = House(1000).hour(MODE_FORCE_CHARGING, 7000, price=-0.05).accounts
    assert accounts.average_price == pytest.approx(-0.05)


def test_grid_charge_at_a_price_of_zero():
    accounts = House(1000).hour(MODE_FORCE_CHARGING, 3000, price=0.0).accounts
    assert accounts.grid_wh == pytest.approx(2000)
    assert accounts.average_price == 0


def test_the_forecast_cannot_book_more_pv_than_was_charged():
    accounts = House(1000).hour(
        MODE_FORCE_CHARGING, 3000, production=5000).accounts
    assert accounts.pv_wh == pytest.approx(2000)
    assert accounts.grid_wh == pytest.approx(0)


def test_pv_share_is_kept_while_the_soc_shows_no_step():
    """ 10 cycles of 100 Wh PV and 100 Wh grid, the SoC moves once. """
    accounting = BatteryAccounting()
    for i in range(10):
        accounting.update(MODE_FORCE_CHARGING, reading(
            T0 + i * CYCLE, 1000, production=2000))
    state = accounting.update(MODE_FORCE_CHARGING, reading(
        T0 + 10 * CYCLE, 3000, production=2000))
    assert state.accounts.pv_wh == pytest.approx(1000)
    assert state.accounts.grid_wh == pytest.approx(1000)


@pytest.mark.parametrize('mode', [MODE_ALLOW_DISCHARGING, MODE_AVOID_DISCHARGING])
def test_a_flickering_soc_books_nothing(mode):
    accounting = BatteryAccounting()
    accounting.update(None, reading(T0, 1000, price=0.20))
    accounting.update(MODE_FORCE_CHARGING, reading(T0 + CYCLE, 6000))
    for i in range(2, 42):
        state = accounting.update(mode, reading(
            T0 + i * CYCLE, 5900 if i % 2 else 6000))
    assert state.accounts.grid_wh == pytest.approx(5000)
    assert state.accounts.average_price == pytest.approx(0.20)
    assert state.reference.reference == 1000


def test_a_real_reversal_is_booked_completely():
    house = House(1000, price=0.20).hour(MODE_FORCE_CHARGING, 6000, price=0.20)
    assert house.hour(MODE_ALLOW_DISCHARGING, 5000).accounts.grid_wh \
        == pytest.approx(4000)


def test_the_accounts_survive_a_long_gap():
    house = House(1000).hour(MODE_FORCE_CHARGING, 6000, price=0.20)
    state = house.accounting.update(None, reading(
        house.now + 5 * MAX_GAP_SECONDS, 4000))
    assert state.accounts.grid_wh == pytest.approx(3000)
    assert state.accounts.average_price == pytest.approx(0.20)


# --------------------------------------------------------------------------
# The battery without batcontrol
# --------------------------------------------------------------------------

def test_held_energy_is_extra_at_the_price_of_that_hour():
    """ 2 kWh of demand came from the grid, the other battery is empty. """
    house = House(3000).hour(MODE_AVOID_DISCHARGING, 3000, consumption=2000)
    assert house.reference.reference == pytest.approx(1000)
    assert house.reference.extra_cost == pytest.approx(2000 * 0.30)


def test_grid_charge_is_extra_at_its_price():
    house = House(1000).hour(MODE_FORCE_CHARGING, 4500, price=0.20, production=500)
    assert house.reference.reference == pytest.approx(1500)
    assert house.reference.extra_cost == pytest.approx(3000 * 0.20)


def test_use_takes_energy_out_at_the_mean_price():
    house = House(1000).hour(MODE_FORCE_CHARGING, 3000, price=0.20)
    house.hour(MODE_FORCE_CHARGING, 5000, price=0.40)
    house.hour(MODE_ALLOW_DISCHARGING, 4000, price=0.50)
    assert house.reference.extra == pytest.approx(3000)
    assert house.reference.extra_cost == pytest.approx(3000 * 0.30)


@pytest.mark.parametrize('mode, forecast, after', [
    (MODE_ALLOW_DISCHARGING, {'consumption': 2000}, 4000),
    (MODE_ALLOW_DISCHARGING, {'production': 500}, 7000),
    (MODE_AVOID_DISCHARGING, {'production': 500}, 6000),
    (MODE_AVOID_DISCHARGING, {'consumption': 500}, 6000),
    # A forecast that is too low does not turn PV into grid energy
    (MODE_LIMIT_BATTERY_CHARGE_RATE, {'production': 500}, 7000),
])
def test_both_batteries_move_alike_without_an_intervention(mode, forecast, after):
    reference = House(5000).hour(mode, after, **forecast).reference
    assert reference.reference == pytest.approx(after)
    assert reference.extra_cost == pytest.approx(0)


def test_solar_that_was_limited_is_missing_in_the_real_battery():
    reference = House(5000).hour(
        MODE_LIMIT_BATTERY_CHARGE_RATE, 6000, production=3000).reference
    assert reference.reference == pytest.approx(8000)
    assert reference.extra == 0


@pytest.mark.parametrize('mode', [
    MODE_ALLOW_DISCHARGING, MODE_AVOID_DISCHARGING,
    MODE_LIMIT_BATTERY_CHARGE_RATE])
def test_a_grid_charge_pushes_pv_out_of_a_full_battery(mode):
    """ The other battery still has room for it, with a margin for a
    forecast that is too low. """
    house = House(1000).hour(MODE_FORCE_CHARGING, 10000, price=0.20)
    assert house.reference.extra == pytest.approx(9000)
    house.hour(mode, 10000, production=1000)
    assert house.reference.reference == pytest.approx(
        1000 + 1000 * FULL_SURPLUS_FACTOR)
    house.hour(mode, 10000, production=5000)
    assert house.reference.extra == house.reference.extra_cost == 0


@pytest.mark.parametrize('mode', [
    MODE_ALLOW_DISCHARGING, MODE_LIMIT_BATTERY_CHARGE_RATE])
def test_the_reference_battery_also_runs_empty(mode):
    """ The limit left it 2 kWh ahead; at MIN_SOC the SoC stands still. """
    house = House(5000).hour(
        MODE_LIMIT_BATTERY_CHARGE_RATE, 6000, production=3000)
    house.hour(MODE_ALLOW_DISCHARGING, 1000, consumption=5000)
    assert house.reference.reference == pytest.approx(3000)
    house.hour(mode, 1000, consumption=800)
    assert house.reference.reference == pytest.approx(2200)
    for _ in range(3):
        house.hour(mode, 1000, consumption=800)
    assert house.reference.reference == pytest.approx(1000)


def test_an_empty_battery_gets_no_extra_from_the_forecast():
    house = House(1000).hour(MODE_ALLOW_DISCHARGING, 1000, consumption=800)
    assert house.reference.extra == 0


@pytest.mark.parametrize('soc_step', [1, 100, 200])
@pytest.mark.parametrize('forecast, expected', [
    (1000, 5000),      # exact, the limit does not bind
    (500, 5000),       # too low
    (2000, 7000),      # the limit binds
])
def test_limited_surplus_counts_once(soc_step, forecast, expected):
    """ 2 h with 1 kW into the battery, whatever the SoC resolution. """
    accounting = BatteryAccounting()
    for i in range(41):
        stored = (3000 + 50 * i) // soc_step * soc_step
        state = accounting.update(
            MODE_LIMIT_BATTERY_CHARGE_RATE if i else None,
            reading(T0 + i * CYCLE, stored, production=forecast))
    assert state.reference.reference == pytest.approx(expected, abs=soc_step)


def test_a_long_gap_does_not_turn_unknown_energy_into_pv():
    house = House(1000, production=3500)
    state = house.accounting.update(None, reading(T0 + 12 * 3600, 6000))
    assert state.accounts.pv_wh == 0
    assert state.accounts.grid_wh == pytest.approx(5000)


def test_a_full_battery_at_night_keeps_the_extra():
    house = House(1000).hour(MODE_FORCE_CHARGING, 10000, price=0.20)
    house.hour(MODE_AVOID_DISCHARGING, 10000, consumption=200)
    assert house.reference.extra == pytest.approx(9000)


def test_a_restart_during_a_grid_charge_keeps_the_extra():
    """ After a start the mode since the last cycle is unknown. """
    house = House(1000).hour(MODE_FORCE_CHARGING, 2000, price=0.20)
    state = house.accounting.update(None, reading(house.now + 600, 3000))
    assert state.reference.extra == pytest.approx(2000)
    assert state.accounts.grid_wh == pytest.approx(2000)
    assert state.accounts.pv_wh == 0


def test_skipped_cycles_do_not_trust_the_mode():
    """ The mode may have been set after a grid charge in the gap. """
    house = House(1000)
    state = house.accounting.update(
        MODE_ALLOW_DISCHARGING, reading(T0 + 1200, 2000))
    assert state.reference.extra == pytest.approx(1000)


def test_both_batteries_start_equal_after_a_long_gap():
    house = House(3000).hour(MODE_AVOID_DISCHARGING, 3000, consumption=2000)
    state = house.accounting.update(None, reading(
        house.now + MAX_GAP_SECONDS + 1, 3000))
    assert state.reference.reference == 3000
    assert state.reference.extra_cost == 0


@pytest.mark.parametrize('now, gross', [(T0 - 1, GROSS), (T0 + CYCLE, 20000.0)])
def test_everything_starts_again_for_another_battery_or_clock(now, gross):
    house = House(1000)
    state = house.accounting.update(None, reading(now, 3000, gross=gross))
    assert state.reference.reference == 3000
    assert state.accounts.energy == 3000 - gross / 10


# --------------------------------------------------------------------------
# Data quality
# --------------------------------------------------------------------------

def test_quality_grows_over_the_first_day():
    house = House(5000)
    state = house.accounting.state
    assert state.tracked_share == 0
    assert not state.accurate
    for _ in range(12):
        house.hour(MODE_ALLOW_DISCHARGING, 5000)
    assert house.accounting.state.tracked_share == pytest.approx(0.5)
    for _ in range(12):
        house.hour(MODE_ALLOW_DISCHARGING, 5000)
    assert house.accounting.state.tracked_share == 1
    assert house.accounting.state.accurate


@pytest.mark.parametrize('gap, accurate', [
    (MAX_STEP_SECONDS, True),         # a restart is not a gap
    (1200, True),
    (MAX_GAP_SECONDS + 1, False),     # the reference battery started again
])
def test_quality_after_a_gap(gap, accurate):
    house = House(5000)
    for _ in range(24):
        house.hour(MODE_ALLOW_DISCHARGING, 5000)
    state = house.accounting.update(None, reading(house.now + gap, 5000))
    assert state.accurate is accurate
    assert (state.tracked_share == 1) is (gap == MAX_STEP_SECONDS)


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------

def test_state_survives_a_restart(tmp_path):
    path = tmp_path / 'accounting' / 'battery.json'
    house = House(3000, path).hour(
        MODE_FORCE_CHARGING, 5000, price=0.20, production=500)
    house.accounting.save()
    assert BatteryAccounting(path).state == house.accounting.state


def test_the_file_is_only_readable_by_the_owner(tmp_path):
    path = tmp_path / 'state.json'
    House(3000, path)
    assert path.stat().st_mode & 0o777 == 0o600


def test_state_is_not_written_every_cycle(tmp_path):
    path = tmp_path / 'state.json'
    accounting = BatteryAccounting(path)
    for now in (T0, T0 + CYCLE):
        accounting.update(None, reading(now, 3000))
    saved = json.loads(path.read_text(encoding='utf-8'))
    assert saved['reading']['timestamp'] == T0


@pytest.mark.parametrize('content', [
    '', 'no json', '[]', '{"version": 99}', '{"version": 1}',
    '{"version": 1, "reading": 5}', '[' * 100000,
])
def test_a_damaged_file_is_replaced_with_an_error(tmp_path, caplog, content):
    path = tmp_path / 'state.json'
    path.write_text(content, encoding='utf-8')
    with caplog.at_level(logging.ERROR, logger='batcontrol.battery_accounting'):
        accounting = BatteryAccounting(path)
    assert accounting.state is None
    assert [r.levelname for r in caplog.records] == ['ERROR']
    assert str(path) in caplog.text

    state = accounting.update(None, reading(T0, 3000))      # the first cycle
    caplog.clear()
    assert BatteryAccounting(path).state == state
    assert not caplog.records


def test_a_missing_file_is_not_an_error(tmp_path, caplog):
    assert BatteryAccounting(tmp_path / 'state.json').state is None
    assert not caplog.records


@pytest.mark.parametrize('section, key, value', [
    (None, 'direction', float('inf')),
    (None, 'gaps', [[T0 + 5, T0]]),
    ('accounts', 'grid_wh', -5),
    ('reading', 'price', float('nan')),
])
def test_a_file_with_impossible_values_is_ignored(tmp_path, section, key, value):
    path = tmp_path / 'state.json'
    House(3000, path)
    document = json.loads(path.read_text(encoding='utf-8'))
    assert BatteryAccounting(path).state is not None
    (document[section] if section else document)[key] = value
    path.write_text(json.dumps(document), encoding='utf-8')
    assert BatteryAccounting(path).state is None


def test_an_unwritable_path_does_not_raise(tmp_path):
    blocker = tmp_path / 'file'
    blocker.write_text('', encoding='utf-8')
    accounting = BatteryAccounting(blocker / 'state.json')
    assert accounting.update(None, reading(T0, 3000))
