"""Tests for MqttApi._handle_message, focusing on bytes payload decoding."""
import dataclasses
import json
import threading
import warnings
from unittest.mock import MagicMock, call, patch

import numpy as np
import paho.mqtt.client as mqtt
import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from batcontrol.core import Batcontrol
from batcontrol.decision_journal import StatusChangeEvent
from batcontrol.logic.decision_trace import (
    Decision, DecisionRecord, DecisionTrace, Outcome, Reason,
)
from batcontrol.logic import PeakShavingConfig
from batcontrol.mqtt_api import MqttApi, MqttConnectionError


def _make_handler_stub():
    """Return a minimal stub that only has the attributes used by _handle_message.

    This avoids having to initialise a full MqttApi (which tries to connect to
    MQTT broker, requires a full config, etc.).
    """
    stub = MagicMock(spec=MqttApi)
    stub.callbacks = {}
    stub.raw_subscriptions = {}
    stub._command_executor = None
    # Bind the real _handle_message and _dispatch to our stub
    stub._handle_message = MqttApi._handle_message.__get__(stub, MqttApi)
    stub._dispatch = MqttApi._dispatch.__get__(stub, MqttApi)
    return stub


CONNACK_SUCCESS = ReasonCode(PacketTypes.CONNACK, 'Success')
CONNACK_BAD_CREDENTIALS = ReasonCode(
    PacketTypes.CONNACK, 'Bad user name or password')


def _make_message(topic: str, payload):
    """Create a minimal MQTT message mock."""
    msg = MagicMock()
    msg.topic = topic
    msg.payload = payload
    return msg


class TestClientIdConfig:
    """The MQTT client ID should default to batcontrol but be user-overridable."""

    def test_defaults_to_batcontrol(self):
        config = {
            'broker': 'localhost',
            'port': 1883,
            'topic': 'house/batcontrol',
            'auto_discover_enable': False,
            'tls': False,
        }

        with patch('batcontrol.mqtt_api.mqtt.Client') as mock_client:
            mock_client.return_value.is_connected.return_value = False
            MqttApi(config)

        mock_client.assert_called_once_with(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id='batcontrol')

    def test_uses_configured_client_id(self):
        config = {
            'broker': 'localhost',
            'port': 1883,
            'topic': 'house/batcontrol',
            'client_id': 'house-batcontrol-1',
            'auto_discover_enable': False,
            'tls': False,
        }

        with patch('batcontrol.mqtt_api.mqtt.Client') as mock_client:
            mock_client.return_value.is_connected.return_value = False
            MqttApi(config)

        mock_client.assert_called_once_with(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id='house-batcontrol-1')

    def test_rejects_empty_client_id(self):
        config = {
            'broker': 'localhost',
            'port': 1883,
            'topic': 'house/batcontrol',
            'client_id': '',
            'auto_discover_enable': False,
            'tls': False,
        }

        with pytest.raises(ValueError, match='client_id'):
            MqttApi(config)

    def test_rejects_whitespace_only_client_id(self):
        config = {
            'broker': 'localhost',
            'port': 1883,
            'topic': 'house/batcontrol',
            'client_id': '   ',
            'auto_discover_enable': False,
            'tls': False,
        }

        with pytest.raises(ValueError, match='client_id'):
            MqttApi(config)


def _make_discovery_stub():
    """Return a minimal stub for discovery helper tests."""
    api = MagicMock(spec=MqttApi)
    api.base_topic = 'batcontrol'
    api.publish_mqtt_discovery_message = MagicMock()
    api._topic = MqttApi._topic.__get__(api, MqttApi)
    api._set_topic = MqttApi._set_topic.__get__(api, MqttApi)
    api.currency = 'EUR'
    api._price_unit = MqttApi._price_unit.__get__(api, MqttApi)
    api.send_mqtt_discovery_for_mode = (
        MqttApi.send_mqtt_discovery_for_mode.__get__(api, MqttApi)
    )
    api.send_mqtt_discovery_messages = (
        MqttApi.send_mqtt_discovery_messages.__get__(api, MqttApi)
    )
    api.client = MagicMock()
    api.auto_discover_topic = 'homeassistant'
    return api


def _make_publish_stub():
    """Return a minimal stub for publish helper tests."""
    api = MagicMock(spec=MqttApi)
    api.base_topic = 'batcontrol'
    api.client = MagicMock()
    api.client.is_connected.return_value = True
    api.client.publish.return_value.rc = mqtt.MQTT_ERR_SUCCESS
    api._topic = MqttApi._topic.__get__(api, MqttApi)
    api.publish_SOC = MqttApi.publish_SOC.__get__(api, MqttApi)
    api.publish_discharge_blocked = (
        MqttApi.publish_discharge_blocked.__get__(api, MqttApi)
    )
    api.publish_control_source = (
        MqttApi.publish_control_source.__get__(api, MqttApi)
    )
    api.publish_status_change = (
        MqttApi.publish_status_change.__get__(api, MqttApi)
    )
    api.publish_min_grid_charge_soc = (
        MqttApi.publish_min_grid_charge_soc.__get__(api, MqttApi)
    )
    api.publish_effective_min_grid_charge_soc = (
        MqttApi.publish_effective_min_grid_charge_soc.__get__(api, MqttApi)
    )
    api.publish_grid_charge_locked = (
        MqttApi.publish_grid_charge_locked.__get__(api, MqttApi)
    )
    api.publish_gross_energy_capacity = (
        MqttApi.publish_gross_energy_capacity.__get__(api, MqttApi)
    )
    api.publish_reserved_energy_capacity_effective = (
        MqttApi.publish_reserved_energy_capacity_effective.__get__(api, MqttApi)
    )
    return api


class TestHandleMessageCommandExecutor:
    """With a command executor, callbacks leave paho's network thread."""

    def test_callback_is_submitted_not_called(self):
        api = _make_handler_stub()
        received = []
        api.callbacks['batcontrol/test/set'] = {
            'function': received.append, 'convert': int}
        executor = MagicMock()
        api._command_executor = executor

        api._handle_message(
            None, None, _make_message('batcontrol/test/set', b'5'))

        assert received == []
        executor.submit.assert_called_once_with(
            api._dispatch, 'batcontrol/test/set', b'5')
        # the worker then runs the conversion and the callback
        func, *args = executor.submit.call_args.args
        func(*args)
        assert received == [5]

    def test_unknown_topic_is_not_submitted(self):
        api = _make_handler_stub()
        executor = MagicMock()
        api._command_executor = executor

        api._handle_message(None, None, _make_message('other/topic', b'1'))

        executor.submit.assert_not_called()

    def test_conversion_error_on_worker_is_logged(self, caplog):
        api = _make_handler_stub()
        api.callbacks['batcontrol/test/set'] = {
            'function': MagicMock(), 'convert': int}

        api._dispatch('batcontrol/test/set', b'not-a-number')

        api.callbacks['batcontrol/test/set']['function'].assert_not_called()
        assert 'Error in callback batcontrol/test/set' in caplog.text


