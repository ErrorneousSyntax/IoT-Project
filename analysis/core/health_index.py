"""Fit a healthy motor baseline and score 1.0 V recordings against it.

Pipeline: record_baseline.py -> [health_index.py fit] -> export_model.py -> ESP32.
This is the Python reference for the maths. include/health_math.h repeats it on the
ESP32, and tests/test_health_math.py checks that the two agree.

Steps for one recording:
  read_windows -> vibration_outliers -> window_spectra -> estimate_rotation_hz
  -> window_features -> distances -> is_unhealthy

Reads:  data/runs.csv, data/runs/*.csv
Writes: data/models/<motor>_baseline.json (fit), data/health_monitoring_results.csv
        (score, one row appended per recording) and data/plots/health/
"""

import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path

import matplotlib
import numpy as np
import pandas as pd

matplotlib.use("Agg")
import matplotlib.pyplot as plt


DATA = Path(__file__).resolve().parents[2] / "data"
RAW_COLUMNS = ("time_us", "ax", "ay", "az", "gx", "gy", "gz", "adc_raw")
WINDOW_SAMPLES = 2000
PROBE_V = 1.0
SEARCH_BAND = (350, 495)  # Hz. Where to look for the 6X current ripple: 3500 to 4950 rpm.
SHRINKAGE = 0.2  # How far off-diagonal covariances are pulled towards zero.
PERCENTILE = 95  # Alarm limit, as a percentile of held-out healthy distances.
ORDER_GRID = np.linspace(0, 14, 701)  # Multiples of motor speed, for plotted spectra.
METRICS = ("euclidean", "mahalanobis")
SCORE_FEATURES = (
    *(f"az_log_energy_{order}X" for order in range(1, 7)),
    "az_rms", "current_log_energy_6X", "current_log_energy_12X",
    "current_rms",
)
RESULT_COLUMNS = (
    "scored_at", "motor", "source", "cycle", "windows",
    "euclidean_median", "mahalanobis_median", "euclidean_threshold",
    "mahalanobis_threshold", "alarm_fraction", "rpm_est_median",
    "current_mean_adc_median", "top_features", "verdict",
)


def read_windows(path, *, include_encoder=False):
    """Read a raw CSV and split it into 2 s windows.

    Returns:
        windows: (good windows, 2000 samples, 8 channels), in RAW_COLUMNS order.
            include_encoder adds a ninth channel, the encoder rpm.
        indices: (good windows,), each window's position in the recording, from 1.
        rejected: number of windows dropped for timing gaps or invalid samples.
    """
    rows = []
    with path.open(newline="") as file:
        header = next(csv.reader(file), [])
        if not set(RAW_COLUMNS).issubset(header):
            raise ValueError("unexpected raw CSV header")
        columns = [header.index(name) for name in RAW_COLUMNS]
        encoder_column = header.index("rpm") if include_encoder and "rpm" in header else None
        # Parse each physical line separately so a broken quote cannot swallow later samples.
        for line in file:
            try:
                fields = next(csv.reader([line], strict=True))
                row = [float(fields[index]) for index in columns]
            except (csv.Error, IndexError, ValueError):
                continue
            if include_encoder:
                # Only the separate speed validation requests this optional channel.
                rpm = np.nan
                if encoder_column is not None:
                    try:
                        rpm = float(fields[encoder_column])
                    except (IndexError, ValueError):
                        pass
                row.append(rpm)
            rows.append(row)

    # Samples have shape (rows, channels). The first eight columns are required.
    channel_count = len(RAW_COLUMNS) + int(include_encoder)
    samples = np.asarray(rows, dtype=float).reshape(-1, channel_count)
    timestamps = samples[:, 0]
    finite_times = timestamps[np.isfinite(timestamps)]
    spacing = np.diff(finite_times)
    positive_spacing = spacing[np.isfinite(spacing) & (spacing > 0)]
    if not positive_spacing.size:
        return samples[:0].reshape(0, WINDOW_SAMPLES, channel_count), np.array([], dtype=int), 0

    # The first two seconds after switch-on let the motor settle.
    settled_indices = np.flatnonzero(
        np.isfinite(timestamps) & (timestamps >= finite_times[0] + 2_000_000)
    )
    settled = samples[settled_indices[0]:] if settled_indices.size else samples[:0]
    count = len(settled) // WINDOW_SAMPLES
    # Shape (windows, 2000 samples, channels). Each window spans 2 s at 1 kHz.
    windows = settled[:count * WINDOW_SAMPLES].reshape(count, WINDOW_SAMPLES, channel_count)
    gaps = np.diff(windows[:, :, 0], axis=1)
    # Dropped serial lines and invalid timestamps break the uniform time base assumed by the FFT.
    valid = np.isfinite(windows[:, :, :len(RAW_COLUMNS)]).all(axis=(1, 2)) & (
        (gaps > 0) & (gaps <= 1.5 * np.median(positive_spacing))
    ).all(axis=1)
    return windows[valid], np.flatnonzero(valid) + 1, count - int(valid.sum())


