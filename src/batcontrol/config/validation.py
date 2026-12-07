"""Startup validation of the configuration.

validate_config() is the first step of Batcontrol.__init__. Values the
core cannot start with stop batcontrol there in every mode, before the
inverter is created and changed. The checks use the parsers of the core,
so only configurations stop that never started. One exception:
always_allow_discharge_limit 0 or below stops startup, because it switches
the whole control off.

The environment variable BATCONTROL_CONFIG_VALIDATION selects what happens
with values that start, but fail later in the control cycle:

- warn (default): they are logged as errors and startup continues. A
  configuration that started before keeps starting.
- strict: they stop startup as well.

Plausibility findings are warnings in both modes. Also in both modes,
numeric strings are replaced by their numbers in the config dict (the Home
Assistant add-on delivers some numbers as strings).

See docs/development/pydantic-config-migration.md.
"""
import logging
import os
from dataclasses import dataclass, field
from typing import Optional

from pydantic import BaseModel, ValidationError

from ..evcc_api import evcc_config_errors, evcc_config_warnings
from ..inverter import Inverter
from ..logic.logic_interface import PeakShavingConfig
from ..mqtt_api import mqtt_config_errors
from .battery_control import (
    EXPERT_SECTION,
    NOT_PARSED_AT_STARTUP,
    NUMERIC_KEYS,
    SECTION,
    BatteryControlExpertSection,
    BatteryControlSection,
    check_always_allow_disabled,
    check_legacy_charge_rate_multiplier,
    check_max_soc,
    coerce_numeric_strings,
    unknown_keys,
)
from .general import (
    TIME_RESOLUTION_KEY,
    parse_time_resolution,
    parse_timezone,
)

logger = logging.getLogger(__name__)

VALIDATION_ENV = 'BATCONTROL_CONFIG_VALIDATION'
MODE_WARN = 'warn'
MODE_STRICT = 'strict'
VALIDATION_MODES = (MODE_WARN, MODE_STRICT)

PEAK_SHAVING_SECTION = 'peak_shaving'


class ConfigValidationError(ValueError):
    """The configuration stops startup; the message names the keys."""


@dataclass
class ValidationReport:
    """Findings of one validation run, as log ready messages.

    fatal stops startup in every mode, errors only in strict mode.
    """
    fatal: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


def validation_mode() -> str:
    """The configured validation mode; unknown values fall back to warn."""
    raw = os.environ.get(VALIDATION_ENV)
    if raw is None or not raw.strip():
        return MODE_WARN
    mode = raw.strip().lower()
    if mode not in VALIDATION_MODES:
        logger.warning(
            '[Config] %s=%r is not one of %s, using %r',
            VALIDATION_ENV, raw, VALIDATION_MODES, MODE_WARN)
        return MODE_WARN
    return mode


def _format_error(section: str, error: dict) -> str:
    """One readable line for a pydantic error entry."""
    location = '.'.join(str(part) for part in error.get('loc', ()))
    key = f'{section}.{location}' if location else section
    message = error.get('msg', '')
    # A ValueError raised by one of the value_utils parsers already names
    # the key, pydantic only prefixes it.
    message = message.removeprefix('Value error, ')
    if key in message:
        return message
    return f'{key}: {message}, got {error.get("input")!r}'


def _validate_section(config: dict, section: str, model: type[BaseModel],
                      report: ValidationReport,
                      not_fatal: tuple = ()) -> None:
    """Validate one mapping section, collect its findings.

    An unusable value is fatal, the core raises on it at startup. Keys in
    not_fatal are the exception: the core does not look at them before the
    control cycle, so they are errors.
    """
    raw = config.get(section)
    if raw is None:
        return
    if not isinstance(raw, dict):
        report.fatal.append(
            f'{section} must be a mapping of key: value settings, '
            f'got {type(raw).__name__}')
        return
    for key in unknown_keys(raw, model):
        report.warnings.append(
            f'Unknown key {section}.{key} is ignored (typo?)')
    context = {'warnings': []}
    # A key that is not a string can only be unknown (reported above);
    # pydantic would turn it into an error the code never raised.
    known = {key: value for key, value in raw.items() if isinstance(key, str)}
    try:
        model.model_validate(known, context=context)
    except ValidationError as exc:
        for error in exc.errors():
            findings = (report.errors if error['loc'][0] in not_fatal
                        else report.fatal)
            findings.append(_format_error(section, error))
    # Field level warnings are collected even when another field failed
    report.warnings.extend(context['warnings'])


