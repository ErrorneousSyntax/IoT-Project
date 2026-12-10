# MODIP

Built on PlatformIO

Motor health monitoring. Start with [PIPELINE.md](PIPELINE.md).

## Bench dashboard

Displays live acceleration, current-sensor readings, RPM and FFT spectra from the ESP32.

## Run

```bash
.venv/bin/python analysis/experiments/dashboard.py --port /dev/cu.usbserial-0001 --baud 921600
```

## Record for 10 seconds

```bash
.venv/bin/python analysis/experiments/dashboard.py --port /dev/cu.usbserial-0001 --baud 921600 --record data/run01.csv --duration 10
```

Use a new filename for each recording. Recording stops automatically; close the dashboard afterwards.

## CSV Fields

- `time_us`: timestamp in microseconds.
- `ax, ay, az`: acceleration in nominal g.
- `gx, gy, gz`: angular velocity in degrees/second.
- `adc_raw`: current-sensor ADC counts, not amperes.
- `rpm`: motor speed in revolutions per minute.

## Dashboard Corrections

- Acceleration: X `0`, Y `+0.05`, Z `+0.125` g.
- Current sensor: subtract `1323.89` ADC counts.

Corrections affect the dashboard only. CSV files preserve original transmitted readings.
