"""Constants for the Ride the API integration.

Nessun nome di brand qui: le capability sono quelle che il catalogo dichiara, e un connettore
aggiunto domani non richiede di toccare questo file.
"""

from __future__ import annotations

DOMAIN = "ride_the_api"
DEFAULT_NAME = "Ride the API"
DEFAULT_SCAN_INTERVAL = 30

CONF_BASE_URL = "base_url"
CONF_API_KEY = "api_key"

# Il servizio che manda un comando qualunque: l'ultima risorsa per un dispositivo le cui
# capability il hub conosce ma per cui non esiste ancora una piattaforma dedicata.
SERVICE_SEND_COMMAND = "send_command"
ATTR_DEVICE_ID = "device_id"
ATTR_COMMAND = "command"
ATTR_PARAMS = "params"

# Capability dichiarate dal catalogo (core/device_catalog.py) e cosa abilitano qui.
CAP_BATTERY = "battery_monitoring"
CAP_CLEANING = "cleaning_control"
CAP_FAN_SPEED = "fan_speed_control"
CAP_MODE = "mode_control"
CAP_TEMPERATURE = "temperature_control"
CAP_INDOOR_TEMP = "indoor_temp_sensor"
CAP_SWING = "swing_control"
CAP_POWER = "power_control"
