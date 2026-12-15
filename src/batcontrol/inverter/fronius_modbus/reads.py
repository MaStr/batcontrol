"""Pure Fronius GEN24 Modbus storage-register decoding helpers."""

from dataclasses import dataclass
from typing import Optional

from ..exceptions import InverterRequestRejected
from .registers import (
    OFFSET_CHAGRISET,
    OFFSET_CHAST,
    OFFSET_CHASTATE,
    OFFSET_CHASTATE_SF,
    OFFSET_INOUTWRTE_SF,
    OFFSET_INWRTE,
    OFFSET_MIN_RSV_PCT,
    OFFSET_MIN_RSV_PCT_SF,
    OFFSET_OUTWRTE,
    OFFSET_RVRT_TMS,
    OFFSET_STORCTL_MOD,
    OFFSET_WCHAMAX,
    OFFSET_WCHAMAX_SF,
)

CHAGRISET_ENABLED = 1
SUNSPEC_SF_NOT_IMPLEMENTED = -32768
# SunSpec "not implemented / not available" markers of the raw registers
UINT16_NOT_AVAILABLE = 0xFFFF
INT16_NOT_AVAILABLE = 0x8000


class StorageValueUnavailable(InverterRequestRejected):
    """A storage register holds the SunSpec "not available" marker.

    The inverter answered, but has no value (e.g. no battery connected or
    the battery is not ready). Like a refused request it is a definitive
    answer of the device, not a lost connection.
    """


@dataclass(frozen=True)
class FroniusStorageStatus:  # pylint: disable=too-many-instance-attributes
    """Decoded model 124 values; None where the inverter reports "not available"."""
    max_charge_rate_w: Optional[float]
    storage_control_mode: Optional[int]
    minimum_reserve_pct: Optional[float]
    soc_pct: Optional[float]
    charge_status: Optional[int]
    discharge_rate_pct: Optional[float]
    charge_rate_pct: Optional[float]
    revert_seconds: Optional[int]
    grid_charging_enabled: Optional[bool]
    soc_scale_factor: Optional[int]
    rate_scale_factor: Optional[int]
    min_reserve_scale_factor: Optional[int]
    # Raw ChaGriSet value; grid_charging_enabled is its boolean reading
    grid_charge_setting: Optional[int]


def unsigned_to_signed_16(value: int) -> int:
    """Convert an unsigned 16-bit Modbus value to signed."""
    if value >= 32768:
        return value - 65536
    return value


def decode_scaled_percent(raw_value: int, scale_factor: int) -> float:
    """Decode a SunSpec-style scaled percent value."""
    return raw_value * (10 ** scale_factor)


def decode_scale_factor(raw_value: int) -> int:
    """Decode a SunSpec scale factor; 0x8000 (not implemented) means 0.

    Only used for WChaMax_SF: WChaMax is a plain watt value on inverters
    that do not implement its scale factor (issue #496).
    """
    scale_factor = unsigned_to_signed_16(raw_value)
    if scale_factor == SUNSPEC_SF_NOT_IMPLEMENTED:
        return 0
    return scale_factor


def decode_optional_scale_factor(raw_value: int) -> Optional[int]:
    """Decode a SunSpec scale factor; None for 0x8000 (not implemented)."""
    if raw_value == INT16_NOT_AVAILABLE:
        return None
    return unsigned_to_signed_16(raw_value)


def decode_optional_uint16(raw_value: int) -> Optional[int]:
    """Return an uint16/enum16/bitfield16 value; None for 0xFFFF."""
    if raw_value == UINT16_NOT_AVAILABLE:
        return None
    return raw_value


def decode_optional_scaled(
    raw_value: Optional[int],
    scale_factor: Optional[int],
) -> Optional[float]:
    """Scale a value; None if the value or its scale factor is not available."""
    if raw_value is None or scale_factor is None:
        return None
    return decode_scaled_percent(raw_value, scale_factor)


def decode_optional_int16(raw_value: int) -> Optional[int]:
    """Return a signed int16 value; None for 0x8000."""
    if raw_value == INT16_NOT_AVAILABLE:
        return None
    return unsigned_to_signed_16(raw_value)


def decode_storage_status(registers: dict[int, int]) -> FroniusStorageStatus:
    """Decode the known Fronius storage control/status registers.

    ``registers`` maps the offset within SunSpec model 124 to the raw value.

    SunSpec "not available" markers (0xFFFF for unsigned registers, 0x8000
    for signed registers and scale factors) decode to None, also for every
    value scaled with an unavailable scale factor (issue #544). They are
    never used as numbers: ChaState 0xFFFF would otherwise be a SoC of
    655.35 %.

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
        OFFSET_MIN_RSV_PCT_SF,
        OFFSET_CHASTATE_SF,
        OFFSET_INOUTWRTE_SF,
    ]

    for offset in required_offsets:
        if offset not in registers:
            raise KeyError(f"Missing required register offset {offset}")

    soc_scale_factor = decode_optional_scale_factor(
        registers[OFFSET_CHASTATE_SF])
    min_reserve_scale_factor = decode_optional_scale_factor(
        registers[OFFSET_MIN_RSV_PCT_SF])
    rate_scale_factor = decode_optional_scale_factor(
        registers[OFFSET_INOUTWRTE_SF])
    wchamax_scale_factor = decode_scale_factor(registers[OFFSET_WCHAMAX_SF])

    wchamax = decode_optional_uint16(registers[OFFSET_WCHAMAX])
    grid_charging = decode_optional_uint16(registers[OFFSET_CHAGRISET])

    return FroniusStorageStatus(
        max_charge_rate_w=decode_optional_scaled(wchamax, wchamax_scale_factor),
        storage_control_mode=decode_optional_uint16(
            registers[OFFSET_STORCTL_MOD]),
        minimum_reserve_pct=decode_optional_scaled(
            decode_optional_uint16(registers[OFFSET_MIN_RSV_PCT]),
            min_reserve_scale_factor,
        ),
        soc_pct=decode_optional_scaled(
            decode_optional_uint16(registers[OFFSET_CHASTATE]),
            soc_scale_factor,
        ),
        charge_status=decode_optional_uint16(registers[OFFSET_CHAST]),
        discharge_rate_pct=decode_optional_scaled(
            decode_optional_int16(registers[OFFSET_OUTWRTE]),
            rate_scale_factor,
        ),
        charge_rate_pct=decode_optional_scaled(
            decode_optional_int16(registers[OFFSET_INWRTE]),
            rate_scale_factor,
        ),
        revert_seconds=decode_optional_uint16(registers[OFFSET_RVRT_TMS]),
        grid_charging_enabled=(None if grid_charging is None
                               else grid_charging == CHAGRISET_ENABLED),
        soc_scale_factor=soc_scale_factor,
        rate_scale_factor=rate_scale_factor,
        min_reserve_scale_factor=min_reserve_scale_factor,
        grid_charge_setting=grid_charging,
    )


def require_soc(status: FroniusStorageStatus) -> float:
    """Return the SoC of status.

    Raises:
        StorageValueUnavailable: If ChaState or ChaState_SF carries the
            SunSpec "not available" marker.
    """
    if status.soc_pct is None:
        raise StorageValueUnavailable(
            "Fronius Modbus battery SoC (ChaState, storage model 124) is "
            "not available (SunSpec marker 0xFFFF / scale factor 0x8000); "
            "is the battery connected and ready?")
    return status.soc_pct
