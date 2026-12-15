import math
import struct

import pytest

from batcontrol.inverter.fronius_modbus.grid_status import (
    GRID_FREQUENCY_TOLERANCE_HZ,
    NOMINAL_GRID_FREQUENCIES_HZ,
    FroniusModbusGridStatus,
    FroniusModbusGridStatusReader,
    infer_grid_status,
)
from batcontrol.inverter.fronius_modbus.sunspec import (
    SunSpecError,
    read_model_chain,
)

from .sunspec_device import (
    FLOAT_CHAIN,
    FLOAT_METER_CHAIN,
    INT_SF_CHAIN,
    INT_SF_METER_CHAIN,
    SunSpecDevice,
    register_map,
)


def test_infers_on_grid_operating_from_meter_and_inverter_frequency():
    assert infer_grid_status(
        inverter_frequency_hz=49.91,
        meter_frequency_hz=49.90,
    ) == FroniusModbusGridStatus.ON_GRID_OPERATING


def test_infers_off_grid_operating_when_meter_is_offline_and_inverter_is_running():
    assert infer_grid_status(
        inverter_frequency_hz=53.0,
        meter_frequency_hz=0.0,
    ) == FroniusModbusGridStatus.OFF_GRID_OPERATING


def test_infers_on_grid_when_meter_is_online_and_inverter_is_sleeping():
    assert infer_grid_status(
        inverter_frequency_hz=0.0,
        meter_frequency_hz=49.90,
    ) == FroniusModbusGridStatus.ON_GRID


def test_infers_off_grid_when_meter_and_inverter_are_offline():
    assert infer_grid_status(
        inverter_frequency_hz=0.0,
        meter_frequency_hz=0.0,
    ) == FroniusModbusGridStatus.OFF_GRID


def test_infers_unknown_when_frequency_combination_is_not_understood():
    assert infer_grid_status(
        inverter_frequency_hz=60.0,
        meter_frequency_hz=49.90,
    ) == FroniusModbusGridStatus.UNKNOWN


@pytest.mark.parametrize("nominal", NOMINAL_GRID_FREQUENCIES_HZ)
@pytest.mark.parametrize("sign", [-1, 1])
def test_infers_on_grid_operating_at_grid_frequency_tolerance_boundaries(
    nominal, sign,
):
    boundary_frequency = nominal + sign * GRID_FREQUENCY_TOLERANCE_HZ
    assert infer_grid_status(
        inverter_frequency_hz=boundary_frequency,
        meter_frequency_hz=boundary_frequency,
    ) == FroniusModbusGridStatus.ON_GRID_OPERATING
    assert infer_grid_status(
        inverter_frequency_hz=boundary_frequency,
        meter_frequency_hz=boundary_frequency,
        nominal_hz=nominal,
    ) == FroniusModbusGridStatus.ON_GRID_OPERATING


# Issue #549: 60 Hz grids, nominal frequency detected from the meter

@pytest.mark.parametrize("inverter_hz, meter_hz, expected", [
    (59.98, 60.01, FroniusModbusGridStatus.ON_GRID_OPERATING),
    (0.0, 60.01, FroniusModbusGridStatus.ON_GRID),
    (61.5, 0.0, FroniusModbusGridStatus.OFF_GRID_OPERATING),
    (0.0, 0.0, FroniusModbusGridStatus.OFF_GRID),
    # the inverter has to run at the frequency the meter reads
    (50.0, 60.0, FroniusModbusGridStatus.UNKNOWN),
    (60.0, 50.0, FroniusModbusGridStatus.UNKNOWN),
    # between the two grids: never on-grid
    (55.0, 55.0, FroniusModbusGridStatus.OFF_GRID_OPERATING),
])
def test_infers_status_in_60_hz_grids(inverter_hz, meter_hz, expected):
    assert infer_grid_status(inverter_hz, meter_hz) == expected


@pytest.mark.parametrize("inverter_hz, meter_hz, expected", [
    # once a 50 Hz grid is known, 60 Hz is no grid
    (60.0, 60.0, FroniusModbusGridStatus.UNKNOWN),
    (0.0, 60.0, FroniusModbusGridStatus.UNKNOWN),
    # meter offline: island only within 5 Hz of 50 Hz
    (56.0, 0.0, FroniusModbusGridStatus.UNKNOWN),
    (53.0, 0.0, FroniusModbusGridStatus.OFF_GRID_OPERATING),
    (49.9, 50.1, FroniusModbusGridStatus.ON_GRID_OPERATING),
])
def test_known_nominal_frequency_accepts_only_that_grid(
        inverter_hz, meter_hz, expected):
    assert infer_grid_status(inverter_hz, meter_hz, nominal_hz=50.0) \
        == expected


def _float_words(frequency):
    return struct.unpack(">HH", struct.pack(">f", frequency))


def _device(chain, frequency):
    """Device with a frequency in Hz; None: value not available."""
    model_id = chain[1][0]
    if model_id in (101, 102, 103, 201, 202, 203, 204):
        values = ([0xFFFF, 0x8000] if frequency is None
                  else [round(frequency * 100), 65534])
        offset = 14
    else:
        values = _float_words(math.nan if frequency is None else frequency)
        offset = 22 if model_id in (111, 112, 113) else 24
    return SunSpecDevice(register_map(
        chain, {model_id: {offset: values[0], offset + 1: values[1]}}))


