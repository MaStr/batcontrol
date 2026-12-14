#!/bin/sh
set -e

CONFIG_FILE="/app/config/evcc_optimizer.yaml"
TEMPLATE_FILE="/app/config_template/evcc_optimizer_dummy.yaml"

# Check if the config file is available
if test ! -f "$CONFIG_FILE" ; then
  echo "Config file not found: $CONFIG_FILE"
  echo "Copying the template for first startup..."
  cp "$TEMPLATE_FILE" "$CONFIG_FILE"
  echo "NOTE: Template copied. Every key in it is commented out, so the"
  echo "      optimizer runs on its defaults (port 7050, time zone Europe/Berlin)."
  echo "      Edit $CONFIG_FILE to change settings and restart the container."
  echo "      If you also run batcontrol for the same battery, copy the"
  echo "      battery_control, battery_control_expert and peak_shaving values"
  echo "      from batcontrol_config.yaml, otherwise evcc shows a plan that"
  echo "      batcontrol does not follow."
  echo ""
  echo "       You can download the latest sample config from:"
  if [ "snapshot" = "$BATCONTROL_VERSION" ]; then
     echo "        https://raw.githubusercontent.com/MaStr/batcontrol/${BATCONTROL_GIT_SHA}/config/evcc_optimizer_dummy.yaml"
  else
     echo "        https://raw.githubusercontent.com/MaStr/batcontrol/refs/tags/${BATCONTROL_VERSION}/config/evcc_optimizer_dummy.yaml"
  fi
  echo ""
fi

# Print BATCONTROL_VERSION and BATCONTROL_GIT_SHA
echo "BATCONTROL_VERSION: $BATCONTROL_VERSION"
echo "BATCONTROL_GIT_SHA: $BATCONTROL_GIT_SHA"

# Output the timezone
echo "Current local time is: $(date)"
echo "Configured timezone (env var TZ) is: $TZ"

# Start the evcc optimizer API (exec: signals reach python directly)
exec python -m batcontrol.evopt --config "$CONFIG_FILE" "$@"
