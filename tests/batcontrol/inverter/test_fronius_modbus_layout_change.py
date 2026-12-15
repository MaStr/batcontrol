"""The SunSpec model type is switched while batcontrol runs (issue #538).

batcontrol reads the model chain again, with the same checks as at startup,
and continues at the new addresses. It never writes to the old ones.
"""

import logging

import pytest

from batcontrol.inverter.fronius_modbus.storage_reader import (
    FroniusModbusStorageReader,
)
from batcontrol.inverter.fronius_modbus.sunspec import (
    StorageLayoutChanged,
    StorageModelLocation,
    SunSpecError,
    check_storage_header,
)
from batcontrol.inverter.fronius_modbus.tcp_transport import (
    READ_HOLDING_REGISTERS,
    WRITE_SINGLE_REGISTER,
    ModbusRequestRejected,
    modbus_exception,
)
from batcontrol.inverter.inverter import Inverter

from .sunspec_device import (
    FLOAT_CHAIN,
    FLOAT_METER_CHAIN,
    INT_SF_CHAIN,
    INT_SF_METER_CHAIN,
    STORAGE_VALUES,
    SunSpecDevice,
    register_map,
    storage_values,
    switch_layout,
)

INT_SF_START = 40345
FLOAT_START = 40355
SWITCHES = {
    "int+SF -> float": (INT_SF_CHAIN, FLOAT_CHAIN, INT_SF_START, FLOAT_START),
    "float -> int+SF": (FLOAT_CHAIN, INT_SF_CHAIN, FLOAT_START, INT_SF_START),
}


@pytest.mark.parametrize("header", [[124, 24]])
def test_header_of_model_124_passes(header):
    check_storage_header(header, INT_SF_START)


@pytest.mark.parametrize("header", [
    [123, 24],   # wrong ID
    [124, 26],   # wrong length
    [24, 124],
])
def test_any_other_header_fails(header):
    with pytest.raises(StorageLayoutChanged, match="register 40343"):
        check_storage_header(header, INT_SF_START)


def _device(chain):
    return SunSpecDevice(register_map(chain, {124: STORAGE_VALUES}))


@pytest.mark.parametrize("switch", SWITCHES)
def test_storage_read_follows_the_moved_model(switch, caplog):
    old_chain, new_chain, old_start, new_start = SWITCHES[switch]
    device = _device(old_chain)
    reader = FroniusModbusStorageReader(StorageModelLocation(device, old_start))
    switch_layout(device, old_chain, new_chain)

    with caplog.at_level(logging.WARNING):
        status = reader.read_storage_status()

    assert reader.storage_start == new_start
    assert status.soc_pct == pytest.approx(6.3)
    assert status.minimum_reserve_pct == pytest.approx(7.0)
    assert f"from header register {old_start - 2} to {new_start - 2}" \
        in caplog.text


def test_storage_read_beyond_the_register_map_also_relocates():
    """float -> int+SF: the old read reaches past the last int+SF register."""
    device = _device(FLOAT_CHAIN)
    reader = FroniusModbusStorageReader(StorageModelLocation(device, FLOAT_START))
    switch_layout(device, FLOAT_CHAIN, INT_SF_CHAIN)

    reader.read_storage_status()

    assert device.read_requests[0] == (FLOAT_START - 2, 26)
    assert max(device.registers) < FLOAT_START - 2 + 26  # exception 2
    assert device.read_requests[-1] == (INT_SF_START - 2, 26)


def test_storage_read_relocates_at_most_once(mocker):
    device = _device(INT_SF_CHAIN)
    reader = FroniusModbusStorageReader(StorageModelLocation(device, INT_SF_START))
    # The chain still says 40345, but the header there is wrong
    device.registers[INT_SF_START - 2] = 0
    relocate = mocker.spy(reader.location, "relocate")

    with pytest.raises(SunSpecError):
        reader.read_storage_status()

    assert relocate.call_count == 1