class TestHandleMessageBytesDecoding:
    """_handle_message must decode bytes payloads before calling convert."""

    def test_str_convert_with_bytes_true(self):
        """bytes b'true' must be decoded to 'true', not "b'true'"."""
        api = _make_handler_stub()
        received = []
        api.callbacks['batcontrol/test/set'] = {
            'function': received.append,
            'convert': str,
        }
        msg = _make_message('batcontrol/test/set', b'true')
        api._handle_message(None, None, msg)
        assert received == ['true']

    def test_str_convert_with_bytes_false(self):
        """bytes b'false' must be decoded to 'false'."""
        api = _make_handler_stub()
        received = []
        api.callbacks['batcontrol/test/set'] = {
            'function': received.append,
            'convert': str,
        }
        msg = _make_message('batcontrol/test/set', b'false')
        api._handle_message(None, None, msg)
        assert received == ['false']

    def test_float_convert_with_bytes(self):
        """float conversion from bytes string still works correctly."""
        api = _make_handler_stub()
        received = []
        api.callbacks['batcontrol/test/set'] = {
            'function': received.append,
            'convert': float,
        }
        msg = _make_message('batcontrol/test/set', b'1.5')
        api._handle_message(None, None, msg)
        assert received == [1.5]

    def test_int_convert_with_bytes(self):
        """int conversion from bytes string still works correctly."""
        api = _make_handler_stub()
        received = []
        api.callbacks['batcontrol/test/set'] = {
            'function': received.append,
            'convert': int,
        }
        msg = _make_message('batcontrol/test/set', b'42')
        api._handle_message(None, None, msg)
        assert received == [42]

    def test_str_convert_with_plain_string(self):
        """Plain string payloads (already decoded) remain unchanged."""
        api = _make_handler_stub()
        received = []
        api.callbacks['batcontrol/test/set'] = {
            'function': received.append,
            'convert': str,
        }
        msg = _make_message('batcontrol/test/set', 'true')
        api._handle_message(None, None, msg)
        assert received == ['true']


class TestReconnectSubscriptions:
    """Reconnect handling should subscribe to each callback topic once."""

    def test_on_connect_subscribes_each_callback_topic_once(self):
        api = _make_handler_stub()
        api.base_topic = 'batcontrol'
        api.auto_discover_enable = False
        api.callbacks = {
            'batcontrol/mode/set': {},
            'batcontrol/charge_rate/set': {},
        }
        api.on_connect = MqttApi.on_connect.__get__(api, MqttApi)
        client = MagicMock()

        api.on_connect(client, None, None, CONNACK_SUCCESS, None)

        assert client.subscribe.call_args_list == [
            call('batcontrol/mode/set'),
            call('batcontrol/charge_rate/set'),
        ]
        client.publish.assert_called_once_with(
            'batcontrol/status', 'online', retain=True)

    def test_on_connect_refused_is_handled_as_failure(self, caplog):
        """A refused connect (bad credentials) must not publish online or
        subscribe, and must be logged as an error with the reason."""
        api = _make_handler_stub()
        api.base_topic = 'batcontrol'
        api.auto_discover_enable = True
        api.callbacks = {'batcontrol/mode/set': {}}
        api.raw_subscriptions = {'inv/status/#': MagicMock()}
        api.on_connect = MqttApi.on_connect.__get__(api, MqttApi)
        client = MagicMock()

        with caplog.at_level('ERROR', logger='batcontrol.mqtt_api'):
            api.on_connect(client, None, None, CONNACK_BAD_CREDENTIALS, None)

        client.publish.assert_not_called()
        client.subscribe.assert_not_called()
        api.send_mqtt_discovery_messages.assert_not_called()
        assert 'Bad user name or password' in caplog.text


class TestCallbackApiVersion:
    """The client must use paho's callback API v2 (v1 is deprecated)."""

    def test_real_client_uses_version2_without_deprecation_warning(self):
        config = {
            'broker': 'localhost',
            'port': 1883,
            'topic': 'house/batcontrol',
            'auto_discover_enable': False,
            'tls': False,
        }
        with warnings.catch_warnings():
            warnings.simplefilter('error', DeprecationWarning)
            with patch('batcontrol.mqtt_api.connect_with_retry'), \
                    patch.object(mqtt.Client, 'loop_start'):
                api = MqttApi(config)

        assert api.client.callback_api_version == \
            mqtt.CallbackAPIVersion.VERSION2


class TestRawSubscriptions:
    """Subscriptions with their own callback (MQTT inverter status/#) must be
    renewed after a reconnect, paho does not do that on a clean session."""

    def _api(self):
        api = _make_handler_stub()
        api.base_topic = 'batcontrol'
        api.auto_discover_enable = False
        api.client = MagicMock()
        for name in ('on_connect', 'register_raw_subscription',
                     'unregister_raw_subscription'):
            setattr(api, name, getattr(MqttApi, name).__get__(api, MqttApi))
        return api

    def test_register_subscribes_and_adds_callback(self):
        api = self._api()
        callback = MagicMock()

        api.register_raw_subscription('inv/status/#', callback)

        api.client.message_callback_add.assert_called_once_with(
            'inv/status/#', callback)
        api.client.subscribe.assert_called_once_with('inv/status/#')

    def test_on_connect_resubscribes_raw_subscription(self):
        """Regression: status/# was lost after a broker reconnect."""
        api = self._api()
        api.callbacks = {'batcontrol/mode/set': {}}
        api.register_raw_subscription('inv/status/#', MagicMock())
        client = MagicMock()

        api.on_connect(client, None, None, CONNACK_SUCCESS, None)

        assert client.subscribe.call_args_list == [
            call('batcontrol/mode/set'),
            call('inv/status/#'),
        ]

    def test_unregister_removes_subscription(self):
        api = self._api()
        api.register_raw_subscription('inv/status/#', MagicMock())

        api.unregister_raw_subscription('inv/status/#')

        api.client.message_callback_remove.assert_called_once_with('inv/status/#')
        api.client.unsubscribe.assert_called_once_with('inv/status/#')
        client = MagicMock()
        api.on_connect(client, None, None, CONNACK_SUCCESS, None)
        client.subscribe.assert_not_called()


