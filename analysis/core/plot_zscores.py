"""Plot which features shifted in each flagged recording, as signed z-scores.

Pipeline: report figures. Reads a saved baseline plus recordings or the MQTT log.

z = (value - healthy mean) / healthy SD, using the mean and SD saved in the detector's
own baseline model. Each bar is the median z over a recording's 2 s windows.
z ignores covariance, so the bars do not add up to the Mahalanobis distance.

Run from the project folder:
    .venv/bin/python analysis/core/plot_zscores.py --motor M02 --cycle 1
    .venv/bin/python analysis/core/plot_zscores.py --motor M04 path/to/recording.csv
    .venv/bin/python analysis/core/plot_zscores.py --motor M04 --mqtt-log data/M04_mqtt.log --last 6
"""

import argparse
from datetime import datetime
import json
from pathlib import Path

import numpy as np
import pandas as pd

import health_index as health
from health_index import plt

VIBRATION_COLOUR, CURRENT_COLOUR = "#257de0", "#f47230"


def signed_z(table, model):
    """Return median z per feature, (features,). Missing from every window stays NaN."""
    # table[names] is (windows, features). mu and sigma are (features,), so they
    # broadcast across the windows.
    z = (table[model["feature_names"]] - model["mu"]) / model["sigma"]
    return z.median().to_numpy()


def flagged_recordings(model, sources):
    """Score raw recordings with the saved model and keep the UNHEALTHY ones."""
    parameters = health.model_parameters(model)
    limit = model["thresholds"]["mahalanobis"]
    flagged = []
    for source, path, _ in sources:
        table, _ = health.extract_recording(source, path, model["search_band_hz"])
        if table.empty:
            continue
        _, values = health.distances(table, model["feature_names"], *parameters)
        mahalanobis = values[:, 1]
        if health.is_unhealthy(mahalanobis, limit):
            flagged.append((Path(source).stem, np.median(mahalanobis), table.rpm_est.median(),
                            signed_z(table, model)))
    return flagged


def flagged_checks(model, log_path, motor):
    """Read UNHEALTHY live checks that carry feature values and used this same baseline."""
    names, limit = model["feature_names"], model["thresholds"]["mahalanobis"]
    flagged, no_features, other_baseline = [], 0, 0
    for line in log_path.read_text(errors="replace").splitlines():
        parts = line.split(" ", 2)
        if len(parts) < 3 or parts[1] != f"motors/{motor}/health":
            continue
        try:
            message = json.loads(parts[2])
        except ValueError:
            continue
        if message.get("verdict") != "UNHEALTHY":
            continue
        # A different threshold means the board was running a different baseline.
        if not np.isclose(message["threshold"], limit, rtol=1e-6):
            other_baseline += 1
            continue
        windows = message.get("windows")
        if not windows or len(windows[0]) != len(names):
            no_features += 1
            continue
        table = pd.DataFrame(windows, columns=names, dtype=float)
        time = datetime.fromtimestamp(float(parts[0])).strftime("%d %b %H:%M")
        flagged.append((f"{motor} {time}", message["distance"], message["rpm"],
                        signed_z(table, model)))
    print(f"{len(flagged)} usable flagged checks. Skipped {other_baseline} scored with another "
          f"baseline and {no_features} without feature values.")
    return flagged


def short_name(feature):
    """Turn az_log_energy_1X into 'Vibration 1X' and current_rms into 'Current RMS'."""
    sensor = "Vibration" if feature.startswith("az_") else "Current"
    return f"{sensor} {feature.rsplit('_', 1)[1].replace('rms', 'RMS')}"


