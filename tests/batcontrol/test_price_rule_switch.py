"""Price rule switch and unset price limit (R-K03).

- peak_shaving.price_limit has no off-value any more: -1 is a real
  threshold, the price rule is switched off with price_active, which MQTT
  can now change at runtime.
- An unset price limit is published as "None", not as -1.
"""
import json
import threading
from unittest.mock import MagicMock

import paho.mqtt.client as mqtt
import pytest

from batcontrol.core import Batcontrol
from batcontrol.logic import PeakShavingConfig
from batcontrol.mqtt_api import (
    PAYLOAD_UNSET, PRICE_LIMIT_BOUND, MqttApi,
)
from batcontrol.value_utils import parse_optional_price, parse_switch_payload


# -- MQTT payload parsers -----------------------------------------------------

@pytest.mark.parametrize('payload', ['', '   ', 'None', 'none', 'NULL', 'null'])
def test_unset_payloads_parse_to_none(payload):
    assert parse_optional_price(payload) is None


@pytest.mark.parametrize('payload, expected', [
    ('0.05', 0.05), ('-1', -1.0), ('-1.5', -1.5), (' 2.5 ', 2.5), ('0', 0.0),
])
def test_numbers_parse_to_float(payload, expected):
    assert parse_optional_price(payload) == expected


@pytest.mark.parametrize('payload', ['cheap', 'nan', 'inf', '-inf', '1,5'])
def test_invalid_price_payloads_raise(payload):
    with pytest.raises(ValueError):
        parse_optional_price(payload)


@pytest.mark.parametrize('payload, expected', [
    ('true', True), ('false', False), ('ON', True), ('OFF', False),
    ('1', True), ('0', False), (' True ', True),
])
def test_switch_payloads(payload, expected):
    assert parse_switch_payload(payload) is expected


def test_invalid_switch_payload_raises():
    with pytest.raises(ValueError):
        parse_switch_payload('maybe')


# -- core setters -------------------------------------------------------------

def _bc_stub(config: PeakShavingConfig) -> MagicMock:
    bc = MagicMock(spec=Batcontrol)
    bc.peak_shaving_config = config
    bc.mqtt_api = MagicMock()
    bc._control_lock = threading.RLock()
    bc._shutting_down = False
    return bc


class TestPriceActiveSetter:
    def test_switches_the_price_rule_off_and_publishes(self):
        original = PeakShavingConfig(price_active=True, price_limit=0.05)
        bc = _bc_stub(original)
        Batcontrol.api_set_peak_shaving_price_active(bc, False)
        assert bc.peak_shaving_config.price_active is False
        # Replaced by one assignment, the limit is kept
        assert bc.peak_shaving_config is not original
        assert bc.peak_shaving_config.price_limit == 0.05
        assert original.price_active is True
        bc.mqtt_api.publish_peak_shaving_price_active.assert_called_once_with(
            False)

    def test_switches_the_price_rule_on(self):
        bc = _bc_stub(PeakShavingConfig(price_active=False))
        Batcontrol.api_set_peak_shaving_price_active(bc, True)
        assert bc.peak_shaving_config.price_active is True

    @pytest.mark.parametrize('value', ['true', 1, None])
    def test_non_bool_is_rejected(self, value):
        original = PeakShavingConfig(price_active=True)
        bc = _bc_stub(original)
        Batcontrol.api_set_peak_shaving_price_active(bc, value)
        assert bc.peak_shaving_config is original
        bc.mqtt_api.publish_peak_shaving_price_active.assert_not_called()


# -- MQTT publish -------------------------------------------------------------

def _publish_stub() -> MagicMock:
    api = MagicMock(spec=MqttApi)
    api.base_topic = 'batcontrol'
    api.client = MagicMock()
    api.client.is_connected.return_value = True
    api.client.publish.return_value.rc = mqtt.MQTT_ERR_SUCCESS
    api._topic = MqttApi._topic.__get__(api, MqttApi)
    return api


class TestPublishPriceLimit:
    def test_unset_limit_is_published_as_none_not_minus_one(self):
        api = _publish_stub()
        MqttApi.publish_peak_shaving_price_limit(api, None)
        api.client.publish.assert_called_once_with(
            'batcontrol/peak_shaving/price_limit', PAYLOAD_UNSET, retain=True)
        assert PAYLOAD_UNSET == 'None'

    @pytest.mark.parametrize('limit, payload', [
        (0.05, '0.05'), (-1.0, '-1.0'), (-1.5, '-1.5'), (2.4, '2.4')])
    def test_every_number_is_published_as_is(self, limit, payload):
        api = _publish_stub()
        MqttApi.publish_peak_shaving_price_limit(api, limit)
        api.client.publish.assert_called_once_with(
            'batcontrol/peak_shaving/price_limit', payload, retain=True)

    def test_unset_roundtrips_through_the_set_parser(self):
        # What batcontrol publishes for "unset" must unset again when an
        # integration writes it back to the /set topic.
        assert parse_optional_price(PAYLOAD_UNSET) is None