class TestRegisterExternalTopicCallback:
    """register_external_topic_callback subscribes to the raw topic as-is,
    without namespacing it below base_topic or appending a /set suffix."""

    def test_subscribes_to_raw_topic_and_registers_callback(self):
        from unittest.mock import Mock

        mock_config = {
            'broker': 'localhost',
            'port': 1883,
            'topic': 'test/batcontrol',
            'auto_discover_enable': False,
            'tls': False,
        }

        with patch('batcontrol.mqtt_api.mqtt.Client') as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client

            mqtt_api = MqttApi(mock_config)

            callback_fn = Mock()
            mqtt_api.register_external_topic_callback(
                'hems/batcontrol/grid_charge_lock', callback_fn, str)

            mock_client.subscribe.assert_called_with(
                'hems/batcontrol/grid_charge_lock')
            assert 'hems/batcontrol/grid_charge_lock' in mqtt_api.callbacks
            # Not namespaced below base_topic, unlike register_set_callback
            assert 'test/batcontrol/hems/batcontrol/grid_charge_lock' \
                not in mqtt_api.callbacks

    def test_dispatches_received_message_to_callback(self):
        api = _make_handler_stub()
        received = []
        api.callbacks['hems/batcontrol/grid_charge_lock'] = {
            'function': received.append,
            'convert': str,
        }
        msg = _make_message('hems/batcontrol/grid_charge_lock', b'1')
        api._handle_message(None, None, msg)
        assert received == ['1']


class TestPublishedState:
    """Published state payloads should preserve precision and parse cleanly."""

    def test_publish_soc_uses_decimal_precision(self):
        api = _make_publish_stub()

        api.publish_SOC(87.65)

        api.client.publish.assert_called_once_with('batcontrol/SOC', '87.65')

    def test_publish_discharge_blocked_uses_lowercase_boolean(self):
        api = _make_publish_stub()

        api.publish_discharge_blocked(True)

        api.client.publish.assert_called_once_with(
            'batcontrol/discharge_blocked',
            'true',
        )

    def test_publish_min_grid_charge_soc_publishes_ratio_and_percent(self):
        api = _make_publish_stub()

        api.publish_min_grid_charge_soc(0.55)

        assert api.client.publish.call_args_list == [
            call('batcontrol/min_grid_charge_soc_percent', '55'),
            call('batcontrol/min_grid_charge_soc', '0.55'),
        ]

    def test_publish_effective_min_grid_charge_soc_publishes_ratio_and_percent(self):
        api = _make_publish_stub()

        api.publish_effective_min_grid_charge_soc(0.79)

        assert api.client.publish.call_args_list == [
            call('batcontrol/effective_min_grid_charge_soc_percent', '79'),
            call('batcontrol/effective_min_grid_charge_soc', '0.79'),
        ]

    def test_publish_gross_energy_capacity_in_wh(self):
        api = _make_publish_stub()

        api.publish_gross_energy_capacity(10000)

        api.client.publish.assert_called_once_with(
            'batcontrol/gross_energy_capacity', '10000.0')

    def test_publish_reserved_energy_capacity_effective_in_wh(self):
        api = _make_publish_stub()

        api.publish_reserved_energy_capacity_effective(8000.04)

        api.client.publish.assert_called_once_with(
            'batcontrol/reserved_energy_capacity_effective', '8000.0')

    def test_publish_grid_charge_locked_uses_lowercase_boolean(self):
        api = _make_publish_stub()

        api.publish_grid_charge_locked(True)

        api.client.publish.assert_called_once_with(
            'batcontrol/grid_charge_locked',
            'true',
            retain=True,
        )


def _make_forecast_publish_stub(interval_minutes: int):
    """Stub for FCST/* forecast publish tests."""
    api = MagicMock(spec=MqttApi)
    api.base_topic = 'batcontrol'
    api.interval_minutes = interval_minutes
    api.client = MagicMock()
    api.client.is_connected.return_value = True
    api._create_forecast = MqttApi._create_forecast.__get__(api, MqttApi)
    api.publish_production = MqttApi.publish_production.__get__(api, MqttApi)
    api.publish_consumption = MqttApi.publish_consumption.__get__(api, MqttApi)
    api.publish_net_consumption = MqttApi.publish_net_consumption.__get__(api, MqttApi)
    api.publish_prices = MqttApi.publish_prices.__get__(api, MqttApi)
    return api


class TestForecastPublishing:
    """FCST/production, /consumption and /net_consumption always publish the
    raw Wh-per-interval value in 'value' (consistent regardless of interval
    length), plus a derived 'power_w' field with the average power in W, so
    consumers get an unambiguous, resolution-independent number without
    having to know the configured time_resolution_minutes themselves.
    """

    def test_publish_production_keeps_wh_and_adds_power_w_at_15min(self):
        api = _make_forecast_publish_stub(interval_minutes=15)

        api.publish_production(np.array([1000.0, 500.0]), timestamp=0.0)

        payload = json.loads(api.client.publish.call_args[0][1])
        assert [entry['value'] for entry in payload['data']] == [1000.0, 500.0]
        assert [entry['power_w'] for entry in payload['data']] == [4000.0, 2000.0]

    def test_publish_consumption_keeps_wh_and_adds_power_w_at_15min(self):
        api = _make_forecast_publish_stub(interval_minutes=15)

        api.publish_consumption(np.array([250.0]), timestamp=0.0)

        payload = json.loads(api.client.publish.call_args[0][1])
        assert payload['data'][0]['value'] == 250.0
        assert payload['data'][0]['power_w'] == 1000.0

    def test_publish_net_consumption_keeps_wh_and_adds_power_w_at_15min(self):
        api = _make_forecast_publish_stub(interval_minutes=15)

        api.publish_net_consumption(np.array([-100.0]), timestamp=0.0)

        payload = json.loads(api.client.publish.call_args[0][1])
        assert payload['data'][0]['value'] == -100.0
        assert payload['data'][0]['power_w'] == -400.0

    def test_publish_production_power_w_matches_value_at_60min(self):
        api = _make_forecast_publish_stub(interval_minutes=60)

        api.publish_production(np.array([1000.0]), timestamp=0.0)

        payload = json.loads(api.client.publish.call_args[0][1])
        assert payload['data'][0]['value'] == 1000.0
        assert payload['data'][0]['power_w'] == 1000.0

    def test_publish_prices_have_no_power_w_field(self):
        api = _make_forecast_publish_stub(interval_minutes=15)

        api.publish_prices(np.array([0.25]), timestamp=0.0)

        payload = json.loads(api.client.publish.call_args[0][1])
        assert payload['data'][0]['value'] == 0.25
        assert 'power_w' not in payload['data'][0]