def test_storage_read_fails_if_model_124_is_gone(caplog):
    device = _device(INT_SF_CHAIN)
    reader = FroniusModbusStorageReader(StorageModelLocation(device, INT_SF_START))
    device.registers.clear()
    device.registers.update(register_map(INT_SF_CHAIN[:-1]))

    with caplog.at_level(logging.ERROR):
        with pytest.raises(SunSpecError, match="124 not found"):
            reader.read_storage_status()

    assert any(record.levelname == "ERROR" for record in caplog.records)


# Through the real factory and driver. Expected addresses are absolute.

COMMANDS = {
    "force_charge": ("set_mode_force_charge", (2560,), [
        (40360, 1), (40358, 900), (40355, 65536 - 2500), (40356, 10000),
        (40348, 2)]),
    "avoid_discharge": ("set_mode_avoid_discharge", (), [
        (40358, 900), (40355, 0), (40356, 10000), (40348, 2)]),
    "limit_battery_charge": ("set_mode_limit_battery_charge", (2560,), [
        (40358, 900), (40355, 10000), (40356, 2500), (40348, 1)]),
    "allow_discharge": ("set_mode_allow_discharge", (), [
        (40348, 0), (40355, 10000), (40356, 10000), (40358, 0)]),
    "shutdown": ("shutdown", (), [
        (40348, 0), (40355, 10000), (40356, 10000), (40358, 0)]),
}


def _create(mocker, *devices, **config):
    mocker.patch(
        "batcontrol.inverter.inverter.FroniusModbusTcpTransport",
        side_effect=list(devices),
    )
    return Inverter.create_inverter({
        "type": "fronius-modbus",
        "address": "192.0.2.1",
        "capacity": 10240,
        "max_grid_charge_rate": 5120,
        "revert_seconds": 900,
        "enable_resilient_wrapper": False,
        **config,
    }, inverter_num=0)


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("switch", SWITCHES)
def test_commands_follow_the_moved_model_while_a_mode_is_active(
        mocker, switch, command):
    old_chain, new_chain, old_start, new_start = SWITCHES[switch]
    device = _device(old_chain)
    inverter = _create(mocker, device)
    inverter.set_mode_force_charge(2560)  # active mode before the switch
    switch_layout(device, old_chain, new_chain)
    device.writes.clear()
    name, args, expected = COMMANDS[command]

    getattr(inverter, name)(*args)

    assert device.writes == [
        (register - INT_SF_START + new_start, value)
        for register, value in expected]
    # WChaMax and MinRsvPct of the new layout are untouched
    values = storage_values(device.registers, new_chain)
    assert values[0] == 10240
    assert values[5] == 700


@pytest.mark.parametrize("command", COMMANDS)
def test_nothing_is_written_if_the_chain_is_unusable_after_a_switch(
        mocker, command, caplog):
    device = _device(INT_SF_CHAIN)
    inverter = _create(mocker, device)
    device.registers.clear()  # e.g. the Modbus server restarts
    device.registers.update({40000: 0, 40001: 0})
    name, args, _expected = COMMANDS[command]

    with caplog.at_level(logging.ERROR):
        if name == "shutdown":
            inverter.shutdown()  # never raises
        else:
            with pytest.raises(SunSpecError, match="No SunSpec marker"):
                getattr(inverter, name)(*args)

    assert not device.writes
    assert "not usable after a failed operation" in caplog.text


@pytest.mark.parametrize("command", COMMANDS)
def test_commands_relocate_at_most_once(mocker, command):
    device = _device(INT_SF_CHAIN)
    inverter = _create(mocker, device)
    device.registers[INT_SF_START - 2] = 0
    # Relocating finds nothing better, so the header stays wrong
    relocate = mocker.patch.object(inverter.control.location, "relocate")
    inverter.control.update_inverter_max_charge_rate(10240)
    inverter._storage_read_attempted = True  # only the write, no WChaMax read
    inverter.control.grid_charge_setting.original = 0  # no ChaGriSet read
    name, args, _expected = COMMANDS[command]

    if name == "shutdown":
        inverter.shutdown()  # never raises
    else:
        with pytest.raises(StorageLayoutChanged):
            getattr(inverter, name)(*args)

    assert relocate.call_count == 1
    assert not device.writes


