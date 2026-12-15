from typing import Optional

from .reads import decode_storage_status
from .sunspec import (
    MODEL_HEADER_LENGTH,
    STORAGE_MODEL_LENGTH,
    StorageModelLocation,
    check_storage_header,
)
from .types import FroniusModbusTransport


class FroniusModbusStorageReader:
    def __init__(
        self,
        transport: FroniusModbusTransport,
        storage_start: Optional[int] = None,
        location: Optional[StorageModelLocation] = None,
    ):
        self.transport = transport
        self.location = location or StorageModelLocation(
            transport, storage_start)

    @property
    def storage_start(self) -> int:
        """First data register of model 124 (WChaMax), after the header."""
        return self.location.storage_start

    def read_storage_status(self):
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
