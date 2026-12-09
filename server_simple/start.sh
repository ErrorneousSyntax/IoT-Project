#!/bin/bash
# Start the simple MODIP server:  bash server_simple/start.sh   (extra options are passed on)
set -e
cd "$(dirname "$0")"
if [ -z "$MQTT_SERVER_PASS" ] && [[ " $* " != *" --no-mqtt "* ]]; then
    read -r -s -p 'MQTT password for user server: ' MQTT_SERVER_PASS; echo
    export MQTT_SERVER_PASS
fi
[ -x .venv/bin/python ] || python3 -m venv .venv                       # first run: private Python
.venv/bin/python -c 'import fastapi, uvicorn, paho' 2>/dev/null || .venv/bin/python -m pip install -r requirements.txt
exec .venv/bin/python server.py "$@"
