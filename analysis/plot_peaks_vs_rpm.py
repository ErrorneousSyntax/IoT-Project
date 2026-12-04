"""Plot the strongest detected M02 peaks against mean window RPM."""

import csv
from pathlib import Path

import matplotlib.pyplot as plt


def main():
    data_dir = Path(__file__).resolve().parents[1] / "data"
    peak_files = sorted((data_dir / "features").glob("M02_*_multimodal_peaks.csv"))
    if not peak_files:
        raise SystemExit(f"No M02 peak CSVs found in {data_dir / 'features'}")

    # Keep the largest reported amplitude for each recording, window and channel.
    # A window-channel combination with no detected peaks has no row to plot.
    strongest = {}
    for path in peak_files:
        with path.open(newline="") as file:
            for row in csv.DictReader(file):
                key = (row["run_id"], int(row["window"]), row["axis"])
                amplitude = float(row["peak_amplitude"])
                if key not in strongest or amplitude > strongest[key][2]:
                    strongest[key] = (
                        float(row["mean_rpm"]),
                        float(row["peak_frequency_hz"]),
                        amplitude,
                    )

    if not strongest:
        raise SystemExit("The M02 peak CSVs contain no detected peaks")

    channels = (
        ("adc_raw", "Current (adc_raw)", "ADC counts"),
        ("ax", "Vibration X", "nominal g"),
        ("ay", "Vibration Y", "nominal g"),
        ("az", "Vibration Z", "nominal g"),
    )
    run_ids = sorted({run_id for run_id, _, _ in strongest})
    colors = plt.get_cmap("tab20").colors
    fig, axes = plt.subplots(4, 2, figsize=(12, 13), sharex=True)
    fig.subplots_adjust(top=0.83, bottom=0.06, hspace=0.45, wspace=0.30)
    fig.suptitle("M02 strongest detected peaks vs. mean RPM", fontsize=17)
    fig.text(0.5, 0.949, "The strongest peak can switch between harmonics.",
             ha="center")

    legend_points = {}
    for (channel, title, unit), (frequency_ax, amplitude_ax) in zip(channels, axes):
        for index, run_id in enumerate(run_ids):
            points = [
                peak for (run, _, axis), peak in strongest.items()
                if run == run_id and axis == channel
            ]
            if not points:
                continue
            rpm, frequency, amplitude = zip(*points)
            color = colors[index % len(colors)]
            marker = frequency_ax.scatter(rpm, frequency, color=color, s=24)
            amplitude_ax.scatter(rpm, amplitude, color=color, s=24)
            legend_points[run_id] = marker

        frequency_ax.set(title=f"{title} frequency", ylabel="Frequency (Hz)")
        amplitude_ax.set(title=f"{title} amplitude", ylabel=f"Amplitude ({unit})")
        for ax in (frequency_ax, amplitude_ax):
            ax.set_axisbelow(True)
            ax.grid(color="0.9", linewidth=0.7)

    for ax in axes[-1]:
        ax.set_xlabel("Mean RPM")
    fig.legend([legend_points[run_id] for run_id in run_ids], run_ids,
               title="Recording ID", loc="upper center", bbox_to_anchor=(0.5, 0.941),
               ncols=5, frameon=False)

    output = data_dir / "plots" / "M02_peaks_vs_rpm.png"
    output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output, dpi=180)
    print(f"Saved {len(strongest)} strongest peaks across {len(run_ids)} recordings to {output}",
          flush=True)
    plt.show()


if __name__ == "__main__":
    main()