def vibration_outliers(windows):
    """Flag windows with more than twice the recording's median vibration.

    windows is (windows, 2000, channels). Returns a boolean mask (windows,).
    """
    # az is (windows, samples). Remove gravity and sensor offset before measuring RMS.
    az = windows[:, :, RAW_COLUMNS.index("az")]
    if not len(az):
        return np.zeros(0, dtype=bool)
    az = az - az.mean(axis=1, keepdims=True)
    rms = np.sqrt(np.mean(az**2, axis=1))
    # A sudden knock on the bench can dominate one window's vibration.
    return rms > 2 * np.median(rms)


def window_spectra(window):
    """Return centred az/current signals and their one-sided power spectra.

    window is (2000, channels). Returns signals (2000, 2), frequencies (1001,) in Hz
    and power (1001, 2). Column 0 is az and column 1 is current.
    """
    # Signals are (samples, 2 channels) and power is (FFT bins, 2 channels).
    signals = window[:, [RAW_COLUMNS.index("az"), RAW_COLUMNS.index("adc_raw")]]
    signals -= signals.mean(axis=0)
    spacing_s = np.median(np.diff(window[:, 0])) / 1_000_000
    frequencies = np.fft.rfftfreq(len(window), d=spacing_s)

    # Two seconds need not contain a whole number of revolutions. A rectangular
    # window leaks strong peaks into neighboring orders. Hann sidelobes fall
    # faster, and the ±0.1-order bands absorb the slightly wider main lobe.
    hann = np.hanning(len(window))
    fft = np.fft.rfft(signals * hann[:, None], axis=0)
    power = np.abs(fft)**2 / (len(window) * np.sum(hann**2))
    power[1:-1] *= 2  # Fold negative frequencies into positive bins, excluding DC and Nyquist.
    return signals, frequencies, power


def estimate_rotation_hz(frequencies, power, search_band):
    def estimate_rotation_hz(frequencies, power, search_band):
    """Estimate motor speed f1 (turns per second) from the 6X current ripple.

    frequencies and power are (1001,), one entry per FFT bin. Returns None when no
    peak in search_band is clear enough.
    """
    # Unpack the band (Hz) where the 6X ripple is expected for this probe voltage.
    low, high = search_band
    # Boolean mask, shape (1001,): True for bins whose frequency lies inside the band.
    search = (frequencies >= low) & (frequencies <= high)
    # A bin is a peak if it is strictly
    # above the bin to its left and at least equal to the bin to its right (the
    # >= stops a flat-topped peak being missed). search[1:-1] keeps only in-band bins.
    # flatnonzero returns the positions of True values in the shortened array, and
    # + 1 shifts them back to indices in the full (1001,) array.
    peaks = np.flatnonzero(search[1:-1] & (power[1:-1] > power[:-2])
                           & (power[1:-1] >= power[2:])) + 1
    # No local maximum anywhere in the band, so no speed estimate for this window.
    if not peaks.size:
        return None
    # Of all in-band peaks, take the index of the one with the highest power.
    index = peaks[np.argmax(power[peaks])]
    # A peak under three times the band median cannot reliably identify speed.
    # The median of the in-band power estimates the noise floor; requiring 3x above
    # it rejects windows where the "peak" is just noise.
    if power[index] < 3 * np.median(power[search]):
        return None
    # Takes the tallest bin and its two neighbours, 
    # swaps any zero for a tiny number so the log can't blow up, 
    # and then takes the natural log of all three. The three results
    #  become left, centre and right, the points the parabola gets fitted through.
    left, center, right = np.log(np.maximum(power[index - 1:index + 2], np.finfo(float).tiny))

    # Second difference of the three log powers: the parabola's curvature.
    # It is negative when the centre bin is a true maximum (curves downwards).
    curvature = left - 2 * center + right
    # The vertex of the parabola through the three log powers is offset from
    # the center by (left - right) / (2 * (left - 2 * center + right)) bins.
    # The offset lies between -0.5 and +0.5 bins. If the curvature is not negative
    # the fit has no maximum, so fall back to the bin centre (offset 0).
    offset = 0.5 * (left - right) / curvature if curvature < 0 else 0.0
    # Convert the fractional bin offset to Hz using the bin spacing (frequency
    # resolution), and add it to the peak bin's frequency. This gives a 6X
    # estimate finer than the FFT bin width.
    peak_hz = frequencies[index] + offset * (frequencies[1] - frequencies[0])
    # Three commutator segments × two brushes give six ripple events per revolution.
    # Dividing the ripple frequency by 6 gives the shaft rotation frequency in Hz
    # (multiply by 60 elsewhere for RPM).
    return peak_hz / 6


