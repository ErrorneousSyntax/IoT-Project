"""Record alternating ESP32 radio probes and compare them with the M02 baseline."""

import argparse
import csv
import json
from pathlib import Path
import shutil
import subprocess
import time

import numpy as np
import pandas as pd

if __package__:
    from . import health_index as health
else:
    import health_index as health


ROOT = health.DATA.parent
BAUD = 921600
MAX_DEVICE_TIMESTAMP = (1 << 32) - 1  # ESP32 micros() is an unsigned 32-bit counter.
HEADER = (*health.RAW_COLUMNS, "rpm")
VOLTAGES = ("motor_off", "1V")
RADIOS = ("off", "on")
MIN_WINDOWS = 3
METRICS = ("noise_floor_db", "current_rms_counts", "mahalanobis")
DEFAULT_PAIRS = 1


def capture(port, duration, radio, path):
    """Write a timed, numeric serial capture after the firmware is ready."""
    import serial

    # Leave the ESP32 running after upload. The modem control lines on many
    # ESP32 dev boards are wired to reset and boot mode.
    stream = serial.Serial(baudrate=BAUD, timeout=0.25, exclusive=True)
    stream.port = port
    stream.dtr = False
    stream.rts = False
    with stream:
        stream.reset_input_buffer()
        # The ESP32 streams continuously, so opening the port can land mid-line.
        at_line_start = False
        ready_by = time.monotonic() + 75
        deadline = None
        published = False
        active_during_capture = False
        last_timestamp = None
        samples = 0
        if radio == "on":
            print("Waiting up to 75 seconds for a successful MQTT test publish.", flush=True)
        with path.open("x", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(HEADER)
            while time.monotonic() < (deadline if deadline is not None else ready_by):
                line = stream.read_until(b"\n", size=256)
                if radio == "on" and deadline is None:
                    for marker in (b"Wi-Fi connection timed out.", b"MQTT: failed, state="):
                        if marker in line:
                            print(line[line.index(marker):].decode(errors="replace").strip(),
                                  flush=True)
                if b"MQTT: test sent" in line:
                    if radio == "off":
                        raise ValueError("radio-off firmware unexpectedly reported an MQTT publish")
                    published = True
                    active_during_capture |= deadline is not None
                if radio == "on" and not published:
                    continue
                complete = line.endswith(b"\n")
                usable = at_line_start and complete
                if line:
                    at_line_start = complete
                if not usable:
                    continue
                fields = line.strip().split(b",")
                if len(fields) != len(HEADER):
                    continue  # Ignore boot diagnostics and malformed or interleaved lines.
                try:
                    timestamp = int(fields[0])
                    values = [float(field) for field in fields[1:]]
                except ValueError:
                    continue
                # Corruption can concatenate timestamp digits into a valid Python
                # int. Reject it before it can poison the monotonicity check.
                if not 0 <= timestamp <= MAX_DEVICE_TIMESTAMP or not np.isfinite(values).all():
                    continue
                if last_timestamp is not None and timestamp <= last_timestamp:
                    raise ValueError(f"{path.name}: device timestamp moved backwards "
                                     f"({last_timestamp} → {timestamp} µs)")
                last_timestamp = timestamp
                if deadline is None:
                    deadline = time.monotonic() + duration
                    print(f"Recording for {duration:g} seconds.", flush=True)
                writer.writerow([timestamp, *values])
                samples += 1
    if radio == "on" and not published:
        raise ValueError(f"{path.name}: no successful MQTT publish in 75 seconds. "
                         "Check the ESP32 Wi-Fi and MQTT broker connection.")
    if not samples:
        raise ValueError(f"{path.name}: no valid serial samples")
    if radio == "on" and not active_during_capture:
        raise ValueError(f"{path.name}: no successful MQTT publish during capture")
    print(f"Saved {samples} samples to {path}")


def run_probes(output, port, pairs, duration, pio):
    """Flash the matching build and record both motor conditions in each radio block."""
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError(f"{output} already contains files. Choose an empty probe directory.")
    # Reverse radio order every pair, so drift does not always favor the same build.
    # Adjacent pairs share one radio block at the boundary and need no reflash there.
    flashed = None
    for pair in range(1, pairs + 1):
        order = RADIOS if pair % 2 else RADIOS[::-1]
        for radio in order:
            if flashed != radio:
                input(f"Pair {pair}: switch the motor OFF, then press Enter to upload radio_{radio}. ")
                subprocess.run([pio, "run", "-e", f"radio_{radio}", "-t", "upload",
                                "--upload-port", port], cwd=ROOT, check=True)
                flashed = radio
            for condition in VOLTAGES:
                setting = "OFF" if condition == "motor_off" else "1.0 V"
                input(f"Pair {pair}, radio {radio}: set the motor to {setting} and press Enter to record. ")
                stem = f"pair_{pair:02d}_{condition}_{radio}"
                # Publish the filename used by report only after acquisition checks pass.
                partial = output / f"{stem}.partial"
                capture(port, duration, radio, partial)
                partial.rename(output / f"{stem}.csv")
    input("Switch the motor OFF, then press Enter to finish. ")


def noise_floor(window, rpm, search_band):
    """Return median current PSD in dB re 1 ADC count²/Hz, excluding the spinning 6X line."""
    _, frequencies, power = health.window_spectra(window)
    low, high = search_band
    bins = (low <= frequencies) & (frequencies <= high)
    if rpm is not None:
        f1 = rpm / 60
        # Use the same ±0.1 order guard band as the health features.
        bins &= np.abs(frequencies - 6 * f1) > 0.1 * f1
    if not bins.any():
        raise ValueError("recording has no FFT bins in the noise-floor band")
    psd = np.median(power[bins, 1]) / (frequencies[1] - frequencies[0])
    return 10 * np.log10(max(psd, np.finfo(float).tiny))


def measure(path, condition, model):
    """Return recording medians using health_index window and baseline rules."""
    search_band = model["search_band_hz"]
    windows, indices, _ = health.read_windows(path)
    if condition == "motor_off":
        # A stationary motor has no 6X peak and cannot be scored against a spinning baseline.
        windows = windows[~health.vibration_outliers(windows)]
        rms = np.std(windows[:, :, health.RAW_COLUMNS.index("adc_raw")], axis=1)
        rpms = [None] * len(windows)
        distances = np.empty((0, 2))
    else:
        table, _ = health.extract_recording(path.stem, path, search_band)
        windows = windows[np.searchsorted(indices, table.window.to_numpy(dtype=int))]
        rms = table.current_rms
        rpms = table.rpm_est
        parameters = [np.asarray(model[key]) for key in ("mu", "sigma", "R_inv")]
        _, distances = health.distances(table, model["feature_names"], *parameters)
    if len(windows) < MIN_WINDOWS:
        raise ValueError(f"{path}: only {len(windows)} usable windows, need {MIN_WINDOWS}")
    floor = [noise_floor(window, rpm, search_band) for window, rpm in zip(windows, rpms)]
    medians = {
        "windows": len(windows), "noise_floor_db": np.median(floor),
        "current_rms_counts": np.median(rms),
        "mahalanobis": np.median(distances[:, 1]) if len(distances) else np.nan,
    }
    return medians, {"noise_floor_db": floor, "current_rms_counts": rms,
                     "distances": distances}


def normal_spread(reference):
    """Estimate normal run-to-run variation from absolute differences of recording medians."""
    values = np.asarray(reference)
    left, right = np.triu_indices(len(values), k=1)
    return np.percentile(np.abs(values[left] - values[right]), 95)


def plot_distances(output, captures, model):
    """Show per-window 1 V distances and compare each radio state's median."""
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 2, figsize=(9, 4), layout="constrained")
    for column, (ax, metric) in enumerate(zip(axes, health.METRICS)):
        for position, radio in enumerate(RADIOS):
            values = np.concatenate(captures[radio])[:, column]
            offsets = np.linspace(-0.08, 0.08, len(values))
            color = ("tab:blue", "tab:orange")[position]
            ax.scatter(position + offsets, values, color=color, alpha=0.7, label=None)
            ax.hlines(np.median(values), position - 0.18, position + 0.18,
                      colors=color, linewidth=3, label="Median" if position == 0 else None)
        ax.axhline(model["thresholds"][metric], color="0.35", linestyle="--",
                   label="M02 alarm threshold")
        ax.set(title=metric.title(), ylabel="Distance", xlim=(-0.4, 1.4),
               xticks=[0, 1], xticklabels=["Radio off", "Radio on"])
        ax.legend(loc="best")
    fig.suptitle("1.0 V health distances")
    fig.savefig(output / "radio_health_distances.png", dpi=150)
    plt.close(fig)


