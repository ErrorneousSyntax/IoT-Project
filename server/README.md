# MODIP Python server

This is a small local Python/FastAPI server, not a native Mac app. It receives device verdicts; it never computes distance, fits a model, or changes a verdict.

## Start — one command from your PlatformIO project root

```bash
bash server/start.sh
```

The first run creates `server/.venv` and installs dependencies. If `MQTT_SERVER_PASS` is not set, the launcher asks for it without echoing and exports it for the server process. Alternatively set that environment variable yourself first. No credentials are written to disk. MQTT username is **server**, host **localhost**, port **1883**. Keep Mosquitto running, and ensure the `server` broker account has subscribe/read access to `motors/+/health`.

Open **http://127.0.0.1:8000**. Only loopback is bound. Stop with Control-C. Reconnects are automatic. Use one server process: duplicate clients with the same MQTT client ID will disconnect each other. The dashboard is entirely offline-capable after dependencies are installed: no CDN, fonts or external chart scripts.

After applying the MQTT payload change, close the serial monitor and build/upload the health environment yourself:

```bash
~/.platformio/penv/bin/pio run -e health -t upload
```

The installer never uploads firmware. Until you upload, old-format messages will be stored as invalid; they do not populate live cards.

## Files you can explain

| File | Responsibility |
|---|---|
| `messaging.py` | MQTT login, reconnect, subscribe, save callback |
| `db.py` | Validate incoming JSON, save every arrival, retrieve results and delivery statistics |
| `main.py` | FastAPI routes, startup/shutdown, localhost HTTP server |
| `config.json` | Baseline RPM and optional independent ground-truth labels |
| `static/` | Browser cards, alerts and two canvas charts; refresh every 5 s |
| `fake_messages.py` | Synthetic MQTT messages for testing without hardware |
| `tests/` | Database/API and real broker tests |

SQLite is saved at `server/data/messages.sqlite3`. The raw payload BLOB, receive time in epoch ms, payload size, topic, QoS, retain flag, validation error and parsed fields are saved for **every** arrival. Invalid JSON is saved but cannot update a health card. Duplicates and out-of-order packets are kept; they do not refresh the latest status. Retained snapshots are saved but do not masquerade as fresh reports. No automatic data deletion occurs.

## Device message

Topic: `motors/<id>/health`. Motor ID is taken from the topic.

```json
{"boot":"4e28a23e576102a7","seq":1,"sent_ms":1796670000123,"verdict":"UNHEALTHY","distance":9.3,"threshold":5.41,"rpm":4108.8,"valid_windows":5}
```

All eight keys are required. `boot` stays constant until the ESP32 restarts; `seq` increments per probe. `sent_ms` is UTC epoch milliseconds, or null before NTP sync. Missing numeric values are null. Valid verdicts: HEALTHY, UNHEALTHY, NO_SPEED, NO_DATA. Existing old-format `time`/`mahalanobis` messages are saved as invalid until the firmware payload is updated.

The provided installer changes only the health-publish function, message-support includes, and its call in `src/health.cpp`. It leaves sampling, scoring, thresholds, timing, the model and `platformio.ini` untouched. The device's 512-byte JSON buffer and 640-byte MQTT buffer accommodate the message. NTP completion is tracked via its callback; timestamp creation occurs after MQTT connect on each publish attempt. Publishing remains QoS 0 as in the original firmware.

## Baseline RPM and false flags

Edit `server/config.json`, then restart the server. M02's initial value **4593 RPM** comes from your reported C0 summary, not a fresh fit. Add another motor only with its actual baseline. A null baseline displays “not configured” and no percentage. This baseline changes only the displayed RPM percentage; it never changes the device verdict.

`ground_truth` defaults to **unknown**. For a test that you independently know is healthy, set it to **healthy** before starting that labelled test. Set **aged** or **unknown** for other data. The label is copied into each received row at ingestion; editing configuration does not relabel history. `false_alarm_count` counts unique UNHEALTHY **reports** received under a healthy label. It is null when no healthy-labelled data exists; this is not proof of zero false alarms. It does not count three-report alert episodes. A healthy test label must not be inferred from the verdict itself.

