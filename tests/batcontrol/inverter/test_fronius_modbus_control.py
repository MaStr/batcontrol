import pytest

from batcontrol.inverter.fronius_modbus.commands import (
    build_allow_discharge_register_writes,
    build_avoid_discharge_register_writes,
    build_force_charge_register_writes,
    build_limit_battery_charge_register_writes,
)
from batcontrol.inverter.fronius_modbus.control import FroniusModbusControl
from batcontrol.inverter.fronius_modbus.grid_status import FroniusModbusGridStatus
from batcontrol.inverter.fronius_modbus.sunspec import StorageModelLocation
from batcontrol.inverter.fronius_modbus.types import RegisterRead, RegisterWrite

STORAGE_START = 40345


class RecordingModbusTransport:
    def __init__(self):
        self.writes = []

    def read_registers(self, register: int, count: int) -> RegisterRead:
        assert (register, count) == (40343, 2)  # header of model 124
        return RegisterRead(register, [124, 24])

    def write_registers(self, writes: list[RegisterWrite]):
        self.writes.append(writes)


def test_force_charge_writes_command_builder_output():
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START),
        max_charge_rate=5000,
        revert_seconds=900,
    )

    control.set_mode_force_charge(3000)

    assert transport.writes == [
        build_force_charge_register_writes(
            STORAGE_START, 3000, 5000, revert_seconds=900)
    ]


def test_avoid_discharge_writes_command_builder_output():
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START),
        max_charge_rate=5000,
        revert_seconds=900,
    )

    control.set_mode_avoid_discharge()

    assert transport.writes == [
        build_avoid_discharge_register_writes(
            STORAGE_START, revert_seconds=900)
    ]


def test_allow_discharge_writes_command_builder_output():
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START),
        max_charge_rate=5000,
        revert_seconds=900,
    )

    control.set_mode_allow_discharge()

    assert transport.writes == [build_allow_discharge_register_writes(STORAGE_START)]


def test_limit_battery_charge_writes_command_builder_output():
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START),
        max_charge_rate=5000,
        revert_seconds=900,
    )

    control.set_mode_limit_battery_charge(2000)

    assert transport.writes == [
        build_limit_battery_charge_register_writes(
            STORAGE_START, 2000, 5000, revert_seconds=900)
    ]


def test_revert_seconds_defaults_to_zero():
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START), max_charge_rate=5000)

    control.set_mode_force_charge(3000)

    assert transport.writes == [
        build_force_charge_register_writes(
            STORAGE_START, 3000, 5000, revert_seconds=0)
    ]


class StubGridStatusReader:
    def __init__(self, status=None, error=None):
        self.status = status
        self.error = error
        self.read_count = 0

    def read_grid_status(self):
        self.read_count += 1
        if self.error is not None:
            raise self.error
        return self.status


@pytest.mark.parametrize(
    "grid_status",
    [
        FroniusModbusGridStatus.ON_GRID,
        FroniusModbusGridStatus.ON_GRID_OPERATING,
    ],
)
def test_restrictive_modes_write_normally_when_grid_status_is_on_grid(grid_status):
    transport = RecordingModbusTransport()
    grid_status_reader = StubGridStatusReader(grid_status)
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START),
        max_charge_rate=5000,
        revert_seconds=900,
        grid_status_reader=grid_status_reader,
    )

    control.set_mode_avoid_discharge()

    assert transport.writes == [
        build_avoid_discharge_register_writes(
            STORAGE_START, revert_seconds=900)
    ]
    assert grid_status_reader.read_count == 1


def test_restrictive_modes_fail_open_to_allow_discharge_when_off_grid():
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START),
        max_charge_rate=5000,
        revert_seconds=900,
        grid_status_reader=StubGridStatusReader(FroniusModbusGridStatus.OFF_GRID_OPERATING),
    )

    control.set_mode_avoid_discharge()

    assert transport.writes == [build_allow_discharge_register_writes(STORAGE_START)]


def test_force_charge_fails_open_to_allow_discharge_when_grid_status_is_unknown():
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START),
        max_charge_rate=5000,
        revert_seconds=900,
        grid_status_reader=StubGridStatusReader(FroniusModbusGridStatus.UNKNOWN),
    )

    control.set_mode_force_charge(3000)

    assert transport.writes == [build_allow_discharge_register_writes(STORAGE_START)]


def test_limit_battery_charge_fails_open_when_grid_status_reader_fails():
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START),
        max_charge_rate=5000,
        revert_seconds=900,
        grid_status_reader=StubGridStatusReader(error=RuntimeError("read failed")),
    )

    control.set_mode_limit_battery_charge(2000)

    assert transport.writes == [build_allow_discharge_register_writes(STORAGE_START)]


