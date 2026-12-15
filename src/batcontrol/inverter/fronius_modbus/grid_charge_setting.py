"""Restore ChaGriSet to the value found at startup (issue #547).

Force charge writes ChaGriSet = 1 (grid charging allowed). Allow-discharge
and shutdown write back the value of the first storage read, taken before
batcontrol wrote ChaGriSet itself. If that value is unknown, batcontrol never
writes a guessed one: ChaGriSet is left alone and a warning is logged once.
"""

import logging
from typing import Optional

from .registers import OFFSET_CHAGRISET
from .types import RegisterWrite

logger = logging.getLogger(__name__)


class GridChargeSettingRestore:
    """Tracks ChaGriSet as found and as written by batcontrol."""

    def __init__(self):
        # None while unknown
        self.original: Optional[int] = None
        # True while ChaGriSet may differ from the original value because
        # batcontrol wrote it
        self.changed = False
        self._unknown_warned = False

    def unknown(self) -> bool:
        """True while ChaGriSet was neither read nor written by batcontrol."""
        return self.original is None and not self.changed

    def observe(self, grid_charge_setting: Optional[int]):
        """Remember the value of a storage read, until batcontrol wrote it.

        None ("not available") is not a value to restore and is ignored.
        """
        if grid_charge_setting is None or not self.unknown():
            return
        self.original = grid_charge_setting
        logger.info(
            "Fronius Modbus ChaGriSet (grid charging) found at startup: %d; "
            "restored by allow-discharge and at shutdown",
            grid_charge_setting)

    def value_to_restore(self) -> Optional[int]:
        """ChaGriSet value allow-discharge writes, None to leave it alone."""
        if not self.changed:
            return None
        if self.original is None:
            if not self._unknown_warned:
                logger.warning(
                    "Fronius Modbus ChaGriSet was not read before batcontrol "
                    "enabled grid charging; it cannot be restored and stays "
                    "at 1 (grid charging allowed). Check the setting in the "
                    "inverter web UI")
                self._unknown_warned = True
            return None
        return self.original

    @staticmethod
    def _written_value(storage_start: int,
                       writes: list[RegisterWrite]) -> Optional[int]:
        return next((write.value for write in writes
                     if write.register == storage_start + OFFSET_CHAGRISET),
                    None)

    def before_write(self, storage_start: int, writes: list[RegisterWrite]):
        """Mark ChaGriSet changed before a batch that changes it is sent.

        Set before writing, because a failed batch may have changed it.
        """
        value = self._written_value(storage_start, writes)
        if value is not None and value != self.original:
            self.changed = True

    def after_write(self, storage_start: int, writes: list[RegisterWrite]):
        """Mark ChaGriSet restored once a batch writing the original went through."""
        value = self._written_value(storage_start, writes)
        if value is not None and value == self.original:
            self.changed = False
