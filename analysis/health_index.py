"""Measure window-level motor health against a cycle 0 baseline."""

import argparse
import csv
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


RAW_COLUMNS = ("time_us", "ax", "ay", "az", "gx", "gy", "gz", "adc_raw")
METADATA = ["run_id", "cycle", "probe_v", "cumulative_stress_min", "window", "f1_est"]
WINDOW_SAMPLES = 2000
EPSILON = 1e-12
VIBRATION_ORDERS = range(1, 7)
CURRENT_ORDERS = (6, 12)
SEARCH_BANDS = {0.5: (120, 300), 1.0: (350, 495)}


def feature_names(use_magnitude):
    signals = ("az", "vibration_magnitude") if use_magnitude else ("az",)
    vibration = [
        f"{signal}_{feature}"
        for signal in signals
        for feature in (
            *(f"log_energy_{order}X" for order in VIBRATION_ORDERS),
            "rms", "kurtosis", "crest_factor",
        )
    ]
    return vibration + ["current_log_energy_6X", "current_log_energy_12X",
                        "current_mean_adc", "current_rms", "rpm_est"]


def read_windows(path):
    """Return (valid windows, 2000 samples, 9 columns) and original window indices."""
    rows = []
    with path.open(newline="") as file:
        header = next(csv.reader(file), [])
        if not set(RAW_COLUMNS).issubset(header):
            raise ValueError("unexpected raw CSV header")
        required_columns = [header.index(name) for name in RAW_COLUMNS]
        encoder_column = header.index("rpm") if "rpm" in header else None
        # Read each physical line independently so a corrupt quote cannot consume later rows.
        for line in file:
            try:
                fields = next(csv.reader([line], strict=True))
                required = [float(fields[index]) for index in required_columns]
            except (IndexError, ValueError, csv.Error):
                continue
            encoder_rpm = np.nan
            if encoder_column is not None:
                try:
                    encoder_rpm = float(fields[encoder_column])
                except (IndexError, ValueError):
                    pass  # Encoder data is optional and never affects window validity.
            rows.append([*required, encoder_rpm])

    column_count = len(RAW_COLUMNS) + 1
    samples = np.array(rows, dtype=float).reshape(-1, column_count)
    timestamps = samples[:, 0]
    finite_times = timestamps[np.isfinite(timestamps)]
    spacing = np.diff(finite_times)
    positive_spacing = spacing[np.isfinite(spacing) & (spacing > 0)]
    if not positive_spacing.size:
        print(f"WARNING: {path.stem} has no usable timestamp spacing")
        return samples[:0].reshape(0, WINDOW_SAMPLES, column_count), np.array([], dtype=int), 0

    median_spacing = np.median(positive_spacing)
    # Start at the first sample at least two seconds after the recording starts.
    after_settling = np.flatnonzero(
        np.isfinite(timestamps) & (timestamps >= finite_times[0] + 2_000_000)
    )
    settled = samples[after_settling[0]:] if after_settling.size else samples[:0]
    count = len(settled) // WINDOW_SAMPLES
    windows = settled[:count * WINDOW_SAMPLES].reshape(count, WINDOW_SAMPLES, column_count)
    gaps = np.diff(windows[:, :, 0], axis=1)
    valid = np.isfinite(windows[:, :, :-1]).all(axis=(1, 2)) & (
        (gaps > 0) & (gaps <= 1.5 * median_spacing)
    ).all(axis=1)
    return windows[valid], np.flatnonzero(valid) + 1, count - int(valid.sum())


def power_spectrum(signals):
    """Map (samples, channels) to one-sided power (FFT bins, channels)."""
    hann = np.hanning(len(signals))
    fft = np.fft.rfft(signals * hann[:, None], axis=0)
    power = np.abs(fft) ** 2 / (len(signals) * np.sum(hann ** 2))
    power[1:-1] *= 2  # Account for negative frequencies, excluding DC and Nyquist.
    return power


def vibration_outliers(windows):
    """Flag windows above twice the recording median of mean-removed az RMS."""
    if not len(windows):
        return np.zeros(0, dtype=bool)
    az = windows[:, :, RAW_COLUMNS.index("az")]
    centered = az - az.mean(axis=1, keepdims=True)
    rms = np.sqrt(np.mean(centered**2, axis=1))
    return rms > 2 * np.median(rms)


