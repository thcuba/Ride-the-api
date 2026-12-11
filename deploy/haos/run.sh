#!/usr/bin/with-contenv bashio
set -e

LOG_LEVEL=$(bashio::config 'log_level')
PROXY_PORT=$(bashio::config 'proxy_port')
DNS_ENABLED=$(bashio::config 'dns_enabled')
MQTT_DISCOVERY=$(bashio::config 'mqtt_discovery')
MQTT_HOST=$(bashio::config 'mqtt_host')
MQTT_PORT=$(bashio::config 'mqtt_port')
MQTT_USERNAME=$(bashio::config 'mqtt_username')
MQTT_PASSWORD=$(bashio::config 'mqtt_password')
DISCOVERY_PREFIX=$(bashio::config 'discovery_prefix')
QUIET_HOURS=$(bashio::config 'quiet_hours')
INHIBIT_TOPIC=$(bashio::config 'inhibit_topic')

export RIDE_LOG_LEVEL="${LOG_LEVEL}"
export RIDE_PROXY_PORT="${PROXY_PORT}"
export RIDE_DNS_ENABLED="${DNS_ENABLED}"
export RIDE_MQTT_DISCOVERY="${MQTT_DISCOVERY}"
export RIDE_MQTT_HOST="${MQTT_HOST}"
export RIDE_MQTT_PORT="${MQTT_PORT}"
export RIDE_MQTT_USERNAME="${MQTT_USERNAME}"
export RIDE_MQTT_PASSWORD="${MQTT_PASSWORD}"
export RIDE_DISCOVERY_PREFIX="${DISCOVERY_PREFIX}"
export RIDE_QUIET_HOURS="${QUIET_HOURS}"
export RIDE_INHIBIT_TOPIC="${INHIBIT_TOPIC}"

bashio::log.info "Applying add-on options to config/config.yaml"

# Ride-the-API reads config/config.yaml and nothing else: exporting RIDE_* variables
# would be a no-op, so the options are merged into the file instead.
python3 - <<'PY'
import os
import pathlib

import yaml

path = pathlib.Path("config/config.yaml")
data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

data.setdefault("proxy", {})["port"] = int(os.environ.get("RIDE_PROXY_PORT", "8911"))
data.setdefault("dns", {})["enabled"] = os.environ.get("RIDE_DNS_ENABLED") == "true"
data.setdefault("observability", {}).setdefault("logging", {})["level"] = (
    os.environ.get("RIDE_LOG_LEVEL", "info").upper()
)

ha = data.setdefault("homeassistant", {})
ha["enabled"] = os.environ.get("RIDE_MQTT_DISCOVERY") == "true"
ha["host"] = os.environ.get("RIDE_MQTT_HOST", "")
ha["port"] = int(os.environ.get("RIDE_MQTT_PORT", "1883"))
ha["username"] = os.environ.get("RIDE_MQTT_USERNAME") or None
ha["password"] = os.environ.get("RIDE_MQTT_PASSWORD") or None
ha["discovery_prefix"] = os.environ.get("RIDE_DISCOVERY_PREFIX", "homeassistant")
ha["quiet_hours"] = os.environ.get("RIDE_QUIET_HOURS") or None
ha["inhibit_topic"] = os.environ.get("RIDE_INHIBIT_TOPIC") or None

path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
PY

# The preflight answers "what is broken right now" before anything is exposed to Home Assistant.
# It never blocks the boot: a device that works is worth more than a device that is refused
# because a certificate is about to expire. The verdict goes to the add-on log, where a person
# will actually see it.
bashio::log.info "Running preflight"
if python3 -m core.preflight > /tmp/preflight.json 2>/tmp/preflight.err; then
  bashio::log.info "Preflight: no failures"
else
  bashio::log.warning "Preflight reported failures:"
  cat /tmp/preflight.json || true
  cat /tmp/preflight.err || true
fi

bashio::log.info "Starting Ride-the-API on port ${PROXY_PORT}"

exec python3 -m core.server