def test_write_error_is_raised_unchanged_if_the_layout_is_the_same(mocker):
    """E.g. "Allow Control" is off: no layout change, nothing repeated."""
    device = _device(INT_SF_CHAIN)
    inverter = _create(mocker, device)
    error = RuntimeError("Modbus exception: 3")
    mocker.patch.object(device, "write_registers", side_effect=error)

    with pytest.raises(RuntimeError) as raised:
        inverter.set_mode_avoid_discharge()

    assert raised.value is error
    assert device.write_registers.call_count == 1
    assert inverter.control.storage_start == INT_SF_START


@pytest.mark.parametrize("code, cause", [
    (1, "Allow Control"),
    (2, "Allow Control"),
    (3, "does not accept the value"),
    (4, "internal error"),
])
def test_refused_write_names_the_likely_cause(mocker, caplog, code, cause):
    """Issue #542: a refused write says why, the error stays unchanged."""
    device = _device(INT_SF_CHAIN)
    inverter = _create(mocker, device)
    error = modbus_exception(code, WRITE_SINGLE_REGISTER, INT_SF_START + 12)
    mocker.patch.object(device, "write_registers", side_effect=error)

    with caplog.at_level(logging.ERROR):
        with pytest.raises(ModbusRequestRejected) as raised:
            inverter.set_mode_avoid_discharge()

    assert raised.value is error
    assert device.write_registers.call_count == 1
    assert "refused a battery control write" in caplog.text
    assert cause in caplog.text


def test_refused_read_is_no_write_problem(mocker, caplog):
    device = _device(INT_SF_CHAIN)
    inverter = _create(mocker, device)
    error = modbus_exception(2, READ_HOLDING_REGISTERS, INT_SF_START - 2)
    mocker.patch.object(device, "read_registers", side_effect=error)
    mocker.patch.object(inverter.control.location, "relocate",
                        return_value=False)

    with pytest.raises(ModbusRequestRejected):
        inverter.set_mode_avoid_discharge()

    assert "battery control write" not in caplog.text


class SwitchingDevice(SunSpecDevice):
    """Switches int+SF -> float after the first write of a batch."""

    def __init__(self):
        super().__init__(register_map(INT_SF_CHAIN, {124: STORAGE_VALUES}))
        self.switch_after_write = False

    def write_registers(self, writes):
        super().write_registers(writes[:1])
        if self.switch_after_write:
            self.switch_after_write = False
            switch_layout(self, INT_SF_CHAIN, FLOAT_CHAIN)
        super().write_registers(writes[1:])


def test_switch_during_a_batch_is_reported_and_the_batch_repeated(
        mocker, caplog):
    device = SwitchingDevice()
    inverter = _create(mocker, device)
    device.switch_after_write = True

    with caplog.at_level(logging.ERROR):
        inverter.set_mode_avoid_discharge()

    expected = COMMANDS["avoid_discharge"][2]
    assert device.writes == [
        *expected,  # the rest went to the old addresses
        *[(register + 10, value) for register, value in expected],
    ]
    assert "layout changed while writing" in caplog.text
    assert "[40358, 40355, 40356, 40348]" in caplog.text


def test_chagriset_is_restored_at_the_new_place_after_a_switch(mocker):
    # Issue #547: a restore that went to the old addresses does not count
    device = SwitchingDevice()
    device.registers[INT_SF_START + 15] = 0  # ChaGriSet found at startup
    inverter = _create(mocker, device)
    inverter.get_SOC()
    inverter.set_mode_force_charge(2560)
    device.writes.clear()
    device.switch_after_write = True

    inverter.set_mode_allow_discharge()

    assert (FLOAT_START + 15, 0) in device.writes
    assert storage_values(device.registers, FLOAT_CHAIN)[15] == 0
    assert inverter.control.grid_charge_setting.value_to_restore() is None