def log_band_energies(frequencies, power, rotation_hz, orders):
    energies = []
    for order in orders:
        center = order * rotation_hz
        limit = min(480, frequencies[-1])
        if not 0 < center <= limit:
            # Mark unavailable bands so the entire column can be omitted for this voltage.
            energies.append(np.nan)
            continue
        low = (order - 0.1) * rotation_hz
        high = min((order + 0.1) * rotation_hz, limit)
        energy = power[(frequencies >= low) & (frequencies <= high)].sum()
        energies.append(np.log10(energy + EPSILON))
    return energies


def estimate_rotation_hz(frequencies, power, search_band):
    """Locate the current's 6X peak and refine it using three log-power bins."""
    low, high = search_band
    search = (frequencies >= low) & (frequencies <= high)
    peaks = np.flatnonzero(search[1:-1] & (power[1:-1] > power[:-2])
                           & (power[1:-1] >= power[2:])) + 1
    if not peaks.size:
        return None
    index = peaks[np.argmax(power[peaks])]
    if power[index] < 3 * np.median(power[search]):
        return None
    left, center, right = np.log(np.maximum(power[index - 1:index + 2], np.finfo(float).tiny))
    curvature = left - 2 * center + right
    offset = 0.5 * (left - right) / curvature if curvature < 0 else 0.0
    return (frequencies[index] + offset * (frequencies[1] - frequencies[0])) / 6


def extract_features(window, use_magnitude, search_band):
    """Return the selected features and az/current spectra for one valid window."""
    _, ax, ay, az, _, _, _, current, _ = window.T
    # Use this window's measured spacing to place the FFT bins in Hz.
    spacing_s = np.median(np.diff(window[:, 0])) / 1_000_000
    frequencies = np.fft.rfftfreq(WINDOW_SAMPLES, d=spacing_s)
    vibration = [az]
    if use_magnitude:
        vibration.append(np.sqrt(ax**2 + ay**2 + az**2))
    signals = np.column_stack([*vibration, current])
    signals -= signals.mean(axis=0)

    power = power_spectrum(signals)
    rotation_hz = estimate_rotation_hz(frequencies, power[:, -1], search_band)
    if rotation_hz is None:
        return None
    rms = np.sqrt(np.mean(signals**2, axis=0))
    features = []
    for channel in range(len(vibration)):
        features.extend(log_band_energies(
            frequencies, power[:, channel], rotation_hz, VIBRATION_ORDERS
        ))
        # Population kurtosis (Gaussian = 3) and peak-to-RMS crest factor.
        normalised = signals[:, channel] / rms[channel] if rms[channel] else np.zeros(WINDOW_SAMPLES)
        features.extend((rms[channel], np.mean(normalised**4), np.max(np.abs(normalised))))
    features.extend(log_band_energies(frequencies, power[:, -1], rotation_hz, CURRENT_ORDERS))
    features.extend((current.mean(), rms[-1], 60 * rotation_hz))
    return features, rotation_hz, frequencies, power[:, [0, -1]]


def fit_baseline(values, shrinkage, report=False):
    """Fit on (baseline windows, features), returning a feature-space model."""
    mean = values.mean(axis=0)
    centered = values - mean
    covariance = centered.T @ centered / (len(values) - 1)
    variances = np.diag(covariance)
    # Constant features use a scale of one feature unit to keep z-scores finite.
    scale = np.sqrt(np.where(variances > 0, variances, 1.0))
    shrunk = (1 - shrinkage) * covariance + shrinkage * np.diag(variances)
    if report:
        raw_condition = np.linalg.cond(covariance)
        shrunk_condition = np.linalg.cond(shrunk)
        print(f"Covariance condition numbers: S = {raw_condition:.3g}, S_shrunk = {shrunk_condition:.3g}")
        if np.linalg.matrix_rank(shrunk / np.outer(scale, scale)) < len(scale):
            print("WARNING: Shrunk covariance is singular. Mahalanobis scoring uses a pseudoinverse.")

    # Invert in scaled coordinates for numerical stability. This gives the same
    # Mahalanobis distance as using S_shrunk in the original feature units when invertible.
    scaled_covariance = shrunk / np.outer(scale, scale)
    precision = np.linalg.pinv(scaled_covariance, hermitian=True)
    return mean, scale, precision


def score(values, model):
    mean, scale, precision = model
    z = (values - mean) / scale  # (windows, features)
    squared = np.sum((z @ precision) * z, axis=1)
    return z, np.column_stack((np.linalg.norm(z, axis=1), np.sqrt(np.maximum(squared, 0))))


