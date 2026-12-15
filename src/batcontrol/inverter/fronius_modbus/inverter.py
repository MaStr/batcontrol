import logging
from typing import Optional

from ..baseclass import DEFAULT_MAX_SOC, DEFAULT_MIN_SOC, InverterBaseclass
from .control import FroniusModbusControl
from .reads import require_soc
from .storage_reader import FroniusModbusStorageReader
from .sunspec import StorageModelLocation
from .types import FroniusModbusTransport

logger = logging.getLogger(__name__)


class FroniusModbusInverter(InverterBaseclass):
    def __init__(
        self,
        transport: FroniusModbusTransport,
        max_charge_rate: float,
        storage_start: int,
        capacity: float = -1,
        min_soc: float = DEFAULT_MIN_SOC,
        max_soc: float = DEFAULT_MAX_SOC,
        revert_seconds: int = 0,
        grid_status_reader=None,
        extra_transports: Optional[list[FroniusModbusTransport]] = None,
    ):
        super().__init__({})
        self.transport = transport
        self.capacity = capacity
        self.min_soc = min_soc
        self.max_soc = max_soc
        self.max_grid_charge_rate = max_charge_rate
        # One location for reads and writes: if model 124 moves, both follow
        location = StorageModelLocation(transport, storage_start)
        layout_changed = getattr(grid_status_reader, "layout_changed", None)
        if layout_changed is not None:
            location.add_listener(layout_changed)
        self.control = FroniusModbusControl(
            location,
            max_charge_rate=max_charge_rate,
            revert_seconds=revert_seconds,
            grid_status_reader=grid_status_reader,
        )
        self.storage_reader = FroniusModbusStorageReader(location)
        self.extra_transports = extra_transports or []
        # Set once a storage read happened or was tried, so a write never
        # triggers more than one extra read for WChaMax and InOutWRte_SF.
        self._storage_read_attempted = False

    def _ensure_inverter_max_charge_rate(self) -> bool:
        """Read WChaMax and InOutWRte_SF once if no storage read happened yet.

        Later storage reads (every control cycle) refresh the cached values;
        a WChaMax of 0 or a failed read is not retried on each write.
        Returns True if a read was tried now.
        """
        if self._storage_read_attempted:
            return False
        self._try_read_storage_status("WChaMax and InOutWRte_SF")
        return True

    def _try_read_storage_status(self, purpose: str):
        """Read the storage status for purpose, log a failure."""
        self._storage_read_attempted = True
        try:
            self.read_storage_status()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning(
                "Could not read %s from the inverter: %s",
                purpose,
                exc,
            )

    def set_mode_force_charge(self, chargerate: float):
        read_now = self._ensure_inverter_max_charge_rate()
        if not read_now and self.control.grid_charge_setting.unknown():
            # Last chance to learn ChaGriSet before force charge sets it
            self._try_read_storage_status("ChaGriSet")
        self.control.set_mode_force_charge(chargerate)

    def set_mode_avoid_discharge(self):
        self._ensure_inverter_max_charge_rate()
        self.control.set_mode_avoid_discharge()

    def set_mode_allow_discharge(self):
        self._ensure_inverter_max_charge_rate()
        self.control.set_mode_allow_discharge()

    def set_mode_limit_battery_charge(self, limit_charge_rate: int):
        self._ensure_inverter_max_charge_rate()
        self.control.set_mode_limit_battery_charge(limit_charge_rate)

    def get_capacity(self) -> float:
        return self.capacity

    def read_storage_status(self):
        self._storage_read_attempted = True
        status = self.storage_reader.read_storage_status()
        self.control.update_inverter_max_charge_rate(status.max_charge_rate_w)
        self.control.observe_storage_status(status)
        return status

    def get_SOC(self) -> float:
        """Return the SoC in percent.

        Raises:
            StorageValueUnavailable: If the inverter reports the SoC as
                "not available"; never a computed 655.35 %.
        """
        return require_soc(self.read_storage_status())

    def get_max_charge_rate(self) -> Optional[float]:
        """Return WChaMax in W, None if the inverter reports it unavailable."""
        return self.read_storage_status().max_charge_rate_w

    def is_grid_charging_enabled(self) -> Optional[bool]:
        """Return ChaGriSet, None if the inverter reports it unavailable."""
        return self.read_storage_status().grid_charging_enabled

    def get_min_reserve_soc(self) -> Optional[float]:
        """Return MinRsvPct in percent, None if unavailable."""
        return self.read_storage_status().minimum_reserve_pct

    def get_charge_status(self) -> Optional[int]:
        return self.read_storage_status().charge_status

    def shutdown(self):
        try:
            self.control.set_mode_allow_discharge()
        except Exception as exc:
            logger.warning(
                "Failed to restore automatic mode during shutdown: %s",
                exc,
            )
        finally:
            close = getattr(self.transport, "close", None)
            if close is not None:
                close()
            for transport in self.extra_transports:
                close = getattr(transport, "close", None)
                if close is not None:
                    close()

    def activate_mqtt(self, api_mqtt_api: object):
        pass
