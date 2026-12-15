"""ChaGriSet is restored to the value found at startup (issue #547).

Force charge writes ChaGriSet = 1 (grid charging allowed). Allow-discharge
and shutdown write back the value batcontrol found before it changed it.
"""

import logging

import pytest

from batcontrol.inverter.fronius_modbus.commands import (
    build_allow_discharge_register_writes,
)
from batcontrol.inverter.fronius_modbus.grid_status import FroniusModbusGridStatus
from batcontrol.inverter.fronius_modbus.inverter import FroniusModbusInverter
from batcontrol.inverter.fronius_modbus.registers import OFFSET_CHAGRISET
from batcontrol.inverter.fronius_modbus.types import RegisterWrite
from batcontrol.inverter.resilient_wrapper import ResilientInverterWrapper

from .sunspec_device import (
    INT_SF_CHAIN,
    STORAGE_VALUES,
    SunSpecDevice,
    register_map,
)

STORAGE_START = 40345
CHAGRISET = STORAGE_START + OFFSET_CHAGRISET


def _device(chagriset):
    values = {**STORAGE_VALUES, OFFSET_CHAGRISET: chagriset}
    return SunSpecDevice(register_map(INT_SF_CHAIN, {124: values}))


def _inverter(device):
    return FroniusModbusInverter(
        device, max_charge_rate=5000, storage_start=STORAGE_START)


def _chagriset_writes(device):
    return [value for register, value in device.writes if register == CHAGRISET]


class FailingReads(SunSpecDevice):
    """Device whose storage reads fail, while writes go through."""

    fail_reads = True

    def read_registers(self, register, count):
        if self.fail_reads and count > 2:
            raise ConnectionError("read timed out")
        return super().read_registers(register, count)


def test_allow_discharge_builder_restores_given_value():
    writes = build_allow_discharge_register_writes(
        STORAGE_START, grid_charge_setting=0)

    assert writes[-1] == RegisterWrite(CHAGRISET, 0)
    assert len(build_allow_discharge_register_writes(STORAGE_START)) == 4


def test_startup_value_is_read_from_the_first_storage_read(caplog):
    device = _device(0)
    inverter = _inverter(device)

    with caplog.at_level(logging.INFO):
        inverter.get_SOC()

    assert inverter.control.grid_charge_setting.original == 0
    assert "ChaGriSet (grid charging) found at startup: 0" in caplog.text


def test_allow_discharge_restores_value_after_force_charge():
    device = _device(0)
    inverter = _inverter(device)
    inverter.get_SOC()

    inverter.set_mode_force_charge(2500)
    assert device.registers[CHAGRISET] == 1
    inverter.get_SOC()  # a read after the force charge sees 1
    inverter.set_mode_allow_discharge()

    assert device.registers[CHAGRISET] == 0
    assert _chagriset_writes(device) == [1, 0]
    assert inverter.control.grid_charge_setting.original == 0


def test_value_is_restored_only_once():
    device = _device(0)
    inverter = _inverter(device)
    inverter.get_SOC()
    inverter.set_mode_force_charge(2500)

    inverter.set_mode_allow_discharge()
    inverter.set_mode_allow_discharge()
    inverter.set_mode_avoid_discharge()

    assert _chagriset_writes(device) == [1, 0]


def test_avoid_discharge_and_limit_keep_the_force_charge_value():
    device = _device(0)
    inverter = _inverter(device)
    inverter.get_SOC()
    inverter.set_mode_force_charge(2500)

    inverter.set_mode_avoid_discharge()
    inverter.set_mode_limit_battery_charge(1000)

    assert device.registers[CHAGRISET] == 1
    inverter.set_mode_allow_discharge()
    assert device.registers[CHAGRISET] == 0


def test_allow_discharge_without_force_charge_leaves_chagriset_alone():
    device = _device(0)
    inverter = _inverter(device)
    inverter.get_SOC()

    inverter.set_mode_allow_discharge()
    inverter.shutdown()

    assert not _chagriset_writes(device)


