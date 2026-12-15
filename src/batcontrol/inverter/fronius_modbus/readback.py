"""Check that the inverter applied the last mode command (issue #543).

The inverter ignores writes to read-only or unsupported registers without an
error, and another Modbus client can overwrite batcontrol's values. The
storage status read in every control cycle already holds the written
registers of model 124, so the first read after a command is compared with
the values written and a mismatch is logged as a warning.

Only a log message results; the API, MQTT and the decision trace are not
affected.
"""

import logging
import math
import time
from dataclasses import dataclass
from typing import Callable, Optional

from .commands import DEFAULT_RATE_SCALE_FACTOR
from .reads import FroniusStorageStatus, unsigned_to_signed_16
from .registers import (
    OFFSET_CHAGRISET,
    OFFSET_INWRTE,
    OFFSET_OUTWRTE,
    OFFSET_RVRT_TMS,
    OFFSET_STORCTL_MOD,
)
from .types import RegisterWrite

logger = logging.getLogger(__name__)

# Rates are compared as decoded percentages, so a different scale factor of
# the inverter is noticed as well; this only absorbs float rounding.
RATE_TOLERANCE_PCT = 1e-6


@dataclass(frozen=True)
class WrittenCommand:
    """Values of one mode command, keyed by offset within model 124."""

    mode_name: str
    values: dict[int, int]
    written_at: float
    # InOutWRte_SF the rates were written with (issue #546)
    rate_scale_factor: int = DEFAULT_RATE_SCALE_FACTOR


@dataclass(frozen=True)
class Mismatch:
    """One register that does not hold the value written."""

    register: str
    written: str
    read: str


def _rate_pct(raw_value: int, scale_factor: int) -> float:
    """Percent value batcontrol meant with a written InWRte/OutWRte."""
    return unsigned_to_signed_16(raw_value) * (10 ** scale_factor)


def find_mismatches(
        values: dict[int, int],
        status: FroniusStorageStatus,
        rate_scale_factor: int = DEFAULT_RATE_SCALE_FACTOR,
) -> list[Mismatch]:
    """Compare written register values with a decoded storage status.

    Rates are compared as percentages: the written ones decoded with
    rate_scale_factor, the scale factor they were written with. The revert
    timer may count down after the write, so any value from 0 up to the
    written one is accepted; a written 0 has to read back as 0. A register
    the inverter reports as "not available" (None) cannot be checked and is
    skipped.
    """
    found = []
    if OFFSET_STORCTL_MOD in values \
            and status.storage_control_mode is not None \
            and status.storage_control_mode != values[OFFSET_STORCTL_MOD]:
        found.append(Mismatch("StorCtl_Mod", str(values[OFFSET_STORCTL_MOD]),
                              str(status.storage_control_mode)))
    for offset, name, actual in (
            (OFFSET_OUTWRTE, "OutWRte", status.discharge_rate_pct),
            (OFFSET_INWRTE, "InWRte", status.charge_rate_pct)):
        if offset not in values or actual is None:
            continue
        expected = _rate_pct(values[offset], rate_scale_factor)
        if not math.isclose(expected, actual, abs_tol=RATE_TOLERANCE_PCT):
            found.append(
                Mismatch(name, f"{expected:.2f} %", f"{actual:.2f} %"))
    if OFFSET_RVRT_TMS in values and status.revert_seconds is not None:
        expected = values[OFFSET_RVRT_TMS]
        if not 0 <= status.revert_seconds <= expected:
            found.append(Mismatch("InOutWRte_RvrtTms", f"{expected} s",
                                  f"{status.revert_seconds} s"))
    if OFFSET_CHAGRISET in values \
            and status.grid_charge_setting is not None \
            and status.grid_charge_setting != values[OFFSET_CHAGRISET]:
        found.append(Mismatch("ChaGriSet", str(values[OFFSET_CHAGRISET]),
                              str(status.grid_charge_setting)))
    return found


class CommandReadback:
    """Compare the first storage read after a command with its writes.

    Each command is checked once, by the next storage read. The same
    mismatch of the same mode is warned about only once; repeats are logged
    at debug level until the inverter holds the written values again or the
    mismatch changes.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._pending: Optional[WrittenCommand] = None
        self._last_warning: Optional[tuple] = None

    def command_written(
            self, mode_name: str, storage_start: int,
            writes: list[RegisterWrite],
            rate_scale_factor: int = DEFAULT_RATE_SCALE_FACTOR):
        """Remember a command whose writes all went through.

        rate_scale_factor is the InOutWRte_SF the rates were written with.
        """
        self._pending = WrittenCommand(
            mode_name,
            {write.register - storage_start: write.value for write in writes},
            self._clock(),
            rate_scale_factor,
        )

    def forget(self):
        """Drop the pending command, e.g. because its writes failed."""
        self._pending = None

    def check(self, status: FroniusStorageStatus):
        """Compare the storage status with the pending command, if any."""
        command, self._pending = self._pending, None
        if command is None:
            return
        revert_seconds = command.values.get(OFFSET_RVRT_TMS, 0)
        if 0 < revert_seconds <= self._clock() - command.written_at:
            # The inverter may have reverted to automatic mode legitimately
            logger.debug(
                "Fronius Modbus %s: read-back skipped, the revert timer of "
                "%d s may have run out since the write",
                command.mode_name, revert_seconds)
            return
        mismatches = find_mismatches(command.values, status,
                                     command.rate_scale_factor)
        if not mismatches:
            if self._last_warning is not None:
                logger.info(
                    "Fronius Modbus inverter applied the %s command",
                    command.mode_name)
            self._last_warning = None
            return
        key = (command.mode_name,
               tuple((m.register, m.written) for m in mismatches))
        details = "; ".join(
            f"{m.register}={m.written} written, {m.read} read"
            for m in mismatches)
        if key == self._last_warning:
            logger.debug(
                "Fronius Modbus inverter still did not apply %s: %s",
                command.mode_name, details)
            return
        self._last_warning = key
        logger.warning(
            "Fronius Modbus inverter did not apply the %s command: %s. "
            "Another tool writing the battery-control registers, or an "
            "inverter that ignores the write, can cause this",
            command.mode_name, details)