def report(output, pairs):
    """Summarize measured changes and check them against the radio-off spread."""
    model_path = health.DATA / "models" / "M02_baseline.json"
    model = json.loads(model_path.read_text())
    if model["motor"] != "M02" or model["probe_v"] != 1.0:
        raise ValueError(f"{model_path} must contain the M02 1.0 V model")
    run_ids = model["baseline_run_ids"]
    if len(run_ids) < 3:
        raise ValueError("need at least three M02 baseline recordings to estimate healthy spread")

    baseline = pd.DataFrame([
        measure(health.DATA / "runs" / f"{run_id}.csv", "1V", model)[0]
        for run_id in run_ids
    ])
    probe_rows = []
    stationary_off = {}
    captures = {radio: [] for radio in RADIOS}
    for pair in range(1, pairs + 1):
        for condition in VOLTAGES:
            for radio in RADIOS:
                path = output / f"pair_{pair:02d}_{condition}_{radio}.csv"
                medians, windows = measure(path, condition, model)
                probe_rows.append({"pair": pair, "condition": condition, "radio": radio, **medians})
                if condition == "1V":
                    captures[radio].append(windows["distances"])
                elif radio == "off":
                    stationary_off[pair] = windows
    probes = pd.DataFrame(probe_rows)
    labels = {
        "noise_floor_db": "Noise floor (dB re ADC count²/Hz)",
        "current_rms_counts": "Current RMS (ADC counts)",
        "mahalanobis": "Median Mahalanobis",
    }
    rows, exceeded = [], []
    for condition in VOLTAGES:
        group = probes[probes.condition == condition]
        off = group[group.radio == "off"].set_index("pair")
        on = group[group.radio == "on"].set_index("pair")
        label = "Motor off" if condition == "motor_off" else "1.0 V"
        row = {"Motor": label}
        for metric, heading in labels.items():
            row[f"{heading} off"] = off[metric].median() if off[metric].notna().any() else np.nan
            row[f"{heading} on"] = on[metric].median() if on[metric].notna().any() else np.nan
            if condition == "motor_off" and metric == "mahalanobis":
                continue
            # Use historical recording medians at 1 V. With one stationary
            # recording, its radio-off windows give a within-capture reference.
            if condition == "1V":
                spread = normal_spread(baseline[metric])
            else:
                spread = normal_spread(off[metric] if pairs > 1 else stationary_off[1][metric])
            row[f"{heading} spread"] = spread
            if ((on[metric] - off[metric]).abs() > spread).any():
                exceeded.append(f"{label} {heading}")
        rows.append(row)

    summary = pd.DataFrame(rows)
    if exceeded:
        verdict = f"Outside radio-off spread ({', '.join(exceeded)}). Capture with radio off and send afterwards."
    else:
        verdict = "Within radio-off spread. Publish while sampling under the tested MQTT workload."
    probes.to_csv(output / "probe_metrics.csv", index=False)
    summary.to_csv(output / "radio_comparison.csv", index=False)
    plot_distances(output, captures, model)
    (output / "radio_verdict.txt").write_text(verdict + "\n")
    columns = ["Motor", *[f"{heading} {radio}" for heading in labels.values() for radio in RADIOS]]
    print(summary[columns].to_string(index=False, na_rep="N/A", float_format=lambda number: f"{number:.3f}"))
    print(verdict)


def main():
    """Run interactive acquisition and analysis, or regenerate a report from saved probes."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    record_parser = commands.add_parser("record", help="upload builds, capture probes, and report")
    record_parser.add_argument("--port", required=True)
    record_parser.add_argument("--duration", type=float, default=10, help="seconds per probe (default: 10)")
    record_parser.add_argument("--pio", default=shutil.which("pio") or
                               str(Path.home() / ".platformio/penv/bin/pio"))
    report_parser = commands.add_parser("report", help="analyze a previously recorded directory")
    for command in (record_parser, report_parser):
        command.add_argument("--output", type=Path, required=True, help="probe directory")
        command.add_argument("--pairs", type=int, default=DEFAULT_PAIRS,
                             help="matched pairs per motor condition (default: 1)")
    args = parser.parse_args()
    if args.pairs < 1:
        parser.error("--pairs must be at least 1")
    try:
        if args.command == "record":
            if not np.isfinite(args.duration) or args.duration < 10:
                parser.error("--duration must be at least 10 seconds")
            run_probes(args.output, args.port, args.pairs, args.duration, args.pio)
        report(args.output, args.pairs)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