def check_battery_control(config: dict,
                          inverter_max_soc=None) -> ValidationReport:
    """Validate battery_control and battery_control_expert.

    Never raises and never changes config. inverter_max_soc is the
    inverter's max_soc in percent, if known, for the cross-check against
    always_allow_discharge_limit.
    """
    report = ValidationReport()
    section = config.get(SECTION)
    not_fatal = NOT_PARSED_AT_STARTUP
    if section is None:
        report.fatal.append(f'Section {SECTION} is missing')
    elif isinstance(section, dict) \
            and section.get('min_grid_charge_soc') is not None:
        # The core compares the two at startup, which fails on a limit
        # that is not a number
        not_fatal = tuple(key for key in NOT_PARSED_AT_STARTUP
                          if key != 'max_charging_from_grid_limit')
    _validate_section(
        config, SECTION, BatteryControlSection, report, not_fatal)
    _validate_section(
        config, EXPERT_SECTION, BatteryControlExpertSection, report)
    fatal = check_legacy_charge_rate_multiplier(config)
    if fatal:
        report.fatal.append(fatal)

    if isinstance(section, dict):
        fatal = check_always_allow_disabled(
            section.get('always_allow_discharge_limit', 0.9))
        if fatal:
            report.fatal.append(fatal)
        warning = check_max_soc(
            section.get('always_allow_discharge_limit', 0.9),
            inverter_max_soc)
        if warning:
            report.warnings.append(warning)
    return report


def _check_general(config: dict, report: ValidationReport) -> None:
    """Check time_resolution_minutes and timezone with the core's parsers."""
    for parser, value in (
            (parse_time_resolution, config.get(TIME_RESOLUTION_KEY, 60)),
            (parse_timezone, config.get('timezone'))):
        try:
            parser(value)
        except ValueError as exc:
            report.fatal.append(str(exc))


def _check_peak_shaving(config: dict, report: ValidationReport) -> None:
    """Check peak_shaving with the parser the core uses."""
    section = config.get(PEAK_SHAVING_SECTION, {})
    if not isinstance(section, dict):
        report.fatal.append(
            f'{PEAK_SHAVING_SECTION} must be a mapping of key: value '
            f'settings, got {type(section).__name__}')
        return
    try:
        PeakShavingConfig.parse_config(config)
    except ValueError as exc:
        report.fatal.append(str(exc))


def _check_inverter(config: dict, report: ValidationReport) -> None:
    """Check the inverter section with the checks of the factory."""
    if 'inverter' not in config:
        report.fatal.append('Section inverter is missing')
        return
    section = config['inverter']
    report.fatal.extend(Inverter.config_errors(
        section, mqtt_enabled=_enabled_section(config, 'mqtt') is not None))
    report.warnings.extend(Inverter.config_warnings(section))
    for index, entry in enumerate(
            section if isinstance(section, list) else [section]):
        if not isinstance(entry, dict):
            continue
        # The core computes with a bool as 0 or 1, so it starts.
        # max_grid_charge_rate is stricter and already fatal.
        report.warnings.extend(
            f'[Inverter] Inverter {index}: {key} is {entry[key]!r}, expected '
            f'a number; it is used as {int(entry[key])}.'
            for key in NUMERIC_KEYS['inverter']
            if key not in ('max_grid_charge_rate', 'max_charge_rate')
            and isinstance(entry.get(key), bool))


def _enabled_section(config: dict, name: str) -> Optional[dict]:
    """The mqtt or evcc section if it is a mapping and enabled."""
    section = config.get(name)
    if isinstance(section, dict) and section.get('enabled', False):
        return section
    return None


def _check_broker_mapping(config: dict, name: str,
                          report: ValidationReport) -> None:
    """Report a mqtt or evcc section that is not a mapping."""
    section = config.get(name)
    if section is not None and not isinstance(section, dict):
        report.fatal.append(
            f'{name} must be a mapping of key: value settings, '
            f'got {type(section).__name__}')


