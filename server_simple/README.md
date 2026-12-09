# server_simple: the MODIP server in one file

`server.py` does everything the original `server/` folder does for the dashboard, in one
file of about 400 lines. The original needed three files and about 870 lines. The dashboard
looks the same, the alerts and network statistics are the same, and it opens the same
database files. Your M04 data is copied into `data/`.

Read `GUIDE.html` first: it explains the networking from zero, then walks through `server.py`.

## Run

```bash
bash server_simple/start.sh                                         # your 985-report M04 log
bash server_simple/start.sh --db data/M04_restart_wed.sqlite3       # another M04 run
bash server_simple/start.sh --no-mqtt                               # dashboard only, no broker
```

Open http://127.0.0.1:8000. Run only one server (original, new or simple) at a time,
because they all use the same MQTT client name.

The ESP32 firmware is unchanged: keep using `src/health.cpp` (`pio run -e health -t upload`).

## What was left out, compared with server/

| Removed | Effect |
|---|---|
| `/history` and `/status` routes | Not used by the dashboard |
| Config file checks | A typo in `config.json` shows up as an error when you start the server |
| Rejecting a late packet from before an ESP32 restart | Such a packet could briefly show as "latest". It never happened in your data |
| A few rare validation rules (threshold exactly 0, odd motor names) | Such messages are stored as normal instead of as errors |

## How it was checked

All 1,134 messages in your four M04 databases were replayed through the original server
and through `server.py`. The stored rows, the motor state and every dashboard request
(`/motors`, `recent`, `stats`, `diagnostics`, `latest`, `/export.csv`) were identical.
The dashboard was rendered from both in a browser on 30 page states, with no differences.
A test with a real Mosquitto broker received, stored and counted messages correctly.
