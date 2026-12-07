"""
This module provides an API to publish data from batcontrol to MQTT
for further processing and visualization.

The following topics are published:
- /status: online/offline status of batcontrol
- /evaluation_intervall: interval in seconds
- /last_evaluation: timestamp of last evaluation
- /mode: operational mode (-1 = charge from grid, 0 = avoid discharge,
  8 = limit battery charge, 10 = discharge allowed)
- /max_charging_from_grid_limit: charge limit in 0.1-1
- /max_charging_from_grid_limit_percent: charge limit in %
- /min_grid_charge_soc: configured optional minimum grid-charge target in 0.0-1.0
- /min_grid_charge_soc_percent: configured optional minimum grid-charge target in %
- /effective_min_grid_charge_soc: runtime effective minimum grid-charge target in 0.0-1.0
- /effective_min_grid_charge_soc_percent: runtime effective minimum grid-charge target in %
- /always_allow_discharge_limit: always discharge limit in 0.1-1
- /always_allow_discharge_limit_percent: always discharge limit in %
- /always_allow_discharge_limit_capacity: always discharge limit in Wh
- /charge_rate: charge rate in W
- /limit_battery_charge_rate: dynamic battery charge rate limit in W
- /max_energy_capacity: maximum capacity of battery in Wh
- /gross_energy_capacity: capacity of battery in Wh without the max SOC reduction
- /stored_energy_capacity: energy stored in battery in Wh
- /stored_usable_energy_capacity: energy stored in battery in Wh and usable (min SOC considered)
- /reserved_energy_capacity: estimated energy reserved for discharge in Wh
- /reserved_energy_capacity_effective: reserved energy in Wh capped to what the
  battery can hold back (between min SOC and always_allow_discharge_limit)
- /SOC: state of charge in %
- /min_price_difference : minimum price difference in currency/kWh
- /discharge_blocked        : bool  # Discharge is blocked by other sources
- /production_offset: production offset percentage (1.0 = 100%, 0.8 = 80%, etc.)
- /api_override_active: bool indicating whether a temporary external/API override is active
- /control_source: source that last selected the current control state (api or optimizer)
- /decision: current mode with its value and the reason as text, e.g.
  "Charge from Grid 1250 W - Grid recharge required" (retained). Updated on a status
  change of the decision journal (new mode, or the value of the mode changed by 25 %)
  and on its refresh events (reason changed, or 15 minutes since the last update)
- /decision/attributes: JSON with the decision trace behind that text (retained),
  used as attributes of the Home Assistant "Decision" sensor
- /solar_surplus_wh: expected solar surplus energy in Wh (>0 means usable surplus available)
- /solar_active: bool indicating whether solar is currently producing (slot 0 > 0)
- /pv_start_battery_wh: battery level in Wh (above MIN_SOC) at the next net-charging point
  (when PV first exceeds consumption)
- /forecast_min_battery_wh: minimum battery level in Wh (above MIN_SOC) over the entire
  forecast horizon (0 = shortage expected)
- /grid_charge_locked: bool indicating whether an external (e.g. HEMS/grid operator,
  section 14a EnWG) request is currently blocking charging from the grid

The following statistical arrays are published as JSON arrays:
- /FCST/production: forecasted production, Wh per interval (plus power_w: average W)
- /FCST/consumption: forecasted consumption, Wh per interval (plus power_w: average W)
- /FCST/prices: forecasted price in currency/kWh
- /FCST/net_consumption: forecasted net consumption, Wh per interval (plus power_w: average W)

Note: "interval" is 15 or 60 minutes depending on time_resolution_minutes.
The Wh value is energy for that interval; power_w is the same quantity expressed
as average power, so it stays comparable across both interval lengths.

Implemented Input-API:
- /mode/set: set mode (-1 = charge from grid, 0 = avoid discharge, 8 = limit battery charge,
  10 = discharge allowed)
- /charge_rate/set: set charge rate in W, sets mode to -1
- /limit_battery_charge_rate/set: set dynamic battery charge rate limit in W
- /always_allow_discharge_limit/set: set always discharge limit in 0.1-1
- /max_charging_from_grid_limit/set: set charge limit in 0-1
- /min_price_difference/set: set minimum price difference in currency/kWh
- /production_offset/set: set production offset percentage (0.0-2.0)
- /peak_shaving/price_limit/set: set the cheap-slot threshold in currency/kWh;
  an empty payload, "none" or "null" unsets it
- /peak_shaving/price_active/set: switch the price rule on/off (true/false, ON/OFF)

"currency" is utility.currency (default EUR), see the currency argument.

Additionally, an arbitrary external topic (not namespaced below the base topic) can be
registered via register_external_topic_callback(), e.g. to receive a grid-charge-lock
signal from a HEMS or grid operator (section 14a EnWG). See core.py for the
grid_charge_lock_topic config option.

The module uses the paho-mqtt library for MQTT communication and numpy for handling arrays.
"""
import os
import time
import json
import logging
import importlib.metadata
from typing import Optional, TYPE_CHECKING
import paho.mqtt.client as mqtt
import numpy as np

from .interval_utils import iter_slots

if TYPE_CHECKING:
    from .decision_journal import StatusChangeEvent

logger = logging.getLogger(__name__)
logger.info('Loading module')

TOPIC_MODE = 'mode'
TOPIC_CHARGE_RATE = 'charge_rate'
TOPIC_LIMIT_BATTERY_CHARGE_RATE = 'limit_battery_charge_rate'
TOPIC_API_OVERRIDE_ACTIVE = 'api_override_active'
TOPIC_CONTROL_SOURCE = 'control_source'
TOPIC_DECISION = 'decision'
TOPIC_DECISION_ATTRIBUTES = 'decision/attributes'
TOPIC_GRID_CHARGE_LOCKED = 'grid_charge_locked'
TOPIC_SET_SUFFIX = '/set'
TOPIC_PEAK_SHAVING_PRICE_LIMIT = 'peak_shaving/price_limit'
TOPIC_PEAK_SHAVING_PRICE_ACTIVE = 'peak_shaving/price_active'
# Published for an unset optional value. It is the default payload_reset of
# a Home Assistant MQTT number, which then shows the entity as unknown.
PAYLOAD_UNSET = 'None'


class MqttConnectionError(RuntimeError):
    """The MQTT broker could not be reached at startup.

    batcontrol does not run without a configured broker: it exits with an
    error, so a supervisor (Docker, HA add-on, systemd) can restart it.
    """


# Bounds of the price limit number entity in currency/kWh. Wide on purpose:
# the entity is a text box, the bounds only have to admit every currency.
PRICE_LIMIT_BOUND = 1000.0

