"""Find the SunSpec models in the register map of a Fronius device.

The register address of a model depends on the models before it. With the
SunSpec model type "float" the GEN24 exposes model 113 (60 registers) instead
of model 103 (50 registers), so every model behind it moves by 10 registers.
Addresses are therefore never hardcoded, but read from the model chain
(issue #538).
"""

import logging
from dataclasses import dataclass
from typing import Callable, Optional

from ..exceptions import InverterRequestRejected
from .types import FroniusModbusTransport

logger = logging.getLogger(__name__)

SUNSPEC_MARKER_REGISTER = 40000
SUNSPEC_MARKER = [0x5375, 0x6E53]  # "SunS"
MODEL_HEADER_LENGTH = 2
END_MODEL_ID = 0xFFFF
# Far more than any device has. Ends the walk if the registers hold no chain.
MAX_MODELS = 64

STORAGE_MODEL_ID = 124
STORAGE_MODEL_LENGTH = 24
# WChaMax (first data register of model 124) of an inverter that exposes the
# model without supporting it, e.g. a US GEN24 without battery (issue #544)
WCHAMAX_NOT_SUPPORTED = 0xFFFF


class SunSpecError(RuntimeError):
    """The register map does not contain what batcontrol needs."""


class SunSpecReadRejected(SunSpecError, InverterRequestRejected):
    """The device refused to read the model chain (Modbus exception 1-4).

    Still a refusal for the resilient wrapper, not a lost connection.
    """


class StorageLayoutChanged(SunSpecError):
    """Model 124 is no longer where it was found."""


@dataclass(frozen=True)
class SunSpecModel:
    """One model of the chain; start is the first register after the header."""

    model_id: int
    length: int
    start: int


def format_model_chain(models: list[SunSpecModel]) -> str:
    """Format a chain for messages, e.g. '(1,65) (103,50)'."""
    if not models:
        return "none"
    return " ".join(f"({model.model_id},{model.length})" for model in models)


def read_model_chain(transport: FroniusModbusTransport) -> list[SunSpecModel]:
    """Read the headers of all SunSpec models of a device.

    Raises:
        SunSpecError: If there is no SunSpec marker or the chain has no end.
        OSError: If the device cannot be reached.
    """
    marker = _read(transport, SUNSPEC_MARKER_REGISTER, [])
    if marker != SUNSPEC_MARKER:
        raise SunSpecError(
            f"No SunSpec marker at register {SUNSPEC_MARKER_REGISTER}, "
            f"got {marker}"
        )

    models = []
    header = SUNSPEC_MARKER_REGISTER + len(SUNSPEC_MARKER)
    while len(models) < MAX_MODELS and header + MODEL_HEADER_LENGTH <= 0x10000:
        model_id, length = _read(transport, header, models)
        if model_id == END_MODEL_ID:
            return models
        start = header + MODEL_HEADER_LENGTH
        models.append(SunSpecModel(model_id, length, start))
        header = start + length
    raise SunSpecError(
        "The SunSpec model chain has no end. "
        f"Models found: {format_model_chain(models)}"
    )


def _read(
    transport: FroniusModbusTransport,
    register: int,
    models: list[SunSpecModel],
) -> list[int]:
    """Read two registers; a Modbus error names the place in the chain."""
    try:
        return list(transport.read_registers(register, 2).values)
    except RuntimeError as exc:
        error = (SunSpecReadRejected
                 if isinstance(exc, InverterRequestRejected) else SunSpecError)
        raise error(
            f"Could not read the SunSpec model chain at register {register}: "
            f"{exc}. Models found: {format_model_chain(models)}"
        ) from exc


def find_model(
    models: list[SunSpecModel],
    model_ids,
) -> Optional[SunSpecModel]:
    """Return the first model of the chain with one of the IDs."""
    for model in models:
        if model.model_id in model_ids:
            return model
    return None


def find_storage_model(models: list[SunSpecModel]) -> SunSpecModel:
    """Return the storage control model (124).

    Raises:
        SunSpecError: If it is missing or has an unexpected length. There is
            no fallback address: a write could hit any other setting.
    """
    storage = find_model(models, (STORAGE_MODEL_ID,))
    if storage is None:
        problem = (f"SunSpec storage model {STORAGE_MODEL_ID} not found. "
                   "The inverter offers it only with a battery configured "
                   "(not on a GEN24 without battery, a Verto without storage "
                   "or a Tauro)")
    elif storage.length != STORAGE_MODEL_LENGTH:
        problem = (f"SunSpec storage model {STORAGE_MODEL_ID} has length "
                   f"{storage.length}, expected {STORAGE_MODEL_LENGTH}")
    else:
        return storage
    raise SunSpecError(
        f"{problem}, cannot control the battery. "
        f"Models found: {format_model_chain(models)}"
    )