def test_allow_discharge_does_not_require_grid_status():
    transport = RecordingModbusTransport()
    grid_status_reader = StubGridStatusReader(error=RuntimeError("read failed"))
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START),
        max_charge_rate=5000,
        grid_status_reader=grid_status_reader,
    )

    control.set_mode_allow_discharge()

    assert transport.writes == [build_allow_discharge_register_writes(STORAGE_START)]
    assert grid_status_reader.read_count == 0


# Issue #496: InWRte/OutWRte are percentages of WChaMax, the configured
# max_grid_charge_rate only caps the requested rate.

@pytest.mark.parametrize(
    "requested, expected_pct_value",
    [
        (2500, 2441),   # 2500 / 10240 = 24.41 %, not 50 %
        (6000, 4882),   # capped at 5000 W config: 5000 / 10240 = 48.83 %
    ],
)
def test_force_charge_converts_against_wchamax(requested, expected_pct_value):
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START), max_charge_rate=5000)
    control.update_inverter_max_charge_rate(10240)

    control.set_mode_force_charge(requested)

    assert transport.writes == [
        build_force_charge_register_writes(
            STORAGE_START, min(requested, 5000), 10240, revert_seconds=0
        )
    ]
    outwrte = {w.register: w.value for w in transport.writes[0]}[40355]
    assert outwrte == (-expected_pct_value) & 0xFFFF


def test_limit_battery_charge_converts_against_wchamax():
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START), max_charge_rate=5000)
    control.update_inverter_max_charge_rate(10240)

    control.set_mode_limit_battery_charge(2500)

    inwrte = {w.register: w.value for w in transport.writes[0]}[40356]
    assert inwrte == 2441


def test_hardware_verified_values_from_issue_496():
    # GEN24 8.0 Plus, BYD HVM 19.3: WChaMax 17920 W, measured 3000/6500 W.
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START), max_charge_rate=6500)
    control.update_inverter_max_charge_rate(17920)

    control.set_mode_force_charge(3000)
    control.set_mode_force_charge(6500)

    outwrte = [{w.register: w.value for w in ws}[40355] for ws in transport.writes]
    assert outwrte == [(-1674) & 0xFFFF, (-3627) & 0xFFFF]


def test_configured_limit_caps_rate_when_above_wchamax():
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START), max_charge_rate=12000)
    control.update_inverter_max_charge_rate(10240)

    control.set_mode_force_charge(11000)

    outwrte = {w.register: w.value for w in transport.writes[0]}[40355]
    assert outwrte == (-10000) & 0xFFFF


@pytest.mark.parametrize("wchamax", [None, 0])
def test_falls_back_to_configured_rate_without_wchamax(wchamax, caplog):
    transport = RecordingModbusTransport()
    control = FroniusModbusControl(
        StorageModelLocation(transport, STORAGE_START), max_charge_rate=5000)
    control.update_inverter_max_charge_rate(wchamax)

    with caplog.at_level("WARNING"):
        control.set_mode_force_charge(2500)
        control.set_mode_force_charge(2500)

    assert transport.writes == [
        build_force_charge_register_writes(
            STORAGE_START, 2500, 5000, revert_seconds=0)
    ] * 2
    fallback_warnings = [r for r in caplog.records if "WChaMax unknown" in r.message]
    assert len(fallback_warnings) == 1


def test_warns_when_configured_rate_exceeds_wchamax(caplog):
    control = FroniusModbusControl(
        StorageModelLocation(RecordingModbusTransport(), STORAGE_START),
        max_charge_rate=12000)

    with caplog.at_level("WARNING"):
        control.update_inverter_max_charge_rate(10240)
        control.update_inverter_max_charge_rate(10240)

    warnings = [r for r in caplog.records if "exceeds the inverter" in r.message]
    assert len(warnings) == 1


def test_no_warning_when_configured_rate_below_wchamax(caplog):
    control = FroniusModbusControl(
        StorageModelLocation(RecordingModbusTransport(), STORAGE_START),
        max_charge_rate=5000)

    with caplog.at_level("WARNING"):
        control.update_inverter_max_charge_rate(10240)

    assert not [r for r in caplog.records if r.levelname == "WARNING"]


# Issue #552: the address of model 124 is required at construction time

def test_control_without_location_fails_at_once():
    with pytest.raises(TypeError):
        FroniusModbusControl(max_charge_rate=5000)  # pylint: disable=no-value-for-parameter
    with pytest.raises(TypeError, match="StorageModelLocation"):
        FroniusModbusControl(RecordingModbusTransport(), max_charge_rate=5000)
