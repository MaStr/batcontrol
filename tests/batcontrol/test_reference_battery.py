""" Tests for the battery without batcontrol behind the estimated savings. """
import json

import pytest

from batcontrol.modes import (
    MODE_ALLOW_DISCHARGING,
    MODE_AVOID_DISCHARGING,
    MODE_FORCE_CHARGING,
    MODE_LIMIT_BATTERY_CHARGE_RATE,
)
from batcontrol.reference_battery import MAX_GAP_SECONDS, ReferenceBattery

T0 = 1_780_000_000.0
HOUR = 3600


def run(battery, stored, *rows):
    """ Hourly steps of a 1000..10000 Wh battery.

    rows: (mode, price, forecast surplus in W, stored Wh at the end)
    """
    now = T0
    first = rows[0]
    state = battery.update(now, None, 10000, stored, 1000, 10000,
                           first[1], first[2])
    for i, (mode, _price, _surplus, after) in enumerate(rows):
        now += HOUR
        following = rows[min(i + 1, len(rows) - 1)]
        state = battery.update(now, mode, 10000, after, 1000, 10000,
                               following[1], following[2])
    return state


def test_held_energy_is_extra_at_the_price_of_that_hour():
    """ 2 kWh of demand came from the grid, the other battery is empty. """
    state = run(ReferenceBattery(), 3000,
                (MODE_AVOID_DISCHARGING, 0.30, -2000, 3000))
    assert state.reference == 1000
    assert state.extra == 2000
    assert state.extra_cost == pytest.approx(2000 * 0.30)


def test_grid_charge_is_extra_at_its_price():
    state = run(ReferenceBattery(), 1000,
                (MODE_FORCE_CHARGING, 0.20, 500, 4500))
    assert state.reference == 1500           # takes the solar surplus
    assert state.extra_cost == pytest.approx(3000 * 0.20)


def test_use_takes_energy_out_at_the_mean_price():
    state = run(ReferenceBattery(), 1000,
                (MODE_FORCE_CHARGING, 0.20, 0, 3000),
                (MODE_FORCE_CHARGING, 0.40, 0, 5000),
                (MODE_ALLOW_DISCHARGING, 0.50, -500, 4000))
    assert state.extra == 3000
    assert state.extra_cost == pytest.approx(3000 * 0.30)


@pytest.mark.parametrize('mode, forecast, after', [
    (MODE_ALLOW_DISCHARGING, -2000, 4000),   # the SoC counts, not the forecast
    (MODE_ALLOW_DISCHARGING, 500, 7000),
    (MODE_AVOID_DISCHARGING, 500, 6000),     # solar surplus shows in the SoC
    (MODE_AVOID_DISCHARGING, -500, 6000),
    (None, -500, 4500),
])
def test_both_batteries_move_alike_without_an_intervention(mode, forecast, after):
    state = run(ReferenceBattery(), 5000, (mode, 0.30, forecast, after))
    assert state.reference == after
    assert state.extra_cost == 0


def test_solar_that_was_limited_is_missing_in_the_real_battery():
    state = run(ReferenceBattery(), 5000,
                (MODE_LIMIT_BATTERY_CHARGE_RATE, 0.30, 3000, 6000))
    assert state.reference == 8000
    assert state.extra == 0


def test_a_full_battery_hides_the_surplus():
    """ The other battery still has room, the extra energy is worthless. """
    state = run(ReferenceBattery(), 1000,
                (MODE_FORCE_CHARGING, 0.20, 0, 10000),
                (MODE_ALLOW_DISCHARGING, 0.30, 9000, 10000))
    assert state.extra == 0
    assert state.extra_cost == 0


@pytest.mark.parametrize('now, gross', [
    (T0 + HOUR + MAX_GAP_SECONDS + 1, 10000),    # off for too long
    (T0, 10000),                                 # clock went backwards
    (T0 + HOUR + 180, 20000),                    # another battery
])
def test_both_start_equal_again(now, gross):
    battery = ReferenceBattery()
    assert run(battery, 3000,
               (MODE_AVOID_DISCHARGING, 0.30, -2000, 3000)).extra > 0
    state = battery.update(now, None, gross, 3000, 1000, gross, 0.30, 0)
    assert state.reference == 3000
    assert state.extra_cost == 0


def test_state_survives_a_restart(tmp_path):
    path = tmp_path / 'savings' / 'reference_battery.json'
    state = run(ReferenceBattery(path), 3000,
                (MODE_AVOID_DISCHARGING, 0.30, -2000, 3000))
    assert ReferenceBattery(path).state == state


def test_state_is_not_written_every_cycle(tmp_path):
    path = tmp_path / 'state.json'
    battery = ReferenceBattery(path)
    for now in (T0, T0 + 180):
        battery.update(now, None, 10000, 3000, 1000, 10000, 0.3, 0)
    assert json.loads(path.read_text(encoding='utf-8'))['timestamp'] == T0


@pytest.mark.parametrize('content', [
    'no json', '[]', '{"version": 99}', '{"version": 1}',
])
def test_an_unusable_file_is_ignored(tmp_path, content):
    path = tmp_path / 'state.json'
    path.write_text(content, encoding='utf-8')
    assert ReferenceBattery(path).state is None


def test_an_unwritable_path_does_not_raise(tmp_path):
    blocker = tmp_path / 'file'
    blocker.write_text('', encoding='utf-8')
    battery = ReferenceBattery(blocker / 'state.json')
    assert battery.update(T0, None, 10000, 3000, 1000, 10000, 0.3, 0)