DEFAULT_RETRY_ATTEMPTS = 5
DEFAULT_RETRY_DELAY = 10  # seconds


def parse_int_setting(config: dict, key: str, default=None,
                      section: str = 'mqtt') -> int:
    """ Read an integer setting, accepting integer strings (HA add-on form).

    Booleans and fractional numbers are rejected instead of being coerced
    silently (``True`` -> 1, ``2.7`` -> 2), so a config typo is reported.

    Raises:
        ValueError: naming the key, if the value is missing or not an integer.
    """
    value = config.get(key, default)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            pass
    raise ValueError(f'{section}: {key} must be an integer, got {value!r}')


def connect_with_retry(client, broker, port: int, *,
                       attempts: int = DEFAULT_RETRY_ATTEMPTS,
                       delay: int = DEFAULT_RETRY_DELAY,
                       name: str = 'MQTT broker') -> None:
    """ Connect a paho client, retrying while the broker is unreachable.

    paho raises OSError (connection refused, timeout, DNS) when the
    broker is unreachable - only that is retried. ValueError/TypeError
    mean invalid arguments and fail at once. Call loop_start() only after
    this returned, so paho's own reconnect does not race with the retries.

    Raises:
        MqttConnectionError: after the last failed attempt, or at once
            if paho rejects the arguments.
    """
    attempts = max(1, attempts)
    delay = max(0, delay)
    for attempt in range(1, attempts + 1):
        try:
            client.connect(broker, port, 60)
            return
        except (ValueError, TypeError) as e:
            raise MqttConnectionError(
                f'Invalid {name} settings {broker}:{port}: {e}'
            ) from e
        except OSError as e:
            if attempt == attempts:
                raise MqttConnectionError(
                    f'Could not connect to {name} {broker}:{port} '
                    f'after {attempts} attempt(s): {e}'
                ) from e
            logger.error(
                'Connection to %s %s:%s failed (attempt %d/%d): %s. '
                'Retrying in %d seconds',
                name, broker, port, attempt, attempts, e, delay)
            time.sleep(delay)


def check_tls(config: dict, section: str) -> None:
    """Check the TLS settings of a broker config section.

    Accepts everything unless ``tls`` is true. ``cafile`` is required, ``certfile``
    and ``keyfile`` are only for mutual TLS and must be set together. Every
    configured file must exist, so a wrong path is reported by name instead
    of as a bare FileNotFoundError from the ssl module.

    Raises:
        ValueError: on missing, incomplete or non-existent TLS settings.
    """
    if config.get('tls') is not True:
        return
    cafile = config.get('cafile')
    if not cafile:
        raise ValueError(f'{section}: tls is enabled but cafile is missing or empty')
    certfile = config.get('certfile') or None
    keyfile = config.get('keyfile') or None
    if bool(certfile) != bool(keyfile):
        raise ValueError(
            f'{section}: certfile and keyfile must both be set or both be absent'
        )
    files = (
        ('cafile', cafile),
        ('certfile', certfile),
        ('keyfile', keyfile),
    )
    for key, path in files:
        if path and not (isinstance(path, str) and os.path.isfile(path)):
            raise ValueError(f'{section}: {key} not found or not a file: {path}')


def configure_tls(client, config: dict, section: str) -> None:
    """Apply the TLS settings of a broker config section to a paho client.

    Does nothing unless ``tls`` is true.

    Raises:
        ValueError: on unusable TLS settings, see check_tls(), and on
            certificates, keys or ciphers the ssl module rejects.
    """
    if config.get('tls') is not True:
        return
    check_tls(config, section)
    try:
        client.tls_set(
            ca_certs=config['cafile'],
            certfile=config.get('certfile') or None,
            keyfile=config.get('keyfile') or None,
            ciphers=config.get('ciphers') or None,
        )
    except (OSError, TypeError, ValueError) as exc:
        # ssl.SSLError is an OSError and does not name the setting
        raise ValueError(
            f'{section}: cafile, certfile, keyfile or ciphers cannot be '
            f'used for TLS: {exc}') from exc


def parse_client_id(config: dict) -> str:
    """ The configured MQTT client id, 'batcontrol' if there is none.

    Raises:
        ValueError: if client_id is configured but empty.
    """
    if 'client_id' not in config:
        return 'batcontrol'
    client_id = config['client_id']
    if client_id is None:
        raise ValueError('mqtt: client_id must not be null when configured')
    client_id = str(client_id).strip()
    if not client_id:
        raise ValueError('mqtt: client_id must be a non-empty string when configured')
    return client_id


def collect_errors(*checks) -> list:
    """ Run the checks and return the messages of those raising ValueError. """
    errors = []
    for check in checks:
        try:
            check()
        except ValueError as exc:
            errors.append(str(exc))
    return errors


def is_topic_filter(topic) -> bool:
    """ Whether paho accepts topic for a subscription.

    A wildcard must fill a whole level, and # must be the last one.
    """
    if not isinstance(topic, str) or not topic \
            or len(topic.encode('utf-8')) > 65535:
        return False
    *parents, last = topic.split('/')
    return (all(level == '+' or not set(level) & {'+', '#'}
                for level in parents)
            and (last in ('+', '#') or not set(last) & {'+', '#'}))


def _credential_errors(config: dict, section: str) -> list:
    """ Credentials paho cannot send. The values are never part of the
    message. They are only used if both keys are present. """
    if 'username' not in config or 'password' not in config \
            or config['username'] is None:
        return []
    return [f'{section}: {key} must be a text, got a value of type '
            f'{type(config[key]).__name__} (put it in quotes)'
            for key in ('username', 'password')
            if config[key] is not None and not isinstance(config[key], str)]


def broker_config_errors(config: dict, section: str) -> list:
    """ What keeps a broker section from connecting, without connecting.

    Only reports settings that can never work. Used by the startup
    validation (config/validation.py) for the mqtt and the evcc section.
    """
    errors = []
    broker = config.get('broker')
    if not isinstance(broker, str) or not broker.strip():
        errors.append(
            f'{section}: broker must be a host name or IP address, '
            f'got {broker!r}')

    def check_port():
        port = parse_int_setting(config, 'port', section=section)
        if port <= 0:
            raise ValueError(
                f'{section}: port must be greater than 0, got {port}')

    def check_tls_files():
        # Loads the files into a client that is never connected
        configure_tls(
            mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2),
            config, section)

    return errors + _credential_errors(config, section) + collect_errors(
        check_port, check_tls_files)