class TestModeDiscovery:
    """Mode discovery should expose the full externally supported mode model."""

    def test_mode_discovery_includes_limit_battery_charge_mode(self):
        api = _make_discovery_stub()

        api.send_mqtt_discovery_for_mode()

        options = api.publish_mqtt_discovery_message.call_args.kwargs['options']
        value_template = api.publish_mqtt_discovery_message.call_args.kwargs['value_template']
        command_template = api.publish_mqtt_discovery_message.call_args.kwargs['command_template']

        assert options == [
            'Charge from Grid',
            'Avoid Discharge',
            'Limit Battery Charge',
            'Discharge Allowed',
        ]
        assert "{% elif value == '8' %}Limit Battery Charge" in value_template
        assert "{% elif value == 'Limit Battery Charge' %}8" in command_template


class TestDiscoveryMessages:
    """Discovery should expose key externally visible runtime state."""

    def test_discovery_includes_limit_battery_charge_rate_number(self):
        api = _make_discovery_stub()

        api.send_mqtt_discovery_messages()

        assert any(
            call.args[:3] == (
                'Limit Battery Charge Rate',
                'batcontrol_limit_battery_charge_rate',
                'number',
            )
            and call.args[3] == 'power'
            and call.args[4] == 'W'
            and call.args[5] == 'batcontrol/limit_battery_charge_rate'
            and call.args[6] == 'batcontrol/limit_battery_charge_rate/set'
            and call.kwargs['entity_category'] == 'config'
            and call.kwargs['min_value'] == -1
            and call.kwargs['max_value'] == 10000
            and call.kwargs['initial_value'] == -1
            for call in api.publish_mqtt_discovery_message.call_args_list
        )

    def test_always_allow_discharge_limit_number_excludes_only_zero(self):
        """0 is rejected by the setter; whole percentages from evcc
        bufferSoc (0.01-0.09) must stay valid Home Assistant states."""
        api = _make_discovery_stub()

        api.send_mqtt_discovery_messages()

        calls = [
            call for call in api.publish_mqtt_discovery_message.call_args_list
            if call.args[1] == 'batcontrol_always_allow_discharge_limit']
        assert len(calls) == 1
        assert calls[0].kwargs['min_value'] == 0.01
        assert calls[0].kwargs['step_value'] == 0.01
        assert calls[0].kwargs['max_value'] == 1.0

    def test_discovery_includes_the_new_battery_sensors(self):
        api = _make_discovery_stub()

        api.send_mqtt_discovery_messages()

        sensors = {
            call.args[1]: call.args[5]
            for call in api.publish_mqtt_discovery_message.call_args_list
        }
        assert sensors['batcontrol_gross_energy_capacity'] == (
            'batcontrol/gross_energy_capacity')
        assert sensors['batcontrol_reserved_energy_capacity_effective'] == (
            'batcontrol/reserved_energy_capacity_effective')

    def test_discovery_includes_api_override_active_binary_sensor(self):
        api = _make_discovery_stub()

        api.send_mqtt_discovery_messages()

        assert any(
            call.args[:3] == (
                'API Override Active',
                'batcontrol_api_override_active',
                'binary_sensor',
            )
            and call.args[5] == 'batcontrol/api_override_active'
            and call.kwargs['entity_category'] == 'diagnostic'
            and "value == 'true'" in call.kwargs['value_template']
            for call in api.publish_mqtt_discovery_message.call_args_list
        )

    def test_discharge_blocked_discovery_accepts_lowercase_true(self):
        api = _make_discovery_stub()

        api.send_mqtt_discovery_messages()

        assert any(
            call.args[:3] == (
                'Discharge Blocked',
                'batcontrol_discharge_blocked',
                'sensor',
            )
            and call.args[5] == 'batcontrol/discharge_blocked'
            and "value | lower == 'true'" in call.kwargs['value_template']
            for call in api.publish_mqtt_discovery_message.call_args_list
        )

    def test_discovery_includes_control_source_diagnostic_sensor(self):
        api = _make_discovery_stub()

        api.send_mqtt_discovery_messages()

        assert any(
            call.args[:3] == (
                'Control Source',
                'batcontrol_control_source',
                'sensor',
            )
            and call.args[5] == 'batcontrol/control_source'
            and call.kwargs['entity_category'] == 'diagnostic'
            for call in api.publish_mqtt_discovery_message.call_args_list
        )

    def test_discovery_includes_min_grid_charge_soc_sensor(self):
        api = _make_discovery_stub()

        api.send_mqtt_discovery_messages()

        assert any(
            call.args[:3] == (
                'Minimum Grid Charge SOC',
                'batcontrol_min_grid_charge_soc',
                'sensor',
            )
            and call.args[3] == 'battery'
            and call.args[4] == '%'
            and call.args[5] == 'batcontrol/min_grid_charge_soc_percent'
            and call.kwargs['entity_category'] == 'diagnostic'
            for call in api.publish_mqtt_discovery_message.call_args_list
        )

    def test_discovery_includes_grid_charge_locked_binary_sensor(self):
        api = _make_discovery_stub()

        api.send_mqtt_discovery_messages()

        assert any(
            call.args[:3] == (
                'Grid Charge Locked',
                'batcontrol_grid_charge_locked',
                'binary_sensor',
            )
            and call.args[5] == 'batcontrol/grid_charge_locked'
            and call.kwargs['entity_category'] == 'diagnostic'
            and "value == 'true'" in call.kwargs['value_template']
            for call in api.publish_mqtt_discovery_message.call_args_list
        )

    def test_discovery_includes_effective_min_grid_charge_soc_sensor(self):
        api = _make_discovery_stub()

        api.send_mqtt_discovery_messages()

        assert any(
            call.args[:3] == (
                'Effective Minimum Grid Charge SOC',
                'batcontrol_effective_min_grid_charge_soc',
                'sensor',
            )
            and call.args[3] == 'battery'
            and call.args[4] == '%'
            and call.args[5] == 'batcontrol/effective_min_grid_charge_soc_percent'
            and call.kwargs['entity_category'] == 'diagnostic'
            for call in api.publish_mqtt_discovery_message.call_args_list
        )


