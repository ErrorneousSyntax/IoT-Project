"""One MQTT connection, owned by paho's network thread."""
import logging
import os
import paho.mqtt.client as mqtt


def start_subscriber(database, status, host="localhost", port=1883):
    password = os.environ.get("MQTT_SERVER_PASS")
    if not password:
        raise RuntimeError("Set MQTT_SERVER_PASS before starting the server")
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="modip-python-server", clean_session=True)
    client.username_pw_set("server", password)
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    def connected(client, userdata, flags, reason, properties):
        status.update(connected=not reason.is_failure, subscribed=False, reason=str(reason))
        if not reason.is_failure:
            client.subscribe("motors/+/health", qos=1)
        logging.info("MQTT connection: %s", reason)

    def subscribed(client, userdata, mid, reasons, properties):
        status["subscribed"] = bool(reasons) and all(not r.is_failure for r in reasons)

    def disconnected(client, userdata, flags, reason, properties):
        status.update(connected=False, subscribed=False, reason=str(reason))

    def received(client, userdata, message):
        try:
            database.ingest(message.topic, message.payload, qos=message.qos, retained=message.retain)
        except Exception:
            status["storage_error"] = True
            logging.exception("Failed to store message; see SQLite status")

    client.on_connect = connected
    client.on_subscribe = subscribed
    client.on_disconnect = disconnected
    client.on_message = received
    client.connect_async(host, port, keepalive=60)
    client.loop_start()
    return client
