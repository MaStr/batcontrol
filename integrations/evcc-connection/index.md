# evcc Integration

Batcontrol can integrate with [evcc (Electric Vehicle Charging Controller)](https://evcc.io/) to intelligently manage battery usage during electric vehicle charging. This integration helps prevent unnecessary battery discharge while your EV is charging, optimizing your overall energy management.

## How It Works

When evcc is charging your electric vehicle, batcontrol can automatically:

1. **Block battery discharge** to prevent the home battery from being used while the EV charges
1. **Temporarily adjust discharge limits** based on evcc's buffer SOC settings
1. **Monitor multiple charging loadpoints** for comprehensive EV charging detection
1. **Restore original settings** when charging stops

## Basic Configuration

```
evcc:
  enabled: true
  broker: localhost
  port: 1883
  status_topic: evcc/status
  loadpoint_topic:
    - evcc/loadpoints/1/charging
    - evcc/loadpoints/2/charging
  block_battery_while_charging: true
```

### Required Parameters

| Parameter         | Type        | Description                                            |
| ----------------- | ----------- | ------------------------------------------------------ |
| `enabled`         | boolean     | Enable or disable evcc integration                     |
| `broker`          | string      | MQTT broker hostname or IP address (same as evcc uses) |
| `port`            | integer     | MQTT broker port (typically 1883 or 8883 for TLS)      |
| `status_topic`    | string      | MQTT topic for evcc online/offline status              |
| `loadpoint_topic` | list/string | MQTT topic(s) for loadpoint charging status            |

### Basic Parameters Explained

- **`status_topic`**: Usually `evcc/status` - monitors if evcc is online/offline
- **`loadpoint_topic`**: Can be a single string or list of topics like:
- `evcc/loadpoints/1/charging` (for loadpoint 1)
- `evcc/loadpoints/2/charging` (for loadpoint 2)
- Add more loadpoints as needed for your setup

evcc can also ask batcontrol for its plan

Besides this MQTT connection, a separate program from the batcontrol package (`python -m batcontrol.evopt`, with its own configuration file) can serve evcc's optimizer API, so evcc's plan shows what the battery logic will do. This is experimental. See [evcc Optimizer](https://mastr.github.io/batcontrol/integrations/evcc-optimizer/index.md).

## Advanced Configuration

### Authentication

```
evcc:
  username: mqtt_user
  password: mqtt_password
```

### TLS/SSL Support

Batcontrol supports TLS-encrypted MQTT connections to the evcc broker. Configure TLS with flat keys at the same level as other evcc connection parameters:

```
evcc:
  broker: mqtt.home.local
  port: 8883
  tls: true
  cafile: /etc/ssl/certs/ca-certificates.crt   # path to CA certificate (required when tls: true)
  # certfile: /etc/ssl/certs/client.crt         # only for mutual TLS
  # keyfile: /etc/ssl/certs/client.key          # only for mutual TLS
```

| Parameter  | Type    | Description                                                                                                   |
| ---------- | ------- | ------------------------------------------------------------------------------------------------------------- |
| `tls`      | boolean | Enable TLS encryption (default: `false`). Use port 8883 for TLS-secured brokers                               |
| `cafile`   | string  | Path to the CA certificate file. **Required** when `tls: true`                                                |
| `certfile` | string  | Path to the client certificate file. Optional; required for mutual TLS                                        |
| `keyfile`  | string  | Path to the client private key file. Optional; required for mutual TLS (must be set together with `certfile`) |
| `ciphers`  | string  | Optional OpenSSL cipher string (e.g. `ECDHE+AESGCM`); default: Python's ssl defaults                          |

> **Note**: `certfile` and `keyfile` must both be set or both be absent — partial mutual TLS configuration raises an error at startup. All configured files must exist; otherwise batcontrol stops at startup with an error naming the missing file (e.g. `evcc: certfile not found or not a file: /etc/ssl/certs/client.crt`). Leave `certfile` and `keyfile` unset unless your broker requires client certificates.

### Battery Management Options

```
evcc:
  block_battery_while_charging: true
  battery_halt_topic: evcc/site/bufferSoc
```

| Parameter                      | Type    | Default            | Description                                                                                                                                                 |
| ------------------------------ | ------- | ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `block_battery_while_charging` | boolean | `true`             | If `true`: Block battery discharge while EV is charging. If `false`: Battery discharge follows normal batcontrol algorithm regardless of EV charging status |
| `battery_halt_topic`           | string  | *unset (disabled)* | Topic for dynamic discharge limit control, e.g. `evcc/site/bufferSoc`                                                                                       |

## Battery Halt Topic (Advanced)

The `battery_halt_topic` enables dynamic battery discharge limit management based on evcc's buffer SOC setting.

### How It Works

1. **Normal Operation**: Batcontrol uses your configured `always_allow_discharge_limit`
1. **EV Charging Starts**:
1. Batcontrol saves current discharge limit
1. Sets new limit based on evcc's `bufferSoc` value
1. **EV Charging Stops**:
1. Restores original discharge limit
1. Returns to normal battery management

### Example Scenario

- Your normal `always_allow_discharge_limit`: `0.20` (20%)
- evcc `bufferSoc` setting: `50` (50%)
- **Result**: While EV charges, battery discharge is blocked above 50% SOC instead of 20%

## MQTT Topics Monitored

Batcontrol subscribes to the following evcc MQTT topics:

### Status Monitoring

- `evcc/status` - evcc online/offline status (`online`/`offline`)

### Charging Detection

- `evcc/loadpoints/1/charging` - Loadpoint 1 charging status (`true`/`false`)
- `evcc/loadpoints/2/charging` - Loadpoint 2 charging status (`true`/`false`)
- Additional loadpoints as configured

### Loadpoint Mode and Connection State (derived automatically)

For every configured `.../charging` topic, batcontrol additionally subscribes to the sibling topics:

- `evcc/loadpoints/1/mode` - Loadpoint charging mode (`pv`, `minpv`, `smart`, `now`, `off`)
- `evcc/loadpoints/1/connected` - Whether an EV is connected (`true`/`false`)

These are used by [peak shaving](https://mastr.github.io/batcontrol/features/peak-shaving/index.md): peak shaving is automatically disabled while evcc is actively charging or while an EV is connected in a PV-surplus mode (`pv`, `minpv`, or `smart`), and re-enabled when the EV disconnects or the mode changes.

### Buffer SOC (Optional)

- `evcc/site/bufferSoc` - Dynamic discharge threshold (integer 0-100)
- `0` would allow discharging at every SoC, so batcontrol uses `1` (1 %) instead and logs a warning.
- Values outside 0-100 are ignored with a warning; the current limit stays.

## Behavior During EV Charging

### When Charging Starts

1. **Battery Blocking**: If `block_battery_while_charging: true`, battery discharge is blocked. If `false`, battery discharge continues according to normal batcontrol algorithm
1. **Limit Adjustment**: If `battery_halt_topic` configured, discharge limit is temporarily set to buffer SOC
1. **Logging**: Batcontrol logs: `"evcc is charging, set block"` (only if blocking enabled)

If the block arrives while batcontrol is in the middle of an evaluation, it is applied right after that evaluation, so the evaluation cannot switch the battery back to discharging. See [Threading and Control Lock](https://mastr.github.io/batcontrol/development/threading/index.md).

### When Charging Stops

1. **Battery Unblocking**: Battery discharge blocking is removed
1. **Limit Restoration**: Original discharge limit is restored
1. **Logging**: Batcontrol logs: `"evcc is not charging, remove block"`

The battery is not released at that moment. The end of the block does not tell batcontrol which mode would be right, so discharging stays avoided until the next evaluation (at most 3 minutes later) decides. During that time the Decision sensor shows the reason `EXTERNAL_DISCHARGE_UNBLOCK`. Above `always_allow_discharge_limit` nothing is held back.

### When evcc Goes Offline

1. **Safety Mechanism**: If evcc goes offline while charging, blocks are automatically removed
1. **Limit Restoration**: Original settings are restored
1. **Logging**: Batcontrol logs: `"evcc went offline"` and `"evcc was charging, remove block"`

### When evcc Stops Sending Updates

evcc repeats `charging` and `connected` on every update of a loadpoint, also when nothing changed: every 30 seconds with the default evcc `interval`. evcc updates one loadpoint per interval, in turn, so with two loadpoints each one is repeated every 60 seconds. All active loadpoints in evcc count, including heat pumps and loadpoints that are not configured in batcontrol. Batcontrol relies on these updates: evcc `interval` x number of loadpoints has to stay well below 10 minutes.

If a `true` is not repeated for **10 minutes**, batcontrol no longer trusts it. This covers the case that evcc disappears without an `offline` message, for example because the broker went down at the same time:

1. **Check in every evaluation**: The evaluation (every 3 minutes) drops the outdated value, so a block ends 10 to 13 minutes after the last update
1. **Block and Limits**: If no other loadpoint is charging, the discharge block is removed and the original limits are restored. The same evaluation decides the new mode, unless an API override or a forecast error keeps the current one for now
1. **Peak Shaving**: An outdated `connected` no longer suspends [peak shaving](https://mastr.github.io/batcontrol/features/peak-shaving/index.md)
1. **Logging**: Batcontrol logs: `"evcc has not confirmed evcc/loadpoints/1/charging for 612 s, ignoring its last value"` and `"evcc no longer confirms charging, remove block"`

The next `true` sets the block again.

**evcc is running, but sends no update**: evcc skips the update of a loadpoint while it cannot read its meters (for example the grid meter) or the charger. If this lasts longer than 10 minutes, the block ends although the car may still be charging. It is set again with the next `true`.

**Interrupted connections**: A short interruption between batcontrol and the broker, or a short broker outage, does not lift the block. After a reconnect, the values retained by the broker apply immediately. If evcc is gone and the broker still holds an old `true`, a reconnect of batcontrol therefore blocks the battery again for 10 to 13 minutes. If evcc itself loses the connection, the broker sends `offline` and the block ends at once, see above.

If something other than evcc publishes the `charging` topic, it has to repeat the value regularly as well.

## Example Configurations

### Single Loadpoint Setup

```
evcc:
  enabled: true
  broker: 192.168.1.100
  port: 1883
  status_topic: evcc/status
  loadpoint_topic: evcc/loadpoints/1/charging
  block_battery_while_charging: true
```

### Multiple Loadpoints with Authentication

```
evcc:
  enabled: true
  broker: evcc.local
  port: 1883
  status_topic: evcc/status
  loadpoint_topic:
    - evcc/loadpoints/1/charging
    - evcc/loadpoints/2/charging
  block_battery_while_charging: true
  username: batcontrol
  password: secure_password
```

### Advanced Setup with Buffer SOC

```
evcc:
  enabled: true
  broker: mqtt.home.local
  port: 1883
  status_topic: evcc/status
  loadpoint_topic:
    - evcc/loadpoints/1/charging
  block_battery_while_charging: true
  battery_halt_topic: evcc/site/bufferSoc
  username: mqtt_user
  password: mqtt_pass
```

### Monitoring Only (No Battery Blocking)

```
evcc:
  enabled: true
  broker: localhost
  port: 1883
  status_topic: evcc/status
  loadpoint_topic:
    - evcc/loadpoints/1/charging
  block_battery_while_charging: false  # Battery discharge follows normal batcontrol algorithm
```

**Use Case**: This configuration allows you to monitor EV charging status without affecting battery discharge behavior. The battery will charge/discharge according to batcontrol's normal price-based algorithm, regardless of whether the EV is charging.

## Troubleshooting

### Common Issues

1. **Connection Failed**
1. At startup batcontrol tries to reach the evcc broker 5 times, 10 seconds apart. If it is still unreachable, or does not accept the connection (credentials, TLS), batcontrol restores the inverter settings and exits with an error (exit code 1), like for the [MQTT API](https://mastr.github.io/batcontrol/integrations/mqtt-api/#connection-reliability). Let Docker, the Home Assistant add-on watchdog or systemd restart it.
1. Verify evcc MQTT broker settings match batcontrol configuration
1. Check network connectivity between batcontrol and MQTT broker
1. Ensure MQTT credentials are correct
1. **Charging Not Detected**
1. Verify loadpoint topic names match your evcc configuration
1. Check evcc MQTT API is enabled and publishing messages
1. Use MQTT client to monitor topics: `mosquitto_sub -h localhost -t evcc/+/+`
1. **Buffer SOC Not Working**
1. Ensure `battery_halt_topic` matches evcc's bufferSoc topic
1. Verify evcc is publishing bufferSoc values
1. Check logs for: `"Enabling battery threshold management"`

### Debug Logging

Enable detailed logging for troubleshooting:

```
evcc:
  enabled: true
  # ... other config ...
  logger: true  # Enable MQTT debug logging
```

### Log Messages to Watch For

- `"evcc is online"` - evcc status detection working
- `"Loadpoint evcc/loadpoints/1/charging is charging"` - charging detection
- `"evcc is charging, set block"` - battery blocking activated
- `"Enabling battery threshold management"` - buffer SOC feature active
- `"New battery_halt value: 50"` - buffer SOC updated
- `"evcc has not confirmed ... for ... s, ignoring its last value"` - no update from evcc for 10 minutes, see [When evcc Stops Sending Updates](#when-evcc-stops-sending-updates)

## Integration with Home Assistant

When using both batcontrol and evcc with Home Assistant:

1. Use the same MQTT broker for all three systems
1. Configure evcc auto-discovery: `homeassistant` topic
1. Configure batcontrol MQTT auto-discovery for the same topic
1. Both systems will create entities in Home Assistant automatically

## Security Considerations

- Use authentication for production MQTT brokers
- Use TLS encryption (`tls: true` with a valid `cafile`) when the MQTT broker is not on a fully trusted local network
- Ensure MQTT user has appropriate topic permissions
- Keep MQTT credentials secure and unique
