import argparse
import csv
from pathlib import Path
import numpy as np
from dashboard import spectrum

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input", help="Recorded CSV file")
    parser.add_argument("--run-id", required=True, help="Unique recording ID")
    args = parser.parse_args()

    data = np.atleast_1d(
        np.genfromtxt(args.input, delimiter=",", names=True)
    )

    time_s = data["time_us"] / 1_000_000
    intervals = np.diff(time_s)
    valid_intervals = intervals[
        np.isfinite(intervals) & (intervals > 0)
    ]

    if len(valid_intervals) == 0:
        raise ValueError("No valid timestamp intervals")

    typical_interval = np.median(valid_intervals)
    sample_rate = 1 / typical_interval

    samples_per_window = round(sample_rate * 2)
    window_count = len(data) // samples_per_window

    print(f"Samples: {len(data)}")
    print(f"Sampling rate: {sample_rate:.2f} Hz")
    print(f"Samples per 2-second window: {samples_per_window}")
    print(f"Complete windows: {window_count}")
    peak_rows = []  
    for i in range(window_count):
        start = i * samples_per_window
        window = data[start:start + samples_per_window]
        # Include neighbours to catch errors at window boundaries.
        end = start + samples_per_window
        check_times = time_s[max(0, start - 1):min(len(data), end + 1)]
        spacing = np.diff(check_times)

        bad_timing = (
            not np.all(np.isfinite(check_times))
            or np.any(check_times < 0)
            or np.any(np.abs(spacing - typical_interval)
                      > 0.2 * typical_interval)
        )

        bad_values = any(
            not np.all(np.isfinite(window[name]))
            for name in ("ax", "ay", "az", "adc_raw", "rpm")
        )

        if bad_timing or bad_values:
            print(
                f"WARNING: skipping window {i + 1}, "
                f"CSV lines {start + 2}–{end + 1}: "
                "invalid values or timestamp spacing"
            )
            continue
        
        rpm = window["rpm"].mean()
        print(f"\nWindow {i + 1}: RPM = {rpm:.1f}, rotation = {rpm / 60:.2f} Hz")

        t = window["time_us"] / 1_000_000
        channels = ("ax", "ay", "az", "adc_raw")
        signals = np.array([window[name] for name in channels])

        result, info = spectrum(t, signals)
        if result is None:
            print(info)
            continue

        frequencies, amplitudes = result
        
        for axis, amplitude in zip(channels, amplitudes):
            unit = "ADC counts" if axis == "adc_raw" else "nominal g"
            # Local maxima: higher than neighbouring FFT bins.
            candidates = np.where(
                (amplitude[1:-1] > amplitude[:-2])
                & (amplitude[1:-1] >= amplitude[2:])
            )[0] + 1

            # Initial screening settings, adjustable later.
            candidates = candidates[
                (frequencies[candidates] >= 5.0)
                & (amplitude[candidates] >= 0.05 * amplitude.max())
            ]

            # Rank by amplitude and keep peaks at least 2 Hz apart.
            ranked = candidates[np.argsort(amplitude[candidates])[::-1]]
            selected = []

            for index in ranked:
                if all(
                    abs(frequencies[index] - frequencies[j]) >= 2.0
                    for j in selected
                ):
                    selected.append(index)
                if len(selected) == 5:
                    break

            print(f"  {axis}:")
            for index in selected:
                frequency = frequencies[index]
                order = frequency / (rpm / 60) if rpm > 0 else np.nan
                peak_rows.append({
                    "run_id": args.run_id,
                    "window": i + 1,
                    "axis": axis,
                    "mean_rpm": rpm,
                    "peak_frequency_hz": frequency,
                    "peak_amplitude": amplitude[index],
                    "amplitude_unit": unit,
                    "rotation_order": order
                })
                print(
                    f"    {frequency:.2f} Hz | "
                    f"{amplitude[index]:.5f} {unit} | "
                    f"{order:.2f}× rotation"
                )
        output = Path(args.input).with_name(
        Path(args.input).stem + "_multimodal_peaks.csv"
    )

    fields = [
        "run_id", "window", "axis", "mean_rpm",
        "peak_frequency_hz", "peak_amplitude",
        "amplitude_unit", "rotation_order",
    ]

    with output.open("x", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(peak_rows)

    print(f"\nSaved peaks to {output}")


if __name__ == "__main__":
    main()