def plot(flagged, model, output):
    """Draw one panel per flagged recording and one bar per feature.

    flagged holds (label, distance, rpm, z), where z is (features,).
    """
    names = model["feature_names"]
    limit = model["thresholds"]["mahalanobis"]
    colours = [VIBRATION_COLOUR if name.startswith("az_") else CURRENT_COLOUR for name in names]
    columns = min(4, len(flagged))
    rows = -(-len(flagged) // columns)  # Round up.
    fig, axes = plt.subplots(rows, columns, figsize=(2.3 * columns + 1.6, 2.9 * rows + 0.9),
                             sharex=True, sharey=True, squeeze=False, layout="constrained")
    positions = np.arange(len(names))
    furthest = max(3, np.nanmax(np.abs([item[3] for item in flagged])))
    for ax, (label, distance, rpm, z) in zip(axes.flat, flagged):
        ax.axvspan(-2, 2, color="#efefef", zorder=0)
        ax.axvline(0, color="#666666", linewidth=0.8)
        ax.barh(positions, np.nan_to_num(z), color=colours, height=0.65, zorder=2)
        for position in np.flatnonzero(np.isnan(z)):
            ax.text(0.2, position, "no data", va="center", fontsize=7, color="#666666")
        # Label only the largest shift, so the panel stays readable.
        top = np.nanargmax(np.abs(z))
        ax.annotate(f"{z[top]:+.1f}", (z[top], top), xytext=(3 if z[top] > 0 else -3, 0),
                    textcoords="offset points", va="center",
                    ha="left" if z[top] > 0 else "right", fontsize=8)
        ax.set_title(f"{label}\ndistance {distance:.1f}, {rpm:.0f} rpm", fontsize=9)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.tick_params(axis="y", length=0)
        ax.tick_params(labelsize=8)
    for ax in axes.flat[len(flagged):]:
        ax.set_visible(False)
    # The lowest visible panel in each column needs its own tick labels.
    for index in range(max(0, len(flagged) - columns), len(flagged)):
        axes.flat[index].tick_params(labelbottom=True)
    axes[0, 0].set_yticks(positions, [short_name(name) for name in names])
    axes[0, 0].invert_yaxis()
    axes[0, 0].set_xlim(-1.3 * furthest, 1.3 * furthest)
    fig.supxlabel("Median z (healthy standard deviations). Grey band: ±2", fontsize=9)
    fig.suptitle(f"Feature shift from the {model['motor']} healthy baseline "
                 f"(Mahalanobis limit {limit:.1f})", fontsize=10)
    output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output, dpi=200)
    plt.close(fig)


def main():
    """Parse the arguments, score the chosen source, print a table and save the plot."""
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--motor", required=True)
    parser.add_argument("--cycle", type=int, help="score this cycle from runs.csv")
    parser.add_argument("--mqtt-log", type=Path, help="use live checks from this log")
    parser.add_argument("--last", type=int, default=8, help="live checks to plot (default 8)")
    parser.add_argument("files", nargs="*", type=Path, metavar="FILE.csv")
    args = parser.parse_args()
    if sum((args.cycle is not None, args.mqtt_log is not None, bool(args.files))) != 1:
        parser.error("give exactly one of --cycle, --mqtt-log or CSV files")
    if args.last < 1:
        parser.error("--last must be at least 1")

    try:
        model = json.loads((health.DATA / "models" / f"{args.motor}_baseline.json").read_text())
        if args.mqtt_log:
            flagged = flagged_checks(model, args.mqtt_log, args.motor)[-args.last:]
            suffix = "live"
        elif args.cycle is not None:
            flagged = flagged_recordings(model, health.logged_sources(args.motor, args.cycle))
            suffix = f"C{args.cycle}"
        else:
            flagged = flagged_recordings(model, [(str(path), path, None) for path in args.files])
            suffix = "files"
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    if not flagged:
        print("No flagged recordings to plot.")
        return

    summary = pd.DataFrame([item[3] for item in flagged], index=[item[0] for item in flagged],
                           columns=[short_name(name) for name in model["feature_names"]])
    summary.insert(0, "rpm", [item[2] for item in flagged])
    summary.insert(0, "distance", [item[1] for item in flagged])
    print(summary.T.to_string(float_format=lambda number: f"{number:.1f}"))
    output = health.DATA / "plots" / "health" / f"{args.motor}_{suffix}_zscores.png"
    plot(flagged, model, output)
    print(f"Saved {output}")


if __name__ == "__main__":
    main()
