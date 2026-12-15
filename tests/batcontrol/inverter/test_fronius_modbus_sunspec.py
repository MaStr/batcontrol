"""Register addresses come from the SunSpec model chain (issue #538)."""

from unittest.mock import MagicMock

import pytest

from batcontrol.inverter.exceptions import InverterRequestRejected
from batcontrol.inverter.fronius_modbus.sunspec import (
    MAX_MODELS,
    SunSpecError,
    SunSpecReadRejected,
    SunSpecModel,
    find_storage_model,
    read_model_chain,
)
from batcontrol.inverter.fronius_modbus.tcp_transport import (
    READ_HOLDING_REGISTERS,
    modbus_exception,
)
from batcontrol.inverter.inverter import Inverter

from .sunspec_device import (
    FLOAT_CHAIN,
    INT_SF_CHAIN,
    STORAGE_VALUES,
    SunSpecDevice,
    register_map,
)


@pytest.mark.parametrize("chain, grid_start, storage_start", [
    (INT_SF_CHAIN, 40071, 40345),
    (FLOAT_CHAIN, 40071, 40355),
])
def test_reads_chain_up_to_the_end_model(chain, grid_start, storage_start):
    models = read_model_chain(SunSpecDevice(register_map(chain)))

    assert [(model.model_id, model.length) for model in models] == chain
    assert models[1].start == grid_start
    assert find_storage_model(models) == SunSpecModel(124, 24, storage_start)


def test_rejects_device_without_sunspec_marker():
    registers = register_map(INT_SF_CHAIN)
    registers[40001] = 0

    with pytest.raises(SunSpecError, match="No SunSpec marker"):
        read_model_chain(SunSpecDevice(registers))


def test_read_error_names_the_models_found_so_far():
    registers = register_map([(1, 65), (103, 50)])
    del registers[40121]  # header behind model 103

    with pytest.raises(SunSpecError) as error:
        read_model_chain(SunSpecDevice(registers))

    assert "at register 40121: Modbus exception 2 (illegal data address)" in str(
        error.value)
    assert "(1,65) (103,50)" in str(error.value)


def test_connection_error_is_not_reported_as_sunspec_error(mocker):
    transport = mocker.Mock()
    transport.read_registers.side_effect = TimeoutError("timed out")

    with pytest.raises(TimeoutError):
        read_model_chain(transport)


def test_chain_without_end_is_bounded():
    device = SunSpecDevice(register_map([(0, 0)] * (MAX_MODELS + 10)))

    with pytest.raises(SunSpecError, match="has no end"):
        read_model_chain(device)

    assert len(device.read_requests) == MAX_MODELS + 1


def test_chain_beyond_the_address_space_is_rejected():
    device = SunSpecDevice(register_map([(1, 65), (103, 60000)]))

    with pytest.raises(SunSpecError, match="has no end"):
        read_model_chain(device)


@pytest.mark.parametrize("chain, problem", [
    ([(1, 65), (103, 50)], "model 124 not found"),
    ([(1, 65), (103, 50), (124, 26)], "model 124 has length 26, expected 24"),
])
def test_storage_model_must_exist_with_known_length(chain, problem):
    models = read_model_chain(SunSpecDevice(register_map(chain)))

    with pytest.raises(SunSpecError) as error:
        find_storage_model(models)

    assert problem in str(error.value)
    for model_id, length in chain:
        assert f"({model_id},{length})" in str(error.value)


# From here on: the real factory and driver against a simulated inverter.
# Expected addresses are absolute on purpose.

def _create(mocker, device):
    mocker.patch(
        "batcontrol.inverter.inverter.FroniusModbusTcpTransport",
        return_value=device,
    )
    return Inverter.create_inverter({
        "type": "fronius-modbus",
        "address": "192.0.2.1",
        "capacity": 10240,
        "max_grid_charge_rate": 5120,
        "revert_seconds": 900,
        "enable_resilient_wrapper": False,
    }, inverter_num=0)