def _check_mqtt(config: dict, report: ValidationReport) -> None:
    """Check mqtt, if it is enabled. Does not connect."""
    _check_broker_mapping(config, 'mqtt', report)
    section = _enabled_section(config, 'mqtt')
    if section is not None:
        report.fatal.extend(mqtt_config_errors(section))


def _check_evcc(config: dict, report: ValidationReport) -> None:
    """Check evcc, if it is enabled. Does not connect."""
    _check_broker_mapping(config, 'evcc', report)
    section = _enabled_section(config, 'evcc')
    if section is not None:
        report.fatal.extend(evcc_config_errors(section))
        report.warnings.extend(evcc_config_warnings(section))


def _check_battery_control(config: dict, report: ValidationReport) -> None:
    """Add the findings of check_battery_control() to report."""
    found = check_battery_control(config)
    report.fatal.extend(found.fatal)
    report.errors.extend(found.errors)
    report.warnings.extend(found.warnings)


def check_config(config: dict, skip_failing: bool = False) -> ValidationReport:
    """Run every check that needs nothing but the configuration.

    With skip_failing a check that raises (a bug in the check) is logged
    and left out; the findings of the other checks still count.

    Never changes config. Covers time_resolution_minutes, timezone,
    battery_control, battery_control_expert, peak_shaving, inverter, mqtt
    and evcc. The sections of the providers are checked by the providers,
    which Batcontrol creates before the inverter.
    """
    report = ValidationReport()
    for check in (_check_battery_control, _check_general,
                  _check_peak_shaving, _check_inverter, _check_mqtt,
                  _check_evcc):
        try:
            check(config, report)
        except Exception:  # pylint: disable=broad-exception-caught
            if not skip_failing:
                raise
            logger.exception(
                '[Config] %s failed unexpectedly, continuing without it',
                check.__name__)
    return report


def validate_config(config: dict,
                    mode: Optional[str] = None) -> ValidationReport:
    """Validate the configuration and log the findings: the first step of
    the startup, before any provider or inverter is created.

    The inverters write to the device in their constructor. A
    configuration that stops startup must do so here, otherwise it leaves
    the inverter changed.

    First replaces numeric strings in config by their numbers (in every
    mode), so the core reads numbers. Raises ConfigValidationError for
    fatal findings (in every mode) and in strict mode also for errors;
    every such message is logged as critical first. The max_soc
    cross-check needs the inverter, see warn_unreachable_always_allow().
    """
    if mode is None:
        mode = validation_mode()
    try:
        for key, raw, number in coerce_numeric_strings(config):
            logger.debug('[Config] %s: string %r is used as %r',
                         key, raw, number)
        report = check_config(config, skip_failing=mode != MODE_STRICT)
    except Exception:  # pylint: disable=broad-exception-caught
        if mode == MODE_STRICT:
            raise
        # A bug in the validation must never stop a configuration that
        # starts without it. The core keeps its own checks.
        logger.exception(
            '[Config] Validation failed unexpectedly, continuing without it')
        return ValidationReport()
    for warning in report.warnings:
        logger.warning('[Config] %s', warning)
    stopping = list(report.fatal)
    if mode == MODE_STRICT:
        stopping.extend(report.errors)
    else:
        for error in report.errors:
            if report.fatal:
                # Startup stops anyway, "not stopping here" would mislead
                logger.error('[Config] %s', error)
            else:
                logger.error(
                    '[Config] %s (%s=%s: not stopping here; the value is '
                    'expected to fail in the control cycle)',
                    error, VALIDATION_ENV, MODE_WARN)
    if stopping:
        for message in stopping:
            logger.critical('[Config] %s', message)
        raise ConfigValidationError(
            'Invalid configuration: ' + '; '.join(stopping))
    return report


def warn_unreachable_always_allow(config: dict, inverter_max_soc) -> None:
    """Log the cross-check of the inverter max_soc against
    always_allow_discharge_limit (a warning in every mode).

    Separate from validate_config(), because it needs the
    inverter, and the inverter must not be created (it writes to the
    device) for a configuration that stops startup. Never raises.
    """
    try:
        section = config.get(SECTION)
        if not isinstance(section, dict):
            return
        warning = check_max_soc(
            section.get('always_allow_discharge_limit', 0.9),
            inverter_max_soc)
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception('[Config] max_soc cross-check failed, skipped')
        return
    if warning:
        logger.warning('[Config] %s', warning)
