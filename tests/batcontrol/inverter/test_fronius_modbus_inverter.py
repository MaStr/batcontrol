from __future__ import annotations

import logging

import pytest

from batcontrol.inverter.exceptions import InverterRejectedError
from batcontrol.inverter.fronius_modbus.inverter import FroniusModbusInverter
from batcontrol.inverter.fronius_modbus.reads import StorageValueUnavailable
from batcontrol.inverter.resilient_wrapper import ResilientInverterWrapper
from batcontrol.inverter.fronius_modbus.types import RegisterRead, RegisterWrite


class RecordingModbusTransport:
    def __init__(
        self,
        reads: dict[tuple[int, int], RegisterRead] | None = None,
        write_error: Exception | None = None,
    ):
        self.reads = reads or {}
        self.write_error = write_error
        self.read_requests = []
        self.writes = []
        self.events = []
        self.close_count = 0

    def read_registers(self, register: int, count: int) -> RegisterRead:
        if (register, count) == (40343, 2):  # header check before a write
            return RegisterRead(register, [124, 24])
        self.read_requests.append((register, count))
        return self.reads[(register, count)]

    def write_registers(self, writes: list[RegisterWrite]):
        self.events.append("write")
        if self.write_error is not None:
            raise self.write_error
        self.writes.append(writes)

    def close(self):
        self.events.append("close")
        self.close_count += 1


def test_inverter_reads_soc_via_storage_reader():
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
    inverter = FroniusModbusInverter(
        transport,
        max_charge_rate=5000,
        storage_start=40345,
        min_soc=10,
        max_soc=95,
    )

    assert inverter.get_SOC() == 97.0


def test_inverter_delegates_force_charge_to_control_layer():
    transport = RecordingModbusTransport()
    inverter = FroniusModbusInverter(
        transport,
        max_charge_rate=5000,
        storage_start=40345,
        revert_seconds=900,
    )

    inverter.set_mode_force_charge(3000)

    assert transport.writes == [
        [
            RegisterWrite(40360, 1),
            RegisterWrite(40358, 900),
            RegisterWrite(40355, 59536),
            RegisterWrite(40356, 10000),
            RegisterWrite(40348, 2),
        ]
    ]


def test_inverter_exposes_configured_capacity_limits_for_baseclass_math():
    transport = RecordingModbusTransport()
    inverter = FroniusModbusInverter(
        transport,
        max_charge_rate=5000,
        storage_start=40345,
        capacity=10000,
        min_soc=10,
        max_soc=95,
    )

    assert inverter.get_capacity() == 10000
    assert inverter.min_soc == 10
    assert inverter.max_soc == 95


def test_inverter_exposes_configured_max_grid_charge_rate():
    transport = RecordingModbusTransport()
    inverter = FroniusModbusInverter(
        transport,
        max_charge_rate=5000,
        storage_start=40345,
    )

    assert inverter.max_grid_charge_rate == 5000


def test_inverter_defaults_to_common_soc_limits():
    transport = RecordingModbusTransport()
    inverter = FroniusModbusInverter(
        transport,
        max_charge_rate=5000,
        storage_start=40345,
        capacity=10000,
    )

    assert inverter.min_soc == 5
    assert inverter.max_soc == 100


def test_inverter_uses_default_soc_limits_in_baseclass_math():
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
                    6500,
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
    inverter = FroniusModbusInverter(
        transport,
        max_charge_rate=5000,
        storage_start=40345,
        capacity=10000,
    )

    assert inverter.get_stored_energy() == 6500
    assert inverter.get_stored_usable_energy() == 6000
    assert inverter.get_free_capacity() == 3500


def test_inverter_exposes_decoded_storage_status():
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
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    status = inverter.read_storage_status()

    assert status.soc_pct == 97.0
    assert status.max_charge_rate_w == 10240
    assert status.minimum_reserve_pct == 10.0