class TestPublishControlSource:
    """Control source should publish to its dedicated state topic."""

    def test_publish_control_source_uses_control_source_topic(self):
        api = _make_publish_stub()

        api.publish_control_source('api')

        api.client.publish.assert_called_once_with(
            'batcontrol/control_source',
            'api',
            retain=True,
        )


class TestPublishStatusChange:
    """The Decision sensor: text state plus JSON attributes, both retained."""

    @staticmethod
    def _event(kind='mode', mode=-1, value=1250, previous_value=None):
        trace = DecisionTrace()
        trace.add(DecisionRecord(
            Decision.GRID_RECHARGE, Outcome.CHARGE,
            Reason.GRID_RECHARGE_REQUIRED,
            {'charge_rate': np.int64(value)}, decisive=True))
        trace.add(DecisionRecord(
            Decision.MODE, 'force_charge', Reason.GRID_RECHARGE_REQUIRED,
            {'mode': mode, 'value': value}))
        return StatusChangeEvent(kind, 0, mode, 'optimizer', trace,
                                 value, previous_value)

    def test_publishes_text_and_attributes_retained(self):
        api = _make_publish_stub()

        api.publish_status_change(self._event())

        assert api.client.publish.call_count == 2
        attributes_call, text_call = api.client.publish.call_args_list
        assert text_call == call(
            'batcontrol/decision',
            'Charge from Grid 1250 W - Grid recharge required',
            retain=True)
        assert attributes_call.args[0] == 'batcontrol/decision/attributes'
        assert attributes_call.kwargs == {'retain': True}

    def test_attributes_are_json_with_trace_and_event_data(self):
        api = _make_publish_stub()

        api.publish_status_change(
            self._event(kind='value', value=1250, previous_value=1000))

        attributes = json.loads(api.client.publish.call_args_list[0].args[1])
        assert attributes['kind'] == 'value'
        assert attributes['mode'] == -1
        assert attributes['previous_mode'] == 0
        assert attributes['value'] == 1250
        assert attributes['previous_value'] == 1000
        assert attributes['control_source'] == 'optimizer'
        assert attributes['decided_by']['decision'] == 'grid_recharge'
        assert [r['decision'] for r in attributes['records']] == [
            'grid_recharge', 'mode']

    def test_numpy_value_is_published(self):
        api = _make_publish_stub()

        api.publish_status_change(self._event(value=np.int64(900)))

        attributes = json.loads(api.client.publish.call_args_list[0].args[1])
        assert attributes['value'] == 900

    def test_unserializable_attributes_publish_nothing(self, caplog):
        """A broken payload must neither raise into the control loop nor
        leave the text topic ahead of the attributes."""
        api = _make_publish_stub()
        event = dataclasses.replace(self._event(), value=float('nan'))

        with caplog.at_level('ERROR'):
            api.publish_status_change(event)

        api.client.publish.assert_not_called()
        assert 'not JSON serializable' in caplog.text

    def test_nothing_is_published_while_disconnected(self):
        api = _make_publish_stub()
        api.client.is_connected.return_value = False

        api.publish_status_change(self._event())

        api.client.publish.assert_not_called()

    def test_text_is_not_published_if_attributes_publish_fails(self, caplog):
        """A broker-level publish failure (e.g. queue full) must not let the
        text topic advance ahead of the attributes topic."""
        api = _make_publish_stub()
        api.client.publish.return_value.rc = mqtt.MQTT_ERR_QUEUE_SIZE

        with caplog.at_level('WARNING'):
            api.publish_status_change(self._event())

        assert api.client.publish.call_count == 1
        assert api.client.publish.call_args.args[0] == \
            'batcontrol/decision/attributes'
        assert 'Failed to publish decision attributes' in caplog.text

    def test_warns_when_the_text_publish_itself_fails(self, caplog):
        """The attributes already went out at that point and cannot be
        un-published; a warning is the best that can be done so the
        mismatch is visible instead of silent."""
        api = _make_publish_stub()
        api.client.publish.side_effect = [
            MagicMock(rc=mqtt.MQTT_ERR_SUCCESS),   # attributes
            MagicMock(rc=mqtt.MQTT_ERR_QUEUE_SIZE),  # text
        ]

        with caplog.at_level('WARNING'):
            api.publish_status_change(self._event())

        assert api.client.publish.call_count == 2
        assert 'Failed to publish decision text' in caplog.text

    def test_discovery_offers_decision_sensor_with_attributes(self):
        api = _make_discovery_stub()

        api.send_mqtt_discovery_messages()

        calls = [c for c in api.publish_mqtt_discovery_message.call_args_list
                 if c.args[1] == 'batcontrol_decision']
        assert len(calls) == 1
        assert calls[0].args[2] == 'sensor'
        assert calls[0].args[5] == 'batcontrol/decision'
        assert calls[0].kwargs['json_attributes_topic'] == \
            'batcontrol/decision/attributes'

    def test_discovery_message_contains_json_attributes_topic(self):
        api = MagicMock(spec=MqttApi)
        api.client = MagicMock()
        api.client.is_connected.return_value = True
        api.auto_discover_topic = 'homeassistant'
        publish = MqttApi.publish_mqtt_discovery_message.__get__(api, MqttApi)

        publish('Decision', 'batcontrol_decision', 'sensor', None, None,
                'batcontrol/decision',
                json_attributes_topic='batcontrol/decision/attributes')

        payload = json.loads(api.client.publish.call_args.args[1])
        assert payload['json_attributes_topic'] == \
            'batcontrol/decision/attributes'
        assert payload['state_topic'] == 'batcontrol/decision'


