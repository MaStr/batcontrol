"""
This module provides the EvccApi class for interacting with an
evcc (Electric Vehicle Charging Controller) via MQTT.
"""
import time
import re
import logging
import threading
import paho.mqtt.client as mqtt

from .mqtt_api import (
    MqttConnectionError, broker_config_errors, configure_tls,
    connect_with_retry, is_topic_filter, parse_int_setting)

logger = logging.getLogger(__name__)
logger.info('Loading module')

# evcc repeats charging and connected on every update of a loadpoint, also
# without a change: one loadpoint per evcc interval (30 s by default), in turn.
# An update is skipped while evcc cannot read its meters or the charger.
# A 'true' that is not repeated for this long is dropped. Long enough for a
# broker restart and the reconnect (up to 120 s between attempts).
CONFIRMATION_TIMEOUT_SECONDS = 600


def evcc_config_errors(config: dict) -> list:
    """ What keeps EvccApi from starting with this evcc section.

    A loadpoint_topic of another type than text or list is not reported:
    EvccApi logs it and runs without loadpoints.
    """
    errors = []
    if config.get('status_topic') is None:
        errors.append('evcc: status_topic is missing')
    for key in ('status_topic', 'battery_halt_topic'):
        topic = config.get(key)
        if topic is not None and not isinstance(topic, str):
            errors.append(f'evcc: {key} must be a text, got {topic!r}')
    if 'loadpoint_topic' not in config:
        errors.append('evcc: loadpoint_topic is missing')
    topics = config.get('loadpoint_topic')
    if isinstance(topics, list) \
            and not all(isinstance(topic, str) for topic in topics):
        errors.append(
            f'evcc: loadpoint_topic must be a list of texts, got {topics!r}')
    return errors + broker_config_errors(config, 'evcc')


def evcc_config_warnings(config: dict) -> list:
    """ Topics batcontrol starts with, but cannot subscribe to.

    The subscription fails in on_connect, on the thread of the MQTT client:
    batcontrol runs on without receiving anything from evcc.
    """
    loadpoints = config.get('loadpoint_topic')
    topics = [(key, config.get(key))
              for key in ('status_topic', 'battery_halt_topic')]
    topics += [('loadpoint_topic', topic) for topic in (
        loadpoints if isinstance(loadpoints, list) else [loadpoints])]
    return [f'evcc: {key} {topic!r} is not a valid MQTT topic, batcontrol '
            'will not receive messages from evcc'
            for key, topic in topics
            if isinstance(topic, str) and not is_topic_filter(topic)]