def test_inverter_reads_max_charge_rate_from_storage_status():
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
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    assert inverter.get_max_charge_rate() == 10240


def test_inverter_reports_grid_charging_enabled_from_storage_status():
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
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    assert inverter.is_grid_charging_enabled() is True


def test_inverter_reads_min_reserve_soc_from_storage_status():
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
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    assert inverter.get_min_reserve_soc() == 10.0


def test_inverter_reads_charge_status_from_storage_status():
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
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    assert inverter.get_charge_status() == 3



def test_shutdown_restores_automatic_mode_before_closing_transport():
    transport = RecordingModbusTransport()
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    inverter.shutdown()

    assert transport.writes == [[
        RegisterWrite(40348, 0),
        RegisterWrite(40355, 10000),
        RegisterWrite(40356, 10000),
        RegisterWrite(40358, 0),
    ]]
    assert transport.events == ["write", "close"]
    assert transport.close_count == 1



def test_shutdown_closes_transport_even_if_reset_to_auto_fails():
    transport = RecordingModbusTransport(write_error=RuntimeError("write failed"))
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    inverter.shutdown()

    assert transport.events == ["write", "close"]
    assert transport.close_count == 1


def test_inverter_passes_grid_status_reader_to_control_layer():
    transport = RecordingModbusTransport()
    grid_status_reader = object()

    inverter = FroniusModbusInverter(
        transport,
        max_charge_rate=5000,
        storage_start=40345,
        grid_status_reader=grid_status_reader,
    )

    assert inverter.control.grid_status_reader is grid_status_reader


def test_shutdown_closes_extra_transports():
    transport = RecordingModbusTransport()
    meter_transport = RecordingModbusTransport()
    inverter = FroniusModbusInverter(
        transport,
        max_charge_rate=5000,
        storage_start=40345,
        extra_transports=[meter_transport],
    )

    inverter.shutdown()

    assert transport.close_count == 1
    assert meter_transport.close_count == 1


def _storage_read(wchamax=10240):
    values = [0] * 24
    values[0] = wchamax
    values[6] = 9700
    values[15] = 1
    values[19] = 65534
    values[20] = 65534
    values[23] = 65534
    return RegisterRead(start_register=40343, values=[124, 24] + values)


def test_storage_read_caches_wchamax_for_rate_conversion():
    transport = RecordingModbusTransport(reads={(40343, 26): _storage_read()})
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    inverter.get_SOC()
    inverter.set_mode_force_charge(2500)

    assert transport.read_requests == [(40343, 26)]
    assert {w.register: w.value for w in transport.writes[0]}[40355] == (-2441) & 0xFFFF


def test_force_charge_reads_wchamax_when_not_cached():
    transport = RecordingModbusTransport(reads={(40343, 26): _storage_read()})
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    inverter.set_mode_limit_battery_charge(2500)

    assert transport.read_requests == [(40343, 26)]
    assert {w.register: w.value for w in transport.writes[0]}[40356] == 2441


def test_force_charge_falls_back_to_config_when_wchamax_unreadable():
    transport = RecordingModbusTransport()  # every read raises KeyError
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    inverter.set_mode_force_charge(2500)

    assert {w.register: w.value for w in transport.writes[0]}[40355] == (-5000) & 0xFFFF


def test_writes_do_not_reread_storage_when_wchamax_is_zero():
    transport = RecordingModbusTransport(reads={(40343, 26): _storage_read(wchamax=0)})
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    inverter.set_mode_force_charge(2500)
    inverter.set_mode_force_charge(2500)
    inverter.set_mode_limit_battery_charge(2500)

    assert transport.read_requests == [(40343, 26)]
    assert {w.register: w.value for w in transport.writes[0]}[40355] == (-5000) & 0xFFFF


def test_writes_do_not_retry_failed_wchamax_read():
    transport = RecordingModbusTransport()  # every read raises KeyError
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    inverter.set_mode_force_charge(2500)
    inverter.set_mode_force_charge(2500)

    assert transport.read_requests == [(40343, 26)]


