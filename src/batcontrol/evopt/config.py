""" Configuration of the evcc optimizer API

The optimizer is its own process (``python -m batcontrol.evopt``) with its
own, self-contained file ``evcc_optimizer.yaml``. It never reads the
batcontrol configuration. The logic sections use the same names as the
batcontrol configuration (``timezone``, ``battery_control``,
``battery_control_expert``, ``peak_shaving``), so values can be copied
over. They are checked with the startup validation of batcontrol
(batcontrol.config) and parsed by logic/parameters.py.

Only keys that change the optimizer's result are accepted. Anything else is
ignored with a warning, so a key copied from the batcontrol configuration
that has no effect here does not pass silently.
"""
import dataclasses
import datetime
import logging
import math
import os
from typing import Mapping, Tuple

import yaml

from ..config import check_battery_control, parse_timezone
from ..config.battery_control import coerce_numeric_strings
from ..logic.parameters import LogicSettings, parse_logic_settings
from ..value_utils import parse_bool_config, parse_non_negative_number
from .context import LogicContext

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_FILE = 'config/evcc_optimizer.yaml'

DEFAULT_TIMEZONE = 'Europe/Berlin'

DEFAULT_HOST = '0.0.0.0'
DEFAULT_PORT = 7050
DEFAULT_LOGLEVEL = 'info'
DEFAULT_MAX_GRID_CHARGE_RATE = 0.0
DEFAULT_BLOCK_BATTERY_WHILE_CHARGING = True
DEFAULT_IGNORE_CHARGE_FROM_GRID = False

LOGLEVELS = ('debug', 'info', 'warning', 'error')

# Every key the file may contain. The sections are passed on to the logic
# parser; their keys are the ones with an effect on a simulation (e.g.
# production_offset_percent is left out: evcc sends the PV forecast;
# battery_control.type too: the simulation always runs the default logic,
# also for default_max_charge, see docs/integrations/evcc-optimizer.md).
TOP_LEVEL_KEYS = (
    'host', 'port', 'loglevel', 'timezone',
    'max_grid_charge_rate', 'block_battery_while_charging',
    'ignore_charge_from_grid',
    'battery_control', 'battery_control_expert', 'peak_shaving',
)
SECTION_KEYS: Mapping[str, Tuple[str, ...]] = {
    'battery_control': (
        'min_price_difference', 'min_price_difference_rel',
        'always_allow_discharge_limit', 'max_charging_from_grid_limit',
        'min_recharge_amount', 'min_grid_charge_soc',
        'grid_charge_target_strategy',
    ),
    'battery_control_expert': (
        'charge_rate_multiplier', 'soften_price_difference_on_charging',
        'soften_price_difference_on_charging_factor',
        'spread_grid_charge_over_charge_window', 'round_price_digits',
        'preserve_min_grid_charge_soc', 'max_forecast_hours',
    ),
    'peak_shaving': (
        'enabled', 'time_active', 'price_active', 'solar_cap_active',
        'allow_full_battery_after', 'price_limit', 'feed_in_limit_w',
        'feed_in_limit_headroom',
    ),
}

# Removed keys that are passed on to the logic parser although they are not
# part of the file: peak_shaving.mode stops the start like in batcontrol,
# with the hint to use the switches (dropping it would change the rules).
LEGACY_KEYS: Mapping[str, Tuple[str, ...]] = {
    'peak_shaving': ('mode',),
}
# Keys that moved: ignored here, the warning names the new location.
MOVED_KEYS = {
    ('battery_control', 'charge_rate_multiplier'):
        'battery_control_expert.charge_rate_multiplier',
}

PEAK_SHAVING_SWITCHES = ('enabled', 'time_active', 'price_active',
                         'solar_cap_active')
PEAK_SHAVING_NUMBERS = ('allow_full_battery_after', 'price_limit',
                        'feed_in_limit_w', 'feed_in_limit_headroom')
# Limits of values the simulation computes with directly: (low, high)
VALUE_LIMITS = {
    ('battery_control_expert', 'round_price_digits'): (0, 15),
    ('battery_control_expert', 'max_forecast_hours'): (0, 8760),  # h
    ('battery_control_expert', 'charge_rate_multiplier'): (0, 100),
    ('peak_shaving', 'feed_in_limit_headroom'): (0, 100),
}


