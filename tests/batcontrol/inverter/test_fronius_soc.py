"""Tests for reading the SOC from the Fronius inverter.

Regression: when the inverter kept answering 401/403, get_SOC() returned a
made-up 99 %, and the control loop decided on it.
"""
import json
from unittest.mock import MagicMock, patch

import pytest
from cachetools import TTLCache

from batcontrol.inverter.exceptions import InverterCommunicationError
from batcontrol.inverter.fronius import FroniusWR
from batcontrol.inverter.resilient_wrapper import ResilientInverterWrapper

# pylint: disable=protected-access

SEND = '_FroniusWR__send_one_http_request'


def _response(status_code, soc=None):
    body = {'Body': {'Data': {'Inverters': {'1': {'SOC': soc}}}}}
    return MagicMock(status_code=status_code, headers={},
                     text=json.dumps(body))


@pytest.fixture(name='inverter')
def fixture_inverter():
    """ An inverter without the constructor, which talks to the device. """
    inverter = object.__new__(FroniusWR)
    inverter._soc_cache = TTLCache(maxsize=1, ttl=30)
    inverter.api_config = MagicMock(powerflow_path='/powerflow')
    inverter.inverter_id = '1'
    inverter.inverter_num = 0
    inverter.login = MagicMock()
    with patch.object(FroniusWR, '_FroniusWR__retrieve_auth_from_response'):
        yield inverter


@pytest.mark.parametrize('status_code', [401, 403])
def test_refused_requests_raise_instead_of_a_made_up_soc(inverter,
                                                         status_code):
    """ Three refusals in a row: no value, and nothing is cached. """
    with patch.object(FroniusWR, SEND,
                      return_value=_response(status_code)) as send:
        with pytest.raises(RuntimeError, match='Failed to get SOC'):
            inverter.get_SOC()
    assert send.call_count == 3

    with patch.object(FroniusWR, SEND, return_value=_response(200, 42.5)):
        assert inverter.get_SOC() == 42.5


def test_a_single_refusal_is_retried(inverter):
    """ One 403 and a new login are no failure. """
    with patch.object(FroniusWR, SEND,
                      side_effect=[_response(403), _response(200, 42.5)]):
        assert inverter.get_SOC() == 42.5
    inverter.login.assert_called_once()


def test_the_control_cycle_is_skipped(inverter):
    """ Behind the wrapper the failure is the signal to skip the cycle. """
    inverter.set_mode_allow_discharge = MagicMock()
    wrapper = ResilientInverterWrapper(inverter)
    wrapper.set_mode_allow_discharge()
    with patch.object(FroniusWR, SEND, return_value=_response(403)):
        with pytest.raises(InverterCommunicationError):
            wrapper.get_SOC()