def speed_inliers(rotation_hz):
    """Return the median speed and a mask of estimates within 3% of it.

    rotation_hz and the mask are both (windows,).
    """
    median = np.median(rotation_hz) if len(rotation_hz) else np.nan
    # Estimates more than 3% from the median likely locked onto the wrong peak.
    return median, (0.97 * median <= rotation_hz) & (rotation_hz <= 1.03 * median)


def log_order_energy(frequencies, power, f1, order):
    """Return log10 of the power within 0.1 orders of one multiple of motor speed.

    frequencies and power are (1001,) for one channel. Returns NaN when the order lies
    above 480 Hz. For 6X that happens above 4800 rpm, and from about 4720 rpm the
    band is cut short.
    """
    upper_limit = min(480, frequencies[-1])
    if order * f1 > upper_limit:
        return np.nan
    low = (order - 0.1) * f1
    high = min((order + 0.1) * f1, upper_limit)
    band = (frequencies >= low) & (frequencies <= high)
    return np.log10(power[band].sum() + 1e-12) if band.any() else np.nan


def window_features(window, signals, frequencies, power, f1):
    """Return the 10 SCORE_FEATURES for one window, then mean ADC and rpm.

    window is (2000, 8), signals (2000, 2), frequencies (1001,), power (1001, 2).
    """
    # Each column of signals is a centered time series. RMS measures overall
    # vibration level and current ripple amplitude, independently of order.
    az_rms, current_rms = np.sqrt(np.mean(signals**2, axis=0))
    # Vibration orders measure rotation-synchronous motion and its harmonics.
    az_bands = [log_order_energy(frequencies, power[:, 0], f1, k) for k in range(1, 7)]
    # The 6X ripple and its 12X harmonic track electrical commutation.
    current_bands = [log_order_energy(frequencies, power[:, 1], f1, k) for k in (6, 12)]
    # Report offset-sensitive mean ADC and temperature-sensitive speed outside the scores.
    current_mean = window[:, RAW_COLUMNS.index("adc_raw")].mean()
    return [*az_bands, az_rms, *current_bands, current_rms, current_mean, 60 * f1]


def extract_recording(source, path, search_band):
    """Run every step up to the features for one recording.

    Returns a table with one row per kept window, and spectra of shape
    (kept windows, 701 order bins, 2 channels) for plotting.
    """
    rows, spectra = [], []
    gaps = knocks = unclear = off_speed = 0
    try:
        windows, indices, gaps = read_windows(path)
    except (OSError, ValueError) as error:
        print(f"{source}: {error}")
    else:
        outliers = vibration_outliers(windows)
        knocks = int(outliers.sum())
        candidates = []
        for index, window in zip(indices[~outliers], windows[~outliers]):
            signals, frequencies, power = window_spectra(window)
            f1 = estimate_rotation_hz(frequencies, power[:, 1], search_band)
            if f1 is None:
                unclear += 1
                continue
            features = window_features(window, signals, frequencies, power, f1)
            # Interpolate to (order bins, 2 channels) so spectra align across speeds.
            aligned = np.column_stack([
                np.interp(ORDER_GRID, frequencies / f1, channel, right=np.nan)
                for channel in power.T
            ])
            # Use the recorded midpoint so rejected windows leave gaps on the time axis.
            time_s = (window[0, 0] + window[-1, 0]) / 2e6
            candidates.append((f1, index, time_s, features, aligned))
        _, inliers = speed_inliers(np.array([item[0] for item in candidates]))
        off_speed = int((~inliers).sum())
        for (_, index, time_s, features, aligned), keep in zip(candidates, inliers):
            if keep:
                rows.append([index, time_s, *features])
                spectra.append(aligned)
    rejected = gaps + knocks + unclear + off_speed
    print(f"{source}: kept {len(rows)}, rejected {rejected} "
          f"(timestamp gaps/invalid samples {gaps}, az RMS {knocks}, "
          f"no clear 6X {unclear}, off-speed {off_speed})")
    # Table is (retained windows, named fields), spectra are (windows, order bins, 2).
    table = pd.DataFrame(rows, columns=["window", "time_s", *SCORE_FEATURES,
                                       "current_mean_adc", "rpm_est"])
    if not table.empty:
        table["time_s"] -= table.time_s.iloc[0]
    return table, np.asarray(spectra).reshape(-1, len(ORDER_GRID), 2)