def mqtt_config_errors(config: dict) -> list:
    """ What keeps MqttApi from starting with this mqtt section. """
    errors = []
    topic = config.get('topic')
    if not isinstance(topic, str):
        errors.append(f'mqtt: topic must be a text, got {topic!r}')
    elif not is_topic_filter(f"{topic.rstrip('/')}/mode{TOPIC_SET_SUFFIX}"):
        errors.append(
            f'mqtt: topic must not contain wildcards, got {topic!r}')
    # Both are optional, every empty value counts as not set
    discover_topic = config.get('auto_discover_topic')
    if discover_topic and not isinstance(discover_topic, str):
        errors.append('mqtt: auto_discover_topic must be a text, '
                      f'got {discover_topic!r}')
    lock_topic = config.get('grid_charge_lock_topic')
    if lock_topic and not is_topic_filter(lock_topic):
        errors.append('mqtt: grid_charge_lock_topic must be a valid MQTT '
                      f'topic, got {lock_topic!r}')
    return errors + collect_errors(
        lambda: parse_client_id(config),
        lambda: parse_int_setting(
            config, 'retry_attempts', DEFAULT_RETRY_ATTEMPTS),
        lambda: parse_int_setting(config, 'retry_delay', DEFAULT_RETRY_DELAY),
    ) + broker_config_errors(config, 'mqtt')