def check_storage_header(header: list[int], storage_start: int):
    """Check that the header of model 124 is still in front of storage_start.

    The layout changes if the user switches the SunSpec model type, possibly
    also with a firmware update, while batcontrol runs.

    Raises:
        StorageLayoutChanged: If the two registers are not the header of
            model 124.
    """
    if list(header) != [STORAGE_MODEL_ID, STORAGE_MODEL_LENGTH]:
        raise StorageLayoutChanged(
            f"SunSpec storage model {STORAGE_MODEL_ID} no longer has its header "
            f"at register {storage_start - MODEL_HEADER_LENGTH}, got "
            f"{list(header)}"
        )


def check_storage_supported(
    transport: FroniusModbusTransport,
    models: list[SunSpecModel],
    storage_start: int,
):
    """Check that model 124 is not only a placeholder.

    Since register table 1.2.6-1, US inverters without a battery expose
    model 124 with the expected length, but every register is "not
    supported": WChaMax reads 0xFFFF. A WChaMax of 0 means the battery is
    currently not available and is accepted.

    Raises:
        SunSpecError: If WChaMax carries the "not supported" marker.
    """
    wchamax = transport.read_registers(storage_start, 1).values[0]
    if wchamax == WCHAMAX_NOT_SUPPORTED:
        raise SunSpecError(
            f"SunSpec storage model {STORAGE_MODEL_ID} is present, but its "
            "registers are not supported (WChaMax reads 0xFFFF): no battery "
            "is configured on the inverter, cannot control the battery. "
            f"Models found: {format_model_chain(models)}"
        )


def locate_storage_model(
    transport: FroniusModbusTransport,
) -> tuple[list[SunSpecModel], int]:
    """Read the model chain and return it with the start of model 124.

    Raises:
        SunSpecError: If model 124 is missing, has another length or does
            not support its registers (no battery configured).
        OSError: If the device cannot be reached.
    """
    models = read_model_chain(transport)
    storage_start = find_storage_model(models).start
    check_storage_supported(transport, models, storage_start)
    return models, storage_start


class StorageModelLocation:
    """Where model 124 is, shared by the storage reads and the writes.

    If an operation fails with a RuntimeError (a header that no longer
    matches or a Modbus exception), relocate() reads the model chain again
    with the same checks as at startup. There is no fallback address.
    Connection errors (OSError) are no reason to look.
    """

    def __init__(self, transport: FroniusModbusTransport, storage_start: int):
        # bool is an int subclass, but never a register address
        if not isinstance(storage_start, int) or isinstance(
                storage_start, bool):
            raise TypeError(
                "storage_start must be the register address of model 124 "
                f"as int, got {storage_start!r}")
        self.transport = transport
        # First data register of model 124 (WChaMax), after the header
        self.storage_start = storage_start
        self._listeners: list[Callable[[list[SunSpecModel]], None]] = []

    def add_listener(self, listener: Callable[[list[SunSpecModel]], None]):
        """Call listener with the new model chain after each relocate()."""
        self._listeners.append(listener)

    def check_header(self):
        """Read the header of model 124 and check it.

        Raises:
            StorageLayoutChanged: If it is not the header of model 124.
            RuntimeError: If the device answers with a Modbus exception.
        """
        header = self.transport.read_registers(
            self.storage_start - MODEL_HEADER_LENGTH, MODEL_HEADER_LENGTH)
        check_storage_header(header.values, self.storage_start)

    def relocate(self, reason: Exception) -> bool:
        """Read the model chain again after an operation failed with reason.

        Returns True if model 124 moved: the operation may be repeated once
        at the new place. False if it is still where it was, then reason
        was no layout change and is to be raised unchanged.

        Raises:
            SunSpecError: If model 124 cannot be used any more (logged as an
                error).
            OSError: If the device cannot be reached.
        """
        try:
            models, storage_start = locate_storage_model(self.transport)
        except SunSpecError as exc:
            logger.error(
                "Fronius Modbus storage model 124 not usable after a failed "
                "operation (%s): %s", reason, exc)
            raise
        if storage_start == self.storage_start:
            return False
        logger.warning(
            "Fronius Modbus register layout changed (%s): storage model 124 "
            "moved from header register %d to %d, SunSpec models: %s. "
            "batcontrol continues with the new layout; restart other Modbus "
            "clients such as evcc",
            reason, self.storage_start - MODEL_HEADER_LENGTH,
            storage_start - MODEL_HEADER_LENGTH, format_model_chain(models))
        self.storage_start = storage_start
        for listener in self._listeners:
            listener(models)
        return True
