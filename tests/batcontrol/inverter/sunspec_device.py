"""Simulated SunSpec register maps for the Fronius Modbus tests."""

from batcontrol.inverter.fronius_modbus.tcp_transport import (
    READ_HOLDING_REGISTERS,
    modbus_exception,
)
from batcontrol.inverter.fronius_modbus.types import RegisterRead

# Model chains of a GEN24 Plus, scanned for issue #538: (id, length)
INT_SF_CHAIN = [(1, 65), (103, 50), (120, 26), (121, 30), (122, 44),
                (123, 24), (160, 88), (124, 24)]
FLOAT_CHAIN = [(1, 65), (113, 60), (120, 26), (121, 30), (122, 44),
               (123, 24), (160, 88), (124, 24)]
INT_SF_METER_CHAIN = [(1, 65), (203, 105)]
FLOAT_METER_CHAIN = [(1, 65), (213, 124)]

# Model 124 as read for issue #538, plus the scale factors
STORAGE_VALUES = {0: 10240, 1: 100, 3: 0, 5: 700, 6: 630, 9: 6, 10: 10000,
                  11: 10000, 13: 0, 15: 1, 16: 0, 19: 65534, 20: 65534,
                  23: 65534}


def register_map(chain, values=None):
    """Return {register: value} of a device.

    values maps a model ID to {offset: value}; other registers are 0.
    """
    registers = {40000: 0x5375, 40001: 0x6E53}
    address = 40002
    for model_id, length in [*chain, (0xFFFF, 0)]:
        registers[address] = model_id
        registers[address + 1] = length
        start = address + 2
        data = (values or {}).get(model_id, {})
        for offset in range(length):
            registers[start + offset] = data.get(offset, 0)
        address = start + length
    return registers


def storage_values(registers, chain):
    """Return model 124 of a register map as {offset: value}."""
    start = 40002
    for model_id, length in chain:
        start += 2
        if model_id == 124:
            return {offset: registers[start + offset] for offset in range(24)}
        start += length
    raise KeyError(124)


def switch_layout(device, old_chain, new_chain, extra=None):
    """Switch the SunSpec model type of a running device.

    Model 124 keeps its values (the control state), only its place moves.
    """
    values = {124: storage_values(device.registers, old_chain), **(extra or {})}
    device.registers.clear()
    device.registers.update(register_map(new_chain, values))


class SunSpecDevice:
    """Transport that answers from a register map and applies the writes."""

    def __init__(self, registers):
        self.registers = registers
        self.writes = []
        self.read_requests = []
        self.close_count = 0

    def read_registers(self, register, count):
        self.read_requests.append((register, count))
        wanted = range(register, register + count)
        if any(address not in self.registers for address in wanted):
            raise modbus_exception(2, READ_HOLDING_REGISTERS, register)
        return RegisterRead(
            register, [self.registers[address] for address in wanted])

    def write_registers(self, writes):
        for write in writes:
            self.writes.append((write.register, write.value))
            self.registers[write.register] = write.value

    def close(self):
        self.close_count += 1
