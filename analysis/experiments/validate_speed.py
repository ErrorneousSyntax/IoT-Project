"""Compare current-based rotation speed with the archived optocoupler readings.

Pipeline: report analysis. Supports reading speed from the 6X current ripple.
Reads data/encoder_baseline/ (motor M02, encoder disc fitted) and writes
data/plots/speed_validation_*.
"""

import argparse
from pathlib import Path
import sys

import numpy as np
import pandas as pd

# health_index.py lives in the neighbouring core folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from health_index import (
    SEARCH_BAND, estimate_rotation_hz, read_windows, speed_inliers,
    vibration_outliers, window_spectra,
)

import matplotlib.pyplot as plt

SEARCH_BANDS = {0.5: (120, 300), 1.0: SEARCH_BAND}
PROBE_VOLTAGES = {"V05": 0.5, "V10": 1.0}
COLORS = {0.5: "tab:blue", 1.0: "tab:orange"}
# The encoder counts 20 pulses/rev over 0.5 s, so readings move in 6 rpm
# steps. Differences smaller than 6 rpm are within encoder resolution.
ENCODER_RESOLUTION_RPM = 6


def collect_windows(archive, include_refit):
    """Pair the encoder speed with the ripple speed for every usable window.

    Returns a table with one row per window, and one example spectrum per voltage.
    """
    records = []
    examples = {}
    paths = sorted([*archive.glob("*.csv"), *(archive / "runs").glob("*.csv")])
    for path in paths:
        run_id = path.stem
        if run_id == "runs" or (run_id == "M02_C0_V05_R6" and not include_refit):
            continue
        try:
            windows, indices, _ = read_windows(path, include_encoder=True)
        except (OSError, ValueError) as error:
            print(f"Skipping {path}: {error}")
            continue
        encoder = windows[:, :, -1]
        if not (np.isfinite(encoder) & (encoder != 0)).any():
            continue
        voltage = next((PROBE_VOLTAGES[token] for token in run_id.split("_")
                        if token in PROBE_VOLTAGES), None)
        if voltage is None:
            print(f"Skipping {path}: no supported probe voltage in run ID")
            continue

        outliers = vibration_outliers(windows)
        candidates = []
        for index, window in zip(indices[~outliers], windows[~outliers]):
            _, frequencies, power = window_spectra(window)
            current_power = power[:, -1]
            rotation_hz = estimate_rotation_hz(frequencies, current_power, SEARCH_BANDS[voltage])
            encoder = window[:, -1]
            encoder = encoder[np.isfinite(encoder)]
            rpm_enc = encoder.mean() if np.any(encoder) else np.nan
            candidates.append((index, rpm_enc, rotation_hz, frequencies, current_power))

        clear_peaks = np.array([
            np.nan if candidate[2] is None else candidate[2] for candidate in candidates
        ], dtype=float)
        detected = np.isfinite(clear_peaks)
        # Match the health analysis median, including estimates without encoder data.
        _, inliers = speed_inliers(clear_peaks[detected])
        retained = detected.copy()
        retained[detected] = inliers
        for (index, rpm_enc, rotation_hz, frequencies, power), keep in zip(candidates, retained):
            if not np.isfinite(rpm_enc):
                continue
            rpm_est = 60 * rotation_hz if keep else np.nan
            records.append((voltage, rpm_enc, rpm_est, rotation_hz is not None))
            if keep and voltage not in examples:
                examples[voltage] = (run_id, index, rpm_enc, rotation_hz, frequencies, power)

    table = pd.DataFrame(records, columns=["probe_v", "rpm_enc", "rpm_est", "clear_peak"])
    table["error"] = table.rpm_est - table.rpm_enc
    return table, examples


def summarize(table):
    """Measure peak coverage before speed rejection and error on retained pairs."""
    groups = [(f"{voltage:.1f}", group) for voltage, group in table.groupby("probe_v")]
    rows = []
    for label, group in [*groups, ("Overall", table)]:
        error = group.error.dropna()
        absolute = error.abs()
        rows.append({
            "probe_v": label,
            "windows": len(error),
            "peak_search_windows": len(group),
            "bias_rpm": error.mean(),
            "mae_rpm": absolute.mean(),
            "sd_error_rpm": error.std(),
            "p95_abs_error_rpm": absolute.quantile(0.95),
            "max_abs_error_rpm": absolute.max(),
            "pct_within_6_rpm": 100 * (absolute <= ENCODER_RESOLUTION_RPM).mean(),
            "pct_clear_6x_peak": 100 * group.clear_peak.mean(),
        })
    return pd.DataFrame(rows)


def save_plot(fig, output, name):
    """Save and close one figure."""
    fig.savefig(output / f"speed_validation_{name}.png", dpi=150)
    plt.close(fig)