def _reader(inverter, meter):
    reader = FroniusModbusGridStatusReader(
        inverter, meter, read_model_chain(inverter))
    inverter.read_requests.clear()
    return reader


@pytest.mark.parametrize("inverter_chain, meter_chain, registers", [
    (INT_SF_CHAIN, INT_SF_METER_CHAIN, (40085, 40085)),
    (FLOAT_CHAIN, FLOAT_METER_CHAIN, (40093, 40095)),
    # single and split phase, other meter types
    ([(1, 65), (101, 50)], [(1, 65), (201, 105)], (40085, 40085)),
    ([(1, 65), (102, 50)], [(1, 65), (202, 105)], (40085, 40085)),
    ([(1, 65), (102, 50)], [(1, 65), (204, 105)], (40085, 40085)),
    ([(1, 65), (111, 60)], [(1, 65), (211, 124)], (40093, 40095)),
    ([(1, 65), (112, 60)], [(1, 65), (212, 124)], (40093, 40095)),
    ([(1, 65), (112, 60)], [(1, 65), (214, 124)], (40093, 40095)),
])
def test_grid_status_reader_reads_frequencies_of_both_layouts(
        inverter_chain, meter_chain, registers):
    inverter = _device(inverter_chain, 49.91)
    meter = _device(meter_chain, 49.90)

    status = _reader(inverter, meter).read_grid_status()

    assert status.status == FroniusModbusGridStatus.ON_GRID_OPERATING
    assert status.inverter_frequency_hz == pytest.approx(49.91)
    assert status.meter_frequency_hz == pytest.approx(49.90)
    assert inverter.read_requests == [(registers[0], 2)]
    assert meter.read_requests[-1] == (registers[1], 2)


@pytest.mark.parametrize("inverter_hz, meter_hz, expected", [
    (None, 50.0, FroniusModbusGridStatus.ON_GRID),
    (53.0, None, FroniusModbusGridStatus.OFF_GRID_OPERATING),
    (None, None, FroniusModbusGridStatus.OFF_GRID),
])
@pytest.mark.parametrize("inverter_chain, meter_chain", [
    (INT_SF_CHAIN, INT_SF_METER_CHAIN),
    (FLOAT_CHAIN, FLOAT_METER_CHAIN),
])
def test_unavailable_frequency_counts_as_not_running_in_both_layouts(
        inverter_chain, meter_chain, inverter_hz, meter_hz, expected):
    reader = _reader(
        _device(inverter_chain, inverter_hz), _device(meter_chain, meter_hz))

    assert reader.read_grid_status().status == expected


def test_meter_chain_is_read_once_and_retried_after_a_failure():
    meter = _device(FLOAT_METER_CHAIN, 50.0)
    registers, meter.registers = meter.registers, {}
    reader = _reader(_device(FLOAT_CHAIN, 50.0), meter)  # meter is offline

    with pytest.raises(SunSpecError):
        reader.read_grid_status()

    meter.registers = registers
    reader.read_grid_status()
    meter.read_requests.clear()
    status = reader.read_grid_status()

    assert status.status == FroniusModbusGridStatus.ON_GRID_OPERATING
    assert meter.read_requests == [(40095, 2)]


def test_missing_frequency_model_is_reported_with_the_chain():
    inverter = _device(INT_SF_CHAIN, 50.0)

    with pytest.raises(SunSpecError, match=r"inverter model .*\(1,65\) \(203"):
        FroniusModbusGridStatusReader(
            inverter,
            inverter,
            read_model_chain(_device(INT_SF_METER_CHAIN, 50.0)),
        )
    with pytest.raises(SunSpecError, match=r"meter model .*\(1,65\) \(103"):
        _reader(inverter, inverter).read_grid_status()


@pytest.mark.parametrize("nominal", NOMINAL_GRID_FREQUENCIES_HZ)
def test_reader_detects_the_grid_frequency_once_and_keeps_it(
        nominal, caplog):
    inverter = _device(INT_SF_CHAIN, nominal - 0.05)
    meter = _device(INT_SF_METER_CHAIN, nominal + 0.05)
    reader = _reader(inverter, meter)
    assert reader.nominal_frequency_hz is None

    with caplog.at_level("INFO"):
        status = reader.read_grid_status()

    assert status.status == FroniusModbusGridStatus.ON_GRID_OPERATING
    assert reader.nominal_frequency_hz == nominal
    assert f"{nominal:.0f} Hz grid" in caplog.text

    # The other nominal frequency is never taken for the grid afterwards
    other = 110.0 - nominal
    for device in (inverter, meter):
        device.registers[40085] = round(other * 100)
    reader.layout_changed(read_model_chain(inverter))

    assert reader.read_grid_status().status == FroniusModbusGridStatus.UNKNOWN
    assert reader.nominal_frequency_hz == nominal


def test_reader_does_not_detect_a_grid_frequency_while_off_grid():
    reader = _reader(_device(INT_SF_CHAIN, 51.5), _device(
        INT_SF_METER_CHAIN, None))

    assert reader.read_grid_status().status \
        == FroniusModbusGridStatus.OFF_GRID_OPERATING
    assert reader.nominal_frequency_hz is None
