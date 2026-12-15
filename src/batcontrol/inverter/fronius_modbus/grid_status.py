"""Read and infer Fronius grid connection status via SunSpec Modbus."""

import logging
import math
import struct
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from .reads import unsigned_to_signed_16
from .sunspec import (
    SunSpecError,
    SunSpecModel,
    find_model,
    format_model_chain,
    read_model_chain,
)
from .types import FroniusModbusTransport

logger = logging.getLogger(__name__)

# Offset of the line frequency (Hz) per SunSpec model ID, for single, split
# and three phase devices. int+SF models hold the value and its scale factor
# in one register each, float models one 32-bit value in two registers.
INVERTER_FREQUENCY_OFFSETS = {
    101: 14, 102: 14, 103: 14,  # int+SF
    111: 22, 112: 22, 113: 22,  # float
}
METER_FREQUENCY_OFFSETS = {
    201: 14, 202: 14, 203: 14, 204: 14,  # int+SF
    211: 24, 212: 24, 213: 24, 214: 24,  # float
}
FREQUENCY_OFFSETS = {**INVERTER_FREQUENCY_OFFSETS, **METER_FREQUENCY_OFFSETS}
FLOAT_MODEL_IDS = {111, 112, 113, 211, 212, 213, 214}
FREQUENCY_REGISTER_COUNT = 2

# Nominal grid frequencies batcontrol knows (issue #549). The grid of a
# site is detected from the meter: the first time the meter reads one of
# them while the grid status is on-grid, only that one is accepted from then
# on, so a reading near the other one is never taken for the public grid.
NOMINAL_GRID_FREQUENCIES_HZ = (50.0, 60.0)
GRID_FREQUENCY_TOLERANCE_HZ = 0.2
INVERTER_OPERATING_FREQUENCY_TOLERANCE_HZ = 5.0


class FroniusModbusGridStatus(Enum):
    """Condensed Fronius grid status inferred from meter/inverter frequency."""

    OFF_GRID = "off_grid"
    OFF_GRID_OPERATING = "off_grid_operating"
    ON_GRID = "on_grid"
    ON_GRID_OPERATING = "on_grid_operating"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class FroniusModbusGridStatusRead:
    """Grid-status read result with the frequencies used for inference."""

    status: FroniusModbusGridStatus
    inverter_frequency_hz: float
    meter_frequency_hz: float


def _scaled_frequency(raw_value: int, raw_scale_factor: int) -> float:
    value = unsigned_to_signed_16(raw_value)
    scale_factor = unsigned_to_signed_16(raw_scale_factor)
    return value * (10 ** scale_factor)


def _float_frequency(high_word: int, low_word: int) -> float:
    value = struct.unpack(">f", struct.pack(">HH", high_word, low_word))[0]
    # NaN means "not available", e.g. an inverter that sleeps. The int+SF
    # models decode to about 0 Hz then, see infer_grid_status().
    return 0.0 if math.isnan(value) else value


def _nominal_frequencies(nominal_hz: Optional[float]) -> tuple[float, ...]:
    if nominal_hz is None:
        return NOMINAL_GRID_FREQUENCIES_HZ
    return (nominal_hz,)


def _near(frequency_hz: float, nominal_hz: float, tolerance_hz: float) -> bool:
    return nominal_hz - tolerance_hz <= frequency_hz <= nominal_hz + tolerance_hz


def detect_nominal_frequency(
    meter_frequency_hz: float,
    nominal_hz: Optional[float] = None,
) -> Optional[float]:
    """Return the nominal grid frequency the meter reads, None if none.

    With nominal_hz given, only that frequency is accepted.
    """
    for candidate in _nominal_frequencies(nominal_hz):
        if _near(meter_frequency_hz, candidate, GRID_FREQUENCY_TOLERANCE_HZ):
            return candidate
    return None


def _is_inverter_operating_frequency(
    frequency_hz: float,
    nominal_hz: Optional[float],
) -> bool:
    return any(
        _near(frequency_hz, candidate,
              INVERTER_OPERATING_FREQUENCY_TOLERANCE_HZ)
        for candidate in _nominal_frequencies(nominal_hz))


