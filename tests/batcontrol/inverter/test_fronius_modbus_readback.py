"""The storage read after a mode command is compared with it (issue #543).

A mismatch only results in a log warning.
"""

import logging

import pytest

from batcontrol.inverter.fronius_modbus.inverter import FroniusModbusInverter
from batcontrol.inverter.fronius_modbus.readback import (
    CommandReadback,
    find_mismatches,
)
from batcontrol.inverter.fronius_modbus.reads import FroniusStorageStatus
from batcontrol.inverter.fronius_modbus.registers import (
    OFFSET_CHAGRISET,
    OFFSET_INOUTWRTE_SF,
    OFFSET_INWRTE,
    OFFSET_OUTWRTE,
    OFFSET_RVRT_TMS,
    OFFSET_STORCTL_MOD,
)
from batcontrol.inverter.resilient_wrapper import ResilientInverterWrapper

from .sunspec_device import (
    INT_SF_CHAIN,
    STORAGE_VALUES,
    SunSpecDevice,
    register_map,
)

STORAGE_START = 40345
STORCTL_MOD = STORAGE_START + OFFSET_STORCTL_MOD
RVRT_TMS = STORAGE_START + OFFSET_RVRT_TMS
NOT_APPLIED = "did not apply"


class IgnoringDevice(SunSpecDevice):
    """Device that accepts writes to some registers without storing them."""

    def __init__(self, registers, ignored=()):
        super().__init__(registers)
        self.ignored = set(ignored)

    def write_registers(self, writes):
        for write in writes:
            self.writes.append((write.register, write.value))
            if write.register not in self.ignored:
                self.registers[write.register] = write.value


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _status(**changes):
    """Storage status of an inverter in avoid-discharge mode."""
    values = {
        "max_charge_rate_w": 5000.0, "storage_control_mode": 2,
        "minimum_reserve_pct": 5.0, "soc_pct": 50.0, "charge_status": 4,
        "discharge_rate_pct": 0.0, "charge_rate_pct": 100.0,
        "revert_seconds": 900, "grid_charging_enabled": True,
        "soc_scale_factor": -2, "rate_scale_factor": -2,
        "min_reserve_scale_factor": -2, "grid_charge_setting": 1,
    }
    values.update(changes)
    return FroniusStorageStatus(**values)


def _setup(ignored=(), revert_seconds=0, values=None):
    device = IgnoringDevice(
        register_map(INT_SF_CHAIN, {124: {**STORAGE_VALUES, **(values or {})}}),
        ignored)
    inverter = FroniusModbusInverter(
        device, max_charge_rate=5000, storage_start=STORAGE_START,
        revert_seconds=revert_seconds)
    clock = Clock()
    inverter.control.readback = CommandReadback(clock)
    inverter.get_SOC()  # startup read: WChaMax and ChaGriSet
    return device, inverter, clock


@pytest.mark.parametrize("command, args", [
    ("set_mode_force_charge", (2500,)),
    ("set_mode_avoid_discharge", ()),
    ("set_mode_allow_discharge", ()),
    ("set_mode_limit_battery_charge", (1234,)),
])
def test_applied_command_is_not_reported(command, args, caplog):
    _device, inverter, _clock = _setup(revert_seconds=900)

    with caplog.at_level(logging.DEBUG):
        getattr(inverter, command)(*args)
        inverter.get_SOC()

    assert NOT_APPLIED not in caplog.text


def test_ignored_mode_write_is_warned_about(caplog):
    _device, inverter, _clock = _setup(ignored=[STORCTL_MOD])

    with caplog.at_level(logging.WARNING):
        inverter.set_mode_force_charge(2500)
        inverter.get_SOC()

    assert ("inverter did not apply the force_charge command: "
            "StorCtl_Mod=2 written, 0 read") in caplog.text


def test_rates_are_compared_with_the_scale_factor_they_were_written_with(
        caplog):
    # The inverter reports InOutWRte_SF = -1 instead of the usual -2. The
    # rates are written with -1 (issue #546), so they read back unchanged.
    device, inverter, _clock = _setup(values={OFFSET_INOUTWRTE_SF: 65535})

    with caplog.at_level(logging.WARNING):
        inverter.set_mode_force_charge(2500)
        inverter.get_SOC()

    assert (STORAGE_START + OFFSET_INWRTE, 1000) in device.writes
    assert NOT_APPLIED not in caplog.text


def test_rates_written_with_another_scale_factor_are_reported():
    # Written with -2, while the inverter now reads them with -1
    values = {OFFSET_OUTWRTE: (-2441) & 0xFFFF, OFFSET_INWRTE: 10000}
    status = _status(rate_scale_factor=-1,
                     discharge_rate_pct=-244.1, charge_rate_pct=1000.0)

    mismatches = find_mismatches(values, status, rate_scale_factor=-2)

    assert [(m.register, m.written, m.read) for m in mismatches] == [
        ("OutWRte", "-24.41 %", "-244.10 %"),
        ("InWRte", "100.00 %", "1000.00 %"),
    ]