def test_grid_status_follows_the_switch_of_inverter_and_meter(mocker):
    inverter_device = SunSpecDevice(register_map(INT_SF_CHAIN, {
        124: STORAGE_VALUES, 103: {14: 5000, 15: 65534}}))
    meter_device = SunSpecDevice(register_map(
        INT_SF_METER_CHAIN, {203: {14: 5000, 15: 65534}}))
    inverter = _create(mocker, inverter_device, meter_device,
                       backup_mode_safety_enabled=True)
    inverter.set_mode_avoid_discharge()
    assert inverter_device.writes[-1] == (40348, 2)

    # One setting switches both; 50.0 Hz as float32 is 0x4248 0x0000
    switch_layout(inverter_device, INT_SF_CHAIN, FLOAT_CHAIN,
                  {113: {22: 0x4248, 23: 0}})
    meter_device.registers.clear()
    meter_device.registers.update(register_map(
        FLOAT_METER_CHAIN, {213: {24: 0x4248, 25: 0}}))
    inverter.get_SOC()  # finds the new place of model 124
    inverter_device.writes.clear()

    inverter.set_mode_avoid_discharge()

    # Restrictive mode still allowed: both frequencies read as 50 Hz
    assert inverter_device.writes == [
        (40368, 900), (40365, 0), (40366, 10000), (40358, 2)]
    assert (40093, 2) in inverter_device.read_requests  # Hz of model 113
    assert meter_device.read_requests[-1] == (40095, 2)


def test_grid_status_is_read_from_the_new_layout_after_a_switch(mocker):
    """Issue #551: switch after the last storage read, before the command.

    The registers of the old frequency addresses still decode to 50 Hz,
    but in the new layout the meter reads 0 Hz: the grid is gone. The
    decision has to be made with the new layout, so allow-discharge is
    written, not the restrictive mode.
    """
    inverter_device = SunSpecDevice(register_map(INT_SF_CHAIN, {
        124: STORAGE_VALUES, 103: {14: 5000, 15: 65534}}))
    meter_device = SunSpecDevice(register_map(
        INT_SF_METER_CHAIN, {203: {14: 5000, 15: 65534}}))
    inverter = _create(mocker, inverter_device, meter_device,
                       backup_mode_safety_enabled=True)
    inverter.set_mode_avoid_discharge()  # finds the models of both devices
    assert inverter_device.writes[-1] == (40348, 2)
    inverter.get_SOC()  # last storage read before the switch

    # int+SF 50 Hz at the old addresses (offset 14), float 50 Hz in the
    # inverter and 0 Hz in the meter at the new ones
    switch_layout(inverter_device, INT_SF_CHAIN, FLOAT_CHAIN,
                  {113: {14: 5000, 15: 65534, 22: 0x4248, 23: 0}})
    meter_device.registers.clear()
    meter_device.registers.update(register_map(
        FLOAT_METER_CHAIN, {213: {14: 5000, 15: 65534}}))
    inverter_device.writes.clear()

    inverter.set_mode_avoid_discharge()

    expected = COMMANDS["allow_discharge"][2]
    assert inverter_device.writes == [
        (register + 10, value) for register, value in expected]
    assert meter_device.read_requests[-1] == (40095, 2)  # Hz of model 213


def test_startup_logs_where_model_124_is(mocker, caplog):
    with caplog.at_level(logging.INFO, logger="batcontrol.inverter.inverter"):
        _create(mocker, _device(FLOAT_CHAIN))

    record = next(record for record in caplog.records
                  if "storage model 124" in record.getMessage())
    assert record.levelname == "INFO"
    assert record.getMessage() == (
        "Fronius Modbus storage model 124: header at register 40353, data "
        "(WChaMax) from register 40355, SunSpec models: (1,65) (113,60) "
        "(120,26) (121,30) (122,44) (123,24) (160,88) (124,24)")


def test_startup_closes_both_transports_without_inverter_frequency_model(
        mocker):
    chain = [(1, 65), (124, 24)]  # no inverter frequency model
    inverter_device = SunSpecDevice(register_map(chain))
    meter_device = SunSpecDevice(register_map(INT_SF_METER_CHAIN))

    with pytest.raises(SunSpecError, match="No SunSpec inverter model"):
        _create(mocker, inverter_device, meter_device,
                backup_mode_safety_enabled=True)

    assert inverter_device.close_count == 1
    assert meter_device.close_count == 1
