"""Pure Fronius GEN24 Modbus command building helpers.

``storage_start`` is the first data register of SunSpec model 124 on this
inverter (WChaMax), two registers after the model header.
"""

from .registers import (
    OFFSET_CHAGRISET,
    OFFSET_INWRTE,
    OFFSET_OUTWRTE,
    OFFSET_RVRT_TMS,
    OFFSET_STORCTL_MOD,
)
from .types import RegisterWrite

# InOutWRte_RvrtTms (model 124) accepts 0..28800 s; the inverter answers a
# larger value with Modbus exception 3 (illegal data value).
MAX_REVERT_SECONDS = 28800

STORCTL_CHARGE_LIMIT = 1
STORCTL_DISCHARGE_LIMIT = 2
# InOutWRte_SF of all official Fronius register tables; used only while the
# scale factor read from the inverter is unknown (issue #546).
DEFAULT_RATE_SCALE_FACTOR = -2
# 100 % at DEFAULT_RATE_SCALE_FACTOR
FULL_RATE_PERCENT = 10000
# InWRte/OutWRte are int16 registers
MAX_INT16 = 32767


def signed_to_unsigned_16(value: int) -> int:
    """Convert any integer to unsigned 16-bit (two's complement)."""
    return value & 0xFFFF


def full_rate_register_value(
    scale_factor: int = DEFAULT_RATE_SCALE_FACTOR,
) -> int:
    """Return the InWRte/OutWRte register value for 100 percent.

    Raises:
        ValueError: If 100 percent cannot be written with ``scale_factor``:
            the value would not fit into the int16 register or would be 0.
    """
    value = int(round(100 * (10 ** (-scale_factor))))
    if not 1 <= value <= MAX_INT16:
        raise ValueError(
            f"InOutWRte_SF {scale_factor} cannot be used: 100 % would be "
            f"the register value {value}, which InWRte/OutWRte cannot hold"
        )
    return value


def watts_to_pct_register_value(
    watts: float,
    max_charge_rate: float,
    scale_factor: int = DEFAULT_RATE_SCALE_FACTOR,
) -> int:
    """Convert watts to a scaled percentage register value.

    ``max_charge_rate`` is the watt value that 100 percent stands for. For
    InWRte/OutWRte this is the inverter's WChaMax, not the configured
    max_grid_charge_rate (issue #496).

    Raises:
        ValueError: If ``max_charge_rate`` is zero or negative.
    """
    if max_charge_rate <= 0:
        raise ValueError(
            f"max_charge_rate must be greater than 0, got {max_charge_rate}"
        )

    full_rate = full_rate_register_value(scale_factor)
    fraction = max(0.0, min(1.0, watts / max_charge_rate))
    return min(full_rate, int(fraction * 100.0 * (10 ** (-scale_factor))))



def revert_seconds_problem(revert_seconds) -> str | None:
    """Why the inverter would reject revert_seconds, None if it is usable."""
    if isinstance(revert_seconds, bool) or not isinstance(revert_seconds, int) \
            or not 0 <= revert_seconds <= MAX_REVERT_SECONDS:
        return (f"revert_seconds must be a whole number between 0 and "
                f"{MAX_REVERT_SECONDS}, got {revert_seconds!r}")
    return None


def validate_revert_seconds(revert_seconds: int) -> int:
    """Validate revert_seconds against the range InOutWRte_RvrtTms accepts."""
    problem = revert_seconds_problem(revert_seconds)
    if problem is not None:
        raise ValueError(problem)
    return revert_seconds



def build_force_charge_register_writes(
    storage_start: int,
    rate_watts: float,
    max_charge_rate: float,
    revert_seconds: int = 0,
    scale_factor: int = DEFAULT_RATE_SCALE_FACTOR,
) -> list[RegisterWrite]:
    """Build register writes for force-charge mode.

    ``scale_factor`` is InOutWRte_SF as read from the inverter.
    """
    rate_value = watts_to_pct_register_value(
        rate_watts, max_charge_rate, scale_factor)
    full_rate = full_rate_register_value(scale_factor)
    revert_seconds = validate_revert_seconds(revert_seconds)

    return [
        RegisterWrite(storage_start + OFFSET_CHAGRISET, 1),
        RegisterWrite(storage_start + OFFSET_RVRT_TMS, revert_seconds),
        RegisterWrite(storage_start + OFFSET_OUTWRTE, signed_to_unsigned_16(-rate_value)),
        RegisterWrite(storage_start + OFFSET_INWRTE, full_rate),
        RegisterWrite(storage_start + OFFSET_STORCTL_MOD, STORCTL_DISCHARGE_LIMIT),
    ]



def build_avoid_discharge_register_writes(
    storage_start: int,
    revert_seconds: int = 0,
    scale_factor: int = DEFAULT_RATE_SCALE_FACTOR,
) -> list[RegisterWrite]:
    """Build register writes for hold/avoid-discharge mode."""
    full_rate = full_rate_register_value(scale_factor)
    revert_seconds = validate_revert_seconds(revert_seconds)

    return [
        RegisterWrite(storage_start + OFFSET_RVRT_TMS, revert_seconds),
        RegisterWrite(storage_start + OFFSET_OUTWRTE, 0),
        RegisterWrite(storage_start + OFFSET_INWRTE, full_rate),
        RegisterWrite(storage_start + OFFSET_STORCTL_MOD, STORCTL_DISCHARGE_LIMIT),
    ]



def build_allow_discharge_register_writes(
    storage_start: int,
    scale_factor: int = DEFAULT_RATE_SCALE_FACTOR,
    grid_charge_setting: int | None = None,
) -> list[RegisterWrite]:
    """Build register writes for returning to automatic mode.

    ``grid_charge_setting`` is the ChaGriSet value to restore (issue #547);
    None leaves ChaGriSet untouched.
    """
    full_rate = full_rate_register_value(scale_factor)
    writes = [
        RegisterWrite(storage_start + OFFSET_STORCTL_MOD, 0),
        RegisterWrite(storage_start + OFFSET_OUTWRTE, full_rate),
        RegisterWrite(storage_start + OFFSET_INWRTE, full_rate),
        RegisterWrite(storage_start + OFFSET_RVRT_TMS, 0),
    ]
    if grid_charge_setting is not None:
        writes.append(RegisterWrite(
            storage_start + OFFSET_CHAGRISET, grid_charge_setting))
    return writes



def build_limit_battery_charge_register_writes(
    storage_start: int,
    limit_charge_rate_watts: float,
    max_charge_rate: float,
    revert_seconds: int = 0,
    scale_factor: int = DEFAULT_RATE_SCALE_FACTOR,
) -> list[RegisterWrite]:
    """Build register writes for limiting battery charge while allowing discharge."""
    rate_value = watts_to_pct_register_value(
        limit_charge_rate_watts,
        max_charge_rate,
        scale_factor,
    )
    full_rate = full_rate_register_value(scale_factor)
    revert_seconds = validate_revert_seconds(revert_seconds)

    return [
        RegisterWrite(storage_start + OFFSET_RVRT_TMS, revert_seconds),
        RegisterWrite(storage_start + OFFSET_OUTWRTE, full_rate),
        RegisterWrite(storage_start + OFFSET_INWRTE, rate_value),
        RegisterWrite(storage_start + OFFSET_STORCTL_MOD, STORCTL_CHARGE_LIMIT),
    ]