def fit_model(table):
    """Learn what healthy looks like from a table with one row per window.

    Returns feature names, mu (features,), sigma (features,) and the inverse of the
    shrunk correlation matrix (features, features). Features with no data are dropped.
    """
    # Each column is a candidate score feature and each row is a training window.
    candidates = table.loc[:, list(SCORE_FEATURES)]
    sd = candidates.std()
    names = sd.index[sd >= 1e-9].tolist()
    if not names:
        raise ValueError("no available score features with cycle 0 SD of at least 1e-9")
    values = candidates[names]
    mu = values.mean().to_numpy()
    sigma = sd[names].to_numpy()
    # A band can be unavailable in a subset of windows. Center its missing
    # entries at the baseline mean to give them a neutral standardized value.
    centered = (values - mu).fillna(0).to_numpy()
    covariance = np.atleast_2d(np.cov(centered, rowvar=False, ddof=1))
    # A small training sample relative to the feature count makes covariance
    # noisy or singular. Shrink off-diagonal terms toward zero before inversion.
    variance = covariance.diagonal()
    shrunk = (1 - SHRINKAGE) * covariance + SHRINKAGE * np.diag(variance)
    correlation = shrunk / np.sqrt(np.outer(variance, variance))
    return names, mu, sigma, np.linalg.pinv(correlation, hermitian=True)


def distances(table, names, mu, sigma, precision):
    """Return per-window z-scores and Euclidean and Mahalanobis distances."""
    # z is (windows, features), precision is (features, features),
    # and the output distances are (windows, 2 metrics).
    z = ((table[names] - mu) / sigma).fillna(0).to_numpy()
    euclidean = np.linalg.norm(z, axis=1)
    squared = np.sum((z @ precision) * z, axis=1)
    return z, np.column_stack([euclidean, np.sqrt(np.maximum(squared, 0))])


def model_parameters(model):
    """Return mu (features,), sigma (features,) and R_inv (features, features)."""
    return [np.asarray(model[key]) for key in ("mu", "sigma", "R_inv")]


def is_unhealthy(mahalanobis, limit):
    """Verdict rule: the median distance, or most windows, above the limit.

    mahalanobis is (windows,). The ESP32 applies the same rule.
    """
    return np.median(mahalanobis) > limit or (mahalanobis > limit).mean() > 0.5


def top_features(z, names):
    """Return median |z| per feature, (features,), and text naming the five largest.

    z is (windows, features).
    """
    median_abs = np.median(np.abs(z), axis=0)
    order = np.argsort(-median_abs, kind="stable")[:5]
    return median_abs, ", ".join(f"{names[i]} ({median_abs[i]:.3g})" for i in order)


def median_spectrum(spectra):
    """Reduce (windows, order bins, 2 channels) to a median (order bins, 2) spectrum."""
    return np.ma.median(np.ma.masked_invalid(spectra), axis=0).filled(np.nan)


def logged_sources(motor, cycle):
    """Find this motor's 1.0 V recordings for one cycle in data/runs.csv.

    Returns (run_id, CSV path, cycle) for each. Cycle 0 is the healthy baseline.
    """
    runs = pd.read_csv(DATA / "runs.csv", dtype={"motor": str, "run_id": str})
    selected = runs.loc[
        (runs.motor == motor) & (pd.to_numeric(runs.cycle, errors="coerce") == cycle)
        & (pd.to_numeric(runs.probe_v, errors="coerce") == PROBE_V), "run_id"
    ].dropna().drop_duplicates()
    if selected.empty:
        raise ValueError(f"no 1.0 V recordings for {motor} cycle {cycle}")
    return [(run_id, DATA / "runs" / f"{run_id}.csv", cycle) for run_id in selected]


def save_plot(fig, motor, suffix):
    """Save a diagnostic figure under the motor's plot prefix."""
    directory = DATA / "plots" / "health"
    directory.mkdir(parents=True, exist_ok=True)
    fig.savefig(directory / f"{motor}_{suffix}.png", dpi=150)
    plt.close(fig)


