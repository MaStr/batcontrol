"""Find the SunSpec models in the register map of a Fronius device.

The register address of a model depends on the models before it. With the
SunSpec model type "float" the GEN24 exposes model 113 (60 registers) instead
of model 103 (50 registers), so every model behind it moves by 10 registers.
Addresses are therefore never hardcoded, but read from the model chain
(issue #538).
"""

from dataclasses import dataclass
from typing import Optional

from .types import FroniusModbusTransport

SUNSPEC_MARKER_REGISTER = 40000
SUNSPEC_MARKER = [0x5375, 0x6E53]  # "SunS"
MODEL_HEADER_LENGTH = 2
END_MODEL_ID = 0xFFFF
# Far more than any device has. Ends the walk if the registers hold no chain.
MAX_MODELS = 64

STORAGE_MODEL_ID = 124
STORAGE_MODEL_LENGTH = 24


class SunSpecError(RuntimeError):
    """The register map does not contain what batcontrol needs."""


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
        raise SunSpecError(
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
        problem = f"SunSpec storage model {STORAGE_MODEL_ID} not found"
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
    """Check that the header of model 124 is still where it was at startup.

    The layout changes if the user switches the SunSpec model type, possibly
    also with a firmware update, while batcontrol runs.

    Raises:
        SunSpecError: If the two header registers are not those of model 124.
    """
    if list(header) != [STORAGE_MODEL_ID, STORAGE_MODEL_LENGTH]:
        raise SunSpecError(
            f"SunSpec storage model {STORAGE_MODEL_ID} no longer has its header "
            f"at register {storage_start - MODEL_HEADER_LENGTH}, the register "
            "layout of the inverter "
            "has changed. Nothing is written to the old addresses. "
            "Restart batcontrol to read the new layout."
        )