@dataclasses.dataclass(frozen=True)
class EvoptConfig:  # pylint: disable=too-many-instance-attributes
    """ Validated content of evcc_optimizer.yaml. """
    timezone: datetime.tzinfo
    logic: LogicSettings
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    loglevel: str = DEFAULT_LOGLEVEL
    # W, caps the planned grid charge power of the home battery, 0: the
    # request's c_max
    max_grid_charge_rate: float = DEFAULT_MAX_GRID_CHARGE_RATE
    # no home battery discharge while a vehicle charges (batcontrol's evcc
    # guard)
    block_battery_while_charging: bool = DEFAULT_BLOCK_BATTERY_WHILE_CHARGING
    # plan grid charging although evcc sends charge_from_grid false
    ignore_charge_from_grid: bool = DEFAULT_IGNORE_CHARGE_FROM_GRID

    def describe(self) -> str:
        """ One line summary for the startup log. """
        host = f'[{self.host}]' if ':' in self.host else self.host
        return f'http://{host}:{self.port}'

    def logic_context(self) -> LogicContext:
        """ The LogicContext every simulation of this process uses. """
        return LogicContext.from_settings(
            self.logic, self.timezone,
            max_grid_charge_rate_w=self.max_grid_charge_rate,
            block_battery_while_charging=self.block_battery_while_charging,
            ignore_charge_from_grid=self.ignore_charge_from_grid,
        )


def _unset(value) -> bool:
    """ True for a value that means "not configured" (None or blank). """
    return value is None or (isinstance(value, str) and not value.strip())


def _as_port(value, where: str) -> int:
    if _unset(value):
        return DEFAULT_PORT
    port = None
    # int(True) is 1 and int(7050.9) is 7050: neither is a valid port
    if isinstance(value, float):
        if value.is_integer():
            port = int(value)
    elif isinstance(value, (int, str)) and not isinstance(value, bool):
        try:
            port = int(value)
        except ValueError:
            port = None
    if port is None or not 1 <= port <= 65535:
        raise ValueError(
            f'{where}: port must be a number from 1 to 65535, got {value!r}')
    return port


def _as_host(value, where: str) -> str:
    if _unset(value):
        return DEFAULT_HOST
    if not isinstance(value, str):
        raise ValueError(f'{where}: host must be a string, got {value!r}')
    host = value.strip()
    # '[::1]' is URL notation; uvicorn needs the bare address to bind it.
    if host.startswith('[') and host.endswith(']'):
        host = host[1:-1]
    return host


def _as_loglevel(value, where: str) -> str:
    if _unset(value):
        return DEFAULT_LOGLEVEL
    level = str(value).strip().lower()
    if level not in LOGLEVELS:
        raise ValueError(
            f'{where}: loglevel must be one of {", ".join(LOGLEVELS)},'
            f' got {value!r}')
    return level


def _as_bool(value, key: str, default: bool, where: str) -> bool:
    if _unset(value):
        return default
    try:
        return parse_bool_config(value, key)
    except ValueError as exc:
        raise ValueError(f'{where}: {exc}') from exc


def _known_sections(content: dict, where: str) -> dict:
    """ The logic sections with only the keys that have an effect here.

    Other keys are dropped with a warning; a section that is no mapping
    is an error (YAML null counts as empty).
    """
    sections = {}
    for section, keys in SECTION_KEYS.items():
        keys = keys + LEGACY_KEYS.get(section, ())
        value = content.get(section)
        if value is None:
            sections[section] = {}
            continue
        if not isinstance(value, dict):
            raise ValueError(
                f'{where}: {section} must be a mapping of key: value'
                f' settings, got {type(value).__name__}')
        for key in value:
            if (section, key) in MOVED_KEYS:
                logger.warning(
                    '%s: %s.%s is ignored in the evcc optimizer, set %s'
                    ' instead', where, section, key,
                    MOVED_KEYS[(section, key)])
            elif key not in keys:
                logger.warning(
                    '%s: %s.%s has no effect in the evcc optimizer and is'
                    ' ignored', where, section, key)
        sections[section] = {k: v for k, v in value.items() if k in keys}
    return sections


def _check_simulation_values(checked: dict) -> list:
    """ Problems batcontrol's validation does not look for, but that would
    fail every request: it does not cover peak_shaving, and the simulation
    computes with two expert values without the control loop's limits.

    Parses the peak_shaving switches in place (a quoted "false" would
    otherwise count as true).
    """
    problems = []
    peak_shaving = checked['peak_shaving']
    for key in PEAK_SHAVING_SWITCHES:
        if key in peak_shaving:
            try:
                peak_shaving[key] = parse_bool_config(
                    peak_shaving[key], f'peak_shaving.{key}')
            except ValueError as exc:
                problems.append(str(exc))
    for key in PEAK_SHAVING_NUMBERS:
        value = peak_shaving.get(key)
        if isinstance(value, str):
            # "nan" and "inf" are no numeric strings for the coercion, but
            # the parser would convert them
            try:
                value = float(value)
            except ValueError:
                continue    # the parser names it
        if isinstance(value, float) and not math.isfinite(value):
            problems.append(
                f'peak_shaving.{key} must be a finite number,'
                f' got {peak_shaving[key]!r}')
    for (section, key), (low, high) in VALUE_LIMITS.items():
        value = checked[section].get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) \
                and not low <= value <= high:
            problems.append(
                f'{section}.{key} must be between {low} and {high},'
                f' got {value!r}')
    return problems