def fit(motor, model_path):
    """Calibrate thresholds on held-out recordings and save the full cycle 0 model."""
    recordings = {}
    spectra = []
    for source, path, _ in logged_sources(motor, 0):
        table, power = extract_recording(source, path, SEARCH_BAND)
        if not table.empty:
            recordings[source] = table
            spectra.append(power)
    if len(recordings) < 2:
        raise ValueError("fit requires at least two cycle 0 recordings with usable windows")

    held_out = []
    for source, table in recordings.items():
        # Fit all parameters, including feature selection, using the other recordings.
        training = pd.concat([other for key, other in recordings.items() if key != source])
        try:
            fold = fit_model(training)
        except ValueError as error:
            raise ValueError(f"cannot hold out {source}: {error}") from error
        z, values = distances(table, *fold)
        held_out.append(values)
        print(f"Held out {source} · {top_features(z, fold[0])[1]}")

    # Stack held-out windows across recordings, with one column per metric.
    held_out = np.concatenate(held_out)
    thresholds = np.percentile(held_out, PERCENTILE, axis=0)
    false_alarms = (held_out > thresholds).mean(axis=0)
    for metric, threshold, rate in zip(METRICS, thresholds, false_alarms):
        print(f"{metric.title()} threshold {threshold:.3f}, held-out false-alarm rate {rate:.1%}")

    baseline = pd.concat(recordings.values())
    names, mu, sigma, precision = fit_model(baseline)
    print(f"Score features: {', '.join(names)}")
    # Store the baseline median spectra so field scoring needs only the model and new files.
    spectrum = median_spectrum(np.concatenate(spectra))
    model = {
        "motor": motor, "probe_v": PROBE_V, "search_band_hz": list(SEARCH_BAND),
        "feature_names": names, "mu": mu.tolist(), "sigma": sigma.tolist(),
        "R_inv": precision.tolist(), "shrinkage": SHRINKAGE, "percentile": PERCENTILE,
        "thresholds": dict(zip(METRICS, thresholds.tolist())),
        "baseline_run_ids": list(recordings),
        "window_counts": {key: len(table) for key, table in recordings.items()},
        "created_at": datetime.now(timezone.utc).isoformat(),
        "order_grid": ORDER_GRID.tolist(),
        "median_order_spectra": np.where(np.isfinite(spectrum), spectrum, None).tolist(),
    }
    model_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = model_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(model, indent=2, allow_nan=False) + "\n")
    temporary.replace(model_path)

    fig, axes = plt.subplots(1, 2, figsize=(10, 4), layout="constrained")
    for i, (ax, metric) in enumerate(zip(axes, METRICS)):
        ax.hist(held_out[:, i], bins="auto")
        ax.axvline(thresholds[i], color="tab:red", linestyle="--", label=f"{PERCENTILE}th percentile")
        ax.set(title=metric.title(), xlabel="Held-out distance", ylabel="Windows")
        ax.legend()
    save_plot(fig, motor, "baseline_histogram")
    print(f"Saved {model_path}")


def plot_scores(motor, model, traces, heatmap, spectra):
    """Plot window distances, per-recording feature deviation, and aligned spectra."""
    fig, axes = plt.subplots(2, 1, figsize=(9, 7), sharex=True, layout="constrained")
    for i, (ax, metric) in enumerate(zip(axes, METRICS)):
        # Each trace contains (window times, two distances per window).
        for source, (time_s, values) in traces.items():
            ax.plot(time_s, values[:, i], "o-", markersize=3, label=source)
        ax.axhline(model["thresholds"][metric], color="0.25", linestyle="--", label="Threshold")
        ax.set_ylabel(metric.title() + " distance")
    axes[0].legend(fontsize="small", loc="best")
    axes[-1].set_xlabel("Time relative to first retained window (s)")
    save_plot(fig, motor, "score_distances")

    names = model["feature_names"]
    # Heatmap rows are recordings and columns are fitted features.
    fig, ax = plt.subplots(figsize=(max(9, len(names)), max(3.5, len(heatmap) * 0.35 + 2)),
                           layout="constrained")
    image = ax.imshow(list(heatmap.values()), aspect="auto", cmap="viridis")
    ax.set_xticks(range(len(names)), names, rotation=40, ha="right")
    ax.set_yticks(range(len(heatmap)), list(heatmap))
    fig.colorbar(image, ax=ax, label="Median |z|")
    save_plot(fig, motor, "score_heatmap")

    baseline = np.asarray(model["median_order_spectra"], dtype=float)
    scored = median_spectrum(np.concatenate(spectra))
    # Both arrays are (order bins, 2 channels); the model stores its original grid.
    fig, axes = plt.subplots(2, 1, figsize=(9, 6), sharex=True, layout="constrained")
    for i, (ax, channel, unit) in enumerate(zip(axes, ("az", "Current"), ("g²", "ADC counts²"))):
        ax.plot(model["order_grid"], baseline[:, i], label="Cycle 0 baseline")
        ax.plot(ORDER_GRID, scored[:, i], label="Scored windows")
        ax.set(title=channel, ylabel=f"Power ({unit})")
        ax.legend()
    axes[-1].set(xlabel="Rotation order (f / f1)", xlim=(0, ORDER_GRID[-1]))
    save_plot(fig, motor, "score_spectra")


