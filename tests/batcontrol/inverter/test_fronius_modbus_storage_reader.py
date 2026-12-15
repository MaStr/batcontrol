import pytest

from batcontrol.inverter.fronius_modbus.reads import FroniusStorageStatus
from batcontrol.inverter.fronius_modbus.storage_reader import FroniusModbusStorageReader
from batcontrol.inverter.fronius_modbus.sunspec import (
    StorageModelLocation,
    SunSpecError,
)
from batcontrol.inverter.fronius_modbus.types import RegisterRead

from .sunspec_device import (
    FLOAT_CHAIN,
    INT_SF_CHAIN,
    STORAGE_VALUES,
    SunSpecDevice,
    register_map,
)


class RecordingModbusTransport:
    def __init__(self, reads: dict[tuple[int, int], RegisterRead]):
        self.reads = reads
        self.read_requests = []

    def read_registers(self, register: int, count: int) -> RegisterRead:
        self.read_requests.append((register, count))
        return self.reads[(register, count)]


def test_reader_reads_storage_status_from_known_block():
    transport = RecordingModbusTransport(
        reads={
            (40343, 26): RegisterRead(
                start_register=40343,
                values=[
                    124,
                    24,
                    10240,
                    0,
                    0,
                    2,
                    0,
                    1000,
                    9700,
                    0,
                    0,
                    3,
                    10000,
                    10000,
                    0,
                    0,
                    0,
                    1,
                    0,
                    0,
                    0,
                    65534,
                    65534,
                    0,
                    0,
                    65534,
                ],
            )
        }
    )
    reader = FroniusModbusStorageReader(StorageModelLocation(transport, 40345))

    status = reader.read_storage_status()

    assert status == FroniusStorageStatus(
        max_charge_rate_w=10240,
        storage_control_mode=2,
        minimum_reserve_pct=10.0,
        soc_pct=97.0,
        charge_status=3,
        discharge_rate_pct=100.0,
        charge_rate_pct=100.0,
        revert_seconds=0,
        grid_charging_enabled=True,
        soc_scale_factor=-2,
        rate_scale_factor=-2,
        min_reserve_scale_factor=-2,
        grid_charge_setting=1,
    )


def test_reader_requests_expected_storage_register_block():
    transport = RecordingModbusTransport(
        reads={
            (40343, 26): RegisterRead(
                start_register=40343,
                values=[124, 24] + [0] * 24,
            )
        }
    )
    reader = FroniusModbusStorageReader(StorageModelLocation(transport, 40345))

    reader.read_storage_status()

    assert transport.read_requests == [(40343, 26)]


def test_reader_decodes_register_block_by_offset():
    transport = RecordingModbusTransport(
        reads={
            (40343, 26): RegisterRead(
                start_register=40343,
                values=[
                    124,
                    24,
                    5000,
                    0,
                    0,
                    2,
                    0,
                    500,
                    2500,
                    0,
                    0,
                    4,
                    59536,
                    10000,
                    0,
                    900,
                    0,
                    1,
                    0,
                    0,
                    0,
                    65534,
                    65534,
                    0,
                    0,
                    65534,
                ],
            )
        }
    )
    reader = FroniusModbusStorageReader(StorageModelLocation(transport, 40345))

    status = reader.read_storage_status()

    assert status.max_charge_rate_w == 5000
    assert status.minimum_reserve_pct == 5.0
    assert status.soc_pct == 25.0
    assert status.charge_status == 4
    assert status.discharge_rate_pct == -60.0
    assert status.charge_rate_pct == 100.0
    assert status.revert_seconds == 900


# Header check (issue #538). The model chain still has model 124 at 40345,
# so the read is not repeated elsewhere and the error is raised unchanged.

def _int_sf_device_answering(block):
    device = SunSpecDevice(register_map(INT_SF_CHAIN, {124: STORAGE_VALUES}))
    read = device.read_registers

    def read_registers(register, count):
        if (register, count) == (40343, 26):
            device.read_requests.append((register, count))
            return RegisterRead(register, block)
        return read(register, count)

    device.read_registers = read_registers
    return device


def _float_block_at_int_sf_address():
    registers = register_map(FLOAT_CHAIN, {124: STORAGE_VALUES})
    return [registers[address] for address in range(40343, 40343 + 26)]


@pytest.mark.parametrize("block", [
    pytest.param([124, 26] + [0] * 24, id="wrong-length"),
    pytest.param([123, 24] + [0] * 24, id="wrong-id"),
    pytest.param(_float_block_at_int_sf_address(), id="float-block"),
])
def test_reader_rejects_a_block_without_the_model_124_header(block):
    device = _int_sf_device_answering(block)
    reader = FroniusModbusStorageReader(StorageModelLocation(device, 40345))

    with pytest.raises(SunSpecError, match="header at register 40343"):
        reader.read_storage_status()

    assert reader.storage_start == 40345
    assert device.read_requests.count((40343, 26)) == 1  # not repeated


def test_reader_raises_modbus_error_unchanged_if_the_layout_is_the_same():
    device = SunSpecDevice(register_map(INT_SF_CHAIN, {124: STORAGE_VALUES}))
    error = RuntimeError("Modbus exception: 4")
    read = device.read_registers
    storage_reads = []

    def read_registers(register, count):
        if count == 26:
            storage_reads.append(register)
            raise error
        return read(register, count)

    device.read_registers = read_registers
    reader = FroniusModbusStorageReader(StorageModelLocation(device, 40345))

    with pytest.raises(RuntimeError) as raised:
        reader.read_storage_status()

    assert raised.value is error
    assert reader.storage_start == 40345
    assert storage_reads == [40343]  # not repeated


# Issue #552: the address of model 124 is required at construction time

def test_reader_without_location_fails_at_once():
    with pytest.raises(TypeError):
        FroniusModbusStorageReader()  # pylint: disable=no-value-for-parameter
    with pytest.raises(TypeError, match="StorageModelLocation"):
        FroniusModbusStorageReader(RecordingModbusTransport(reads={}))


@pytest.mark.parametrize("storage_start", [None, "40345", 40345.0, True])
def test_location_rejects_a_storage_start_that_is_no_int(storage_start):
    with pytest.raises(TypeError, match="storage_start"):
        StorageModelLocation(RecordingModbusTransport(reads={}), storage_start)