class TestPublishPriceActive:
    @pytest.mark.parametrize('active, payload', [(True, 'true'), (False, 'false')])
    def test_published_retained_lowercase(self, active, payload):
        api = _publish_stub()
        MqttApi.publish_peak_shaving_price_active(api, active)
        api.client.publish.assert_called_once_with(
            'batcontrol/peak_shaving/price_active', payload, retain=True)

    def test_published_value_parses_back(self):
        assert parse_switch_payload('true') is True
        assert parse_switch_payload('false') is False


# -- MQTT discovery -------------------------------------------------------------

def _discovery_stub() -> MagicMock:
    api = MagicMock(spec=MqttApi)
    api.base_topic = 'batcontrol'
    api.publish_mqtt_discovery_message = MagicMock()
    api._topic = MqttApi._topic.__get__(api, MqttApi)
    api._set_topic = MqttApi._set_topic.__get__(api, MqttApi)
    api.currency = 'EUR'
    api._price_unit = MqttApi._price_unit.__get__(api, MqttApi)
    api.send_mqtt_discovery_for_mode = MagicMock()
    api.client = MagicMock()
    api.auto_discover_topic = 'homeassistant'
    MqttApi.send_mqtt_discovery_messages(api)
    return api


def _discovery_call(api, unique_id):
    calls = [c for c in api.publish_mqtt_discovery_message.call_args_list
             if c.args[1] == unique_id]
    assert len(calls) == 1, unique_id
    return calls[0]


class TestDiscovery:
    def test_price_limit_is_a_wide_text_box(self):
        call = _discovery_call(_discovery_stub(),
                               'batcontrol_peak_shaving_price_limit')
        assert call.args[2] == 'number'
        assert call.args[5] == 'batcontrol/peak_shaving/price_limit'
        assert call.args[6] == 'batcontrol/peak_shaving/price_limit/set'
        assert call.kwargs['min_value'] == -PRICE_LIMIT_BOUND
        assert call.kwargs['max_value'] == PRICE_LIMIT_BOUND
        # Prices above 1 and below -1 are normal in SEK/NOK
        assert call.kwargs['min_value'] < -100
        assert call.kwargs['max_value'] > 100
        assert call.kwargs['payload_reset'] == PAYLOAD_UNSET

    def test_price_active_is_a_switch(self):
        call = _discovery_call(_discovery_stub(),
                               'batcontrol_peak_shaving_price_active')
        assert call.args[2] == 'switch'
        assert call.args[5] == 'batcontrol/peak_shaving/price_active'
        assert call.args[6] == 'batcontrol/peak_shaving/price_active/set'
        assert call.kwargs['entity_category'] == 'config'
        assert "value == 'true'" in call.kwargs['value_template']
        assert parse_switch_payload('true') is True


def _real_discovery_payload(**kwargs) -> dict:
    """Run the real publish_mqtt_discovery_message and return its JSON."""
    api = MagicMock(spec=MqttApi)
    api.client = MagicMock()
    api.client.is_connected.return_value = True
    api.auto_discover_topic = 'homeassistant'
    MqttApi.publish_mqtt_discovery_message(api, **kwargs)
    return json.loads(api.client.publish.call_args.args[1])


def test_number_payload_is_a_box_with_payload_reset():
    payload = _real_discovery_payload(
        name='Peak Shaving Price Limit',
        unique_id='batcontrol_peak_shaving_price_limit',
        item_type='number', device_class=None,
        unit_of_measurement=None,
        state_topic='batcontrol/peak_shaving/price_limit',
        command_topic='batcontrol/peak_shaving/price_limit/set',
        min_value=-PRICE_LIMIT_BOUND, max_value=PRICE_LIMIT_BOUND,
        step_value=0.001, payload_reset=PAYLOAD_UNSET)
    assert payload['mode'] == 'box'
    assert payload['payload_reset'] == 'None'


def test_payload_reset_is_omitted_by_default():
    payload = _real_discovery_payload(
        name='x', unique_id='x', item_type='sensor', device_class=None,
        unit_of_measurement=None, state_topic='batcontrol/x')
    assert 'payload_reset' not in payload