class TestPeakShavingEnabledApi:
    """Regression test: peak_shaving/enabled must correctly parse the bytes payload."""

    def _make_api_with_callback(self):
        api = _make_handler_stub()
        self.enabled_values = []

        def fake_set_enabled(enabled_str: str):
            enabled = enabled_str.strip().lower() in ('true', 'on', '1')
            self.enabled_values.append(enabled)

        topic = 'batcontrol/peak_shaving/enabled/set'
        api.callbacks[topic] = {
            'function': fake_set_enabled,
            'convert': str,
        }
        return api, topic

    def test_bytes_true_sets_enabled(self):
        """Sending b'true' via MQTT must enable peak shaving."""
        api, topic = self._make_api_with_callback()
        api._handle_message(None, None, _make_message(topic, b'true'))
        assert self.enabled_values == [True]

    def test_bytes_false_sets_disabled(self):
        """Sending b'false' via MQTT must disable peak shaving."""
        api, topic = self._make_api_with_callback()
        api._handle_message(None, None, _make_message(topic, b'false'))
        assert self.enabled_values == [False]

    def test_bytes_on_sets_enabled(self):
        """Sending b'ON' (HA switch ON) via MQTT must enable peak shaving."""
        api, topic = self._make_api_with_callback()
        api._handle_message(None, None, _make_message(topic, b'ON'))
        assert self.enabled_values == [True]

    def test_bytes_off_sets_disabled(self):
        """Sending b'OFF' (HA switch OFF) via MQTT must disable peak shaving."""
        api, topic = self._make_api_with_callback()
        api._handle_message(None, None, _make_message(topic, b'OFF'))
        assert self.enabled_values == [False]


def _make_bc_stub(initial_config: PeakShavingConfig = None) -> MagicMock:
    """Stub good enough to invoke Batcontrol.api_set_peak_shaving_* directly.

    Only carries the attributes the setters actually touch.
    """
    bc = MagicMock(spec=Batcontrol)
    bc.peak_shaving_config = (initial_config if initial_config is not None
                              else PeakShavingConfig())
    bc.mqtt_api = MagicMock()
    # The setters run under the control lock (core._serialized)
    bc._control_lock = threading.RLock()
    bc._shutting_down = False
    return bc


class TestPeakShavingPriceLimitApi:
    """Batcontrol.api_set_peak_shaving_price_limit must validate and round-trip."""

    def test_valid_float_updates_and_publishes(self):
        bc = _make_bc_stub()
        Batcontrol.api_set_peak_shaving_price_limit(bc, 0.05)
        assert bc.peak_shaving_config.price_limit == 0.05
        bc.mqtt_api.publish_peak_shaving_price_limit.assert_called_once_with(0.05)

    def test_negative_one_is_a_real_threshold(self):
        # -1 used to be documented as the off-value. In SEK/NOK prices
        # below -1 occur, so it is an ordinary threshold now: stored and
        # published as -1.0, not turned into "unset".
        bc = _make_bc_stub(PeakShavingConfig(price_limit=0.05))
        Batcontrol.api_set_peak_shaving_price_limit(bc, -1)
        assert bc.peak_shaving_config.price_limit == -1.0
        assert bc.peak_shaving_config.price_active is True
        bc.mqtt_api.publish_peak_shaving_price_limit.assert_called_once_with(-1.0)

    def test_none_unsets_the_limit(self):
        bc = _make_bc_stub(PeakShavingConfig(price_limit=0.05))
        Batcontrol.api_set_peak_shaving_price_limit(bc, None)
        assert bc.peak_shaving_config.price_limit is None
        bc.mqtt_api.publish_peak_shaving_price_limit.assert_called_once_with(None)

    def test_zero_is_accepted(self):
        bc = _make_bc_stub()
        Batcontrol.api_set_peak_shaving_price_limit(bc, 0)
        assert bc.peak_shaving_config.price_limit == 0.0

    def test_invalid_string_keeps_old_value(self):
        original = PeakShavingConfig(price_limit=0.10)
        bc = _make_bc_stub(original)
        Batcontrol.api_set_peak_shaving_price_limit(bc, 'cheap')
        assert bc.peak_shaving_config is original
        bc.mqtt_api.publish_peak_shaving_price_limit.assert_not_called()

    def test_bool_inputs_are_rejected(self):
        # float(True)=1.0 / float(False)=0.0 would silently bypass the
        # explicit bool rejection in PeakShavingConfig.__post_init__.
        original = PeakShavingConfig(price_limit=0.10)
        for value in (True, False):
            bc = _make_bc_stub(original)
            Batcontrol.api_set_peak_shaving_price_limit(bc, value)
            assert bc.peak_shaving_config is original
            bc.mqtt_api.publish_peak_shaving_price_limit.assert_not_called()


class TestPeakShavingEnabledAndHourApi:
    """enabled / allow_full_after setters replace the config by one assignment."""

    def test_enabled_replaces_config_object(self):
        original = PeakShavingConfig(enabled=False)
        bc = _make_bc_stub(original)
        Batcontrol.api_set_peak_shaving_enabled(bc, 'true')
        assert bc.peak_shaving_config is not original
        assert bc.peak_shaving_config.enabled is True
        assert original.enabled is False
        bc.mqtt_api.publish_peak_shaving_enabled.assert_called_once_with(True)

    def test_allow_full_after_replaces_config_object(self):
        original = PeakShavingConfig(allow_full_battery_after=14)
        bc = _make_bc_stub(original)
        Batcontrol.api_set_peak_shaving_allow_full_after(bc, 10)
        assert bc.peak_shaving_config is not original
        assert bc.peak_shaving_config.allow_full_battery_after == 10
        assert original.allow_full_battery_after == 14
        bc.mqtt_api.publish_peak_shaving_allow_full_after.assert_called_once_with(10)

    def test_invalid_hours_are_rejected(self):
        original = PeakShavingConfig(allow_full_battery_after=14)
        for hour in (-1, 24, 'noon', True, 10.5):
            bc = _make_bc_stub(original)
            Batcontrol.api_set_peak_shaving_allow_full_after(bc, hour)
            assert bc.peak_shaving_config is original
            bc.mqtt_api.publish_peak_shaving_allow_full_after.assert_not_called()


