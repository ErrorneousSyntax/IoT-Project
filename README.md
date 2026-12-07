# MODIP Dashboard

Displays live acceleration, current-sensor readings, RPM and FFT spectra from the ESP32.

## Run

```bash
.venv/bin/python analysis/dashboard.py --port /dev/cu.usbserial-0001 --baud 921600
```

## Record for 10 seconds

```bash
.venv/bin/python analysis/dashboard.py --port /dev/cu.usbserial-0001 --baud 921600 --record data/run01.csv --duration 10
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

## Compare radio-on and radio-off probes

Set `ENABLE_RADIO=0` to compile out Wi-Fi and MQTT. The default is `1`.
The `radio_off` and `radio_on` PlatformIO environments both use the
`combined` sensor and serial settings. The radio-on build uses the existing
Wi-Fi and MQTT credentials.

Close the serial dashboard, connect the M02 test rig, and use the same
sensor mounting and electrical setup as its cycle 0 baseline. The script
uploads firmware to the selected ESP32 and prompts you to switch the motor
off or set it to 1.0 V. Keep the rest of the setup fixed.

```bash
.venv/bin/python analysis/probe_radio.py record --port /dev/cu.usbserial-0001 \
  --output data/radio_probe_m02
```

The output directory must be new or empty. If an upload fails because the
serial port is busy, close the dashboard or serial monitor before retrying.
The directory receives the raw captures, per-recording
metrics, and `radio_comparison.csv`. Radio-on captures require an MQTT test
publish before and during recording. Use `probe_radio.py report --output
data/radio_probe_m02` to reanalyze the saved CSVs. Supply the same `--pairs`
value if you changed the default of five.

The report compares the median paired radio-on minus radio-off change with
the 95th percentile of absolute differences between reference recordings.
At 1.0 V it uses the M02 cycle 0 recordings and saved model. For the stationary
motor it compares noise floor and RMS against repeated stationary radio-off
probes. The experiment measures the combined Wi-Fi and MQTT workload.