## API

| Endpoint | Result |
|---|---|
| `/motors` | Latest state, freshness, baseline RPM change and alerts for each observed/configured motor |
| `/motors/{id}/latest` | One motor's latest accepted result |
| `/motors/{id}/history?since=1796670000000` | All received rows after that **Mac receive-time epoch ms**, in receive order; default limit 1000 |
| `/motors/{id}/stats` | Median/p95 latency, sequence gaps per boot, daily payload bytes, false flags |
| `/motors/{id}/recent?limit=200` | Recent accepted reports for the charts |
| `/export.csv` | All parsed per-message fields and reception metadata; optional `?motor=M02` |
| `/status` | MQTT connection/subscription and storage-error status |

For large histories, use `limit` (max 10000), then pass `after_id=<last row id>` along with the same `since` to paginate without skipping rows sharing a timestamp. Raw BLOBs remain in SQLite rather than API/CSV responses. `/openapi.json` describes the REST schema; web docs with CDN dependencies are disabled.

## Alerts and metric definitions

- **Three UNHEALTHY:** three accepted reports with adjacent sequence numbers in the same boot. Duplicates don't advance it; a gap or reboot restarts it. A subsequent HEALTHY / NO_SPEED / NO_DATA clears the streak. One UNHEALTHY still appears on the card, but does not trigger this alert.
- **NO_SPEED:** immediate measurement alert, separate from a mechanical fault claim.
- **Silent:** more than 180 seconds without a fresh accepted report, including configured motors never seen. The last verdict stays visible but is marked stale. NO_DATA is visible on the card; it is not one of the requested alert rules.
- **Latency:** Mac receive ms minus device `sent_ms`. Null/unset or future clock values are excluded; clock errors are counted. It measures approximately publish-to-receive delay, subject to NTP errors. It does **not** measure capture-to-alert latency. Duplicate and retained arrivals are excluded from latency summaries. p95 uses linear interpolation over all stored unique valid messages.
- **Lost messages:** for each `(motor, boot)`, `max(seq) - min(seq) + 1 - unique received sequences`. Duplicates don't inflate it; late packets reduce it. No loss is inferred before the first observed sequence, across boots or after the final received report. This measures observed missing **reports**, not physical packet loss, and may include time the subscriber was offline. QoS 1 subscription cannot upgrade the ESP32's QoS 0 publish.
- **Bytes/day:** sum of actual received payload byte lengths by **UTC receive date**, including invalid, retained and duplicate messages. It excludes MQTT headers/topics, TCP/IP, Wi-Fi, retries and keepalives. Use packet capture for total wire traffic.

The broker must grant appropriate permissions. The server does not modify broker accounts or ACLs. Port 1883 remains unencrypted, matching the requested local setup; do not report TLS as implemented. Run the app locally and keep raw data private as appropriate.

## Fake-message test

In another terminal, set `MQTT_SERVER_PASS` there too, then:

```bash
server/.venv/bin/python server/fake_messages.py
```

It publishes synthetic reports under `DEMO_MOTOR`, skips sequence 5, emits three UNHEALTHY reports, then NO_SPEED. After it finishes, the motor becomes silent after three minutes. It uses user **server** by default, which needs publish permission for this test; otherwise use `--username` with an authorised test publisher and set the password environment variable to that account's password. Do not grant extra permissions to production subscribers merely to run this test. Use a separate database for synthetic data if you want clean report metrics:

```bash
bash server/start.sh --db /tmp/modip-fake.sqlite3
```

## Tests

```bash
server/.venv/bin/python -m pip install -r server/requirements-test.txt
server/.venv/bin/python -m unittest discover -s server/tests -v
```

Network tests use an isolated localhost broker on a temporary port, not your live broker. Compiler tests use host stubs to check payload formatting; they do not establish ESP32 hardware timing. The installer can be previewed with `--dry-run` and refuses unexpected firmware or an existing server folder.