def print_held_out_features(run_id, z, names):
    median_abs_z = np.median(np.abs(z), axis=0)
    top = np.argsort(-median_abs_z, kind="stable")[:5]
    details = ", ".join(f"{names[index]}={median_abs_z[index]:.4g}" for index in top)
    print(f"Held-out {run_id}, largest median |z|: {details}")


def healthy_distances(values, run_ids, shrinkage, names):
    # Keep the two distances aligned with the original baseline window rows.
    held_out_distances = np.empty((len(values), 2))
    for run_id in sorted(set(run_ids)):
        held_out = run_ids == run_id
        training_count = int((~held_out).sum())
        if training_count < 2 * len(names):
            print(f"WARNING: Holding out {run_id} leaves {training_count} training windows "
                  f"for {len(names)} features, fewer than two windows per feature.")
        if training_count < 2:
            print(f"WARNING: Cannot fit a baseline with {run_id} held out. "
                  "Thresholds require at least two training windows in each fold.")
            return None
        z, distances = score(values[held_out], fit_baseline(values[~held_out], shrinkage))
        print_held_out_features(run_id, z, names)
        held_out_distances[held_out] = distances
    return held_out_distances


def plot_distances(table, thresholds, percentile, metrics, voltage, output):
    for metric, threshold in zip(metrics, thresholds):
        fig, ax = plt.subplots(figsize=(8, 4.5), layout="constrained")
        ax.scatter(table.cumulative_stress_min, table[metric], s=15, alpha=0.45, label="Windows")
        medians = table.groupby("cycle")[["cumulative_stress_min", metric]].median()
        ax.plot(medians.cumulative_stress_min, medians[metric], "o-", label="Cycle median")
        if np.isfinite(threshold):
            ax.axhline(threshold, ls="--", color="tab:red",
                       label=f"Held-out healthy threshold ({percentile:g}%)")
        ax.set(xlabel="Cumulative stress (min)", ylabel=f"{metric} distance",
               title=f"{metric} distance at {voltage:g} V")
        ax.legend()
        ax.grid(alpha=0.2)
        fig.savefig(output / f"{metric.lower()}_{voltage:g}V.png", dpi=150)
        plt.close(fig)


def plot_feature_trends(table, z, names, voltage, output):
    # Group (windows, features) by cycle, then transpose for feature rows.
    medians = pd.DataFrame(z, columns=names).groupby(table.cycle.to_numpy()).median()
    limit = max(np.abs(medians.to_numpy()).max(), 1)
    fig, ax = plt.subplots(figsize=(9, 8), layout="constrained")
    image = ax.imshow(medians.T, aspect="auto", cmap="RdBu_r", vmin=-limit, vmax=limit)
    ax.set_xticks(np.arange(len(medians)), medians.index)
    ax.set_yticks(np.arange(len(names)), names)
    ax.set(xlabel="Cycle", title=f"Median feature z-scores at {voltage:g} V")
    fig.colorbar(image, ax=ax, label="Median z-score")
    fig.savefig(output / f"feature_trends_{voltage:g}V.png", dpi=150)
    plt.close(fig)


def plot_spectra(spectra, latest_cycle, order_grid, voltage, output):
    fig, axes = plt.subplots(2, 1, figsize=(9, 6), sharex=True, layout="constrained")
    for cycle in sorted({0, latest_cycle}):
        if not spectra.get(cycle):
            print(f"WARNING: Cycle {cycle} has no spectra with positive mean RPM at {voltage:g} V")
            continue
        # (windows, order-grid points, 2 channels). Ignore unavailable orders.
        aligned = np.asarray(spectra[cycle])
        median = np.ma.median(np.ma.masked_invalid(aligned), axis=0).filled(np.nan)
        for ax, power in zip(axes, median.T):
            ax.plot(order_grid, power, label=f"Cycle {cycle}")

    for ax, channel, unit in zip(axes, ("az", "adc_raw"), ("nominal g", "ADC counts")):
        for order in (*VIBRATION_ORDERS, 12):
            ax.axvline(order, ls="--", color="0.75", lw=0.8)
        ax.set(title=channel, ylabel=f"Power ({unit}²)")
        if ax.get_legend_handles_labels()[0]:
            ax.legend()
    axes[-1].set(xlabel="Rotation order (f / f1)", xlim=(0, order_grid[-1]),
                 xticks=[0, *VIBRATION_ORDERS, 8, 10, 12, 14])
    fig.suptitle(f"Median order spectra at {voltage:g} V")
    fig.savefig(output / f"spectra_{voltage:g}V.png", dpi=150)
    plt.close(fig)


