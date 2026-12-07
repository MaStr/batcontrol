"""Startup validation and typed configuration models (Pydantic).

The models are introduced section by section; stage 1 covers
battery_control and battery_control_expert. See
docs/development/pydantic-config-migration.md.
"""
from .general import (
    ALLOWED_TIME_RESOLUTIONS,
    DEFAULT_CURRENCY,
    parse_currency,
    parse_time_resolution,
    parse_timezone,
)
from .validation import (
    ConfigValidationError,
    MODE_STRICT,
    MODE_WARN,
    VALIDATION_ENV,
    ValidationReport,
    check_battery_control,
    check_config,
    validate_config,
    validation_mode,
    warn_unreachable_always_allow,
)

__all__ = [
    'ALLOWED_TIME_RESOLUTIONS',
    'ConfigValidationError',
    'DEFAULT_CURRENCY',
    'MODE_STRICT',
    'MODE_WARN',
    'VALIDATION_ENV',
    'ValidationReport',
    'check_battery_control',
    'check_config',
    'parse_currency',
    'parse_time_resolution',
    'parse_timezone',
    'validate_config',
    'validation_mode',
    'warn_unreachable_always_allow',
]