def _storage_read_with(overrides):
    read = _storage_read()
    values = list(read.values)
    for offset, value in overrides.items():
        values[2 + offset] = value
    return RegisterRead(start_register=40343, values=values)


# Issue #544: an unavailable SoC is never returned as a number
def test_get_soc_raises_when_soc_not_available():
    transport = RecordingModbusTransport(
        reads={(40343, 26): _storage_read_with({6: 0xFFFF})})
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    with pytest.raises(StorageValueUnavailable):
        inverter.get_SOC()


def test_unavailable_soc_is_a_refusal_for_the_resilient_wrapper():
    transport = RecordingModbusTransport(
        reads={(40343, 26): _storage_read_with({6: 0xFFFF})})
    inverter = ResilientInverterWrapper(
        FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345))
    inverter.set_mode_allow_discharge()  # initialized

    with pytest.raises(InverterRejectedError):
        inverter.get_SOC()


def test_unavailable_values_are_returned_as_none():
    transport = RecordingModbusTransport(
        reads={(40343, 26): _storage_read_with(
            {0: 0xFFFF, 5: 0xFFFF, 9: 0xFFFF, 15: 0xFFFF})})
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    assert inverter.get_max_charge_rate() is None
    assert inverter.get_min_reserve_soc() is None
    assert inverter.get_charge_status() is None
    assert inverter.is_grid_charging_enabled() is None


def test_unsupported_wchamax_falls_back_to_configured_rate():
    transport = RecordingModbusTransport(
        reads={(40343, 26): _storage_read_with({0: 0xFFFF})})
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    inverter.set_mode_force_charge(2500)

    assert {w.register: w.value for w in transport.writes[0]}[40355] == (-5000) & 0xFFFF


# Issue #546: rate writes use InOutWRte_SF as read from the inverter
def test_force_charge_uses_rate_scale_factor_read_from_inverter(caplog):
    transport = RecordingModbusTransport(
        reads={(40343, 26): _storage_read_with({0: 5000, 23: 65535})})
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    with caplog.at_level(logging.WARNING):
        inverter.set_mode_force_charge(2500)

    write_map = {w.register: w.value for w in transport.writes[0]}
    assert write_map[40355] == (-500) & 0xFFFF
    assert write_map[40356] == 1000
    assert "InOutWRte_SF is -1" in caplog.text


def test_allow_discharge_uses_rate_scale_factor_read_from_inverter():
    transport = RecordingModbusTransport(
        reads={(40343, 26): _storage_read_with({23: 65535})})
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    inverter.set_mode_allow_discharge()
    inverter.set_mode_avoid_discharge()

    allow = {w.register: w.value for w in transport.writes[0]}
    avoid = {w.register: w.value for w in transport.writes[1]}
    assert allow[40355] == 1000
    assert allow[40356] == 1000
    assert avoid[40356] == 1000
    assert transport.read_requests == [(40343, 26)]


def test_usual_rate_scale_factor_logs_no_warning(caplog):
    transport = RecordingModbusTransport(reads={(40343, 26): _storage_read()})
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    with caplog.at_level(logging.WARNING):
        inverter.set_mode_force_charge(2500)

    assert "InOutWRte_SF" not in caplog.text
    assert {w.register: w.value for w in transport.writes[0]}[40356] == 10000


def test_unknown_rate_scale_factor_falls_back_to_minus_two():
    transport = RecordingModbusTransport(
        reads={(40343, 26): _storage_read_with({23: 0x8000})})
    inverter = FroniusModbusInverter(transport, max_charge_rate=5000, storage_start=40345)

    inverter.set_mode_limit_battery_charge(2500)

    write_map = {w.register: w.value for w in transport.writes[0]}
    assert write_map[40355] == 10000
    assert write_map[40356] == 2441
