"""Compare sensor choices, distance metrics and shrinkage on the cycle 0 and 1 recordings.

Pipeline: report analysis, using the M02 and M03 development recordings only.
Prints a table and saves nothing.

False alarms are nested: each healthy recording is scored by a model AND a threshold
built only from the other healthy recordings of the same motor.
"""

import contextlib
import io
from pathlib import Path
import sys

import numpy as np
import pandas as pd

# health_index.py lives in the neighbouring core folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import health_index as health

VIBRATION = [name for name in health.SCORE_FEATURES if name.startswith("az_")]
CURRENT = [name for name in health.SCORE_FEATURES if name.startswith("current_")]
FEATURE_SETS = {"vibration": VIBRATION, "current": CURRENT, "both": VIBRATION + CURRENT}
PROBE_WINDOWS = 5  # The ESP32 gives one verdict per five windows.


def load(motor, cycle):
    """Return one feature table per recording."""
    tables = []
    for source, path, _ in health.logged_sources(motor, cycle):
        with contextlib.redirect_stdout(io.StringIO()):
            table, _ = health.extract_recording(source, path, health.SEARCH_BAND)
        if len(table):
            tables.append(table)
    return tables


def fit(tables, features):
    """Fit on the chosen features only. Blank columns are dropped by fit_model."""
    data = pd.concat(tables).copy()
    data[[name for name in health.SCORE_FEATURES if name not in features]] = np.nan
    return health.fit_model(data)


def threshold(tables, features):
    """95th percentile of leave-one-recording-out distances, one value per metric."""
    held_out = [
        health.distances(table, *fit(tables[:i] + tables[i + 1:], features))[1]
        for i, table in enumerate(tables)
    ]
    return np.percentile(np.concatenate(held_out), health.PERCENTILE, axis=0)


def verdicts(values, limit):
    """Apply the firmware rule to consecutive groups of five windows, for each metric.

    values is (windows, 2 metrics) and limit is (2,). Returns one (2,) mask per group.
    """
    groups = [values[i:i + PROBE_WINDOWS]
              for i in range(0, len(values) - PROBE_WINDOWS + 1, PROBE_WINDOWS)]
    return [(np.median(g, axis=0) > limit) | ((g > limit).mean(axis=0) > 0.5) for g in groups]


def evaluate(healthy, aged, features):
    """Return window and probe alarm rates plus aged median distance / threshold."""
    false_windows, false_probes = [], []
    for i, table in enumerate(healthy):
        others = healthy[:i] + healthy[i + 1:]
        limit = threshold(others, features)
        values = health.distances(table, *fit(others, features))[1]
        false_windows.append(values > limit)
        false_probes += verdicts(values, limit)
    model, limit = fit(healthy, features), threshold(healthy, features)
    scored = [health.distances(table, *model)[1] for table in aged]
    detected = [verdict for values in scored for verdict in verdicts(values, limit)]
    everything = np.concatenate(scored)
    return (np.concatenate(false_windows).mean(axis=0), np.sum(false_probes, axis=0),
            len(false_probes), (everything > limit).mean(axis=0), np.sum(detected, axis=0),
            len(detected), np.median(everything, axis=0) / limit)


def main():
    """Evaluate every sensor set and shrinkage value on both motors."""
    rows = []
    for motor in ("M02", "M03"):
        healthy, aged = load(motor, 0), load(motor, 1)
        cases = [(name, 0.2) for name in FEATURE_SETS] + [("both", s) for s in (0.05, 0.1, 0.4, 0.8)]
        for name, shrinkage in cases:
            health.SHRINKAGE = shrinkage
            fw, fp, nh, dw, dp, na, ratio = evaluate(healthy, aged, FEATURE_SETS[name])
            for i, metric in enumerate(health.METRICS):
                if metric == "euclidean" and shrinkage != 0.2:
                    continue  # Shrinkage does not affect Euclidean distance.
                rows.append(dict(motor=motor, sensors=name, metric=metric, shrinkage=shrinkage,
                                 false_windows=f"{fw[i]:.1%}", false_probes=f"{fp[i]}/{nh}",
                                 aged_windows=f"{dw[i]:.1%}", aged_probes=f"{dp[i]}/{na}",
                                 aged_distance_over_threshold=round(ratio[i], 2)))
    print(pd.DataFrame(rows).to_string(index=False))


if __name__ == "__main__":
    main()
