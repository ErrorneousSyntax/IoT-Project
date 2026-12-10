# MODIP pipeline

MODIP detects when a motor deviates from its own healthy baseline. It does not name the fault. The ESP32 makes every decision; the Mac stores and displays the results.

## Data flow

```
BASELINE (once per motor)
sensors > src/main.cpp > USB > record_baseline.py > data/runs/*.csv
        > health_index.py fit > data/models/M04_baseline.json
        > export_model.py > include/model.h > built into the live firmware

LIVE (every 60 s, or on a "check" command)
sensors > src/health.cpp + health_math.h > MQTT motors/M04/health > Mosquitto
        > server_simple/server.py (MQTT in, SQLite, REST) > dashboard.js (browser)
```

## How one check is scored

1. Record 12 s of vibration (az) and current at 1 kHz. Skip the first 2 s, then split the rest into five 2 s windows.
2. Drop windows with timing gaps or knocks (vibration above twice the median).
3. Take the spectrum with a Hann window. The current ripple peak between 350 and 495 Hz is 6 times motor speed.
4. Drop windows with no clear peak, or a speed more than 3% from the median.
5. Compute up to 10 features: vibration energy at 1X to 6X, vibration RMS, current energy at 6X and 12X, current RMS. Bands above 480 Hz are unavailable, so 12X is never used at this speed and 6X is lost above 4800 rpm.
6. Convert each feature to a z-score against the baseline, then combine them into one Mahalanobis distance per window.
7. UNHEALTHY if the median distance, or more than half the windows, exceeds the limit. The limit is the 95th percentile of healthy distances, each scored by a model that had not seen that recording.

## Files

| File | Job |
|---|---|
| `src/main.cpp` | Recording firmware: raw samples over USB |
| `src/health.cpp` | Live firmware: capture, score, publish |
| `include/health_math.h`, `include/model.h` | Scoring maths, and the baseline it uses (generated) |
| `analysis/core/record_baseline.py` | Record the healthy runs |
| `analysis/core/health_index.py` | Fit a baseline, or score recordings |
| `analysis/core/export_model.py` | Turn the baseline into `model.h` |
| `server_simple/server.py` | MQTT in, SQLite storage, REST out |
| `server_simple/static/` | Web dashboard |
| `server_simple/network_eval.py` | Network figures and tables from the M04 databases |
| `analysis/experiments/design_prediction.py` | Anti-alias filter and 6X prediction against measurement |
| `analysis/core/plot_zscores.py` | Plot which features shifted |
| `analysis/experiments/validate_speed.py` | Check ripple speed against the encoder (M02) |
| `analysis/experiments/ablation.py` | Compare sensors, distances and shrinkage (M02, M03) |
| `analysis/experiments/walkthrough.py` | Study aid: one window, step by step |
| `analysis/experiments/dashboard.py` | Live serial plots for bench checks |
| `archive/one_off/` | Unused files, under their original paths |

## Run it

From the project folder, with Mosquitto running and the serial monitor closed.

```bash
# 1. Record the baseline
~/.platformio/penv/bin/pio run -e radio_on -t upload
.venv/bin/python analysis/core/record_baseline.py --motor M04

# 2. Fit it and put it on the ESP32 (without --model, export_model.py uses M02)
.venv/bin/python analysis/core/health_index.py fit --motor M04
.venv/bin/python analysis/core/export_model.py --model data/models/M04_baseline.json
~/.platformio/penv/bin/pio run -e health -t upload

# 3. Start the server, then open http://127.0.0.1:8000
bash server_simple/start.sh

# 4. Report figures
.venv/bin/python analysis/core/plot_zscores.py --motor M02 --cycle 1
.venv/bin/python server_simple/network_eval.py
.venv/bin/python analysis/experiments/design_prediction.py
.venv/bin/python analysis/experiments/validate_speed.py
.venv/bin/python analysis/experiments/ablation.py

# 5. Tests
.venv/bin/python -m unittest discover -s tests
```
