from .reads import decode_storage_status
from .sunspec import (
    MODEL_HEADER_LENGTH,
    STORAGE_MODEL_LENGTH,
    check_storage_header,
)
from .types import FroniusModbusTransport


class FroniusModbusStorageReader:
    def __init__(self, transport: FroniusModbusTransport, storage_start: int):
        self.transport = transport
        # First data register of SunSpec model 124 (WChaMax), after the header
        self.storage_start = storage_start

    def read_storage_status(self):
        # Read with the model header, so that a changed layout is noticed
        values = self.transport.read_registers(
            self.storage_start - MODEL_HEADER_LENGTH,
            MODEL_HEADER_LENGTH + STORAGE_MODEL_LENGTH,
        ).values
        check_storage_header(
            values[:MODEL_HEADER_LENGTH], self.storage_start)
        return decode_storage_status(
            dict(enumerate(values[MODEL_HEADER_LENGTH:])))
