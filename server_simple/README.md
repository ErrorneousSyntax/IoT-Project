# server_simple: MODIP server

`server.py` receives the ESP32 health reports over MQTT, stores them in SQLite and serves
the web dashboard. It is one file of about 400 lines in three parts: MQTT in, database,
REST out. The recorded M04 databases are in `data/`.

## Run

Start Mosquitto first, then from the project folder:

```bash
bash server_simple/start.sh                                    # live, stores to data/messages.sqlite3
bash server_simple/start.sh --db data/M04_demo.sqlite3         # M04 from the new baseline onwards
bash server_simple/start.sh --no-mqtt                          # dashboard only, no broker
```

Open http://127.0.0.1:8000. `start.sh` asks for the server's MQTT password unless
`MQTT_SERVER_PASS` is set. The ESP32 runs `src/health.cpp` (`pio run -e health -t upload`).

## Data

| File | Contents |
|---|---|
| `messages.sqlite3` | Run-in (7 to 8 Dec, earlier baseline) and live checks |
| `M04_new_baseline.sqlite3` | First run after the 8 Dec baseline |
| `M04_restart.sqlite3`, `M04_restart_wed.sqlite3` | Runs after the 8 and 9 Dec restarts |
| `M04_demo.sqlite3` | All checks from the 8 Dec baseline onwards, in one file |

## Network evaluation

`network_eval.py` reads these databases and `data/M04_mqtt.log`, and writes the figures and
`results.md` to `evaluation/`.
