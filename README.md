# MODIP motor monitoring

ESP32 with an MPU6050 on the printed split clamp and ACS712 on GPIO 34.
The dashboard displays acceleration XYZ (g), acceleration XYZ FFTs, current
(raw ADC counts), current FFT, and motor RPM in a single Matplotlib window.

## Install and run

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
pio run -e combined -t upload --upload-port /dev/cu.usbserial-0001
python analysis/dashboard.py --port /dev/cu.usbserial-0001
```

Use your serial port (`COM3` on Windows, for example). Close any serial monitor
before starting. Combined firmware and the dashboard default to **921600 baud**.
To record while watching, choose a new file path:

```sh
python analysis/dashboard.py --port /dev/cu.usbserial-0001 --record data/runs/healthy-3V-run01.csv
```

Recording includes both sensors and gyro fields, with original ESP32 `time_us`
timestamps. Files are created exclusively, flushed every second, and closed on
window close or Ctrl-C. Existing files are never overwritten. The acquisition
thread drains serial independently of plot rendering. A bounded display queue
reports overflow; recording occurs before queuing. Disk errors or disconnects
stop acquisition and appear in the window. Malformed lines are counted.

Options: `--baud`, `--window` (seconds, default 2), `--max-freq` (Hz, default 500).
Replay a recorded CSV through the same four plots:

```sh
python analysis/dashboard.py --input data/runs/healthy-3V-run01.csv --time-unit us
```

Replay advances at approximately 1000 rows/s; it does not reproduce wall-clock
timing. It uses recorded timestamps for plots and frequency analysis. IMU-only
and current-only streams/CSVs are supported; absent sensors are marked.

## Firmware

```sh
pio run -e esp32doit-devkit-v1 -e imu -e combined
```

The default environment remains current-only at **115200 baud**. Use dashboard
`--baud 115200` with that build. `imu` and `combined` use **921600 baud**.
MPU6050: address `0x68`, SDA 21, SCL 22, 400 kHz I²C, ±2 g,
±250 degrees/s gyro, 184 Hz accelerometer bandwidth, 1 kHz target output.
The combined CSV schema is:

```text
time_us,ax,ay,az,gx,gy,gz,adc_raw,rpm
```

Acceleration is g, gyro is degrees/s, current is uncalibrated 12-bit ADC counts.
Read failures omit a row. Missed intervals are skipped rather than sent as a
burst. The timestamp precedes sequential IMU/ADC reads; these are not simultaneous
hardware-triggered samples. `micros()` rollover is unwrapped by the dashboard;
other backwards/duplicate timestamps clear the displayed window.

## Optical tachometer

Connect module **VCC** to ESP32 **3V3**, **GND** to ESP32 **GND**, and **OUT**
to **GPIO 27**. If powering the module at 5 V, level-shift OUT to 3.3 V before
connecting it to GPIO 27.

Secure the encoder disk to the shaft you want to measure and center its slotted
track in the sensor gap so it rotates freely. The firmware counts one rising
edge per slot and updates RPM every 0.5 seconds. Set `RPM_PULSES_PER_REV` in the
`combined` build to your disk's slot count before uploading. The default is 20.

## Frequency validity and rig checks

No fixed 1 kHz rate is assumed. Each displayed window estimates rate from ESP32
timestamps. FFTs remove DC/gravity, interpolate small timing jitter onto a uniform
grid, apply a Hann window, and show a one-sided amplitude spectrum. A gap greater
than 1.5 median intervals or timing deviation above 20% of the median withholds
the FFT until that window passes. Fewer than 32 samples also withholds it.
The FFT title reports achieved rate and bin spacing. Clipping warnings indicate
acceleration near ±2 g or ADC near its rails. No-fresh-data warnings clear FFTs.
Gap detection indicates possible loss; without sequence numbers it cannot prove
whether a sample was dropped or the device sampled slowly. A steady slower stream
will report its lower rate. Interpret peaks only below Nyquist and within sensor
bandwidth (acceleration is filtered at 184 Hz).

115200 baud provides roughly 11,520 bytes/s with 8N1 framing; even current-only
1 kHz CSV can exceed that. Combined streaming requires the faster baud and must
still be measured on the rig. Verify achieved rate, gaps, and clipping with the
motor off and running. No firmware has been flashed by this change.

The preserved `data/imu_data.csv` has a `time_ms` header and 20-unit increments.
Its only repository history is the initial commit. The old collector wrote that
header but copied timestamps without conversion, while the old IMU firmware
printed microseconds. Neither the label nor the increments establish provenance.
Do not use it as a frequency reference until the acquisition units are confirmed.
Replay requires an explicit `--time-unit ms` or `us` to make this choice visible;
the file itself is unchanged.

## Healthy baseline and demo

Planned supply setting: **3 V, 1 A current limit**; sensor variant: **ACS712 5 A**.
The limit is not a measured motor current or load, and voltage does not establish
RPM. Record a motor-off trace and several healthy runs at repeatable RPM/load.
Keep a run log next to each CSV: RPM, mechanical load, supply voltage/current
limit, measured supply current, mounting, duration, and healthy/abnormal label.
Identify a safe abnormal condition before collecting an abnormal run.

This dashboard flags acquisition-quality problems; motor anomaly classification
requires those baseline recordings. Next compare explainable features such as
DC-removed vibration RMS, vibration near RPM/60, and mean/RMS current at matching
operating conditions. Validate thresholds on separate healthy and abnormal runs
and report false alerts. Current remains raw: converting to amps requires zero
calibration, ADC/voltage scaling, and verification of the sensor interface.

## Checks

```sh
python -m unittest discover -s tests
```
