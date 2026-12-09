"""A charging/connected state that evcc no longer repeats expires (issue #534).

The control cycle drops it, so a discharge block cannot stay forever when evcc
disappears without an 'offline' message.
"""
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from batcontrol import evcc_api as evcc_module
from batcontrol.core import (
    Batcontrol, MODE_ALLOW_DISCHARGING, MODE_AVOID_DISCHARGING,
    MODE_FORCE_CHARGING)
from batcontrol.evcc_api import CONFIRMATION_TIMEOUT_SECONDS, EvccApi
from batcontrol.logic.common import CommonLogic

STATUS = 'evcc/status'
LP1 = 'evcc/loadpoints/1/charging'
LP2 = 'evcc/loadpoints/2/charging'
CONNECTED = 'evcc/loadpoints/1/connected'
MODE = 'evcc/loadpoints/1/mode'
BUFFER_SOC = 'evcc/site/bufferSoc'

THREAD_TIMEOUT = 5


@pytest.fixture(name='clock')
def fixture_clock(monkeypatch):
    """Replaces the clock of evcc_api; advance with clock.now += seconds."""
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        evcc_module, 'time',
        SimpleNamespace(monotonic=lambda: clock.now, sleep=Mock()))
    return clock


def _make_api(**overrides):
    config = {
        'broker': 'localhost',
        'port': 1883,
        'status_topic': STATUS,
        'loadpoint_topic': [LP1, LP2],
        'block_battery_while_charging': True,
        **overrides,
    }
    with patch('batcontrol.evcc_api.mqtt.Client'):
        return EvccApi(config)


def _send(api, topic, payload, retain=False):
    """Deliver a message the way the MQTT client does."""
    api._handle_message(  # pylint: disable=protected-access
        None, None, SimpleNamespace(
            topic=topic, payload=payload, retain=retain))


class TestExpireUnconfirmed:
    """EvccApi.expire_unconfirmed() on its own."""

    @pytest.fixture(name='api')
    def fixture_api(self, clock):  # pylint: disable=unused-argument
        api = _make_api()
        api.register_block_function(Mock())
        return api

    def test_nothing_to_expire(self, api):
        assert api.expire_unconfirmed() is False

    def test_charging_expires_at_the_timeout(self, api, clock, caplog):
        _send(api, LP1, b'true')

        clock.now += CONFIRMATION_TIMEOUT_SECONDS - 1
        assert api.expire_unconfirmed() is False
        assert api.evcc_is_charging is True

        clock.now += 1
        assert api.expire_unconfirmed() is True
        assert api.evcc_is_charging is False
        assert f'has not confirmed {LP1} for 600 s' in caplog.text
        # Reported once
        assert api.expire_unconfirmed() is False

    def test_repeated_true_keeps_the_state(self, api, clock):
        for _ in range(60):
            _send(api, LP1, b'true')
            clock.now += 30
            assert api.expire_unconfirmed() is False
        assert api.evcc_is_charging is True
        api.block_function.assert_called_once_with(True)

    def test_other_loadpoint_still_charging_keeps_the_block(self, api, clock):
        _send(api, LP1, b'true')
        clock.now += CONFIRMATION_TIMEOUT_SECONDS
        _send(api, LP2, b'true')

        assert api.expire_unconfirmed() is False
        assert api.evcc_loadpoint_status == {LP1: False, LP2: True}
        assert api.evcc_is_charging is True

        # LP1 is gone, so the end of LP2 ends the block
        _send(api, LP2, b'false')
        assert api.evcc_is_charging is False

    def test_true_after_expiry_blocks_again(self, api, clock):
        """Reconnect after a long interruption: the retained value counts."""
        _send(api, LP1, b'true')
        clock.now += CONFIRMATION_TIMEOUT_SECONDS
        assert api.expire_unconfirmed() is True
        api.block_function.reset_mock()

        _send(api, LP1, b'true', retain=True)

        api.block_function.assert_called_once_with(True)
        assert api.evcc_is_charging is True

    def test_retained_true_of_a_dead_evcc_expires(self, api, clock):
        _send(api, LP1, b'true', retain=True)
        assert api.expire_unconfirmed() is False
        clock.now += CONFIRMATION_TIMEOUT_SECONDS
        assert api.expire_unconfirmed() is True

    def test_connected_expires(self, api, clock):
        """Otherwise peak shaving stays suspended forever."""
        _send(api, CONNECTED, b'true')
        _send(api, MODE, b'pv')
        assert api.evcc_ev_expects_pv_surplus is True

        clock.now += CONFIRMATION_TIMEOUT_SECONDS
        assert api.expire_unconfirmed() is False  # was not charging
        assert api.evcc_ev_expects_pv_surplus is False

        _send(api, CONNECTED, b'true')
        assert api.evcc_ev_expects_pv_surplus is True

    def test_connected_topic_as_loadpoint_topic_expires(self, clock):
        """Config 'block while a car is plugged in': the topic is a loadpoint
        topic and a derived connected topic at the same time."""
        api = _make_api(loadpoint_topic=[LP1, CONNECTED])
        api.register_block_function(Mock())
        _send(api, CONNECTED, b'true')
        assert api.evcc_is_charging is True

        clock.now += CONFIRMATION_TIMEOUT_SECONDS
        assert api.expire_unconfirmed() is True
        assert api.evcc_is_charging is False

    def test_failing_callback_does_not_end_the_network_thread(
            self, api, caplog):
        api.register_block_function(Mock(side_effect=RuntimeError('boom')))
        _send(api, LP1, b'true')  # must not raise
        assert f'Handling the evcc message on {LP1} failed' in caplog.text

        # The lock is free again and later messages are handled
        api.register_block_function(Mock())
        _send(api, LP1, b'false')
        api.block_function.assert_called_once_with(False)

    def test_does_not_wait_for_a_message_being_handled(self, api, clock):
        """The message may wait for the control lock the cycle holds."""
        control_lock = threading.Lock()
        in_callback = threading.Event()

        def block(_blocked):
            in_callback.set()
            with control_lock:
                pass

        api.register_block_function(block)
        results = []
        with control_lock:
            network = threading.Thread(
                target=_send, args=(api, LP1, b'true'), daemon=True)
            network.start()
            assert in_callback.wait(THREAD_TIMEOUT)
            clock.now += CONFIRMATION_TIMEOUT_SECONDS
            cycle = threading.Thread(
                target=lambda: results.append(api.expire_unconfirmed()),
                daemon=True)
            cycle.start()
            cycle.join(THREAD_TIMEOUT)
            assert results == [False]
        network.join(THREAD_TIMEOUT)
        assert not network.is_alive()
        assert api.expire_unconfirmed() is True


