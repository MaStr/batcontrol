from batcontrol.inverter.fronius_modbus.reads import (
    FroniusStorageStatus,
    decode_scaled_percent,
    decode_storage_status,
    unsigned_to_signed_16,
)


def test_unsigned_to_signed_16_preserves_positive_values():
    assert unsigned_to_signed_16(12345) == 12345


def test_unsigned_to_signed_16_decodes_twos_complement_negative_values():
    assert unsigned_to_signed_16(65535) == -1


def test_decode_scaled_percent_supports_negative_scale_factors():
    assert decode_scaled_percent(9700, -2) == 97.0


def test_decode_scaled_percent_supports_zero_scale_factor():
    assert decode_scaled_percent(42, 0) == 42.0


def test_decode_storage_status_decodes_known_storage_register_block():
    registers = {
        0: 10240,
        3: 2,
        5: 1000,
        6: 9700,
        9: 3,
        10: 10000,
        11: 10000,
        13: 0,
        15: 1,
        16: 0,
        20: 65534,
        23: 65534,
    }

    status = decode_storage_status(registers)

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
    )


def test_decode_storage_status_decodes_negative_discharge_rate():
    registers = {
        0: 5000,
        3: 2,
        5: 500,
        6: 5000,
        9: 4,
        10: 59536,
        11: 10000,
        13: 900,
        15: 1,
        16: 0,
        20: 65534,
        23: 65534,
    }

    status = decode_storage_status(registers)

    assert status.discharge_rate_pct == -60.0
    assert status.charge_rate_pct == 100.0
    assert status.revert_seconds == 900
    assert status.grid_charging_enabled is True


def test_decode_storage_status_raises_for_missing_required_register():
    registers = {
        0: 10240,
        3: 2,
    }

    try:
        decode_storage_status(registers)
    except KeyError as exc:
        assert str(exc) == "'Missing required register offset 5'"
    else:
        raise AssertionError(
            'Expected decode_storage_status to raise for missing register')


def _storage_registers(overrides):
    registers = {
        0: 10240,
        3: 0,
        5: 0,
        6: 5000,
        9: 3,
        10: 10000,
        11: 10000,
        13: 0,
        15: 1,
        16: 0,
        20: 65534,
        23: 65534,
    }
    registers.update(overrides)
    return registers


def test_decode_storage_status_applies_wchamax_scale_factor():
    status = decode_storage_status(_storage_registers({0: 1792, 16: 1}))

    assert status.max_charge_rate_w == 17920


def test_decode_storage_status_treats_unimplemented_wchamax_scale_factor_as_zero():
    status = decode_storage_status(_storage_registers({16: 0x8000}))

    assert status.max_charge_rate_w == 10240


def test_decode_storage_status_uses_separate_scale_factors():
    status = decode_storage_status(
        _storage_registers({10: 1000, 11: 500, 20: 65534, 23: 65535}))

    assert status.soc_pct == 50.0
    assert status.discharge_rate_pct == 100.0
    assert status.charge_rate_pct == 50.0