def plot_agreement(pairs, output):
    """Draw the scatter plot and the Bland-Altman plot."""
    fig, axes = plt.subplots(1, len(PROBE_VOLTAGES), figsize=(10, 5), layout="constrained")
    for voltage, ax in zip(PROBE_VOLTAGES.values(), axes):
        group = pairs[pairs.probe_v == voltage]
        ax.set(title=f"{voltage:g} V", xlabel="Encoder speed (rpm)",
               ylabel="Estimated speed (rpm)", aspect="equal")
        if group.empty:
            ax.text(0.5, 0.5, "No paired windows", transform=ax.transAxes, ha="center")
            continue
        speeds = group[["rpm_enc", "rpm_est"]].to_numpy()
        limits = (speeds.min() - 2, speeds.max() + 2)
        ax.plot(limits, limits, color="0.35", linestyle="--", label="y = x")
        ax.scatter(group.rpm_enc, group.rpm_est, color=COLORS[voltage], s=20, alpha=0.65)
        ax.set(xlim=limits, ylim=limits)
        ax.legend()
    save_plot(fig, output, "scatter")

    fig, ax = plt.subplots(figsize=(9, 5), layout="constrained")
    ax.axhspan(-ENCODER_RESOLUTION_RPM, ENCODER_RESOLUTION_RPM,
               color="0.9", label="Encoder resolution (±6 rpm)")
    for voltage, group in pairs.groupby("probe_v"):
        mean_speed = (group.rpm_est + group.rpm_enc) / 2
        ax.scatter(mean_speed, group.error, color=COLORS[voltage], s=20, alpha=0.65,
                   label=f"{voltage:g} V")
    bias, sd = pairs.error.mean(), pairs.error.std()
    ax.axhline(bias, color="0.2", label=f"Bias ({bias:+.2f} rpm)")
    if np.isfinite(sd):
        lower, upper = bias - 1.96 * sd, bias + 1.96 * sd
        ax.axhline(lower, color="0.25", linestyle="--",
                   label=f"95% agreement limits ({lower:+.2f}, {upper:+.2f} rpm)")
        ax.axhline(upper, color="0.25", linestyle="--")
    ax.set(title="Bland–Altman agreement", xlabel="Mean of estimated and encoder speeds (rpm)",
           ylabel="Estimated minus encoder speed (rpm)")
    ax.legend()
    save_plot(fig, output, "bland_altman")


def plot_examples(examples, output):
    """Draw the 6X peak for one example window per voltage."""
    fig, axes = plt.subplots(1, len(PROBE_VOLTAGES), figsize=(11, 4.5), layout="constrained")
    for voltage, ax in zip(PROBE_VOLTAGES.values(), axes):
        ax.set(title=f"{voltage:g} V", xlabel="Frequency (Hz)", ylabel="Power (ADC counts²)")
        if voltage not in examples:
            ax.text(0.5, 0.5, "No paired windows", transform=ax.transAxes, ha="center")
            continue
        run_id, index, rpm_enc, rotation_hz, frequencies, power = examples[voltage]
        peak_hz = 6 * rotation_hz
        encoder_hz = 6 * rpm_enc / 60
        low = min(peak_hz, encoder_hz) - 10
        high = max(peak_hz, encoder_hz) + 10
        visible = (frequencies >= low) & (frequencies <= high)
        ax.plot(frequencies[visible], power[visible], color=COLORS[voltage])
        ax.axvline(peak_hz, color="0.2", label=f"Detected 6X ({peak_hz:.2f} Hz)")
        ax.axvline(encoder_hz, color="tab:red", linestyle="--",
                   label=f"Encoder 6X ({encoder_hz:.2f} Hz)")
        ax.set(title=f"{voltage:g} V · {run_id}, window {index}", xlim=(low, high))
        ax.legend()
    save_plot(fig, output, "spectra")


def main():
    """Run the comparison, print the summary and save the plots."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-refit", action="store_true",
                        help="Include M02_C0_V05_R6, which failed the refit check")
    args = parser.parse_args()

    data = Path(__file__).resolve().parents[2] / "data"
    table, examples = collect_windows(data / "encoder_baseline", args.include_refit)
    output = data / "plots"
    output.mkdir(parents=True, exist_ok=True)
    summary = summarize(table)
    print(summary.to_string(index=False, float_format=lambda value: f"{value:.3f}"))
    summary.to_csv(output / "speed_validation_summary.csv", index=False)
    pairs = table.dropna(subset=["rpm_est"])
    if pairs.empty:
        parser.exit(1, "No paired current and encoder speeds available to plot.\n")
    plot_agreement(pairs, output)
    plot_examples(examples, output)


if __name__ == "__main__":
    main()