def _checked_sections(sections: dict, where: str) -> dict:
    """ The logic sections, checked like batcontrol checks them at startup.

    Uses batcontrol's own validation (batcontrol.config) for
    battery_control and battery_control_expert, so a value is accepted,
    warned about or rejected as in batcontrol_config.yaml.
    Differences: a blank value counts as not configured (the default
    applies), and a value that would fail every request stops the start
    here - what batcontrol only trips over later in a control cycle, and
    what _check_simulation_values finds.
    A number given as a string is replaced by the number.
    """
    checked = {
        name: {key: value for key, value in section.items()
               if not _unset(value)}
        for name, section in sections.items()}
    coerce_numeric_strings(checked)
    report = check_battery_control(checked)
    for warning in report.warnings:
        logger.warning('%s: %s', where, warning)
    problems = (report.fatal + report.errors
                + _check_simulation_values(checked))
    if problems:
        raise ValueError(f'{where}: ' + '; '.join(problems))
    return checked


def _timezone(content: dict, where: str) -> datetime.tzinfo:
    """ The configured time zone, DEFAULT_TIMEZONE if not set. """
    value = content.get('timezone')
    if _unset(value):
        logger.warning(
            '%s: timezone is not set, using %s. Set it to the local time'
            ' zone, it places the peak shaving hour', where, DEFAULT_TIMEZONE)
        value = DEFAULT_TIMEZONE
    try:
        return parse_timezone(value)
    except ValueError as exc:
        raise ValueError(f'{where}: {exc}') from exc


def parse_evopt_config(content, source: str = 'evcc_optimizer.yaml'
                       ) -> EvoptConfig:
    """ Build an EvoptConfig from the parsed content of the file.

    Every key falls back to its default, an empty file included (a
    missing `timezone` is logged as a warning). Unknown keys are ignored
    with a warning. Raises ValueError naming `source` and the key.
    """
    if content is None:
        content = {}
    if not isinstance(content, dict):
        raise ValueError(
            f'{source} must be a mapping of settings,'
            f' got {type(content).__name__}')
    for key in content:
        if key == 'enabled':
            logger.warning(
                '%s: enabled is ignored, starting python -m batcontrol.evopt'
                ' is the opt-in', source)
        elif key not in TOP_LEVEL_KEYS:
            logger.warning('%s: unknown key %s is ignored', source, key)

    sections = _checked_sections(_known_sections(content, source), source)
    timezone = _timezone(content, source)
    try:
        logic = parse_logic_settings(sections)
    except (ValueError, RuntimeError) as exc:
        raise ValueError(f'{source}: {exc}') from exc
    rate = content.get('max_grid_charge_rate')
    if _unset(rate):
        rate = DEFAULT_MAX_GRID_CHARGE_RATE
    try:
        rate = parse_non_negative_number(rate, 'max_grid_charge_rate')
    except ValueError as exc:
        raise ValueError(f'{source}: {exc}') from exc

    return EvoptConfig(
        timezone=timezone,
        logic=logic,
        host=_as_host(content.get('host'), source),
        port=_as_port(content.get('port'), source),
        loglevel=_as_loglevel(content.get('loglevel'), source),
        max_grid_charge_rate=rate,
        block_battery_while_charging=_as_bool(
            content.get('block_battery_while_charging'),
            'block_battery_while_charging',
            DEFAULT_BLOCK_BATTERY_WHILE_CHARGING, source),
        ignore_charge_from_grid=_as_bool(
            content.get('ignore_charge_from_grid'),
            'ignore_charge_from_grid',
            DEFAULT_IGNORE_CHARGE_FROM_GRID, source),
    )


def load_evopt_config(path: str) -> EvoptConfig:
    """ Load and validate the optimizer configuration file at `path`.

    Raises ValueError naming the file for a missing, unreadable or invalid
    file - including a path that exists but is no regular file (a
    directory, e.g. from a Docker bind mount of a missing file).
    """
    if not os.path.exists(path):
        raise ValueError(f'{path} not found')
    if not os.path.isfile(path):
        raise ValueError(f'{path} is not a readable file')
    try:
        with open(path, 'r', encoding='UTF-8') as handle:
            content = yaml.safe_load(handle)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f'{path} cannot be read: {exc}') from exc
    return parse_evopt_config(content, path)