def test_nothing_to_restore_when_grid_charging_was_already_allowed():
    device = _device(1)
    inverter = _inverter(device)
    inverter.get_SOC()

    inverter.set_mode_force_charge(2500)
    inverter.set_mode_allow_discharge()

    assert _chagriset_writes(device) == [1]
    assert device.registers[CHAGRISET] == 1


def test_shutdown_through_wrapper_restores_value():
    device = _device(0)
    wrapper = ResilientInverterWrapper(_inverter(device))
    wrapper.get_SOC()
    wrapper.set_mode_force_charge(2500)

    wrapper.shutdown()

    assert device.registers[CHAGRISET] == 0
    assert device.close_count == 1


def test_force_charge_without_earlier_read_reads_chagriset_first():
    device = _device(0)
    inverter = _inverter(device)

    inverter.set_mode_force_charge(2500)
    inverter.shutdown()

    assert _chagriset_writes(device) == [1, 0]


def test_force_charge_retries_a_failed_startup_read_once():
    device = _device(0)
    inverter = _inverter(device)
    inverter._storage_read_attempted = True  # an earlier read failed

    inverter.set_mode_force_charge(2500)
    inverter.set_mode_allow_discharge()

    assert device.registers[CHAGRISET] == 0


def test_unknown_startup_value_is_left_alone_with_one_warning(caplog):
    registers = register_map(INT_SF_CHAIN, {124: {**STORAGE_VALUES,
                                                  OFFSET_CHAGRISET: 0}})
    device = FailingReads(registers)
    inverter = _inverter(device)

    with caplog.at_level(logging.WARNING):
        inverter.set_mode_force_charge(2500)
        inverter.set_mode_allow_discharge()
        inverter.set_mode_allow_discharge()
        inverter.shutdown()

    assert _chagriset_writes(device) == [1]
    assert caplog.text.count("cannot be restored") == 1
    # No later read may take the value batcontrol wrote for the original
    device.fail_reads = False
    inverter.get_SOC()
    assert inverter.control.grid_charge_setting.original is None


def test_failed_restore_is_retried_by_the_next_allow_discharge():
    device = _device(0)
    inverter = _inverter(device)
    inverter.get_SOC()
    inverter.set_mode_force_charge(2500)
    original_write = device.write_registers

    def failing_write(writes):
        raise ConnectionError("write timed out")

    device.write_registers = failing_write
    with pytest.raises(ConnectionError):
        inverter.set_mode_allow_discharge()
    device.write_registers = original_write
    inverter.set_mode_allow_discharge()

    assert device.registers[CHAGRISET] == 0


def test_not_available_startup_value_is_not_taken_for_the_original():
    # ChaGriSet 0xFFFF is "not available" (issue #544), not a value
    device = _device(0xFFFF)
    inverter = _inverter(device)

    inverter.get_SOC()
    assert inverter.control.grid_charge_setting.unknown()

    inverter.set_mode_force_charge(2500)
    inverter.set_mode_allow_discharge()
    assert _chagriset_writes(device) == [1]


class ToggleGridStatus:
    """Grid status reader whose status the test sets."""

    def __init__(self, status):
        self.status = status

    def read_grid_status(self):
        return self.status


@pytest.mark.parametrize("off_grid", [
    FroniusModbusGridStatus.OFF_GRID_OPERATING,
    FroniusModbusGridStatus.UNKNOWN,
])
def test_forbidden_force_charge_falls_back_to_allow_discharge_with_restore(
        off_grid):
    device = _device(0)
    grid = ToggleGridStatus(FroniusModbusGridStatus.ON_GRID)
    inverter = FroniusModbusInverter(
        device, max_charge_rate=5000, storage_start=STORAGE_START,
        grid_status_reader=grid)
    inverter.get_SOC()
    inverter.set_mode_force_charge(2500)
    grid.status = off_grid

    inverter.set_mode_force_charge(2500)

    assert _chagriset_writes(device) == [1, 0]
    # The read-back checks the batch actually written, not force charge
    assert inverter.control.readback._pending.mode_name == "allow_discharge"
