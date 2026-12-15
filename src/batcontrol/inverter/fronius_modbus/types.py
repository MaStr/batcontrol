"""Shared Fronius Modbus value objects and protocols."""

from dataclasses import dataclass
from typing import Protocol


class ModbusExceptionResponse(RuntimeError):
    """The device answered with a Modbus exception, e.g. 2: illegal address."""

    def __init__(self, code: int):
        super().__init__(f"Modbus exception: {code}")
        self.code = code


@dataclass(frozen=True)
class RegisterWrite:
    """Single holding-register write."""

    register: int
    value: int


@dataclass(frozen=True)
class RegisterRead:
    """Register block read result."""

    start_register: int
    values: list[int]


class FroniusModbusTransport(Protocol):
    """Minimal transport seam for Fronius Modbus register access."""

    def read_registers(self, register: int, count: int) -> RegisterRead:
        """Read a contiguous register block."""

    def write_registers(self, writes: list[RegisterWrite]):
        """Write one ordered batch of register values."""