def infer_grid_status(
    inverter_frequency_hz: float,
    meter_frequency_hz: float,
    nominal_hz: Optional[float] = None,
) -> FroniusModbusGridStatus:
    """Infer grid status from inverter and meter line frequency.

    This mirrors the approach used by the external Home Assistant
    ``fronius_modbus`` integration: the meter frequency indicates whether the
    public grid is present; inverter frequency indicates whether the inverter is
    operating while isolated from the grid.

    nominal_hz is the nominal frequency of the grid, 50 or 60 Hz. Without
    it, the meter may read either; the inverter then has to run near the
    same one as the meter to count as on-grid.
    """
    grid_hz = detect_nominal_frequency(meter_frequency_hz, nominal_hz)
    meter_online = grid_hz is not None
    inverter_on_grid = meter_online and _near(
        inverter_frequency_hz, grid_hz, GRID_FREQUENCY_TOLERANCE_HZ)

    if meter_online and inverter_on_grid:
        return FroniusModbusGridStatus.ON_GRID_OPERATING
    if not meter_online and _is_inverter_operating_frequency(
            inverter_frequency_hz, nominal_hz):
        return FroniusModbusGridStatus.OFF_GRID_OPERATING
    if inverter_frequency_hz < 1:
        if meter_online:
            return FroniusModbusGridStatus.ON_GRID
        if meter_frequency_hz < 1:
            return FroniusModbusGridStatus.OFF_GRID
    return FroniusModbusGridStatus.UNKNOWN


def _find_frequency_model(
    models: list[SunSpecModel],
    model_ids,
    device: str,
) -> SunSpecModel:
    model = find_model(models, model_ids)
    if model is None:
        raise SunSpecError(
            f"No SunSpec {device} model with a grid frequency found. "
            f"Models found: {format_model_chain(models)}"
        )
    return model


def _read_frequency(
    transport: FroniusModbusTransport,
    model: SunSpecModel,
) -> float:
    values = transport.read_registers(
        model.start + FREQUENCY_OFFSETS[model.model_id],
        FREQUENCY_REGISTER_COUNT,
    ).values
    if model.model_id in FLOAT_MODEL_IDS:
        return _float_frequency(*values)
    return _scaled_frequency(*values)


class FroniusModbusGridStatusReader:
    """Read inverter/meter frequency and infer Fronius grid status."""

    def __init__(
        self,
        inverter_transport: FroniusModbusTransport,
        meter_transport: FroniusModbusTransport,
        inverter_models: list[SunSpecModel],
    ):
        self.inverter_transport = inverter_transport
        self.meter_transport = meter_transport
        self._inverter_models = inverter_models
        # Checked at startup: an inverter without a frequency model stops it
        self._inverter_model: Optional[SunSpecModel] = _find_frequency_model(
            inverter_models, INVERTER_FREQUENCY_OFFSETS, "inverter")
        # Found with the first read: batcontrol must also start while the
        # meter does not answer, e.g. during a grid outage.
        self._meter_model: Optional[SunSpecModel] = None
        # 50 or 60 Hz, detected from the meter with the first on-grid read.
        # Kept when the layout changes: the grid stays the same.
        self.nominal_frequency_hz: Optional[float] = None

    def layout_changed(self, inverter_models: list[SunSpecModel]):
        """Forget the models found so far, the register layout changed.

        One SunSpec model type setting applies to inverter and meter.
        """
        self._inverter_models = inverter_models
        self._inverter_model = None
        self._meter_model = None

    def read_grid_status(self) -> FroniusModbusGridStatusRead:
        """Read both frequencies and infer the grid status."""
        if self._inverter_model is None:
            self._inverter_model = _find_frequency_model(
                self._inverter_models, INVERTER_FREQUENCY_OFFSETS, "inverter")
        if self._meter_model is None:
            self._meter_model = _find_frequency_model(
                read_model_chain(self.meter_transport),
                METER_FREQUENCY_OFFSETS,
                "meter",
            )
        inverter_frequency = _read_frequency(
            self.inverter_transport, self._inverter_model)
        meter_frequency = _read_frequency(
            self.meter_transport, self._meter_model)
        status = infer_grid_status(
            inverter_frequency, meter_frequency, self.nominal_frequency_hz)
        if self.nominal_frequency_hz is None and status in (
                FroniusModbusGridStatus.ON_GRID,
                FroniusModbusGridStatus.ON_GRID_OPERATING):
            self.nominal_frequency_hz = detect_nominal_frequency(
                meter_frequency)
            logger.info(
                "Fronius Modbus grid frequency detected from the meter: "
                "%.0f Hz grid (meter reads %.2f Hz)",
                self.nominal_frequency_hz, meter_frequency)
        return FroniusModbusGridStatusRead(
            status=status,
            inverter_frequency_hz=inverter_frequency,
            meter_frequency_hz=meter_frequency,
        )