class MqttApi:
    """ MQTT API to publish data from batcontrol to MQTT for further processing+visualization"""

    def __init__(self, config: dict, interval_minutes: int = 60,
                 currency: str = 'EUR'):
        self.config = config
        self.interval_minutes = interval_minutes
        # Label of all prices (utility.currency); the HA discovery messages
        # use it as unit, sent from on_connect - so set before connecting.
        self.currency = currency
        self.base_topic = config['topic']
        if config.get('auto_discover_enable'):
            self.auto_discover_enable = config['auto_discover_enable']
        else:
            self.auto_discover_enable = False

        if config.get('auto_discover_topic'):
            self.auto_discover_topic = config['auto_discover_topic']
        else:
            self.auto_discover_topic = "homeassistant"

        self.callbacks = {}
        # Subscriptions with their own paho message callback (e.g. wildcard
        # topics of the MQTT inverter). Kept here so on_connect can renew them
        # after a reconnect - paho does not resubscribe on a clean session.
        self.raw_subscriptions = {}
        # Optional SerialExecutor for the callbacks, see set_command_executor
        self._command_executor = None

        # Remove trailing slashes if present to avoid double slashes in topics
        self.base_topic = self.base_topic.rstrip('/')
        self.auto_discover_topic = self.auto_discover_topic.rstrip('/')

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=parse_client_id(config))
        if 'logger' in config and config['logger'] is True:
            self.client.enable_logger(logger)

        if 'username' in config and 'password' in config:
            self.client.username_pw_set(config['username'], config['password'])

        self.client.will_set(
            self.base_topic +
            '/status',
            'offline',
            retain=True)

        configure_tls(self.client, config, 'mqtt')

        self.client.on_connect = self.on_connect
        # Validate before connecting: values from the HA add-on form may be
        # strings, and a config error must not look like an unreachable broker.
        port = parse_int_setting(config, 'port')
        attempts = parse_int_setting(
            config, 'retry_attempts', DEFAULT_RETRY_ATTEMPTS)
        delay = parse_int_setting(config, 'retry_delay', DEFAULT_RETRY_DELAY)
        connect_with_retry(
            self.client, config['broker'], port, attempts=attempts, delay=delay)
        # Started after the first successful connect, so paho's own
        # reconnect logic does not race with the retries above. From here
        # on paho handles reconnects.
        self.client.loop_start()

    def on_connect(self, client, userdata, flags, reason_code, properties):  # pylint: disable=unused-argument,too-many-arguments,too-many-positional-arguments
        """ Callback for MQTT connection to serve /status

        paho callback API v2: reason_code is a paho ReasonCode. MQTT 3.1.1
        connack codes are mapped to v5 reason codes, so a refused
        connection (e.g. bad credentials) reports is_failure.
        """
        if reason_code.is_failure:
            logger.error('MQTT broker refused the connection: %s', reason_code)
            return
        logger.info('Connected with result code %s', reason_code)
        # Make public, that we are running.
        client.publish(self.base_topic + '/status', 'online', retain=True)
        # publish HA mqtt AutoDiscovery messages at startup
        if self.auto_discover_enable:
            self.send_mqtt_discovery_messages()
        # Handle reconnect case. Iterate over copies: this runs on paho's
        # network thread while the main thread may register new topics.
        for topic in list(self.callbacks):
            logger.debug('Subscribing topic: %s', topic)
            client.subscribe(topic)
        for topic in list(self.raw_subscriptions):
            logger.debug('Subscribing topic: %s', topic)
            client.subscribe(topic)

    def wait_ready(self) -> bool:
        """ Wait for MQTT connection to be ready"""
        retry = 30
        # Check if we are connected and wait for it
        while self.client.is_connected() is False:
            retry -= 1
            if retry == 0:
                logger.error('Could not connect to MQTT Broker')
                return False
            logger.info('Waiting for connection')
            time.sleep(1)

        return True

    def _topic(self, topic: str) -> str:
        """Build a state topic below the configured base topic."""
        return f"{self.base_topic}/{topic}"

    def _price_unit(self) -> str:
        """Unit of a price entity: the configured currency per kWh."""
        return f"{self.currency}/kWh"

    def _set_topic(self, topic: str) -> str:
        """Build a command topic below the configured base topic."""
        return f"{self.base_topic}/{topic}{TOPIC_SET_SUFFIX}"

    def set_command_executor(self, executor) -> None:
        """ Run the registered set/external topic callbacks on executor
            (a SerialExecutor) instead of on paho's network thread.

            batcontrol's callbacks wait for the control lock while a control
            cycle runs; on the network thread that would stall the client,
            including the MQTT inverter's SOC messages the cycle may wait
            for. None (default) runs them directly on the network thread.
        """
        self._command_executor = executor

    def _handle_message(self, client, userdata, message):  # pylint: disable=unused-argument
        """ Handle and dispatch incoming messages"""
        logger.debug('Received message on %s', message.topic)
        if message.topic in self.callbacks:
            if self._command_executor is not None:
                self._command_executor.submit(
                    self._dispatch, message.topic, message.payload)
            else:
                self._dispatch(message.topic, message.payload)
        else:
            logger.warning('No callback registered for %s', message.topic)

    def _dispatch(self, topic: str, payload) -> None:
        """ Convert the payload and call the callback registered for topic """
        payload_type = type(payload).__name__
        try:
            if isinstance(payload, bytes):
                payload = payload.decode('utf-8')
            self.callbacks[topic]['function'](
                self.callbacks[topic]['convert'](payload)
            )
        except (ValueError, TypeError, UnicodeDecodeError) as e:
            logger.error(
                'Error in callback %s for payload type %s: %s',
                topic,
                payload_type,
                e)

    def register_set_callback(
            self,
            topic: str,
            callback: callable,
            convert: callable) -> None:
        """ Generic- register a callback for changing values inside batcontrol via
            MQTT set topics
        """
        topic_string = self._set_topic(topic)
        logger.debug('Registering callback for %s', topic_string)
        # set api endpoints, generic subscription
        self.callbacks[topic_string] = {
            'function': callback, 'convert': convert}
        self.client.subscribe(topic_string)
        self.client.message_callback_add(topic_string, self._handle_message)

    def register_external_topic_callback(
            self,
            topic: str,
            callback: callable,
            convert: callable) -> None:
        """ Register a callback for an absolute external topic, used as-is
            (not namespaced below base_topic and without a /set suffix).
            Useful for listening to topics published by external systems
            (e.g. a HEMS or grid operator signal).
        """
        logger.debug('Registering callback for external topic %s', topic)
        self.callbacks[topic] = {'function': callback, 'convert': convert}
        self.client.subscribe(topic)
        self.client.message_callback_add(topic, self._handle_message)

    def register_raw_subscription(self, topic: str, callback: callable) -> None:
        """ Subscribe to an absolute topic (wildcards allowed) and hand every
            matching message unchanged to a paho-style callback
            ``callback(client, userdata, message)``.
            The subscription is renewed by on_connect after a reconnect.
        """
        logger.debug('Registering raw subscription for %s', topic)
        self.raw_subscriptions[topic] = callback
        self.client.message_callback_add(topic, callback)
        self.client.subscribe(topic)

    def unregister_raw_subscription(self, topic: str) -> None:
        """ Remove a subscription registered with register_raw_subscription. """
        logger.debug('Removing raw subscription for %s', topic)
        self.raw_subscriptions.pop(topic, None)
        self.client.message_callback_remove(topic)
        self.client.unsubscribe(topic)

    def publish_mode(self, mode: int) -> None:
        """ Publish the mode (charge, lock, discharge) to MQTT
            /mode
        """
        if self.client.is_connected():
            self.client.publish(self._topic(TOPIC_MODE), mode)

    def publish_charge_rate(self, rate: float) -> None:
        """ Publish the forced charge rate in W to MQTT
            /charge_rate
        """
        if self.client.is_connected():
            self.client.publish(self._topic(TOPIC_CHARGE_RATE), rate)

    def publish_limit_battery_charge_rate(self, limit: int) -> None:
        """ Publish dynamic battery charge rate limit to MQTT
            /limit_battery_charge_rate
        """
        if self.client.is_connected():
            self.client.publish(
                self._topic(TOPIC_LIMIT_BATTERY_CHARGE_RATE),
                limit
            )

    def publish_production(
            self,
            production: np.ndarray,
            timestamp: float) -> None:
        """ Publish the production to MQTT
            /FCST/production
            The value is in Wh per interval, based on the solar forecast API.
            Each entry also carries a power_w field (average power in W).
            The length is the same as used in internal arrays.
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/FCST/production',
                json.dumps(self._create_forecast(
                    production, timestamp, include_power=True))
            )

    def _create_forecast(
            self,
            forecast: np.ndarray,
            timestamp: float,
            include_power: bool = False) -> dict:
        """ Create a forecast JSON object from a numpy array and a timestamp.

        Handles both 15-minute and 60-minute intervals based on self.interval_minutes.
        Timestamps are aligned to the start of the current interval.
        'value' is always Wh per interval; set include_power=True to also add
        a power_w field (average power in W) for energy-based forecasts.
        """
        data_list = []
        for _, time_start, time_end, value, power in iter_slots(
                forecast, timestamp, self.interval_minutes):
            entry = {
                'time_start': time_start,
                'value': value,
                'time_end': time_end
            }
            if include_power:
                entry['power_w'] = power
            data_list.append(entry)

        data = {'data': data_list}
        return data

    def publish_consumption(
            self,
            consumption: np.ndarray,
            timestamp: float) -> None:
        """ Publish the consumption to MQTT
            /FCST/consumption
            The value is in Wh per interval, based on load profile and
            multiplied with personal yearly consumption.
            Each entry also carries a power_w field (average power in W).
            The length is the same as used in internal arrays.
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/FCST/consumption',
                json.dumps(self._create_forecast(
                    consumption, timestamp, include_power=True))
            )

    def publish_prices(self, price: np.ndarray, timestamp: float) -> None:
        """ Publish the prices to MQTT
            /FCST/prices
            The length is the same as used in internal arrays.
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/FCST/prices',
                json.dumps(self._create_forecast(price, timestamp))
            )

    def publish_net_consumption(
            self,
            net_consumption: np.ndarray,
            timestamp: float) -> None:
        """ Publish the net consumption to MQTT
            /FCST/net_consumption
            The value is in Wh per interval. Each entry also carries a
            power_w field (average power in W).
            The length is the same as used in internal arrays.
            This is the difference between production and consumption.
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/FCST/net_consumption',
                json.dumps(self._create_forecast(
                    net_consumption, timestamp, include_power=True))
            )

    def publish_SOC(self, soc: float) -> None:       # pylint: disable=invalid-name
        """ Publish the state of charge in % to MQTT
            /SOC
        """
        if self.client.is_connected():
            self.client.publish(self._topic('SOC'), f'{soc:.2f}')

    def publish_stored_energy_capacity(self, stored_energy: float) -> None:
        """ Publish the stored energy capacity in Wh to MQTT
            /stored_energy_capacity
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/stored_energy_capacity',
                f'{stored_energy:.1f}')

    def publish_stored_usable_energy_capacity(
            self, stored_energy: float) -> None:
        """ Publish the stored usable energy capacity in Wh to MQTT
            /stored_usable_energy_capacity
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/stored_usable_energy_capacity',
                f'{stored_energy:.1f}'
            )

    def publish_reserved_energy_capacity(self, reserved_energy: float) -> None:
        """ Publish the reserved energy capacity in Wh to MQTT
            /reserved_energy_capacity
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/reserved_energy_capacity',
                f'{reserved_energy:.1f}'
            )

    def publish_reserved_energy_capacity_effective(
            self, reserved_energy: float) -> None:
        """ Publish the reserved energy capped to the battery in Wh to MQTT
            /reserved_energy_capacity_effective
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/reserved_energy_capacity_effective',
                f'{reserved_energy:.1f}'
            )

    def publish_always_allow_discharge_limit_capacity(
            self, discharge_limit: float) -> None:
        """ Publish the always discharge limit in Wh to MQTT
            /always_allow_discharge_limit_capacity
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/always_allow_discharge_limit_capacity',
                f'{discharge_limit:.1f}'
            )

    def publish_always_allow_discharge_limit(
            self, allow_discharge_limit: float) -> None:
        """ Publish the always discharge limit to MQTT
            /always_allow_discharge_limit as digit
            /always_allow_discharge_limit_percent
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/always_allow_discharge_limit',
                f'{allow_discharge_limit:.2f}'
            )
            self.client.publish(
                self.base_topic + '/always_allow_discharge_limit_percent',
                f'{allow_discharge_limit * 100:.0f}'
            )

    def publish_max_charging_from_grid_limit(
            self, charge_limit: float) -> None:
        """ Publish the maximum charging limit to MQTT
            /max_charging_from_grid_limit_percent
            /max_charging_from_grid_limit   as digit.
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/max_charging_from_grid_limit_percent',
                f'{charge_limit * 100:.0f}'
            )
            self.client.publish(
                self.base_topic + '/max_charging_from_grid_limit',
                f'{charge_limit:.2f}'
            )

    def publish_min_grid_charge_soc(self, min_grid_charge_soc: float) -> None:
        """ Publish the configured optional minimum grid-charge SoC target to MQTT
            /min_grid_charge_soc_percent
            /min_grid_charge_soc as digit.
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/min_grid_charge_soc_percent',
                f'{min_grid_charge_soc * 100:.0f}'
            )
            self.client.publish(
                self.base_topic + '/min_grid_charge_soc',
                f'{min_grid_charge_soc:.2f}'
            )

    def publish_effective_min_grid_charge_soc(
            self, effective_min_grid_charge_soc: float) -> None:
        """ Publish the runtime effective minimum grid-charge SoC target to MQTT
            /effective_min_grid_charge_soc_percent
            /effective_min_grid_charge_soc as digit.
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/effective_min_grid_charge_soc_percent',
                f'{effective_min_grid_charge_soc * 100:.0f}'
            )
            self.client.publish(
                self.base_topic + '/effective_min_grid_charge_soc',
                f'{effective_min_grid_charge_soc:.2f}'
            )

    def publish_min_price_difference(
            self, min_price_difference: float) -> None:
        """ Publish the minimum price difference to MQTT found in config
            /min_price_difference
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/min_price_difference',
                f'{min_price_difference:.3f}'
            )

    def publish_min_price_difference_rel(
            self, min_price_difference_rel: float) -> None:
        """ Publish the relative minimum price difference to MQTT found in config
            /min_price_difference_rel
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/min_price_difference_rel',
                f'{min_price_difference_rel:.3f}'
            )

    def publish_min_dynamic_price_diff(
            self, dynamic_price_diff: float) -> None:
        """ Publish the dynamic price difference limit to MQTT
            /min_dynamic_price_difference
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/min_dynamic_price_difference',
                f'{dynamic_price_diff:.3f}'
            )

    def publish_max_energy_capacity(self, max_capacity: float) -> None:
        """ Publish the maximum energy capacity to MQTT
            /max_energy_capacity
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/max_energy_capacity',
                f'{max_capacity:.1f}'
            )

    def publish_gross_energy_capacity(self, gross_capacity: float) -> None:
        """ Publish the capacity without the max SOC reduction to MQTT
            /gross_energy_capacity
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/gross_energy_capacity',
                f'{gross_capacity:.1f}'
            )

    def publish_evaluation_intervall(self, intervall: int) -> None:
        """ Publish the evaluation intervall to MQTT
            /evaluation_intervall
        """
        if self.client.is_connected():
            self.client.publish(self.base_topic +
                                '/evaluation_intervall', f'{intervall:.0f}')

    def publish_last_evaluation_time(self, timestamp: float) -> None:
        """ Publish the last evaluation timestamp to MQTT
            This is the time when the last evaluation was started.
            /last_evaluation
        """
        if self.client.is_connected():
            self.client.publish(self.base_topic +
                                '/last_evaluation', f'{timestamp:.0f}')

    def publish_discharge_blocked(self, discharge_blocked: bool) -> None:
        """ Publish the discharge blocked status to MQTT
            /discharge_blocked
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic +
                '/discharge_blocked',
                str(discharge_blocked).lower())

    def publish_grid_charge_locked(self, locked: bool) -> None:
        """ Publish whether an external request is blocking charging from the grid
            /grid_charge_locked
        """
        if self.client.is_connected():
            self.client.publish(
                self._topic(TOPIC_GRID_CHARGE_LOCKED),
                str(locked).lower(),
                retain=True)

    def publish_production_offset(self, production_offset: float) -> None:
        """ Publish the production offset percentage to MQTT
            /production_offset
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/production_offset',
                f'{production_offset:.3f}'
            )

    def publish_solar_surplus(self, surplus_wh: float) -> None:
        """ Publish the expected solar surplus energy to MQTT.
            /solar_surplus_wh
            Positive values indicate surplus beyond battery free capacity (during/before)
            or surplus stored energy above expected consumption until next solar (after).
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/solar_surplus_wh',
                f'{surplus_wh:.1f}'
            )

    def publish_pv_start_battery(self, battery_wh: float) -> None:
        """ Publish the battery level at the next net-charging point.
            /pv_start_battery_wh
            Energy in Wh above MIN_SOC at the moment PV production first exceeds
            household consumption. 0 if battery hits MIN_SOC before that point.
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/pv_start_battery_wh',
                f'{battery_wh:.1f}'
            )

    def publish_forecast_min_battery(self, battery_wh: float) -> None:
        """ Publish the minimum battery level over the entire forecast horizon.
            /forecast_min_battery_wh
            Energy in Wh above MIN_SOC at the trough of the slot-by-slot simulation.
            0 means the battery is expected to hit MIN_SOC at some point.
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/forecast_min_battery_wh',
                f'{battery_wh:.1f}'
            )

    def publish_solar_active(self, active: bool) -> None:
        """ Publish whether solar is currently producing.
            /solar_active
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/solar_active',
                str(active).lower(),
                retain=True
            )

    def publish_api_override_active(self, active: bool) -> None:
        """ Publish whether a temporary API override is currently active.
            /api_override_active
        """
        if self.client.is_connected():
            self.client.publish(
                self._topic(TOPIC_API_OVERRIDE_ACTIVE),
                str(active).lower(),
                retain=True
            )

    def publish_control_source(self, source: str) -> None:
        """ Publish the source that last selected the current control state.
            /control_source
        """
        if self.client.is_connected():
            self.client.publish(
                self._topic(TOPIC_CONTROL_SOURCE),
                source,
                retain=True
            )

    def publish_status_change(self, event: 'StatusChangeEvent') -> None:
        """ Publish a status change or refresh event of the decision
            journal: the mode with its value and reason as text, and the
            decision trace behind it as JSON attributes. Registered as
            journal listener (with refresh events) in core.py.
            /decision
            /decision/attributes
        """
        if not self.client.is_connected():
            return
        # Build the payload first: if it cannot be serialized, neither topic
        # is touched and text and attributes stay consistent.
        try:
            attributes = json.dumps(event.to_dict(), allow_nan=False)
        except (TypeError, ValueError):
            logger.exception(
                'Decision attributes are not JSON serializable, '
                'Decision sensor not updated')
            return
        # Only publish the text once the attributes are queued successfully,
        # so the text topic never advances ahead of the attributes.
        info = self.client.publish(
            self._topic(TOPIC_DECISION_ATTRIBUTES),
            attributes,
            retain=True
        )
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            logger.warning(
                'Failed to publish decision attributes (rc=%s), '
                'Decision sensor not updated', info.rc)
            return
        text_info = self.client.publish(
            self._topic(TOPIC_DECISION),
            event.trace.status_text(),
            retain=True
        )
        if text_info.rc != mqtt.MQTT_ERR_SUCCESS:
            # The attributes are already published at this point; logging
            # is the best we can do without retrying, so the mismatch is at
            # least visible instead of silently leaving the two topics out
            # of sync.
            logger.warning(
                'Failed to publish decision text (rc=%s); attributes were '
                'already published and are now ahead of the retained state',
                text_info.rc)

    def publish_peak_shaving_enabled(self, enabled: bool) -> None:
        """ Publish peak shaving enabled status to MQTT
            /peak_shaving/enabled
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/peak_shaving/enabled',
                str(enabled).lower(),
                retain=True
            )

    def publish_peak_shaving_allow_full_after(self, hour: int) -> None:
        """ Publish peak shaving target hour to MQTT
            /peak_shaving/allow_full_battery_after
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/peak_shaving/allow_full_battery_after',
                str(hour),
                retain=True
            )

    def publish_peak_shaving_charge_limit(self, charge_limit: int) -> None:
        """ Publish current peak shaving charge limit to MQTT
            /peak_shaving/charge_limit
        """
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/peak_shaving/charge_limit',
                str(charge_limit)
            )

    def publish_peak_shaving_price_limit(
            self, price_limit: Optional[float]) -> None:
        """ Publish peak shaving price limit to MQTT
            /peak_shaving/price_limit

            The limit in currency/kWh. Every number is a real threshold,
            there is no off-value. An unset (``None``) limit is published
            as "None" (retained): the Home Assistant number shows it as
            unknown (its default payload_reset), and writing it back to
            the /set topic unsets the limit again.
        """
        if self.client.is_connected():
            value = (PAYLOAD_UNSET if price_limit is None
                     else str(float(price_limit)))
            self.client.publish(
                self._topic(TOPIC_PEAK_SHAVING_PRICE_LIMIT),
                value,
                retain=True
            )

    def publish_peak_shaving_price_active(self, price_active: bool) -> None:
        """ Publish whether the peak shaving price rule is active
            /peak_shaving/price_active
        """
        if self.client.is_connected():
            self.client.publish(
                self._topic(TOPIC_PEAK_SHAVING_PRICE_ACTIVE),
                str(bool(price_active)).lower(),
                retain=True
            )

    def shutdown(self) -> None:
        """Publish offline status and cleanly disconnect from the broker."""
        if self.client.is_connected():
            self.client.publish(
                self.base_topic + '/status', 'offline', retain=True)
            time.sleep(0.1)
            self.client.disconnect()
        self.client.loop_stop()

    # For depended APIs like the Fronius Inverter classes, which is not
    # directly batcontrol.
    def generic_publish(self, topic: str, value: str) -> None:
        """ Publish a generic value to a topic
            For depended APIs like the Fronius Inverter classes, which is not directly batcontrol.
        """
        if self.client.is_connected():
            self.client.publish(self.base_topic + '/' + topic, value)

    # mqtt auto discovery
    def send_mqtt_discovery_messages(self) -> None:
        """ Publish all offered mqtt discovery config messages
        """
        # control
        self.send_mqtt_discovery_for_mode()

        # configuration
        self.publish_mqtt_discovery_message(
            "Charge Rate",
            "batcontrol_charge_rate",
            "number",
            "power",
            "W",
            self._topic(TOPIC_CHARGE_RATE),
            self._set_topic(TOPIC_CHARGE_RATE),
            entity_category="config",
            min_value=0,
            max_value=10000,
            initial_value=10000)

        self.publish_mqtt_discovery_message(
            "Limit Battery Charge Rate",
            "batcontrol_limit_battery_charge_rate",
            "number",
            "power",
            "W",
            self._topic(TOPIC_LIMIT_BATTERY_CHARGE_RATE),
            self._set_topic(TOPIC_LIMIT_BATTERY_CHARGE_RATE),
            entity_category="config",
            min_value=-1,
            max_value=10000,
            initial_value=-1)

        self.publish_mqtt_discovery_message(
            "Always Allow Discharge Limit",
            "batcontrol_always_allow_discharge_limit",
            "number",
            None,
            None,
            self.base_topic +
            "/always_allow_discharge_limit",
            self.base_topic +
            "/always_allow_discharge_limit/set",
            entity_category="config",
            # 0 is rejected by api_set_always_allow_discharge_limit;
            # 0.01 steps keep whole percentages from evcc bufferSoc
            # (1-9 %) valid states
            min_value=0.01,
            max_value=1.0,
            step_value=0.01,
            initial_value=0.9)

        self.publish_mqtt_discovery_message(
            "Max Charging From Grid Limit",
            "batcontrol_max_charging_from_grid_limit",
            "number",
            None,
            None,
            self.base_topic +
            "/max_charging_from_grid_limit",
            self.base_topic +
            "/max_charging_from_grid_limit/set",
            entity_category="config",
            min_value=0.0,
            max_value=1.0,
            step_value=0.1,
            initial_value=0.9)

        self.publish_mqtt_discovery_message(
            "Minimum Grid Charge SOC",
            "batcontrol_min_grid_charge_soc",
            "sensor",
            "battery",
            "%",
            self.base_topic +
            "/min_grid_charge_soc_percent",
            entity_category="diagnostic")

        self.publish_mqtt_discovery_message(
            "Effective Minimum Grid Charge SOC",
            "batcontrol_effective_min_grid_charge_soc",
            "sensor",
            "battery",
            "%",
            self.base_topic +
            "/effective_min_grid_charge_soc_percent",
            entity_category="diagnostic")

        self.publish_mqtt_discovery_message(
            "Min Price Difference",
            "batcontrol_min_price_difference",
            "number",
            None,
            self._price_unit(),
            self.base_topic +
            "/min_price_difference",
            self.base_topic +
            "/min_price_difference/set",
            entity_category="config",
            # Upper bound wide like the price limit: the value is in the
            # tariff currency, in SEK/NOK sensible values exceed 0.5.
            min_value=0,
            max_value=PRICE_LIMIT_BOUND,
            step_value=0.001,
            initial_value=0.05)

        self.publish_mqtt_discovery_message(
            "Production Offset",
            "batcontrol_production_offset",
            "number",
            None,
            None,
            self.base_topic +
            "/production_offset",
            self.base_topic +
            "/production_offset/set",
            entity_category="config",
            min_value=0.0,
            max_value=2.0,
            step_value=0.01,
            initial_value=1.0)

        # peak shaving
        self.publish_mqtt_discovery_message(
            "Peak Shaving Enabled",
            "batcontrol_peak_shaving_enabled",
            "switch",
            None,
            None,
            self.base_topic + "/peak_shaving/enabled",
            self.base_topic + "/peak_shaving/enabled/set",
            entity_category="config",
            value_template="{% if value == 'true' %}ON{% else %}OFF{% endif %}",
            command_template="{% if value == 'ON' %}true{% else %}false{% endif %}")

        self.publish_mqtt_discovery_message(
            "Peak Shaving Allow Full After",
            "batcontrol_peak_shaving_allow_full_after",
            "number",
            None,
            "h",
            self.base_topic + "/peak_shaving/allow_full_battery_after",
            self.base_topic + "/peak_shaving/allow_full_battery_after/set",
            entity_category="config",
            min_value=0,
            max_value=23,
            step_value=1,
            initial_value=14)

        self.publish_mqtt_discovery_message(
            "Peak Shaving Charge Limit",
            "batcontrol_peak_shaving_charge_limit",
            "sensor",
            "power",
            "W",
            self.base_topic + "/peak_shaving/charge_limit")

        # A price, so no device_class "monetary": HA only accepts a plain
        # currency as its unit, not a currency per kWh. Wide bounds: in
        # SEK or NOK normal prices are above 1, negative ones below -1.
        self.publish_mqtt_discovery_message(
            "Peak Shaving Price Limit",
            "batcontrol_peak_shaving_price_limit",
            "number",
            None,
            self._price_unit(),
            self._topic(TOPIC_PEAK_SHAVING_PRICE_LIMIT),
            self._set_topic(TOPIC_PEAK_SHAVING_PRICE_LIMIT),
            entity_category="config",
            min_value=-PRICE_LIMIT_BOUND,
            max_value=PRICE_LIMIT_BOUND,
            step_value=0.001,
            payload_reset=PAYLOAD_UNSET)

        self.publish_mqtt_discovery_message(
            "Peak Shaving Price Rule",
            "batcontrol_peak_shaving_price_active",
            "switch",
            None,
            None,
            self._topic(TOPIC_PEAK_SHAVING_PRICE_ACTIVE),
            self._set_topic(TOPIC_PEAK_SHAVING_PRICE_ACTIVE),
            entity_category="config",
            value_template="{% if value == 'true' %}ON{% else %}OFF{% endif %}",
            command_template="{% if value == 'ON' %}true{% else %}false{% endif %}")

        # sensors
        self.publish_mqtt_discovery_message(
            "API Override Active",
            "batcontrol_api_override_active",
            "binary_sensor",
            None,
            None,
            self._topic(TOPIC_API_OVERRIDE_ACTIVE),
            entity_category="diagnostic",
            value_template="{% if value == 'true' %}ON{% else %}OFF{% endif %}")

        self.publish_mqtt_discovery_message(
            "Control Source",
            "batcontrol_control_source",
            "sensor",
            None,
            None,
            self._topic(TOPIC_CONTROL_SOURCE),
            entity_category="diagnostic")

        self.publish_mqtt_discovery_message(
            "Decision",
            "batcontrol_decision",
            "sensor",
            None,
            None,
            self._topic(TOPIC_DECISION),
            json_attributes_topic=self._topic(TOPIC_DECISION_ATTRIBUTES))

        self.publish_mqtt_discovery_message(
            "Grid Charge Locked",
            "batcontrol_grid_charge_locked",
            "binary_sensor",
            None,
            None,
            self._topic(TOPIC_GRID_CHARGE_LOCKED),
            entity_category="diagnostic",
            value_template="{% if value == 'true' %}ON{% else %}OFF{% endif %}")

        # sensors
        self.publish_mqtt_discovery_message(
            "Discharge Blocked",
            "batcontrol_discharge_blocked",
            "sensor",
            None,
            None,
            self.base_topic +
            "/discharge_blocked",
            value_template=(
                "{% if value | lower == 'true' %}blocked"
                "{% else %}not blocked{% endif %}"))

        self.publish_mqtt_discovery_message(
            "Reserved Energy Capacity",
            "batcontrol_reserved_energy_capacity",
            "sensor",
            "energy",
            "Wh",
            self.base_topic +
            "/reserved_energy_capacity")

        self.publish_mqtt_discovery_message(
            "Reserved Energy Capacity Effective",
            "batcontrol_reserved_energy_capacity_effective",
            "sensor",
            "energy",
            "Wh",
            self.base_topic +
            "/reserved_energy_capacity_effective")

        self.publish_mqtt_discovery_message(
            "Gross Energy Capacity",
            "batcontrol_gross_energy_capacity",
            "sensor",
            "energy",
            "Wh",
            self.base_topic +
            "/gross_energy_capacity",
            entity_category="diagnostic")

        self.publish_mqtt_discovery_message(
            "Stored Usable Energy Capacity",
            "batcontrol_stored_usable_energy_capacity",
            "sensor",
            "energy",
            "Wh",
            self.base_topic +
            "/stored_usable_energy_capacity")

        self.publish_mqtt_discovery_message(
            "Min Price Difference Relative",
            "batcontrol_min_price_difference_rel",
            "sensor",
            "monetary",
            None,
            self.base_topic +
            "/min_price_difference_rel")

        self.publish_mqtt_discovery_message(
            "Min Dynamic Price Difference",
            "batcontrol_min_dynamic_price_difference",
            "sensor",
            None,
            self._price_unit(),
            self.base_topic +
            "/min_dynamic_price_difference")

        # diagnostic
        self.publish_mqtt_discovery_message(
            "Status",
            "batcontrol_status",
            "sensor",
            None,
            None,
            self.base_topic +
            "/status",
            command_topic=None,
            entity_category="diagnostic")

        self.publish_mqtt_discovery_message(
            "Last Evaluation",
            "batcontrol_last_evaluation",
            "sensor",
            "timestamp",
            None,
            self.base_topic +
            "/last_evaluation",
            command_topic=None,
            entity_category="diagnostic",
            options=None,
            value_template="{{ (value | int | timestamp_local) }}",
            command_template=None)

        self.publish_mqtt_discovery_message(
            "SOC Main",
            "batcontrol_soc",
            "sensor",
            "battery",
            "%",
            self.base_topic + "/SOC",
            entity_category="diagnostic")

        self.publish_mqtt_discovery_message(
            "Max Energy Capacity",
            "batcontrol_max_energy_capacity",
            "sensor",
            "energy",
            "Wh",
            self.base_topic +
            "/max_energy_capacity",
            entity_category="diagnostic")

        self.publish_mqtt_discovery_message(
            "Always Allow Discharge Limit Capacity",
            "batcontrol_always_allow_discharge_limit_capacity",
            "sensor",
            "energy",
            "Wh",
            self.base_topic +
            "/always_allow_discharge_limit_capacity",
            entity_category="diagnostic")

        self.publish_mqtt_discovery_message(
            "Stored Energy Capacity",
            "batcontrol_stored_energy_capacity",
            "sensor",
            "energy",
            "Wh",
            self.base_topic +
            "/stored_energy_capacity",
            entity_category="diagnostic")

        self.publish_mqtt_discovery_message(
            "Solar Surplus",
            "batcontrol_solar_surplus_wh",
            "sensor",
            "energy",
            "Wh",
            self.base_topic + "/solar_surplus_wh")

        self.publish_mqtt_discovery_message(
            "PV Start Battery",
            "batcontrol_pv_start_battery_wh",
            "sensor",
            "energy",
            "Wh",
            self.base_topic + "/pv_start_battery_wh")

        self.publish_mqtt_discovery_message(
            "Forecast Min Battery",
            "batcontrol_forecast_min_battery_wh",
            "sensor",
            "energy",
            "Wh",
            self.base_topic + "/forecast_min_battery_wh")

        self.publish_mqtt_discovery_message(
            "Solar Active",
            "batcontrol_solar_active",
            "binary_sensor",
            None,
            None,
            self.base_topic + "/solar_active",
            entity_category="diagnostic",
            value_template="{% if value == 'true' %}ON{% else %}OFF{% endif %}")

        # TODO(0.9.1): remove this tombstone block once brokers have been cleaned up.
        # Remove legacy retained discovery config for the renamed metric.
        # An empty retained payload deletes the HA entity from existing brokers.
        if self.client.is_connected():
            self.client.publish(
                self.auto_discover_topic +
                '/sensor/batcontrol/batcontrol_night_surplus_wh/config',
                '',
                retain=True)
            # TODO(0.11.0): remove once brokers have been cleaned up.
            # peak_shaving.mode select was removed in 0.10.0.
            self.client.publish(
                self.auto_discover_topic +
                '/select/batcontrol/batcontrol_peak_shaving_mode/config',
                '',
                retain=True)

    def send_mqtt_discovery_for_mode(self) -> None:
        """ Publish Home Assistant MQTT Auto Discovery message for mode"""
        val_templ = (
            "{% if value == '-1' %}Charge from Grid"
            "{% elif value == '0' %}Avoid Discharge"
            "{% elif value == '8' %}Limit Battery Charge"
            "{% elif value == '10' %}Discharge Allowed"
            "{% else %}Unknown"
            "{% endif %}"
        )
        cmd_templ = (
            "{% if value == 'Charge from Grid' %}-1"
            "{% elif value == 'Avoid Discharge' %}0"
            "{% elif value == 'Limit Battery Charge' %}8"
            "{% elif value == 'Discharge Allowed' %}10"
            "{% else %}-1"
            "{% endif %}"
        )
        self.publish_mqtt_discovery_message(
            "Batcontrol mode",
            "batcontrol_mode",
            "select",
            None,
            None,
            self._topic(TOPIC_MODE),
            self._set_topic(TOPIC_MODE),
            entity_category=None,
            options=[
                "Charge from Grid",
                "Avoid Discharge",
                "Limit Battery Charge",
                "Discharge Allowed"],
            value_template=val_templ,
            command_template=cmd_templ)

    # Home Assistant MQTT Auto Discovery
    # https://www.home-assistant.io/docs/mqtt/discovery/
    # item_type = sensor, switch, binary_sensor, select
    # device_class = battery, power, energy, temperature, humidity,
    #                   timestamp, signal_strength, problem, connectivity
    def publish_mqtt_discovery_message(
            self,
            name: str,
            unique_id: str,
            item_type: str,
            device_class: str,
            unit_of_measurement: str,
            state_topic: str,
            command_topic: str = None,
            entity_category: str = None,
            min_value=None,
            max_value=None,
            step_value=None,
            initial_value=None,
            options: str = None,
            value_template: str = None,
            command_template: str = None,
            json_attributes_topic: str = None,
            payload_reset: str = None) -> None:
        """ Publish Home Assistant MQTT Auto Discovery message"""
        if self.client.is_connected():
            payload = {}
            payload["name"] = name
            payload["unique_id"] = unique_id
            payload["state_topic"] = state_topic
            if value_template:
                payload["value_template"] = value_template
            if command_topic:
                payload["command_topic"] = command_topic
            if command_template:
                payload["command_template"] = command_template
            if json_attributes_topic:
                payload["json_attributes_topic"] = json_attributes_topic
            if device_class:
                payload["device_class"] = device_class
            if unit_of_measurement:
                payload["unit_of_measurement"] = unit_of_measurement
            if item_type == "number":
                payload["min"] = min_value
                payload["max"] = max_value
                if step_value:
                    payload["step"] = step_value
                payload["mode"] = "box"
            if entity_category:
                payload["entity_category"] = entity_category
            if initial_value:
                payload["initial"] = initial_value
            if options:
                payload["options"] = options
            if payload_reset is not None:
                payload["payload_reset"] = payload_reset

            try:
                sw_version = importlib.metadata.version('batcontrol')
            except Exception as e:
                logger.exception(
                    "Failed to retrieve batcontrol package version: %s", e)
                sw_version = "unknown"

            device = {
                "identifiers": "Batcontrol",
                "name": "Batcontrol",
                "manufacturer": "muexxl",
                "model": "batcontrol",
                "sw_version": sw_version
            }
            payload["device"] = device
            logger.debug(
                'Sending HA AD config message for %s',
                self.auto_discover_topic +
                '/' +
                item_type +
                '/' +
                unique_id +
                '/config')
            self.client.publish(
                self.auto_discover_topic +
                '/' +
                item_type +
                '/batcontrol/' +
                unique_id +
                '/config',
                json.dumps(payload),
                retain=True)
