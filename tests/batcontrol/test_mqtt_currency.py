"""utility.currency in the MQTT API: units of the Home Assistant price
entities. The currency is a label only, nothing is converted."""
import json
from unittest.mock import MagicMock, patch

import pytest

from batcontrol.mqtt_api import MqttApi


def _discovery_stub(currency: str) -> MagicMock:
    api = MagicMock(spec=MqttApi)
    api.base_topic = 'batcontrol'
    api.currency = currency
    api.publish_mqtt_discovery_message = MagicMock()
    api._topic = MqttApi._topic.__get__(api, MqttApi)
    api._set_topic = MqttApi._set_topic.__get__(api, MqttApi)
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


@pytest.mark.parametrize('unique_id', [
    'batcontrol_min_price_difference',
    'batcontrol_min_dynamic_price_difference',
    'batcontrol_peak_shaving_price_limit',
])
@pytest.mark.parametrize('currency', ['EUR', 'SEK', 'NOK'])
def test_price_entities_carry_the_currency(unique_id, currency):
    call = _discovery_call(_discovery_stub(currency), unique_id)
    assert call.args[4] == f'{currency}/kWh'
    # HA's monetary device class only accepts a plain currency as unit,
    # not a currency per kWh - so the price entities carry none.
    assert call.args[3] is None


def test_min_price_difference_admits_values_of_any_currency():
    # In SEK/NOK prices are roughly ten times the EUR value, so a cap of
    # 0.5 made sensible values impossible to enter in Home Assistant.
    call = _discovery_call(_discovery_stub('SEK'),
                           'batcontrol_min_price_difference')
    assert call.kwargs['min_value'] == 0
    assert call.kwargs['max_value'] >= 100


def test_discovery_payload_has_the_unit_and_no_monetary_class():
    api = MagicMock(spec=MqttApi)
    api.client = MagicMock()
    api.client.is_connected.return_value = True
    api.auto_discover_topic = 'homeassistant'
    MqttApi.publish_mqtt_discovery_message(
        api, name='Peak Shaving Price Limit',
        unique_id='batcontrol_peak_shaving_price_limit', item_type='number',
        device_class=None, unit_of_measurement='SEK/kWh',
        state_topic='batcontrol/peak_shaving/price_limit',
        command_topic='batcontrol/peak_shaving/price_limit/set',
        min_value=-1000.0, max_value=1000.0)
    payload = json.loads(api.client.publish.call_args.args[1])
    assert payload['unit_of_measurement'] == 'SEK/kWh'
    assert 'device_class' not in payload


def test_mqtt_api_takes_the_currency_before_connecting():
    # The discovery messages go out from on_connect, so the currency has
    # to be set in the constructor, before the connection exists.
    with patch('batcontrol.mqtt_api.mqtt.Client'):
        api = MqttApi({'topic': 'batcontrol', 'broker': 'localhost',
                       'port': 1883}, currency='CHF')
    assert api.currency == 'CHF'
    assert api._price_unit() == 'CHF/kWh'


def test_mqtt_api_currency_defaults_to_eur():
    with patch('batcontrol.mqtt_api.mqtt.Client'):
        api = MqttApi({'topic': 'batcontrol', 'broker': 'localhost',
                       'port': 1883})
    assert api._price_unit() == 'EUR/kWh'