def score(motor, model_path, sources):
    """Apply the saved model without refitting and append one result per source."""
    model = json.loads(model_path.read_text())
    if model["motor"] != motor or model["probe_v"] != PROBE_V:
        raise ValueError(f"{model_path} does not contain the 1.0 V baseline for {motor}")
    names = model["feature_names"]
    parameters = model_parameters(model)
    thresholds = np.array([model["thresholds"][metric] for metric in METRICS])
    timestamp = datetime.now(timezone.utc).isoformat()
    rows, spectra, traces, heatmap = [], [], {}, {}
    for source, path, cycle in sources:
        table, power = extract_recording(source, path, model["search_band_hz"])
        row = dict(scored_at=timestamp, motor=motor, source=source, cycle=cycle,
                   windows=len(table), euclidean_threshold=thresholds[0],
                   mahalanobis_threshold=thresholds[1], verdict="NO DATA")
        if not table.empty:
            z, values = distances(table, names, *parameters)
            medians = np.median(values, axis=0)
            fractions = (values > thresholds).mean(axis=0)
            heatmap[source], detail = top_features(z, names)
            traces[source] = (table.time_s, values)
            spectra.append(power)
            unhealthy = is_unhealthy(values[:, 1], thresholds[1])
            row.update(euclidean_median=medians[0], mahalanobis_median=medians[1],
                       alarm_fraction=fractions[1], rpm_est_median=table.rpm_est.median(),
                       current_mean_adc_median=table.current_mean_adc.median(),
                       top_features=detail, verdict="UNHEALTHY" if unhealthy else "HEALTHY")
            print(f"  Above threshold · Euclidean {fractions[0]:.1%}, "
                  f"Mahalanobis {fractions[1]:.1%} · {detail}")
        rows.append(row)

    output = DATA / "health_monitoring_results.csv"
    with output.open("a", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=RESULT_COLUMNS)
        if file.tell() == 0:
            writer.writeheader()
        writer.writerows(rows)
    summary = pd.DataFrame(rows).reindex(columns=[
        "source", "windows", "euclidean_median", "mahalanobis_median", "alarm_fraction",
        "rpm_est_median", "current_mean_adc_median", "verdict",
    ])
    print(summary.to_string(index=False, na_rep="—", float_format=lambda number: f"{number:.3f}"))
    if traces:
        plot_scores(motor, model, traces, heatmap, spectra)
    else:
        print("No usable windows to plot.")


def main():
    """Parse the two command forms and dispatch to baseline fitting or scoring."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    fit_parser = commands.add_parser("fit", help="fit a cycle 0 baseline")
    fit_parser.add_argument("--motor", required=True)
    score_parser = commands.add_parser("score", help="apply an existing baseline")
    score_parser.add_argument("--motor", required=True)
    score_parser.add_argument("--cycle", type=int)
    score_parser.add_argument("files", nargs="*", type=Path, metavar="FILE.csv")
    args = parser.parse_args()
    if not args.motor.replace("_", "").replace("-", "").isalnum():
        parser.error("--motor must contain only letters, numbers, hyphens, or underscores")
    if args.command == "score" and (args.cycle is not None) == bool(args.files):
        score_parser.error("supply either --cycle or one or more CSV paths")

    model_path = DATA / "models" / f"{args.motor}_baseline.json"
    try:
        if args.command == "fit":
            fit(args.motor, model_path)
        else:
            sources = (logged_sources(args.motor, args.cycle) if args.cycle is not None else
                       [(str(path), path, None) for path in args.files])
            score(args.motor, model_path, sources)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