class TestOffline:
    """'offline' lifts the block, whatever was received before."""

    def test_offline_without_previous_online_unblocks(self):
        api = _make_api()
        api.register_block_function(Mock())
        _send(api, LP1, b'true')
        assert api.evcc_is_online is False

        _send(api, STATUS, b'offline')

        assert api.evcc_is_charging is False
        assert api.evcc_loadpoint_status == {LP1: False, LP2: False}
        api.block_function.assert_called_with(False)

    def test_true_after_offline_blocks_again(self):
        api = _make_api()
        api.register_block_function(Mock())
        _send(api, STATUS, b'online')
        _send(api, LP1, b'true')
        _send(api, STATUS, b'offline')
        _send(api, STATUS, b'online')
        _send(api, LP1, b'true')

        assert [c.args[0] for c in api.block_function.call_args_list] == [
            True, False, True]


class TestControlCycle:
    """The cycle lifts the block in Batcontrol and decides the mode itself."""

    @pytest.fixture(name='setup')
    def fixture_setup(self, mocker, clock):  # pylint: disable=unused-argument
        inverter = mocker.MagicMock(
            max_pv_charge_rate=3000, max_grid_charge_rate=5000)
        inverter.get_max_capacity.return_value = 10000
        inverter.get_SOC.return_value = 50
        inverter.get_stored_energy.return_value = 5000
        inverter.get_stored_usable_energy.return_value = 4500
        inverter.get_free_capacity.return_value = 5000
        tariff = mocker.MagicMock()
        tariff.get_prices.return_value = {0: 0.20, 1: 0.20, 2: 0.20}
        solar = mocker.MagicMock()
        solar.get_forecast.return_value = {0: 0, 1: 0, 2: 0}
        consumption = mocker.MagicMock()
        consumption.get_forecast.return_value = {0: 500, 1: 500, 2: 500}
        for factory, provider in (
                ('tariff_factory.create_tarif_provider', tariff),
                ('inverter_factory.create_inverter', inverter),
                ('solar_factory.create_solar_provider', solar),
                ('consumption_factory.create_consumption', consumption)):
            mocker.patch(f'batcontrol.core.{factory}', autospec=True,
                         return_value=provider)

        CommonLogic._instance = None  # pylint: disable=protected-access
        bc = Batcontrol({
            'timezone': 'Europe/Berlin',
            'time_resolution_minutes': 60,
            'inverter': {
                'type': 'dummy',
                'max_grid_charge_rate': 5000,
                'max_pv_charge_rate': 3000,
                'min_pv_charge_rate': 0,
            },
            'utility': {'type': 'tibber', 'apikey': 'test_token'},
            'pvinstallations': [],
            'consumption_forecast': {'type': 'simple', 'value': 500},
            'battery_control': {
                'type': 'default',
                'max_charging_from_grid_limit': 0.8,
                'min_price_difference': 0.05,
            },
            'mqtt': {'enabled': False},
        })
        api = _make_api(battery_halt_topic=BUFFER_SOC)
        api.register_block_function(bc.set_discharge_blocked)
        api.register_always_allow_discharge_limit(
            bc.set_always_allow_discharge_limit,
            bc.get_always_allow_discharge_limit)
        api.register_max_charge_limit(
            bc.set_max_charging_from_grid_limit,
            bc.get_max_charging_from_grid_limit)
        bc.evcc_api = api
        yield bc, api, inverter, tariff
        bc.shutdown()
        CommonLogic._instance = None  # pylint: disable=protected-access

    def test_block_is_lifted_and_discharging_allowed(self, setup, clock):
        bc, api, inverter, _tariff = setup
        _send(api, LP1, b'true')
        bc.run()
        assert bc.discharge_blocked is True
        assert bc.last_mode == MODE_AVOID_DISCHARGING
        inverter.reset_mock()

        clock.now += CONFIRMATION_TIMEOUT_SECONDS
        bc.run()

        assert bc.discharge_blocked is False
        assert bc.last_mode == MODE_ALLOW_DISCHARGING
        # No detour over "avoid discharging"
        inverter.set_mode_avoid_discharge.assert_not_called()

    def test_limits_are_restored(self, setup, clock):
        bc, api, _inverter, _tariff = setup
        before = bc.get_always_allow_discharge_limit()
        _send(api, BUFFER_SOC, b'70')
        _send(api, LP1, b'true')
        assert bc.get_always_allow_discharge_limit() == 0.7

        clock.now += CONFIRMATION_TIMEOUT_SECONDS
        bc.run()

        assert bc.get_always_allow_discharge_limit() == before
        assert bc.get_max_charging_from_grid_limit() == 0.8

    @pytest.mark.parametrize('topic, payload', [
        (STATUS, b'offline'), (LP1, b'false')])
    def test_limits_are_restored_if_unblocking_fails(
            self, setup, topic, payload):
        bc, api, _inverter, _tariff = setup
        before = bc.get_always_allow_discharge_limit()
        _send(api, BUFFER_SOC, b'70')
        _send(api, LP1, b'true')
        api.register_block_function(Mock(side_effect=RuntimeError('boom')))

        _send(api, topic, payload)

        assert bc.get_always_allow_discharge_limit() == before

    def test_limits_are_set_if_blocking_fails(self, setup):
        """Review of PR #535: the bufferSoc limit must not be skipped."""
        bc, api, _inverter, _tariff = setup
        before = bc.get_always_allow_discharge_limit()
        _send(api, BUFFER_SOC, b'70')
        api.register_block_function(Mock(side_effect=RuntimeError('boom')))

        _send(api, LP1, b'true')

        assert api.evcc_is_charging is True
        assert bc.get_always_allow_discharge_limit() == 0.7

        api.register_block_function(bc.set_discharge_blocked)
        _send(api, LP1, b'false')
        assert bc.get_always_allow_discharge_limit() == before

    def test_limits_expire_without_blocking(self, setup, clock):
        """block_battery_while_charging: false still changes the limits."""
        bc, api, _inverter, _tariff = setup
        api.block_battery_while_charging = False
        before = bc.get_always_allow_discharge_limit()
        _send(api, BUFFER_SOC, b'70')
        _send(api, LP1, b'true')
        assert bc.discharge_blocked is False

        clock.now += CONFIRMATION_TIMEOUT_SECONDS
        bc.run()
        assert bc.get_always_allow_discharge_limit() == before

        # bufferSoc alone must not change the limit after the expiry
        _send(api, BUFFER_SOC, b'60')
        assert bc.get_always_allow_discharge_limit() == before

    def test_expires_during_a_forecast_error(self, setup, clock):
        bc, api, _inverter, tariff = setup
        _send(api, LP1, b'true')
        tariff.get_prices.side_effect = RuntimeError('no prices')

        clock.now += CONFIRMATION_TIMEOUT_SECONDS
        bc.run()

        assert bc.discharge_blocked is False

    def test_api_override_keeps_its_mode(self, setup, clock):
        bc, api, _inverter, _tariff = setup
        _send(api, LP1, b'true')
        bc.api_set_mode(MODE_FORCE_CHARGING)

        clock.now += CONFIRMATION_TIMEOUT_SECONDS
        bc.run()

        assert bc.discharge_blocked is False
        assert bc.last_mode == MODE_FORCE_CHARGING

    def test_expiry_is_published(self, setup, clock, mocker):
        bc, api, _inverter, _tariff = setup
        _send(api, LP1, b'true')
        bc.mqtt_api = mocker.MagicMock()

        clock.now += CONFIRMATION_TIMEOUT_SECONDS
        bc.run()

        bc.mqtt_api.publish_discharge_blocked.assert_any_call(False)
