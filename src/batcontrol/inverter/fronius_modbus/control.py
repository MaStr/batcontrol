import logging
from typing import Optional

from .commands import (
    build_allow_discharge_register_writes,
    build_avoid_discharge_register_writes,
    build_force_charge_register_writes,
    build_limit_battery_charge_register_writes,
)
from .grid_status import FroniusModbusGridStatus
from .sunspec import MODEL_HEADER_LENGTH, check_storage_header
from .types import FroniusModbusTransport

logger = logging.getLogger(__name__)

ON_GRID_STATUSES = {
    FroniusModbusGridStatus.ON_GRID,
    FroniusModbusGridStatus.ON_GRID_OPERATING,
}


class FroniusModbusControl:
    def __init__(
        self,
        transport: FroniusModbusTransport,
        max_charge_rate: float,
        storage_start: int,
        revert_seconds: int = 0,
        grid_status_reader=None,
    ):
        self.transport = transport
        # First data register of SunSpec model 124 (WChaMax), after the header
        self.storage_start = storage_start
        # Configured max_grid_charge_rate: batcontrol-side upper limit only.
        self.max_charge_rate = max_charge_rate
        # WChaMax reported by the inverter. InWRte/OutWRte are percentages
        # of this value (SunSpec model 124), see issue #496.
        self.inverter_max_charge_rate: Optional[float] = None
        self.revert_seconds = revert_seconds
        self.grid_status_reader = grid_status_reader
        self._fallback_warned = False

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
        self._write_restrictive_mode(
            "force_charge",
            build_force_charge_register_writes(
                self.storage_start,
                self._limit_rate(rate_watts),
                self._rate_reference(),
                revert_seconds=self.revert_seconds,
            )
        )

    def set_mode_avoid_discharge(self):
        self._write_restrictive_mode(
            "avoid_discharge",
            build_avoid_discharge_register_writes(
                self.storage_start,
                revert_seconds=self.revert_seconds,
            )
        )

    def set_mode_allow_discharge(self):
        self._write(
            build_allow_discharge_register_writes(self.storage_start))

    def set_mode_limit_battery_charge(self, rate_watts: float):
        self._write_restrictive_mode(
            "limit_battery_charge",
            build_limit_battery_charge_register_writes(
                self.storage_start,
                self._limit_rate(rate_watts),
                self._rate_reference(),
                revert_seconds=self.revert_seconds,
            )
        )

    def _write(self, writes):
        """Write to model 124, but only if it is still where it was found."""
        header = self.transport.read_registers(
            self.storage_start - MODEL_HEADER_LENGTH, MODEL_HEADER_LENGTH)
        check_storage_header(header.values, self.storage_start)
        self.transport.write_registers(writes)

    def _write_restrictive_mode(self, mode_name: str, writes):
        if self._is_restrictive_mode_allowed(mode_name):
            self._write(writes)
            return

        self._write(
            build_allow_discharge_register_writes(self.storage_start))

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
