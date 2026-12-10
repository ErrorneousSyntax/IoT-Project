# MODIP: MOtor DIagnosis Project

A low-cost IoT system that monitors the health of brushed DC motors.
An ESP32 records vibration (MPU6050) and current (ACS712), compares the motor against
its own healthy baseline, and sends only the verdict over MQTT to a server and web dashboard.

DESE71003 Sensing and IoT coursework, Coe Ishikawa, Imperial College London.

## How it works

```
Motor -> MPU6050 + ACS712 -> ESP32 (score on device) -> MQTT -> Mosquitto -> server.py -> SQLite -> dashboard
```

Every 60 s the ESP32 records 12 s at 1 kHz, splits it into five 2 s windows, finds the
motor speed from the 6x current ripple, computes nine features, and scores them as a
Mahalanobis distance against the baseline. More than 2 of 5 windows over the limit means UNHEALTHY.

## Folders

| Folder | What is in it |
|---|---|
| `src/` | ESP32 firmware. `main.cpp` streams raw samples over USB (for recording). `health.cpp` is the live monitor (score and publish). |
| `include/` | `health_math.h`: the scoring maths on the ESP32. `model.h`: the baseline, generated from Python. |
| `analysis/core/` | Record a baseline, fit it, export it to the ESP32, plot feature changes. |
| `analysis/experiments/` | Report analyses: speed validation, sensor ablation (Table 3), filter prediction. |
| `server_simple/` | MQTT server, SQLite storage, web dashboard, network evaluation and its figures. |
| `tests/` | Checks that the ESP32 scoring matches the Python reference exactly. |
| `data/` | All recordings: M02 to M04 runs, baselines (`models/`), M04 logs and plots. |

`PIPELINE.md` explains each step in more detail.

## Run it

Needs PlatformIO, Python 3 and Mosquitto. Wi-Fi and MQTT logins go in `include/secrets.h` (not in the repo).

```bash
pip install -r requirements.txt

# 1. Record a healthy baseline (ESP32 on USB)
pio run -e radio_on -t upload
python analysis/core/record_baseline.py --motor M04

# 2. Fit the baseline and build it into the firmware
python analysis/core/health_index.py fit --motor M04
python analysis/core/export_model.py --model data/models/M04_baseline.json
pio run -e health -t upload

# 3. Start the server (Mosquitto running), then open http://127.0.0.1:8000
bash server_simple/start.sh --db data/M04_demo.sqlite3
```

## Where the report results come from

| Result | Script |
|---|---|
| Speed from current ripple, 1.08 rpm mean error | `analysis/experiments/validate_speed.py` |
| Table 3, sensor and distance comparison | `analysis/experiments/ablation.py` |
| Anti-alias filter and 6x prediction | `analysis/experiments/design_prediction.py` |
| M04 baseline and threshold 4.43 | `analysis/core/health_index.py fit --motor M04` |
| Network delay, delivery, data size (Table 4, Figs 7 and 8) | `server_simple/network_eval.py` |
| ESP32 scoring matches Python | `python -m unittest discover -s tests` |
