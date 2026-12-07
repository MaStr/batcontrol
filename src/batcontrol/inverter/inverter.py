""" Factory for inverter providers """

import logging
import math
from pathlib import Path
from contextlib import suppress
from .baseclass import (
    DEFAULT_MAX_SOC,
    DEFAULT_MIN_CHARGE_RATE,
    DEFAULT_MIN_SOC,
)
from .fronius_modbus import FroniusModbusGridStatusReader
from .fronius_modbus import FroniusModbusInverter
from .fronius_modbus import FroniusModbusTcpTransport
from .group import InverterGroup
from .inverter_interface import InverterInterface
from .resilient_wrapper import (
    ResilientInverterWrapper,
    DEFAULT_OUTAGE_TOLERANCE_SECONDS,
)

logger = logging.getLogger(__name__)

# Keys without a default per inverter type, besides max_grid_charge_rate.
# Also the list of the known types.
REQUIRED_KEYS = {
    'fronius_gen24': ('user', 'password'),
    'fronius-modbus': ('address', 'capacity'),
    'mqtt': ('capacity',),
    'dummy': (),
}


class Inverter:
    """ Factory for inverter providers """
    # Instances of the inverter classes are created here
    num_inverters = 0

    @staticmethod
    def create_inverters(config, data_directory=None) -> InverterInterface:
        """ Create the inverter(s) described by the 'inverter' config section.

        The section is either a single mapping (one inverter) or a list of
        mappings (several inverters). Several inverters are combined into an
        InverterGroup, which behaves like a single, larger battery.

        Args:
            config: the 'inverter' config section.
            data_directory: application data directory; inverters that keep
                backup files store them below it.

        Returns:
            InverterInterface: a single inverter or an InverterGroup.
        """
        Inverter._check_section(config)

        if isinstance(config, dict):
            return Inverter.create_inverter(
                config, data_directory=data_directory)

        if len(config) == 1:
            return Inverter.create_inverter(
                config[0], inverter_num=0, data_directory=data_directory)

        inverters = []
        try:
            for num, entry in enumerate(config):
                inverters.append(
                    Inverter.create_inverter(
                        entry, inverter_num=num,
                        data_directory=data_directory))
        except Exception:
            # Release whatever was already opened before re-raising.
            for created in inverters:
                with suppress(Exception):
                    created.shutdown()
            raise

        return InverterGroup(inverters)

    @staticmethod
    def config_errors(config) -> list:
        """ What keeps create_inverters() from working, as messages.

        Checks the 'inverter' config section without creating an inverter
        and without changing the section. Used by the startup validation
        (config/validation.py).
        """
        try:
            Inverter._check_section(config)
        except RuntimeError as exc:
            return [str(exc)]
        errors = []
        entries = config if isinstance(config, list) else [config]
        for index, entry in enumerate(entries):
            try:
                # A copy: the check resolves the legacy key in place
                Inverter._require_max_grid_charge_rate(dict(entry), index)
            except RuntimeError as exc:
                errors.append(str(exc))
            errors.extend(Inverter._type_errors(entry, index))
            errors.extend(Inverter._number_errors(entry, index))
        return errors

    @staticmethod
    def _number_errors(config: dict, index: int) -> list:
        """ Optional values that are computed with right after the inverter
        was created, as messages if they are not a number. """
        keys = ['max_pv_charge_rate', 'min_pv_charge_rate']
        if config.get('enable_resilient_wrapper', True):
            keys.append('outage_tolerance_minutes')
        return [f'[Inverter] Inverter {index}: {key} must be a number, '
                f'got {config[key]!r}'
                for key in keys
                if key in config and not isinstance(config[key], (int, float))]

    @staticmethod
    def _type_errors(config: dict, index: int) -> list:
        """ Unknown type or missing keys of one inverter, as messages. """
        raw_type = config.get('type')
        inverter_type = raw_type.lower() if isinstance(raw_type, str) else None
        if inverter_type not in REQUIRED_KEYS:
            return [
                f'[Inverter] Inverter {index}: unknown type {raw_type!r}, '
                f'expected one of {tuple(REQUIRED_KEYS)}'
            ]
        missing = [key for key in REQUIRED_KEYS[inverter_type]
                   if key not in config]
        if inverter_type == 'fronius_gen24' \
                and not str(config.get('address') or '').strip():
            missing.insert(0, 'address')
        return [f'[Inverter] Inverter {index} (type {inverter_type}): '
                f'{key} is required' for key in missing]

    @staticmethod
    def _check_section(config) -> None:
        """ Check the structure of the 'inverter' section and that no two
        entries control the same device.

        Raises:
            RuntimeError: naming the problem.
        """
        if isinstance(config, dict):
            return

        if not isinstance(config, list):
            raise RuntimeError(
                '[Inverter] The inverter configuration must be a mapping or a '
                f'list of mappings, got {type(config).__name__}'
            )
        if not config:
            raise RuntimeError(
                '[Inverter] The inverter configuration list is empty'
            )
        for index, entry in enumerate(config):
            if not isinstance(entry, dict):
                raise RuntimeError(
                    f'[Inverter] Inverter entry {index} must be a mapping, '
                    f'got {type(entry).__name__}'
                )

        Inverter._check_unique_mqtt_topics(config)
        Inverter._check_unique_fronius_addresses(config)

    @staticmethod
    def _check_unique_mqtt_topics(config: list) -> None:
        """ Reject MQTT inverters that would share the same base topic.

        Two MQTT inverters on one topic would read the same SOC and send
        their commands to the same receiver, which is always a config error.
        """
        seen = {}
        for index, entry in enumerate(config):
            if str(entry.get('type', '')).lower() != 'mqtt':
                continue
            base_topic = entry.get('base_topic', 'default')
            if base_topic == 'default':
                # Resolved per inverter_num later, so always unique.
                continue
            base_topic = str(base_topic).rstrip('/')
            if base_topic in seen:
                raise RuntimeError(
                    f'[Inverter] MQTT inverters {seen[base_topic]} and {index} '
                    f'share the base_topic "{base_topic}". Every MQTT '
                    'inverter needs its own base_topic.'
                )
            seen[base_topic] = index

    @staticmethod
    def _check_unique_fronius_addresses(config: list) -> None:
        """ Reject Fronius GEN24 entries that share the same address.

        Both would control the same device, and their settings backups are
        named after the address, so they would overwrite each other.
        """
        seen = {}
        for index, entry in enumerate(config):
            if str(entry.get('type', '')).lower() != 'fronius_gen24':
                continue
            address = str(entry.get('address') or '').strip().lower()
            if not address:
                # Reported with a clear message by create_inverter.
                continue
            if address in seen:
                raise RuntimeError(
                    f'[Inverter] Fronius inverters {seen[address]} and {index} '
                    f'share the address "{address}". Every Fronius GEN24 '
                    'inverter needs its own address.'
                )
            seen[address] = index

    @staticmethod
    def create_inverter(config: dict, inverter_num: int = None,
                        data_directory=None) -> InverterInterface:
        """ Select and configure an inverter based on the given configuration

        Args:
            config: the configuration of this single inverter.
            inverter_num: explicit index used for the MQTT topic of this
                inverter. If omitted, a process-wide counter is used.
            data_directory: application data directory. Fronius GEN24 keeps
                its settings backups in <data_directory>/fronius; without it
                they go to ./config as before.
        """
        Inverter._require_max_grid_charge_rate(
            config,
            inverter_num if inverter_num is not None
            else Inverter.num_inverters,
        )

        # introducing parameter max_pv_charge_rate. Assign default value here,
        # in case there is no value defined in the config file to avoid a KeyError
        if not 'max_pv_charge_rate' in config.keys():
            config['max_pv_charge_rate'] = 0

        inverter = None

        if config['type'].lower() == 'fronius_gen24':
            from .fronius import FroniusWR

            address = str(config.get('address') or '').strip()
            if not address:
                raise RuntimeError(
                    '[Inverter] fronius_gen24 requires an address '
                    '(IP or hostname of the inverter)'
                )
            iv_config = {
                'address': address,
                'user': config['user'],
                'password': config['password'],
                'max_grid_charge_rate': config['max_grid_charge_rate'],
                'max_pv_charge_rate': config['max_pv_charge_rate'],
                'fronius_inverter_id': config.get('fronius_inverter_id', 1),
                'fronius_controller_id': config.get('fronius_controller_id', 0),
                'capacity': config.get('capacity', -1),
                'backup_directory': (
                    str(Path(data_directory) / 'fronius')
                    if data_directory is not None else None
                ),
            }
            inverter=FroniusWR(iv_config)
        elif config['type'].lower() == 'dummy':
            from .dummy import Dummy
            iv_config = {
                'max_grid_charge_rate': config['max_grid_charge_rate'],
                'max_pv_charge_rate': config['max_pv_charge_rate'],
            }
            # Optional overrides of the simulated battery, used to demo
            # several differently sized/charged batteries without hardware.
            for key in ('capacity', 'soc', 'min_soc', 'max_soc'):
                if config.get(key) is not None:
                    iv_config[key] = config[key]
            inverter=Dummy(iv_config)
        elif config['type'].lower() == 'mqtt':
            from .mqtt_inverter import MqttInverter
            iv_config = {
                'base_topic': config.get('base_topic', 'default'),
                'capacity': config['capacity'],
                'min_soc': config.get('min_soc', DEFAULT_MIN_SOC),
                'max_soc': config.get('max_soc', DEFAULT_MAX_SOC),
                'max_grid_charge_rate': config['max_grid_charge_rate'],
                **(
                    {'cache_ttl': config['cache_ttl']}
                    if config.get('cache_ttl') is not None else {}
                )
            }
            inverter=MqttInverter(iv_config)
        elif config['type'].lower() == 'fronius-modbus':
            inverter = Inverter._create_fronius_modbus(config)
        else:
            raise RuntimeError(f'[Inverter] Unknown inverter type {config["type"]}')

        inverter.inverter_type = config['type'].lower()
        if inverter_num is None:
            inverter.inverter_num = Inverter.num_inverters
            Inverter.num_inverters += 1
        else:
            inverter.inverter_num = inverter_num

        # Apply the rate limits for every backend in one place. InverterGroup
        # needs them on the inverter to split a group-wide rate correctly, and
        # not every backend reads them from its own config.
        inverter.max_pv_charge_rate = config['max_pv_charge_rate']
        inverter.min_charge_rate = config.get(
            'min_charge_rate', DEFAULT_MIN_CHARGE_RATE)
        inverter.min_pv_charge_rate = config.get('min_pv_charge_rate', 0)

        return Inverter._wrap_resilient(inverter, config)

    @staticmethod
    def _require_max_grid_charge_rate(config: dict, index: int) -> None:
        """ Resolve and validate max_grid_charge_rate of one inverter.

        The value depends on the hardware, so there is no default. The
        legacy key max_charge_rate is still accepted as an alias; the new
        key wins when both are set.

        Raises:
            RuntimeError: if the value is missing, not a number, not
                finite or <= 0.
        """
        inverter_type = config.get('type', 'unknown')
        if ('max_grid_charge_rate' not in config
                and 'max_charge_rate' in config):
            config['max_grid_charge_rate'] = config['max_charge_rate']

        value = config.get('max_grid_charge_rate')
        if value is None:
            raise RuntimeError(
                f'[Inverter] Inverter {index} (type {inverter_type}): '
                'max_grid_charge_rate is required. Set it to the maximum '
                'power in W your inverter may charge the battery from the '
                'grid, e.g. max_grid_charge_rate: 5000'
            )
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RuntimeError(
                f'[Inverter] Inverter {index} (type {inverter_type}): '
                f'max_grid_charge_rate must be a number in W, got {value!r}'
            )
        # NaN passes 'value <= 0', and inf would scale every rate to 0 %.
        if not math.isfinite(value) or value <= 0:
            raise RuntimeError(
                f'[Inverter] Inverter {index} (type {inverter_type}): '
                'max_grid_charge_rate must be a finite number greater than '
                f'0 W, got {value}'
            )

    @staticmethod
    def _create_fronius_modbus(config: dict):
        """ Build a Fronius Modbus inverter, closing transports on failure. """
        transport = None
        extra_transports = []
        try:
            transport = FroniusModbusTcpTransport(
                config['address'],
                port=config.get('port', 502),
                unit_id=config.get('unit_id', 1),
            )
            grid_status_reader = None
            if config.get('backup_mode_safety_enabled', False):
                meter_transport = FroniusModbusTcpTransport(
                    config['address'],
                    port=config.get('port', 502),
                    unit_id=config.get('meter_unit_id', 200),
                )
                extra_transports.append(meter_transport)
                grid_status_reader = FroniusModbusGridStatusReader(
                    transport,
                    meter_transport,
                )
            return FroniusModbusInverter(
                transport,
                max_charge_rate=config['max_grid_charge_rate'],
                capacity=config['capacity'],
                min_soc=config.get('min_soc', DEFAULT_MIN_SOC),
                max_soc=config.get('max_soc', DEFAULT_MAX_SOC),
                revert_seconds=config.get('revert_seconds', 0),
                grid_status_reader=grid_status_reader,
                extra_transports=extra_transports,
            )
        except Exception:  # pylint: disable=broad-exception-caught
            for opened_transport in [transport, *extra_transports]:
                close = getattr(opened_transport, 'close', None)
                if close is not None:
                    with suppress(Exception):
                        close()
            raise

    @staticmethod
    def _wrap_resilient(inverter, config: dict) -> InverterInterface:
        """ Wrap an inverter for graceful outage handling, if enabled.

        The wrapper stays around the individual inverter, also when several
        inverters are combined into a group, so every device keeps its own
        outage clock.
        """
        # Check if resilient wrapper is enabled (default: True)
        if not config.get('enable_resilient_wrapper', True):
            logger.info('Resilient wrapper disabled by configuration')
            return inverter

        # Get outage tolerance from config (default: 24 minutes)
        outage_tolerance = config.get(
            'outage_tolerance_minutes',
            DEFAULT_OUTAGE_TOLERANCE_SECONDS / 60
        ) * 60  # Convert to seconds

        logger.info(
            'Wrapping inverter with resilient wrapper '
            '(outage tolerance: %.1f min)',
            outage_tolerance / 60,
        )
        return ResilientInverterWrapper(
            inverter,
            outage_tolerance_seconds=outage_tolerance,
        )