# Byte-for-byte MQTT forecast payloads, recorded before the slot rendering was
# shared with the web snapshot (interval_utils.iter_slots). Home Assistant
# sensors parse these, so the refactoring must not change a single character:
# key order, float timestamps and unrounded values included.
_GOLDEN_FORECASTS = [
    (15, 'batcontrol/FCST/production',
     '{"data": [{"time_start": 1792083600.0, "value": 0.0, "time_end": 1792084500.0, "power_w": 0.0}, {"time_start": 1792084500.0, "value": 123.456, "time_end": 1792085400.0, "power_w": 493.824}, {"time_start": 1792085400.0, "value": 1500.25, "time_end": 1792086300.0, "power_w": 6001.0}]}'),
    (15, 'batcontrol/FCST/prices',
     '{"data": [{"time_start": 1792083600.0, "value": 0.30812345, "time_end": 1792084500.0}, {"time_start": 1792084500.0, "value": 0.25, "time_end": 1792085400.0}, {"time_start": 1792085400.0, "value": -0.01, "time_end": 1792086300.0}]}'),
    (60, 'batcontrol/FCST/production',
     '{"data": [{"time_start": 1792083600.0, "value": 0.0, "time_end": 1792087200.0, "power_w": 0.0}, {"time_start": 1792087200.0, "value": 123.456, "time_end": 1792090800.0, "power_w": 123.456}, {"time_start": 1792090800.0, "value": 1500.25, "time_end": 1792094400.0, "power_w": 1500.25}]}'),
    (60, 'batcontrol/FCST/prices',
     '{"data": [{"time_start": 1792083600.0, "value": 0.30812345, "time_end": 1792087200.0}, {"time_start": 1792087200.0, "value": 0.25, "time_end": 1792090800.0}, {"time_start": 1792090800.0, "value": -0.01, "time_end": 1792094400.0}]}'),
]


@pytest.mark.parametrize('interval, topic, payload', _GOLDEN_FORECASTS)
def test_forecast_payload_is_unchanged(interval, topic, payload):
    api = _make_forecast_publish_stub(interval)
    timestamp = 1792083725.7  # deliberately not aligned to the slot grid
    api.publish_production(np.array([0.0, 123.456, 1500.25]), timestamp)
    api.publish_prices(np.array([0.30812345, 0.25, -0.01]), timestamp)
    published = {c.args[0]: c.args[1] for c in api.client.publish.call_args_list}
    assert published[topic] == payload


def _make_solar_publish_stub():
    """Stub for solar surplus / solar_active publish tests."""
    api = MagicMock(spec=MqttApi)
    api.base_topic = 'batcontrol'
    api.client = MagicMock()
    api.client.is_connected.return_value = True
    api.publish_solar_surplus = MqttApi.publish_solar_surplus.__get__(api, MqttApi)
    api.publish_solar_active = MqttApi.publish_solar_active.__get__(api, MqttApi)
    return api


class TestPublishSolarSurplus:
    def test_publishes_to_correct_topic(self):
        api = _make_solar_publish_stub()
        api.publish_solar_surplus(1234.5)
        api.client.publish.assert_called_once_with(
            'batcontrol/solar_surplus_wh', '1234.5'
        )

    def test_formats_with_one_decimal(self):
        api = _make_solar_publish_stub()
        api.publish_solar_surplus(999.987)
        topic, payload = api.client.publish.call_args[0]
        assert payload == '1000.0'

    def test_zero_surplus_published(self):
        api = _make_solar_publish_stub()
        api.publish_solar_surplus(0.0)
        _, payload = api.client.publish.call_args[0]
        assert payload == '0.0'

    def test_skips_publish_when_disconnected(self):
        api = _make_solar_publish_stub()
        api.client.is_connected.return_value = False
        api.publish_solar_surplus(500.0)
        api.client.publish.assert_not_called()


class TestTlsSetup:
    """MqttApi.__init__ must configure TLS correctly and reject bad configs."""

    @pytest.fixture(autouse=True)
    def _cert_files(self, tmp_path, monkeypatch):
        """Configured TLS files must exist; create them in a temp cwd."""
        monkeypatch.chdir(tmp_path)
        for name in ('ca.crt', 'client.crt', 'client.key'):
            (tmp_path / name).write_text('dummy', encoding='ascii')

    BASE_CONFIG = {
        'topic': 'house/batcontrol',
        'broker': 'localhost',
        'port': 8883,
        'retry_attempts': 1,
        'retry_delay': 0,
    }

    def _make_config(self, **overrides):
        return {**self.BASE_CONFIG, **overrides}

    def test_tls_disabled_does_not_call_tls_set(self):
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient:
            client = MockClient.return_value
            client.is_connected.return_value = True
            cfg = self._make_config(tls=False)
            MqttApi(cfg)
            client.tls_set.assert_not_called()

    def test_tls_true_calls_tls_set_with_cafile(self):
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient:
            client = MockClient.return_value
            client.is_connected.return_value = True
            cfg = self._make_config(
                tls=True,
                cafile='ca.crt',
            )
            MqttApi(cfg)
            client.tls_set.assert_called_once_with(
                ca_certs='ca.crt',
                certfile=None,
                keyfile=None,
                ciphers=None,
            )

    def test_tls_true_passes_mutual_tls_params(self):
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient:
            client = MockClient.return_value
            client.is_connected.return_value = True
            cfg = self._make_config(
                tls=True,
                cafile='ca.crt',
                certfile='client.crt',
                keyfile='client.key',
            )
            MqttApi(cfg)
            client.tls_set.assert_called_once_with(
                ca_certs='ca.crt',
                certfile='client.crt',
                keyfile='client.key',
                ciphers=None,
            )

    def test_tls_missing_cafile_raises_valueerror(self):
        with patch('batcontrol.mqtt_api.mqtt.Client'):
            cfg = self._make_config(tls=True)
            with pytest.raises(ValueError, match='cafile'):
                MqttApi(cfg)

    def test_tls_certfile_without_keyfile_raises_valueerror(self):
        with patch('batcontrol.mqtt_api.mqtt.Client'):
            cfg = self._make_config(
                tls=True,
                cafile='ca.crt',
                certfile='client.crt',
            )
            with pytest.raises(ValueError, match='certfile and keyfile'):
                MqttApi(cfg)

    def test_tls_keyfile_without_certfile_raises_valueerror(self):
        with patch('batcontrol.mqtt_api.mqtt.Client'):
            cfg = self._make_config(
                tls=True,
                cafile='ca.crt',
                keyfile='client.key',
            )
            with pytest.raises(ValueError, match='certfile and keyfile'):
                MqttApi(cfg)

    @pytest.mark.parametrize('key, overrides', [
        ('cafile', {'cafile': 'missing-ca.crt'}),
        ('certfile', {'certfile': 'missing.crt', 'keyfile': 'client.key'}),
        ('keyfile', {'certfile': 'client.crt', 'keyfile': 'missing.key'}),
    ])
    def test_tls_missing_file_raises_with_path(self, key, overrides):
        """R-K02: a wrong path is reported by name before tls_set()."""
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient:
            cfg = self._make_config(tls=True, **{'cafile': 'ca.crt', **overrides})
            with pytest.raises(ValueError, match=f'{key} not found or not a file: missing'):
                MqttApi(cfg)
            MockClient.return_value.tls_set.assert_not_called()

    def test_tls_passes_ciphers(self):
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient:
            client = MockClient.return_value
            client.is_connected.return_value = True
            cfg = self._make_config(tls=True, cafile='ca.crt', ciphers='ECDHE+AESGCM')
            MqttApi(cfg)
            assert client.tls_set.call_args.kwargs['ciphers'] == 'ECDHE+AESGCM'

    def test_tls_disabled_ignores_missing_files(self):
        """Template paths must not matter while tls is false."""
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient:
            client = MockClient.return_value
            client.is_connected.return_value = True
            cfg = self._make_config(
                tls=False, cafile='/nope/ca.crt',
                certfile='/nope/c.crt', keyfile='/nope/c.key')
            MqttApi(cfg)
            client.tls_set.assert_not_called()