@pytest.fixture(name="layout", params=["int+SF", "float"])
def fixture_layout(request, mocker):
    """(inverter, device, shift of all addresses against int+SF)"""
    chain, shift = {
        "int+SF": (INT_SF_CHAIN, 0),
        "float": (FLOAT_CHAIN, 10),
    }[request.param]
    device = SunSpecDevice(register_map(chain, {124: STORAGE_VALUES}))
    return _create(mocker, device), device, shift


def test_storage_status_is_read_from_the_discovered_model(layout):
    inverter, device, shift = layout
    device.read_requests.clear()

    status = inverter.read_storage_status()

    assert device.read_requests == [(40343 + shift, 26)]
    assert status.max_charge_rate_w == 10240
    assert status.storage_control_mode == 0
    assert status.minimum_reserve_pct == pytest.approx(7.0)
    assert status.soc_pct == pytest.approx(6.3)
    assert status.charge_status == 6
    assert status.discharge_rate_pct == 100
    assert status.charge_rate_pct == 100
    assert status.grid_charging_enabled is True


@pytest.mark.parametrize("command, args, expected", [
    ("set_mode_force_charge", (2560,), [
        (40360, 1), (40358, 900), (40355, 65536 - 2500), (40356, 10000),
        (40348, 2)]),
    ("set_mode_avoid_discharge", (), [
        (40358, 900), (40355, 0), (40356, 10000), (40348, 2)]),
    ("set_mode_limit_battery_charge", (2560,), [
        (40358, 900), (40355, 10000), (40356, 2500), (40348, 1)]),
    ("set_mode_allow_discharge", (), [
        (40348, 0), (40355, 10000), (40356, 10000), (40358, 0)]),
    ("shutdown", (), [
        (40348, 0), (40355, 10000), (40356, 10000), (40358, 0)]),
])
def test_commands_write_to_the_discovered_model(
        layout, command, args, expected):
    inverter, device, shift = layout

    getattr(inverter, command)(*args)

    assert device.writes == [
        (register + shift, value) for register, value in expected]


def test_startup_stops_without_storage_model_and_writes_nothing(
        mocker, caplog):
    device = SunSpecDevice(register_map(INT_SF_CHAIN[:-1]))

    with pytest.raises(SunSpecError, match=r"124 not found.*\(160,88\)"):
        _create(mocker, device)

    assert not device.writes
    assert device.close_count == 1
    assert "192.0.2.1 cannot be used" in caplog.text


def test_refused_chain_read_stays_a_refusal():
    """Issue #542: a refused chain read is no outage for the wrapper."""
    transport = MagicMock()
    transport.read_registers.side_effect = modbus_exception(
        4, READ_HOLDING_REGISTERS, 40000)

    with pytest.raises(SunSpecReadRejected) as error:
        read_model_chain(transport)

    assert isinstance(error.value, InverterRequestRejected)
    assert isinstance(error.value, SunSpecError)
    assert "at register 40000: Modbus exception 4" in str(error.value)


def test_failed_chain_read_without_refusal_is_no_refusal():
    transport = MagicMock()
    transport.read_registers.side_effect = RuntimeError("Malformed response")

    with pytest.raises(SunSpecError) as error:
        read_model_chain(transport)

    assert not isinstance(error.value, InverterRequestRejected)


# Issue #544: US inverters without battery expose model 124 with length 24,
# but every register is "not supported" (WChaMax 0xFFFF).
def test_startup_stops_when_storage_model_is_not_supported(mocker, caplog):
    device = SunSpecDevice(register_map(
        INT_SF_CHAIN, {124: {**STORAGE_VALUES, 0: 0xFFFF}}))

    with pytest.raises(SunSpecError,
                       match=r"WChaMax reads 0xFFFF\): no battery"):
        _create(mocker, device)

    assert not device.writes
    assert device.close_count == 1
    assert "192.0.2.1 cannot be used" in caplog.text


def test_startup_accepts_wchamax_zero(mocker):
    """WChaMax 0 means the battery is currently not available."""
    device = SunSpecDevice(register_map(
        INT_SF_CHAIN, {124: {**STORAGE_VALUES, 0: 0}}))

    inverter = _create(mocker, device)

    assert inverter.read_storage_status().max_charge_rate_w == 0
