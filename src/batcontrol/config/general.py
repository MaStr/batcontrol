"""Checks for top-level keys of the configuration.

Not a Pydantic model yet (the general section is stage 2 of issue #144,
see docs/development/pydantic-config-migration.md).
validate_config() runs the checks for time_resolution_minutes and timezone
first in Batcontrol.__init__, before any provider or inverter exists.
"""
import logging
import math
import re

import pytz

from .battery_control import parse_numeric_string

logger = logging.getLogger(__name__)

TIME_RESOLUTION_KEY = 'time_resolution_minutes'
ALLOWED_TIME_RESOLUTIONS = (15, 60)

CURRENCY_KEY = 'utility.currency'
DEFAULT_CURRENCY = 'EUR'
_CURRENCY_PATTERN = re.compile(r'^[A-Z]{3}$')


def parse_time_resolution(value) -> int:
    """time_resolution_minutes as an int, 15 or 60.

    The Home Assistant add-on schema list(15|60) delivers the value as a
    string, so a numeric string ("15", " 15 ", "15.0") is read as its
    number, with the same parsing as the battery_control coercion. A
    whole float (15.0) is accepted as well. Anything else raises a
    ValueError that names the key and the allowed values.
    """
    number = value
    if isinstance(value, str):
        parsed = parse_numeric_string(value)
        if parsed is not None:
            number = parsed
    if isinstance(number, float) and math.isfinite(number) \
            and number.is_integer():
        number = int(number)
    if isinstance(number, int) and not isinstance(number, bool) \
            and number in ALLOWED_TIME_RESOLUTIONS:
        return number
    raise ValueError(
        f"{TIME_RESOLUTION_KEY} must be either 15 (quarter-hourly) "
        f"or 60 (hourly), got {value!r}. "
        "Please update your configuration file."
    )


def parse_timezone(value):
    """timezone as a pytz time zone; raises a ValueError naming the key."""
    if value is None:
        raise ValueError(
            "Config entry 'timezone' is missing. "
            "Set it to e.g. 'Europe/Berlin'")
    try:
        return pytz.timezone(value)
    except (pytz.UnknownTimeZoneError, AttributeError) as exc:
        # AttributeError: pytz calls .upper() on a non-string value
        raise ValueError(
            f"Config entry 'timezone' is not valid: {value!r}. "
            "Try e.g. 'Europe/Berlin'") from exc


def parse_currency(value) -> str:
    """utility.currency as an ISO 4217 code, e.g. EUR, SEK, NOK.

    The currency only labels prices (dashboard, REST/MCP units, Home
    Assistant entities); batcontrol never converts between currencies,
    every price is taken as the tariff provider delivers it. So a bad
    value must not stop batcontrol: it is logged and the default is used.
    Missing (None) means the default. Surrounding blanks and lower case
    are accepted ("sek" -> "SEK").
    """
    if value is None:
        return DEFAULT_CURRENCY
    if isinstance(value, str):
        code = value.strip().upper()
        if _CURRENCY_PATTERN.match(code):
            return code
    logger.warning(
        '%s must be a three-letter ISO 4217 code such as EUR, SEK or NOK, '
        'got %r. Using %s.', CURRENCY_KEY, value, DEFAULT_CURRENCY)
    return DEFAULT_CURRENCY