def plot_speed(table, voltage, output):
    fig, ax = plt.subplots(figsize=(8, 4.5), layout="constrained")
    ax.scatter(table.cycle, table.rpm_est, s=15, alpha=0.45, label="Windows")
    medians = table.groupby("cycle").rpm_est.median()
    ax.plot(medians.index, medians, "o-", label="Cycle median")
    ax.set(xlabel="Cycle", ylabel="Estimated speed (RPM)", title=f"Current-based speed at {voltage:g} V")
    ax.set_xticks(medians.index)
    ax.grid(alpha=0.2)
    ax.legend()
    fig.savefig(output / f"rpm_est_{voltage:g}V.png", dpi=150)
    plt.close(fig)


def save_summary(table, metrics, thresholds, healthy_alarm_rates, voltage, output):
    grouped = table.groupby("cycle")
    summary = grouped.rpm_est.agg(windows="size", mean_rpm_est="mean")
    summary["current_mean_adc"] = grouped.current_mean_adc.mean()
    for metric, threshold, healthy_rate in zip(metrics, thresholds, healthy_alarm_rates):
        name = metric.lower()
        summary[f"{name}_median"] = grouped[metric].median()
        summary[f"{name}_alarm_fraction"] = (
            (table[metric] > threshold).groupby(table.cycle).mean()
            if np.isfinite(threshold) else np.nan
        )
        summary.loc[0, f"{name}_alarm_fraction"] = healthy_rate
        baseline = table.loc[table.cycle == 0, metric]
        q25, q75 = np.percentile(baseline, [25, 75])
        summary[f"{name}_effect_size"] = (
            (summary[f"{name}_median"] - baseline.median()) / (q75 - q25)
            if q75 > q25 else np.nan
        )
        if q75 == q25:
            print(f"WARNING: Cycle 0 {metric} IQR is zero. Effect size is undefined.")
    print(summary.to_string(float_format=lambda value: f"{value:.4g}", na_rep="N/A"))
    summary.to_csv(output / f"summary_{voltage:g}V.csv")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, default=Path("data/runs.csv"))
    parser.add_argument("--shrinkage", type=float, default=0.2)
    parser.add_argument("--probe-v", type=float, default=0.5, choices=(0.5, 1.0))
    parser.add_argument("--use-magnitude", action="store_true",
                        help="Include vibration magnitude features in addition to az")
    parser.add_argument("--include-mean-current", action="store_true",
                        help="Include mean current in both distance metrics")
    parser.add_argument("--include-rpm", action="store_true",
                        help="Include estimated RPM in both distance metrics")
    parser.add_argument("--six-x-range", "--search-band", dest="search_band",
                        type=float, nargs=2, metavar=("LOW_HZ", "HIGH_HZ"),
                        help="Override the 6X current peak search limits in Hz")
    parser.add_argument("--threshold-percentile", type=float, default=95,
                        help="Held-out healthy distance percentile for alarms (default: 95)")
    args = parser.parse_args()
    if not 0 <= args.shrinkage <= 1:
        parser.error("--shrinkage must be between 0 and 1")
    if not 0 <= args.threshold_percentile <= 100:
        parser.error("--threshold-percentile must be between 0 and 100")
    search_band = args.search_band if args.search_band is not None else SEARCH_BANDS[args.probe_v]
    low_hz, high_hz = search_band
    if not np.isfinite(search_band).all() or not 0 < low_hz < high_hz:
        parser.error("--six-x-range requires two finite limits with 0 < LOW_HZ < HIGH_HZ")
    print(f"Searching for the 6X current peak at {low_hz:g}–{high_hz:g} Hz")

    data_dir = args.runs.parent
    try:
        runs = pd.read_csv(args.runs, dtype={"run_id": str}, on_bad_lines="warn")
    except (OSError, ValueError) as error:
        print(f"WARNING: Cannot read {args.runs}: {error}")
        return
    required = ["run_id", "motor", "cycle", "probe_v", "cumulative_stress_min",
                "cooldown_min", "timestamp", "notes"]
    if not set(required).issubset(runs.columns):
        print(f"WARNING: {args.runs} needs the header {','.join(required)}")
        return

    for column in ("cycle", "probe_v", "cumulative_stress_min"):
        runs[column] = pd.to_numeric(runs[column], errors="coerce")
    runs = runs.loc[runs.probe_v == args.probe_v].copy()
    valid_metadata = (
        runs.run_id.notna()
        & np.isfinite(runs.cycle) & (runs.cycle >= 0) & (runs.cycle % 1 == 0)
        & np.isfinite(runs.cumulative_stress_min)
    )
    if not valid_metadata.all():
        print(f"WARNING: Skipping {(~valid_metadata).sum()} run rows with invalid metadata")
    runs = runs.loc[valid_metadata].copy()
    if runs.empty:
        print(f"WARNING: No usable runs at {args.probe_v:g} V")
        return
    runs["cycle"] = runs.cycle.astype(int)

    records = []
    order_grid = np.linspace(0, 14, 701)
    spectra = {}
    for run in runs.itertuples(index=False):
        try:
            windows, indices, rejected = read_windows(data_dir / "runs" / f"{run.run_id}.csv")
        except (OSError, ValueError) as error:
            print(f"WARNING: {run.run_id}: {error}. Kept 0 windows.")
            continue
        outliers = vibration_outliers(windows)
        rms_rejected = int(outliers.sum())
        rejected += rms_rejected
        candidates = []
        for index, window in zip(indices[~outliers], windows[~outliers]):
            result = extract_features(window, args.use_magnitude, search_band)
            if result is None:
                print(f"WARNING: {run.run_id} window {index}: "
                      f"no clear current peak at {low_hz:g}–{high_hz:g} Hz")
                rejected += 1
                continue
            candidates.append((index, window[:, -1], result))

        # Compare estimates only with other usable windows from the same recording.
        median_f1 = np.median([result[1] for _, _, result in candidates]) if candidates else np.nan
        kept = 0
        speed_rejected = 0
        encoder_checks = []
        for index, encoder, result in candidates:
            features, rotation_hz, frequencies, power = result
            if not 0.97 * median_f1 <= rotation_hz <= 1.03 * median_f1:
                speed_rejected += 1
                continue
            kept += 1
            records.append([run.run_id, run.cycle, run.probe_v,
                            run.cumulative_stress_min, index, rotation_hz, *features])
            encoder = encoder[np.isfinite(encoder)]
            if np.any(encoder):
                encoder_checks.append((encoder.mean(), features[-1]))
            # Align each window in orders before averaging spectra across windows.
            aligned = np.column_stack([
                np.interp(order_grid, frequencies / rotation_hz, channel, right=np.nan)
                for channel in power.T
            ])
            spectra.setdefault(run.cycle, []).append(aligned)
        median_rpm = f"{60 * median_f1:.2f} RPM" if candidates else "unavailable"
        print(f"{run.run_id}: median rpm_est {median_rpm}; "
              f"kept {kept} windows, rejected {rejected + speed_rejected} "
              f"({rms_rejected} above 2x median az RMS, "
              f"{speed_rejected} more than 3% from median estimated speed)")
        if encoder_checks:
            encoder_rpm, estimated_rpm = np.asarray(encoder_checks).T
            difference = estimated_rpm - encoder_rpm
            print(f"  Encoder check ({len(difference)} windows): mean encoder {encoder_rpm.mean():.2f} RPM, "
                  f"mean estimate {estimated_rpm.mean():.2f} RPM, "
                  f"mean estimate minus encoder {difference.mean():+.2f} RPM, "
                  f"max absolute difference {np.abs(difference).max():.2f} RPM")

    names = feature_names(args.use_magnitude)
    table = pd.DataFrame(records, columns=METADATA + names)
    for cycle in sorted(set(runs.cycle) - set(table.cycle)):
        print(f"WARNING: Cycle {cycle} has no valid windows at {args.probe_v:g} V")
    if table.empty:
        return

    # Require a band to be available in every valid window at this voltage.
    unavailable = [name for name in names if table[name].isna().any()]
    for name in unavailable:
        print(f"Skipping unavailable band at {args.probe_v:g} V: {name}")
    table = table.drop(columns=unavailable)
    names = [name for name in names if name not in unavailable]

    feature_file = data_dir / "features" / "health_features.csv"
    feature_file.parent.mkdir(parents=True, exist_ok=True)
    # Retain the other voltage's feature rows when running the CLI separately for each voltage.
    saved_features = table
    if feature_file.exists():
        previous = pd.read_csv(feature_file)
        other_voltage = previous.loc[previous.probe_v != args.probe_v].dropna(axis=1, how="all")
        if not other_voltage.empty:
            saved_features = pd.concat([other_voltage, table], ignore_index=True)
    saved_features.to_csv(feature_file, index=False)
    print(f"Saved {len(table)} feature rows for {args.probe_v:g} V to {feature_file}")

    output = data_dir / "plots" / "health"
    output.mkdir(parents=True, exist_ok=True)
    plot_speed(table, args.probe_v, output)

    baseline = table.cycle.to_numpy() == 0
    if baseline.sum() < 2:
        print("WARNING: At least two valid cycle 0 windows are needed to fit the baseline")
        return
    run_ids = table.run_id.to_numpy()
    baseline_ids = sorted(set(run_ids[baseline]))
    fit_mask = baseline
    sanity_holdout = None
    if runs.cycle.max() == 0 and len(baseline_ids) < 4:
        if len(baseline_ids) == 3:
            fit_ids = baseline_ids[:2]
            holdout_id = baseline_ids[2]
            fit_mask = baseline & np.isin(run_ids, fit_ids)
            sanity_holdout = baseline & (run_ids == holdout_id)
            print(f"Sanity mode: fitting on {', '.join(fit_ids)} and evaluating {holdout_id}")
        else:
            print("WARNING: Sanity mode needs three cycle 0 recordings with valid windows")

    # Use only the fitting recordings to select features in sanity mode.
    values = table[names].to_numpy(dtype=float)
    baseline_sd = values[fit_mask].std(axis=0, ddof=1)
    variable = baseline_sd >= 1e-9
    for name, retained in zip(names, variable):
        if not retained:
            print(f"Dropping feature with cycle 0 standard deviation below 1e-9: {name}")

    mean_current = np.array([name == "current_mean_adc" for name in names])
    estimated_rpm = np.array([name == "rpm_est" for name in names])
    heatmap_columns = variable | mean_current | estimated_rpm
    heatmap_names = [name for name, show in zip(names, heatmap_columns) if show]
    # Show near-constant mean current and RPM deviations in their original units.
    heatmap_scale = np.where(variable, baseline_sd, 1.0)
    heatmap_z = ((values - values[fit_mask].mean(axis=0)) / heatmap_scale)[:, heatmap_columns]

    keep = variable & (~mean_current | args.include_mean_current) & (~estimated_rpm | args.include_rpm)
    if not keep.any():
        print("WARNING: No features remain for fitting")
        return
    names = [name for name, retained in zip(names, keep) if retained]
    values = values[:, keep]
    metrics = ["Euclidean", "Mahalanobis"]
    held_out = None
    if len(set(run_ids[fit_mask])) >= 2:
        held_out = healthy_distances(values[fit_mask], run_ids[fit_mask], args.shrinkage, names)
    thresholds = np.full(2, np.nan)
    healthy_alarm_rates = np.full(2, np.nan)
    if held_out is None:
        print("WARNING: Held-out healthy thresholds are unavailable")
    else:
        thresholds = np.percentile(held_out, args.threshold_percentile, axis=0)
        calibration_windows = table.loc[fit_mask, ["run_id", "window"]]
        for column, (metric, threshold) in enumerate(zip(metrics, thresholds)):
            print(f"{metric} threshold: {threshold:.6g}")
            largest = np.argsort(-held_out[:, column], kind="stable")[:3]
            print(f"Largest held-out {metric} windows:")
            for index in largest:
                row = calibration_windows.iloc[index]
                print(f"  run_id={row.run_id}, window={row.window}, distance={held_out[index, column]:.6g}")

    baseline_model = fit_baseline(values[fit_mask], args.shrinkage, report=True)
    z, distances = score(values, baseline_model)
    table[metrics] = distances
    healthy_evaluation = held_out
    if sanity_holdout is not None:
        print_held_out_features(holdout_id, z[sanity_holdout], names)
        healthy_evaluation = distances[sanity_holdout]
    if held_out is not None:
        healthy_alarm_rates = (healthy_evaluation > thresholds).mean(axis=0)
        for metric, rate in zip(metrics, healthy_alarm_rates):
            print(f"Cycle 0 held-out {metric} false-alarm rate: {rate:.1%} "
                  f"({len(healthy_evaluation)} windows evaluated)")

    plot_distances(table, thresholds, args.threshold_percentile, metrics, args.probe_v, output)
    plot_feature_trends(table, heatmap_z, heatmap_names, args.probe_v, output)
    plot_spectra(spectra, table.cycle.max(), order_grid, args.probe_v, output)
    save_summary(table, metrics, thresholds, healthy_alarm_rates, args.probe_v, output)
    print(f"Saved plots and summary to {output}")


if __name__ == "__main__":
    main()
