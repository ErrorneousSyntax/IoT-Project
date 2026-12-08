#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
if [ -z "${MQTT_SERVER_PASS:-}" ] && [[ " $* " != *" --no-mqtt "* ]]; then
    read -r -s -p 'MQTT password for user server: ' MQTT_SERVER_PASS
    printf '\n'
    export MQTT_SERVER_PASS
fi
if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
fi
if ! .venv/bin/python -c 'import fastapi, uvicorn, paho.mqtt.client' >/dev/null 2>&1; then
    .venv/bin/python -m pip install -r requirements.txt
fi
exec .venv/bin/python main.py "$@"
