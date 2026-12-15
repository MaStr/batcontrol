"""Battery control of a Fronius inverter via SunSpec model 124."""

import logging
import time
from typing import Callable, Optional

from .commands import (
    DEFAULT_RATE_SCALE_FACTOR,
    build_allow_discharge_register_writes,
    build_avoid_discharge_register_writes,
    build_force_charge_register_writes,
    build_limit_battery_charge_register_writes,
)
from .grid_status import FroniusModbusGridStatus
from .grid_charge_setting import GridChargeSettingRestore
from .readback import CommandReadback
from .reads import FroniusStorageStatus
from .sunspec import (
    StorageLayoutChanged,
    StorageModelLocation,
)
from .tcp_transport import WRITE_SINGLE_REGISTER, ModbusRequestRejected
from .types import FroniusModbusTransport

logger = logging.getLogger(__name__)

ON_GRID_STATUSES = {
    FroniusModbusGridStatus.ON_GRID,
    FroniusModbusGridStatus.ON_GRID_OPERATING,
}


class FroniusModbusControl:  # pylint: disable=too-many-instance-attributes
    """Battery control writes to SunSpec model 124 of a Fronius inverter."""
    def __init__(
        self,
        location: StorageModelLocation,
        *,
        max_charge_rate: float,
        revert_seconds: int = 0,
        grid_status_reader=None,
        clock: Callable[[], float] = time.monotonic,
    ):
        """location: where model 124 is, shared with the storage reads.

        The writes go to the transport of the location.
        """
        if not isinstance(location, StorageModelLocation):
            raise TypeError(
                "FroniusModbusControl needs the StorageModelLocation of "
                f"model 124, got {location!r}")
        self.location = location
        self.transport: FroniusModbusTransport = location.transport
        # Configured max_grid_charge_rate: batcontrol-side upper limit only.
        self.max_charge_rate = max_charge_rate
        # WChaMax reported by the inverter. InWRte/OutWRte are percentages
        # of this value (SunSpec model 124), see issue #496.
        self.inverter_max_charge_rate: Optional[float] = None
        # InOutWRte_SF read from the inverter (issue #546); None = unknown
        self.rate_scale_factor: Optional[int] = None
        self.revert_seconds = revert_seconds
        self.grid_status_reader = grid_status_reader
        self._fallback_warned = False
        # ChaGriSet restored by allow-discharge and at shutdown (#547)
        self.grid_charge_setting = GridChargeSettingRestore()
        self.readback = CommandReadback(clock)

    @property
    def storage_start(self) -> int:
        """First data register of model 124 (WChaMax), after the header."""
        return self.location.storage_start

    def update_inverter_max_charge_rate(self, watts: Optional[float]):
        """Store WChaMax as read from the inverter.

        Warns when the value changes and the configured
        max_grid_charge_rate is above it.
        """
        if watts is None or watts <= 0:
            self.inverter_max_charge_rate = None
            return
        if watts == self.inverter_max_charge_rate:
            return
        self.inverter_max_charge_rate = watts
        self._fallback_warned = False
        if self.max_charge_rate > watts:
            logger.warning(
                "Configured max_grid_charge_rate %.0f W exceeds the inverter "
                "maximum charge rate WChaMax %.0f W; the inverter limit applies",
                self.max_charge_rate,
                watts,
            )
        else:
            logger.info(
                "Fronius Modbus WChaMax is %.0f W; charge rates are converted "
                "against it, limited to max_grid_charge_rate %.0f W",
                watts,
                self.max_charge_rate,
            )

    def update_rate_scale_factor(self, scale_factor: Optional[int]):
        """Store InOutWRte_SF as read from the inverter.

        Warns when it changes to a value other than the -2 of all official
        Fronius register tables. None (not read or not implemented) keeps
        the last known value.
        """
        if scale_factor is None or scale_factor == self.rate_scale_factor:
            return
        self.rate_scale_factor = scale_factor
        if scale_factor != DEFAULT_RATE_SCALE_FACTOR:
            logger.warning(
                "Fronius Modbus InOutWRte_SF is %d, not the usual %d; "
                "charge and discharge rates are written with the scale "
                "factor reported by the inverter",
                scale_factor,
                DEFAULT_RATE_SCALE_FACTOR,
            )

    def _rate_scale_factor(self) -> int:
        """Return InOutWRte_SF for the writes, -2 while it is unknown."""
        if self.rate_scale_factor is None:
            return DEFAULT_RATE_SCALE_FACTOR
        return self.rate_scale_factor

    def observe_storage_status(self, status: FroniusStorageStatus):
        """Take note of a storage status read.

        Stores InOutWRte_SF, remembers ChaGriSet while batcontrol has not
        written it yet, and compares the status with the last command
        (issue #543).
        """
        self.update_rate_scale_factor(status.rate_scale_factor)
        self.grid_charge_setting.observe(status.grid_charge_setting)
        self.readback.check(status)

    def _allow_discharge_writes(self, storage_start: int):
        return build_allow_discharge_register_writes(
            storage_start,
            scale_factor=self._rate_scale_factor(),
            grid_charge_setting=self.grid_charge_setting.value_to_restore(),
        )

    def _rate_reference(self) -> float:
        """Return the watt value that 100 percent in InWRte/OutWRte means."""
        if self.inverter_max_charge_rate is not None:
            return self.inverter_max_charge_rate
        if not self._fallback_warned:
            logger.warning(
                "Fronius Modbus WChaMax unknown or 0; converting charge rates "
                "against the configured max_grid_charge_rate %.0f W instead",
                self.max_charge_rate,
            )
            self._fallback_warned = True
        return self.max_charge_rate

    def _limit_rate(self, rate_watts: float) -> float:
        """Cap a requested rate at the configured max_grid_charge_rate."""
        return min(rate_watts, self.max_charge_rate)

    def set_mode_force_charge(self, rate_watts: float):
        rate_watts = self._limit_rate(rate_watts)
        self._write_restrictive_mode(
            "force_charge",
            lambda start: build_force_charge_register_writes(
                start,
                rate_watts,
                self._rate_reference(),
                revert_seconds=self.revert_seconds,
                scale_factor=self._rate_scale_factor(),
            ),
        )

    def set_mode_avoid_discharge(self):
        self._write_restrictive_mode(
            "avoid_discharge",
            lambda start: build_avoid_discharge_register_writes(
                start,
                revert_seconds=self.revert_seconds,
                scale_factor=self._rate_scale_factor(),
            ),
        )

    def set_mode_allow_discharge(self):
        self._write(lambda start: (
            "allow_discharge", self._allow_discharge_writes(start)))

    def set_mode_limit_battery_charge(self, rate_watts: float):
        rate_watts = self._limit_rate(rate_watts)
        self._write_restrictive_mode(
            "limit_battery_charge",
            lambda start: build_limit_battery_charge_register_writes(
                start,
                rate_watts,
                self._rate_reference(),
                revert_seconds=self.revert_seconds,
                scale_factor=self._rate_scale_factor(),
            ),
        )

    def _write(self, build_command):
        """Write to model 124, only while it is where batcontrol expects it.

        build_command(storage_start) returns the mode name and the register
        writes of the command. It is
        called after the header of model 124 was checked, so anything it
        reads (e.g. the grid status) uses the current layout. If the
        batch fails with a RuntimeError, e.g. because the header of model
        124 is not where it was, the model chain is read again. If the model
        moved, the batch is repeated once at the new place; otherwise the
        error is raised unchanged. A write the inverter refuses is logged
        with its likely cause. A command whose writes all went through is
        compared with the next storage read.
        """
        self.readback.forget()
        try:
            try:
                self._write_checked(build_command)
            except RuntimeError as exc:
                if not self.location.relocate(exc):
                    raise
                self._write_checked(build_command)
        except ModbusRequestRejected as exc:
            if exc.function_code == WRITE_SINGLE_REGISTER:
                self._log_rejected_write(exc)
            raise

    @staticmethod
    def _log_rejected_write(exc: ModbusRequestRejected):
        """Name the likely cause of a write to model 124 the inverter refused.

        The writes of a batch go one by one, so the registers before the
        refused one may already hold the new values.
        """
        if exc.exception_code in (1, 2, 3):
            cause = ("Check that 'Allow Control' (inverter control via "
                     "Modbus) is on in the Modbus settings of the inverter")
            if exc.exception_code == 3:
                cause += ("; exception 3 can also mean that the inverter "
                          "does not accept the value, e.g. a charge window "
                          "with -InWRte above OutWRte")
        else:
            cause = "The inverter reports an internal error"
        logger.error(
            "Fronius Modbus inverter refused a battery control write "
            "(storage model 124): %s. %s",
            exc, cause)

    def _write_checked(self, build_command):
        """Check the header of model 124 before and after the batch."""
        self.location.check_header()
        storage_start = self.location.storage_start
        mode_name, writes = build_command(storage_start)
        self.grid_charge_setting.before_write(storage_start, writes)
        self.transport.write_registers(writes)
        try:
            self.location.check_header()
        except StorageLayoutChanged as exc:
            # The layout changed between the check and the writes
            logger.error(
                "Fronius Modbus register layout changed while writing (%s). "
                "Writes to registers %s may have changed other inverter "
                "settings, e.g. the minimum reserve; please check them",
                exc, [write.register for write in writes])
            raise
        # Only a batch that reached model 124 restored ChaGriSet
        self.grid_charge_setting.after_write(storage_start, writes)
        self.readback.command_written(mode_name, storage_start, writes,
                                      self._rate_scale_factor())

    def _write_restrictive_mode(self, mode_name: str, build_writes):
        """Write the mode, or allow-discharge if the grid status forbids it.

        The grid status is read for each attempt of _write(), after the
        header check: if model 124 moved, the grid status reader has already
        forgotten the models of the old layout and the decision is made
        again with the new one (issue #551). The read-back checks the mode
        that was actually written.
        """
        def choose_command(storage_start):
            if self._is_restrictive_mode_allowed(mode_name):
                return mode_name, build_writes(storage_start)
            return "allow_discharge", self._allow_discharge_writes(
                storage_start)

        self._write(choose_command)

    def _is_restrictive_mode_allowed(self, mode_name: str) -> bool:
        if self.grid_status_reader is None:
            return True

        try:
            status_read = self.grid_status_reader.read_grid_status()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning(
                "Skipping Fronius Modbus %s because grid status could not be read: %s",
                mode_name,
                exc,
            )
            return False

        grid_status = getattr(status_read, "status", status_read)
        if grid_status in ON_GRID_STATUSES:
            return True

        logger.warning(
            "Skipping Fronius Modbus %s while grid status is %s; restoring allow-discharge mode",
            mode_name,
            getattr(grid_status, "value", grid_status),
        )
        return False
