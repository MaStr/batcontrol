from .reads import decode_storage_status
from .sunspec import STORAGE_MODEL_LENGTH
from .types import FroniusModbusTransport


class FroniusModbusStorageReader:
    def __init__(self, transport: FroniusModbusTransport, storage_start: int):
        self.transport = transport
        # First register of SunSpec model 124 on this inverter
        self.storage_start = storage_start

    def read_storage_status(self):
        register_read = self.transport.read_registers(
            self.storage_start,
            STORAGE_MODEL_LENGTH,
        )
        return decode_storage_status(dict(enumerate(register_read.values)))