class EvccApi():
    """
    A class to interact with the evcc (Electric Vehicle Charging Controller) via MQTT.

    Attributes:
        config (dict): Configuration dictionary containing MQTT broker details, topics.
        evcc_is_online (bool): Internal state indicating if evcc is online.
        evcc_is_charging (bool): Internal state indicating if evcc is charging.
        evcc_battery_halt_soc (int): BufferSOC value from evcc.
        battery_halt_soc_float (float): BufferSOC value as float.
        block_battery_while_charging (bool): If true, block battery while evcc is charging.
        block_function (function): Function to be called to block/unblock Battery.
        set_always_allow_discharge_limit_function (function): Function to set the discharge limit.
        get_always_allow_discharge_limit_function (function): Function to get the discharge limit.
        evcc_loadpoint_status (dict): Internal state to store the loadpoint status.
        topic_status (str): MQTT topic for evcc status messages.
        topic_loadpoint (str): MQTT topic for evcc loadpoint messages.
        topic_battery_halt_soc (str): MQTT topic for evcc battery SOC threshold.
        client (mqtt.Client): MQTT client instance.
        align_battery_load_thresshold (bool): If set, use evcc/site/bufferSoc as
                                              discharge_allow_threshold while charging.
        old_allow_discharge_limit (int): Old discharge_allow_threshold value.

    Methods:
        __init__(config: dict):
            Initializes the EvccApi instance with the given configuration.

        wait_ready() -> bool:
            Waits until the MQTT client is connected to the broker.

        register_block_function(function):
            Registers a function to be called to block/unblock charging.

        register_always_allow_discharge_limit(setter, getter):
            Registers a function to set and get the discharge limit while charging

        register_max_charge_limit(setter, getter):
            Registers a function to set and get the max charge limit while charging

        set_evcc_online(online: bool):
            Sets the evcc online status and handles state changes.

        set_evcc_charging(charging: bool):
            Sets the evcc charging status and handles state changes.

        handle_status_messages(message):
            Handles incoming status messages from the MQTT broker.

        handle_charging_message(message):
            Handles incoming charging messages from the MQTT broker.

        handle_battery_halt_soc(message):
            Handles incoming evcc config messages from the MQTT broker.

        expire_unconfirmed() -> bool:
            Drops charging/connected states that evcc no longer repeats.

        _handle_message(client, userdata, message):
            Internal callback function to handle incoming MQTT messages.
    """

    def __init__(self, config: dict):
        self.config = config

        # internal state
        self.evcc_is_online = False
        self.evcc_is_charging = False

        self.evcc_loadpoint_status = {}
        # topic_root -> evcc mode string ("pv", "minpv", "smart", "now", "off")
        self.evcc_loadpoint_mode = {}
        self.evcc_loadpoint_connected = {}  # topic_root -> bool
        self.list_topics_mode = []          # derived mode topics
        self.list_topics_connected = []     # derived connected topics
        # charging/connected topic -> monotonic time of its last 'true'.
        # Holds only topics that are currently 'true'.
        self._last_confirmed = {}
        # Held while a message is handled, which may wait for the control lock
        # of the core. The control cycle therefore must never wait for it,
        # see expire_unconfirmed().
        self._state_lock = threading.Lock()

        self.block_function = None
        self.set_always_allow_discharge_limit_function = None
        self.get_always_allow_discharge_limit_function = None
        self.set_max_charge_limit_function = None
        self.get_max_charge_limit_function = None

        self.topic_status = config['status_topic']
        self.list_topics_loadpoint = []
        self.topic_battery_halt_soc = config.get(
            'battery_halt_topic', None)
        self.evcc_battery_halt_soc = None
        self.battery_halt_soc_float = None
        self.old_allow_discharge_limit = None
        self.old_max_charge_limit = None

        if isinstance(config['loadpoint_topic'], str):
            self.list_topics_loadpoint.append(config['loadpoint_topic'])
        elif isinstance(config['loadpoint_topic'], list):
            self.list_topics_loadpoint = config['loadpoint_topic']
        else:
            logger.error('Invalid loadpoint_topic type')

        self.block_battery_while_charging = config.get(
            'block_battery_while_charging', True)

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            clean_session=True)

        if 'logger' in config and config['logger'] is True:
            self.client.enable_logger(logger)

        if 'username' in config and 'password' in config:
            self.client.username_pw_set(config['username'], config['password'])

        configure_tls(self.client, config, 'evcc')

        # Register callback functions, survives reconnects
        self.client.message_callback_add(
            self.topic_status, self._handle_message)
        if self.topic_battery_halt_soc is not None:
            logger.info('Enabling battery threshold management.')
            self.client.message_callback_add(
                self.topic_battery_halt_soc, self._handle_message)
        for topic in self.list_topics_loadpoint:
            self.__store_loadpoint_status(topic, False)
            self.client.message_callback_add(topic, self._handle_message)

        # Derive mode and connected topics from loadpoint charging topics
        for topic in self.list_topics_loadpoint:
            if topic.endswith('/charging'):
                root = topic[:-len('/charging')]
                mode_topic = root + '/mode'
                connected_topic = root + '/connected'
                self.list_topics_mode.append(mode_topic)
                self.list_topics_connected.append(connected_topic)
                self.evcc_loadpoint_mode[root] = None
                self.evcc_loadpoint_connected[root] = False
                self.client.message_callback_add(mode_topic, self._handle_message)
                self.client.message_callback_add(connected_topic, self._handle_message)
            else:
                logger.warning(
                    'Loadpoint topic %s does not end in /charging, '
                    'skipping mode/connected subscription', topic)

        self.client.on_connect = self.on_connect

    def start(self):
        """ Start MQTT connection after all init is completed.

        Retries an unreachable broker like the MQTT API (fixed defaults:
        5 attempts, 10 s apart), then waits for the broker to accept the
        connection.

        Raises:
            MqttConnectionError: if the broker is unreachable or does not
                accept the connection.
            ValueError: if port is not an integer.
        """
        broker = self.config['broker']
        port = parse_int_setting(self.config, 'port', section='evcc')
        connect_with_retry(self.client, broker, port, name='evcc MQTT broker')
        # After the first successful connect, see connect_with_retry.
        self.client.loop_start()
        if not self.wait_ready():
            raise MqttConnectionError(
                f'evcc MQTT broker {broker}:{port} did not accept the '
                'connection (check credentials and TLS)'
            )

    def shutdown(self):
        """ Shutdown the evcc mqtt client """
        self.client.unsubscribe(self.topic_status)
        if self.topic_battery_halt_soc is not None:
            self.client.unsubscribe(self.topic_battery_halt_soc)
        for topic in self.list_topics_loadpoint:
            self.client.unsubscribe(topic)
        for topic in self.list_topics_mode:
            self.client.unsubscribe(topic)
        for topic in self.list_topics_connected:
            self.client.unsubscribe(topic)
        self.client.loop_stop()
        self.client.disconnect()

    def on_connect(self, client, userdata, flags, reason_code, properties):  # pylint: disable=unused-argument,too-many-arguments,too-many-positional-arguments
        """ Callback function for MQTT on_connect (paho callback API v2)

        reason_code is a paho ReasonCode; a refused connection (e.g. bad
        credentials) reports is_failure and must not subscribe.
        """
        if reason_code.is_failure:
            logger.error(
                'evcc MQTT broker refused the connection: %s', reason_code)
            return
        logger.info('Connected to MQTT Broker with result code %s', reason_code)
        # Subscribe to status and loadpoint(s)
        self.client.subscribe(self.topic_status, qos=1)
        if self.topic_battery_halt_soc is not None:
            self.client.subscribe(self.topic_battery_halt_soc, qos=1)
        for topic in self.list_topics_loadpoint:
            logger.info('Subscribing to %s', topic)
            self.client.subscribe(topic)
        for topic in self.list_topics_mode:
            logger.info('Subscribing to %s', topic)
            self.client.subscribe(topic)
        for topic in self.list_topics_connected:
            logger.info('Subscribing to %s', topic)
            self.client.subscribe(topic)

    def wait_ready(self) -> bool:
        """ Wait until the MQTT client is connected to the broker """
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

    def register_block_function(self, function):
        """ Register a function to be called to block/unblock battery while charging """
        self.block_function = function

    def register_always_allow_discharge_limit(self, setter, getter):
        """ Register a function to set and get the discharge limit while charging """
        self.set_always_allow_discharge_limit_function = setter
        self.get_always_allow_discharge_limit_function = getter

    def register_max_charge_limit(self, setter, getter):
        """ Register a function to set and get the max charge limit while charging """
        self.set_max_charge_limit_function = setter
        self.get_max_charge_limit_function = getter

    def __save_old_limits(self):
        """ Save old limits, if not already set."""
        if self.old_allow_discharge_limit is None:
            self.old_allow_discharge_limit = self.get_always_allow_discharge_limit_function()
        if self.old_max_charge_limit is None:
            self.old_max_charge_limit = self.get_max_charge_limit_function()

    def __restore_old_limits(self):
        """ Restore old limits, if set and set to None """
        if not self.old_allow_discharge_limit is None:
            logger.info("Restoring allow_discharge_limit %.2f",
                        self.old_allow_discharge_limit)
            self.set_always_allow_discharge_limit_function(
                self.old_allow_discharge_limit)
            self.old_allow_discharge_limit = None
        # This value may be changed, too, so we restore it
        if not self.old_max_charge_limit is None:
            logger.info("Restoring max_charge_limit %.2f",
                        self.old_max_charge_limit)
            self.set_max_charge_limit_function(self.old_max_charge_limit)
            self.old_max_charge_limit = None

    def set_evcc_discharge_limit_on_batcontrol(self):
        """ Set allow_discharge_limit on batcontrol"""
        if self.evcc_battery_halt_soc is not None:
            logger.info('Setting always_allow_discharge_limit to %.2f',
                        self.battery_halt_soc_float)
            self.set_always_allow_discharge_limit_function(
                self.battery_halt_soc_float
            )
        else:
            logger.error('No evcc battery hold config value received')

    def set_evcc_online(self, online: bool):
        """ Set the evcc online status and handle state changes.
            If the evcc goes offline while charging, we remove an existing block.
            This does not depend on a previous 'online', it may have been missed.
        """
        if self.evcc_is_online != online:
            if online is False:
                logger.error('evcc went offline')
            else:
                logger.info('evcc is online')
            self.evcc_is_online = online
        if online is False:
            self._last_confirmed.clear()
            self.__reset_loadpoint_status()
            # Reset mode/connected state to prevent stale values
            for root in list(self.evcc_loadpoint_mode.keys()):
                self.evcc_loadpoint_mode[root] = None
                self.evcc_loadpoint_connected[root] = False
            if self.evcc_is_charging is True:
                # We remove the block, that we set to not end endless in block mode
                logger.error('evcc was charging, remove block')
                self.__end_charging()

    def __do_block_battery(self, block: bool):
        """ Block or unblock the battery if configured to do so """
        if self.block_battery_while_charging and \
           self.block_function is not None:
            self.block_function(block)
        else:
            logger.debug('Not blocking battery, block_battery_while_charging is False')

    def __end_charging(self):
        """ Remove the block and restore the limits, also if unblocking fails """
        self.evcc_is_charging = False
        try:
            self.__do_block_battery(False)
        finally:
            self.__restore_old_limits()

    def set_evcc_charging(self, charging: bool):
        """ Set the evcc charging status and handle state changes """
        if self.evcc_is_charging != charging:
            if charging is True:
                # We set the block, so we do not discharge the battery
                logger.info('evcc is charging, set block')
                self.evcc_is_charging = True
                # Stays True if blocking fails: the core keeps its block flag
                # and the next cycle applies it, while 'false' and the expiry
                # can still end it. Only the limits must not be skipped.
                try:
                    self.__do_block_battery(True)
                finally:
                    if self.topic_battery_halt_soc is not None:
                        self.__save_old_limits()
                        self.set_evcc_discharge_limit_on_batcontrol()
            else:
                logger.info('evcc is not charging, remove block')
                self.__end_charging()
        self.evcc_is_charging = charging

    def __store_loadpoint_status(self, topic: str, is_charging: bool):
        """ Store the loadpoint status """
        send_info = False
        if topic not in self.evcc_loadpoint_status:
            self.evcc_loadpoint_status[topic] = is_charging
            send_info = True
        if self.evcc_loadpoint_status[topic] != is_charging:
            self.evcc_loadpoint_status[topic] = is_charging
            send_info = True
        # Send info if status changed
        if send_info is True:
            if is_charging is False:
                logger.info('Loadpoint %s is not charging.', topic)
            else:
                logger.info('Loadpoint %s is charging.', topic)

    def __reset_loadpoint_status(self):
        """ Reset the loadpoint status """
        for topic in self.list_topics_loadpoint:
            self.evcc_loadpoint_status[topic] = False

    def __confirm(self, topic: str, active: bool):
        """ Remember when a charging/connected topic was last 'true' """
        if active:
            self._last_confirmed[topic] = time.monotonic()
        else:
            self._last_confirmed.pop(topic, None)

    def expire_unconfirmed(self) -> bool:
        """ Drop charging and connected states that evcc no longer repeats.

        Without this, a block stays forever if evcc disappears without an
        'offline' (GitHub issue #534). Called by the control cycle, which
        holds the control lock. A message being handled may be waiting for
        that lock, so this never waits for the message: evcc is alive then
        and the next cycle checks again.

        The limits changed for charging are restored here. The block itself
        is left to the caller: block_function would command the inverter,
        while the running cycle is about to decide the mode anyway.

        Returns:
            True if evcc counted as charging and no longer does.
        """
        if not self._state_lock.acquire(blocking=False):
            return False
        try:
            now = time.monotonic()
            for topic, confirmed in list(self._last_confirmed.items()):
                age = now - confirmed
                if age < CONFIRMATION_TIMEOUT_SECONDS:
                    continue
                logger.warning(
                    'evcc has not confirmed %s for %.0f s, ignoring its last '
                    'value', topic, age)
                del self._last_confirmed[topic]
                # Same order as __dispatch_message: a .../connected topic may
                # be configured as loadpoint topic and counts as charging then
                if topic in self.list_topics_loadpoint:
                    self.__store_loadpoint_status(topic, False)
                else:
                    root = topic[:-len('/connected')]
                    self.evcc_loadpoint_connected[root] = False

            if not self.evcc_is_charging or \
                    any(self.evcc_loadpoint_status.values()):
                return False
            logger.warning('evcc no longer confirms charging, remove block')
            self.evcc_is_charging = False
            self.__restore_old_limits()
            return True
        finally:
            self._state_lock.release()

    def handle_status_messages(self, message):
        """ Handle incoming status messages from the MQTT broker """
        # logger.debug('Received status message: %s', message.payload)
        if message.payload == b'online':
            self.set_evcc_online(True)
        elif message.payload == b'offline':
            self.set_evcc_online(False)

    def handle_battery_halt_soc(self, message):
        """ Handling incoming config message, change if needed. """
        if message.payload == b'':
            # Initial Messages from evcc on restart.
            return
        try:
            new_soc = int(message.payload)
        except ValueError:
            logger.error('Could not convert battery_halt to int')
            return
        if new_soc < 0 or new_soc > 100:
            logger.warning(
                'Ignoring evcc battery_halt value %s: outside 0..100', new_soc)
            return
        if new_soc == 0:
            # A limit of 0 would allow discharging at every SoC; batcontrol
            # rejects it at startup and over MQTT. Use the smallest valid
            # limit (1 %) instead.
            logger.warning(
                'evcc battery_halt value 0 would disable the discharge '
                'limit, using %s %% instead', 1)
            new_soc = 1
        if self.evcc_battery_halt_soc is None or \
           self.evcc_battery_halt_soc != new_soc:
            self.evcc_battery_halt_soc = new_soc
            logger.info('New battery_halt value: %s', new_soc)
            self.battery_halt_soc_float = new_soc / 100
            if self.evcc_is_charging is True:
                self.__save_old_limits()
                self.set_always_allow_discharge_limit_function(
                    self.battery_halt_soc_float)

    def handle_charging_message(self, message):
        """ Handle incoming charging messages from the MQTT broker """
        if message.payload == b'':
            # Initial Messages from evcc on restart.
            return
        if re.match(b'true', message.payload, re.IGNORECASE):
            self.__confirm(message.topic, True)
            self.__store_loadpoint_status(message.topic, True)
        elif re.match(b'false', message.payload, re.IGNORECASE):
            self.__confirm(message.topic, False)
            self.__store_loadpoint_status(message.topic, False)

        self.evaluate_charging_status()

    def handle_mode_message(self, message):
        """Handle incoming loadpoint mode messages."""
        root = message.topic[:-len('/mode')]
        mode = message.payload.decode('utf-8').strip().lower()
        old_mode = self.evcc_loadpoint_mode.get(root)
        if old_mode != mode:
            logger.info('Loadpoint %s mode changed: %s -> %s', root, old_mode, mode)
            self.evcc_loadpoint_mode[root] = mode

    def handle_connected_message(self, message):
        """Handle incoming loadpoint connected messages."""
        root = message.topic[:-len('/connected')]
        connected = re.match(b'true', message.payload, re.IGNORECASE) is not None
        self.__confirm(message.topic, connected)
        old_connected = self.evcc_loadpoint_connected.get(root, False)
        if old_connected != connected:
            logger.info('Loadpoint %s connected: %s', root, connected)
            self.evcc_loadpoint_connected[root] = connected

    PV_SURPLUS_MODES = {'pv', 'minpv', 'smart'}

    @property
    def evcc_ev_expects_pv_surplus(self) -> bool:
        """True if any loadpoint has an EV connected in a PV-surplus mode."""
        for root in self.evcc_loadpoint_connected:
            if self.evcc_loadpoint_connected.get(root, False) and \
               self.evcc_loadpoint_mode.get(root) in self.PV_SURPLUS_MODES:
                return True
        return False

    def evaluate_charging_status(self):
        """ Go through the loadpoints and check if one is charging """
        for _, is_charging in self.evcc_loadpoint_status.items():
            if is_charging is True:
                self.set_evcc_charging(True)
                return
        self.set_evcc_charging(False)

    def _handle_message(self, client, userdata, message):  # pylint: disable=unused-argument
        """ Callback of the MQTT client, runs on its network thread.

        An exception would end that thread, and with it everything batcontrol
        receives from evcc.
        """
        try:
            with self._state_lock:
                self.__dispatch_message(message)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception(
                'Handling the evcc message on %s failed', message.topic)

    def __dispatch_message(self, message):
        """ Message dispatching function """
        # logger.debug('Received message on %s', message.topic)
        if message.topic == self.topic_status:
            self.handle_status_messages(message)
        elif self.topic_battery_halt_soc is not None and \
                message.topic == self.topic_battery_halt_soc:
            self.handle_battery_halt_soc(message)
        # Check if message.topic is in self.list_topics_loadpoint
        elif message.topic in self.list_topics_loadpoint:
            self.handle_charging_message(message)
        elif message.topic in self.list_topics_mode:
            self.handle_mode_message(message)
        elif message.topic in self.list_topics_connected:
            self.handle_connected_message(message)
        else:
            logger.warning(
                'No callback registered for %s', message.topic)