class TestPublishSolarActive:
    def test_publishes_true_to_correct_topic(self):
        api = _make_solar_publish_stub()
        api.publish_solar_active(True)
        api.client.publish.assert_called_once_with(
            'batcontrol/solar_active', 'true', retain=True
        )

    def test_publishes_false(self):
        api = _make_solar_publish_stub()
        api.publish_solar_active(False)
        _, payload = api.client.publish.call_args[0]
        assert payload == 'false'

    def test_skips_publish_when_disconnected(self):
        api = _make_solar_publish_stub()
        api.client.is_connected.return_value = False
        api.publish_solar_active(True)
        api.client.publish.assert_not_called()


class TestShutdown:
    """MqttApi.shutdown() must publish offline and disconnect cleanly."""

    def _make_stub(self, connected: bool = True):
        api = MagicMock(spec=MqttApi)
        api.base_topic = 'batcontrol'
        api.client = MagicMock()
        api.client.is_connected.return_value = connected
        api.shutdown = MqttApi.shutdown.__get__(api, MqttApi)
        return api

    def test_publishes_offline_when_connected(self):
        api = self._make_stub(connected=True)
        api.shutdown()
        api.client.publish.assert_called_once_with(
            'batcontrol/status', 'offline', retain=True
        )

    def test_calls_disconnect_when_connected(self):
        api = self._make_stub(connected=True)
        api.shutdown()
        api.client.disconnect.assert_called_once()

    def test_calls_loop_stop_always(self):
        api = self._make_stub(connected=False)
        api.shutdown()
        api.client.loop_stop.assert_called_once()
        api.client.publish.assert_not_called()
        api.client.disconnect.assert_not_called()


class TestBrokerUnreachable:
    """R-M01: an unreachable broker is retried, then batcontrol stops with
    a clear MqttConnectionError instead of a traceback on the first try."""

    CONFIG = {
        'topic': 'house/batcontrol',
        'broker': 'mqtt.lan',
        'port': 1883,
        'retry_attempts': 3,
        'retry_delay': 7,
    }

    def test_oserror_is_retried_until_success(self):
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient, \
                patch('batcontrol.mqtt_api.time.sleep') as sleep:
            client = MockClient.return_value
            client.connect.side_effect = [
                ConnectionRefusedError(111, 'Connection refused'),
                OSError(113, 'No route to host'),
                None,
            ]
            MqttApi(dict(self.CONFIG))

        assert client.connect.call_count == 3
        assert sleep.call_args_list == [call(7), call(7)]
        client.loop_start.assert_called_once()

    def test_raises_connection_error_after_last_attempt(self):
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient, \
                patch('batcontrol.mqtt_api.time.sleep'):
            client = MockClient.return_value
            client.connect.side_effect = ConnectionRefusedError(
                111, 'Connection refused')
            with pytest.raises(MqttConnectionError,
                               match=r'mqtt\.lan:1883 after 3 attempt'):
                MqttApi(dict(self.CONFIG))

        assert client.connect.call_count == 3
        client.loop_start.assert_not_called()

    def test_zero_attempts_still_tries_once(self):
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient, \
                patch('batcontrol.mqtt_api.time.sleep'):
            client = MockClient.return_value
            client.connect.side_effect = OSError('timed out')
            with pytest.raises(MqttConnectionError):
                MqttApi(dict(self.CONFIG, retry_attempts=0))

        assert client.connect.call_count == 1

    def test_invalid_arguments_are_not_retried(self):
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient, \
                patch('batcontrol.mqtt_api.time.sleep') as sleep:
            client = MockClient.return_value
            client.connect.side_effect = ValueError('Invalid host.')
            with pytest.raises(MqttConnectionError, match='Invalid MQTT'):
                MqttApi(dict(self.CONFIG))

        assert client.connect.call_count == 1
        sleep.assert_not_called()

    def test_numeric_strings_from_ha_form_are_accepted(self):
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient, \
                patch('batcontrol.mqtt_api.time.sleep') as sleep:
            client = MockClient.return_value
            client.connect.side_effect = [OSError('refused'), None]
            MqttApi(dict(self.CONFIG, port='1883', retry_attempts='2',
                         retry_delay='3'))

        client.connect.assert_called_with('mqtt.lan', 1883, 60)
        sleep.assert_called_once_with(3)

    @pytest.mark.parametrize('value', ['abc', True, 2.7, '2.5', None])
    @pytest.mark.parametrize('key', ['port', 'retry_attempts', 'retry_delay'])
    def test_non_integer_setting_names_the_key(self, key, value):
        """No silent coercion: True -> 1 or 2.7 -> 2 would hide a typo."""
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient:
            with pytest.raises(ValueError, match=key):
                MqttApi(dict(self.CONFIG, **{key: value}))
            MockClient.return_value.connect.assert_not_called()

    @pytest.mark.parametrize('value, expected', [
        (5, 5), ('5', 5), (' 5 ', 5), (5.0, 5)])
    def test_integer_values_are_accepted(self, value, expected):
        with patch('batcontrol.mqtt_api.mqtt.Client') as MockClient, \
                patch('batcontrol.mqtt_api.time.sleep') as sleep:
            MockClient.return_value.connect.side_effect = [OSError(), None]
            MqttApi(dict(self.CONFIG, retry_delay=value))
        sleep.assert_called_once_with(expected)