def test_not_available_values_are_not_reported():
    values = {OFFSET_STORCTL_MOD: 2, OFFSET_OUTWRTE: 0,
              OFFSET_INWRTE: 10000, OFFSET_RVRT_TMS: 900,
              OFFSET_CHAGRISET: 1}
    status = _status(storage_control_mode=None, discharge_rate_pct=None,
                     charge_rate_pct=None, revert_seconds=None,
                     grid_charge_setting=None)

    assert not find_mismatches(values, status)


def test_same_mismatch_is_warned_about_once(caplog):
    device, inverter, _clock = _setup(ignored=[STORCTL_MOD])

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            inverter.set_mode_avoid_discharge()
            inverter.get_SOC()
    assert caplog.text.count(NOT_APPLIED) == 1

    # Applied again: logged, and the next mismatch is a new warning
    device.ignored.clear()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        inverter.set_mode_avoid_discharge()
        inverter.get_SOC()
        assert "applied the avoid_discharge command" in caplog.text
        device.ignored.add(STORCTL_MOD)
        inverter.set_mode_force_charge(2500)
        device.registers[STORCTL_MOD] = 0
        inverter.get_SOC()
    assert caplog.text.count(NOT_APPLIED) == 1


def test_other_mode_with_same_register_is_warned_about_again(caplog):
    _device, inverter, _clock = _setup(ignored=[STORCTL_MOD])

    with caplog.at_level(logging.WARNING):
        inverter.set_mode_avoid_discharge()
        inverter.get_SOC()
        inverter.set_mode_limit_battery_charge(1000)
        inverter.get_SOC()

    assert caplog.text.count(NOT_APPLIED) == 2


def test_each_command_is_checked_by_the_next_read_only(caplog):
    device, inverter, _clock = _setup()

    with caplog.at_level(logging.WARNING):
        inverter.set_mode_avoid_discharge()
        inverter.get_SOC()
        device.registers[STORCTL_MOD] = 0  # e.g. changed by another tool
        inverter.get_SOC()

    assert NOT_APPLIED not in caplog.text


def test_counting_down_revert_timer_is_no_mismatch(caplog):
    device, inverter, clock = _setup(revert_seconds=900)

    with caplog.at_level(logging.WARNING):
        inverter.set_mode_avoid_discharge()
        clock.now += 300
        device.registers[RVRT_TMS] = 600
        inverter.get_SOC()

    assert NOT_APPLIED not in caplog.text


def test_revert_timer_above_written_value_is_a_mismatch(caplog):
    device, inverter, _clock = _setup(revert_seconds=900)

    with caplog.at_level(logging.WARNING):
        inverter.set_mode_avoid_discharge()
        device.registers[RVRT_TMS] = 1200
        inverter.get_SOC()

    assert "InOutWRte_RvrtTms=900 s written, 1200 s read" in caplog.text


def test_no_check_after_the_revert_timer_may_have_run_out(caplog):
    device, inverter, clock = _setup(revert_seconds=120)

    with caplog.at_level(logging.WARNING):
        inverter.set_mode_avoid_discharge()
        clock.now += 180
        # The inverter returned to automatic mode on its own
        device.registers[STORCTL_MOD] = 0
        device.registers[RVRT_TMS] = 0
        inverter.get_SOC()

    assert NOT_APPLIED not in caplog.text


def test_failed_write_is_not_checked(caplog):
    device, inverter, _clock = _setup(ignored=[STORCTL_MOD])
    inverter.set_mode_avoid_discharge()

    def failing_write(writes):
        raise ConnectionError("write timed out")

    device.write_registers = failing_write
    with pytest.raises(ConnectionError):
        inverter.set_mode_force_charge(2500)
    with caplog.at_level(logging.WARNING):
        inverter.get_SOC()

    assert NOT_APPLIED not in caplog.text


def test_restored_chagriset_is_checked(caplog):
    chagriset = STORAGE_START + 15
    _device, inverter, _clock = _setup(
        ignored=[chagriset], values={15: 0})

    with caplog.at_level(logging.WARNING):
        inverter.set_mode_force_charge(2500)
        inverter.get_SOC()
        inverter.set_mode_allow_discharge()
        inverter.get_SOC()

    assert ("did not apply the force_charge command: ChaGriSet=1 written, "
            "0 read") in caplog.text
    assert ("did not apply the allow_discharge command: ChaGriSet=0 written"
            not in caplog.text)


def test_mismatch_is_warned_about_through_the_wrapper(caplog):
    device, inverter, _clock = _setup(ignored=[STORCTL_MOD])
    wrapper = ResilientInverterWrapper(inverter)

    with caplog.at_level(logging.WARNING):
        wrapper.set_mode_avoid_discharge()
        soc = wrapper.get_SOC()

    assert soc == pytest.approx(6.3)
    assert "did not apply the avoid_discharge command" in caplog.text
    assert device.close_count == 0
