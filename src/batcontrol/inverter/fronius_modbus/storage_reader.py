"""Read the storage status of a Fronius inverter via SunSpec model 124."""

from .reads import decode_storage_status
from .sunspec import (
    MODEL_HEADER_LENGTH,
    STORAGE_MODEL_LENGTH,
    StorageModelLocation,
    check_storage_header,
)
from .types import FroniusModbusTransport


class FroniusModbusStorageReader:
    """Read the storage status from SunSpec model 124."""

    def __init__(self, location: StorageModelLocation):
        """location: where model 124 is, shared with the writes.

        The reads go to the transport of the location.
        """
        if not isinstance(location, StorageModelLocation):
            raise TypeError(
                "FroniusModbusStorageReader needs the StorageModelLocation "
                f"of model 124, got {location!r}")
        self.location = location
        self.transport: FroniusModbusTransport = location.transport

    @property
    def storage_start(self) -> int:
        """First data register of model 124 (WChaMax), after the header."""
        return self.location.storage_start

    def read_storage_status(self):
        """Read and decode model 124, following it once if it moved."""
        try:
            return self._read()
        except RuntimeError as exc:
            # Model 124 may have moved: look once, else raise exc unchanged
            if not self.location.relocate(exc):
                raise
            return self._read()

    def _read(self):
        # Read with the model header, so that a changed layout is noticed
        values = self.transport.read_registers(
            self.storage_start - MODEL_HEADER_LENGTH,
            MODEL_HEADER_LENGTH + STORAGE_MODEL_LENGTH,
        ).values
        check_storage_header(
            values[:MODEL_HEADER_LENGTH], self.storage_start)
        return decode_storage_status(
            dict(enumerate(values[MODEL_HEADER_LENGTH:])))
