"""Pure Fronius GEN24 Modbus storage-register decoding helpers."""

from dataclasses import dataclass

from .registers import (
    OFFSET_CHAGRISET,
    OFFSET_CHAST,
    OFFSET_CHASTATE,
    OFFSET_CHASTATE_SF,
    OFFSET_INOUTWRTE_SF,
    OFFSET_INWRTE,
    OFFSET_MIN_RSV_PCT,
    OFFSET_OUTWRTE,
    OFFSET_RVRT_TMS,
    OFFSET_STORCTL_MOD,
    OFFSET_WCHAMAX,
    OFFSET_WCHAMAX_SF,
)

CHAGRISET_ENABLED = 1
SUNSPEC_SF_NOT_IMPLEMENTED = -32768


@dataclass(frozen=True)
class FroniusStorageStatus:
    max_charge_rate_w: float
    storage_control_mode: int
    minimum_reserve_pct: float
    soc_pct: float
    charge_status: int
    discharge_rate_pct: float
    charge_rate_pct: float
    revert_seconds: int
    grid_charging_enabled: bool
    soc_scale_factor: int
    rate_scale_factor: int


def unsigned_to_signed_16(value: int) -> int:
    """Convert an unsigned 16-bit Modbus value to signed."""
    if value >= 32768:
        return value - 65536
    return value


def decode_scaled_percent(raw_value: int, scale_factor: int) -> float:
    """Decode a SunSpec-style scaled percent value."""
    return raw_value * (10 ** scale_factor)


def decode_scale_factor(raw_value: int) -> int:
    """Decode a SunSpec scale factor; 0x8000 (not implemented) means 0."""
    scale_factor = unsigned_to_signed_16(raw_value)
    if scale_factor == SUNSPEC_SF_NOT_IMPLEMENTED:
        return 0
    return scale_factor


def decode_storage_status(registers: dict[int, int]) -> FroniusStorageStatus:
    """Decode the known Fronius storage control/status registers.

    ``registers`` maps the offset within SunSpec model 124 to the raw value.

    The register set and scale handling here match the behavior observed in:
    - local live read-only probing
    - `fronius-modbus-control`
    - `redpomodoro/fronius_modbus`

    Note: `ChaGriSet` semantics are somewhat inconsistently documented across
    ecosystem code. This module currently follows the live probe and
    `fronius-modbus-control` interpretation that `1` means grid charging is
    enabled.
    """
    required_offsets = [
        OFFSET_WCHAMAX,
        OFFSET_STORCTL_MOD,
        OFFSET_MIN_RSV_PCT,
        OFFSET_CHASTATE,
        OFFSET_CHAST,
        OFFSET_OUTWRTE,
        OFFSET_INWRTE,
        OFFSET_RVRT_TMS,
        OFFSET_CHAGRISET,
        OFFSET_WCHAMAX_SF,
        OFFSET_CHASTATE_SF,
        OFFSET_INOUTWRTE_SF,
    ]

    for offset in required_offsets:
        if offset not in registers:
            raise KeyError(f"Missing required register offset {offset}")

    soc_scale_factor = unsigned_to_signed_16(registers[OFFSET_CHASTATE_SF])
    rate_scale_factor = unsigned_to_signed_16(registers[OFFSET_INOUTWRTE_SF])
    wchamax_scale_factor = decode_scale_factor(registers[OFFSET_WCHAMAX_SF])

    return FroniusStorageStatus(
        max_charge_rate_w=registers[OFFSET_WCHAMAX] * (10 ** wchamax_scale_factor),
        storage_control_mode=registers[OFFSET_STORCTL_MOD],
        minimum_reserve_pct=decode_scaled_percent(
            registers[OFFSET_MIN_RSV_PCT],
            soc_scale_factor,
        ),
        soc_pct=decode_scaled_percent(
            registers[OFFSET_CHASTATE],
            soc_scale_factor,
        ),
        charge_status=registers[OFFSET_CHAST],
        discharge_rate_pct=decode_scaled_percent(
            unsigned_to_signed_16(registers[OFFSET_OUTWRTE]),
            rate_scale_factor,
        ),
        charge_rate_pct=decode_scaled_percent(
            unsigned_to_signed_16(registers[OFFSET_INWRTE]),
            rate_scale_factor,
        ),
        revert_seconds=registers[OFFSET_RVRT_TMS],
        grid_charging_enabled=registers[OFFSET_CHAGRISET] == CHAGRISET_ENABLED,
        soc_scale_factor=soc_scale_factor,
        rate_scale_factor=rate_scale_factor,
    )
