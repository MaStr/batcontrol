"""utility.currency: parsing and what Batcontrol makes of it."""
import logging

import pytest

from batcontrol.config import DEFAULT_CURRENCY, parse_currency
from batcontrol.web.service import BatcontrolService

from .test_core_config_validation import (  # pylint: disable=unused-import
    base_config, isolated_core, start,
)


def test_default_is_eur():
    assert DEFAULT_CURRENCY == 'EUR'
    assert parse_currency(None) == 'EUR'


@pytest.mark.parametrize('value, expected', [
    ('EUR', 'EUR'), ('SEK', 'SEK'), ('nok', 'NOK'), (' chf ', 'CHF'),
])
def test_valid_codes_are_normalised(value, expected):
    assert parse_currency(value) == expected


@pytest.mark.parametrize('value', [
    'EURO', 'EU', '', '   ', 'E1R', '\u20ac', 'S E', 1, 0.5, True, ['EUR'],
])
def test_invalid_values_warn_and_fall_back(value, caplog):
    with caplog.at_level(logging.WARNING, logger='batcontrol.config'):
        assert parse_currency(value) == 'EUR'
    messages = [r.getMessage() for r in caplog.records]
    assert any('utility.currency' in m and repr(value) in m for m in messages)


def test_batcontrol_reads_the_currency_from_utility():
    config = base_config()
    config['utility']['currency'] = 'sek'
    bc = start(config)
    assert bc.currency == 'SEK'
    configuration = BatcontrolService(bc).configuration()
    assert configuration['currency'] == 'SEK'


def test_batcontrol_without_currency_uses_eur():
    bc = start(base_config())
    assert bc.currency == 'EUR'


def test_invalid_currency_does_not_stop_batcontrol(caplog):
    config = base_config()
    config['utility']['currency'] = 'Swedish crowns'
    with caplog.at_level(logging.WARNING):
        bc = start(config)
    assert bc.currency == 'EUR'
    assert any('utility.currency' in r.getMessage() for r in caplog.records)
