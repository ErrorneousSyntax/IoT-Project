"""Compile the firmware scorer on the host and compare it with the Python reference.

Run with .venv/bin/python -m unittest discover -s tests -p test_health_math.py.
"""

import csv
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import numpy as np

from analysis import health_index as health


ROOT = Path(__file__).resolve().parents[1]


def host_input(path):
    """Apply the reference CSV parse policy before passing numeric samples to C++."""
    with path.open(newline="") as file:
        header = next(csv.reader(file))
        required = [header.index(name) for name in health.RAW_COLUMNS]
        for line in file:
            try:
                fields = next(csv.reader([line], strict=True))
                raw = [float(fields[index]) for index in required]
            except (csv.Error, IndexError, ValueError):
                continue
            # The ESP32 retains only az and ADC. Mark az invalid in the host
            # adapter when an unused channel makes a CSV window invalid.
            az = raw[3] if np.isfinite(raw[1:7]).all() else np.nan
            yield f"{raw[0]} {az} {raw[7]}\n"


class HealthMathTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.host = Path(cls.scratch.name) / "health_math_host"
        subprocess.run([
            os.environ.get("CXX", "c++"), "-std=c++11", "-O2", "-Wall", "-Wextra",
            "-I", str(ROOT / "include"), str(ROOT / "tests/health_math_host.cpp"),
            "-o", str(cls.host),
        ], check=True)
        cls.model = json.loads((health.DATA / "models/M02_baseline.json").read_text())

    def run_host(self, samples, max_windows=None):
        command = [str(self.host)]
        if max_windows is not None:
            command.append(str(max_windows))
        result = subprocess.run(command, input=samples, text=True, capture_output=True, check=True)
        summary, *rows = result.stdout.splitlines()
        values = np.array([[float(value) for value in row.split()] for row in rows]).reshape(-1, 4)
        return summary.split(), values

    def test_recorded_m02_windows_match_python(self):
        worst = np.zeros(2)
        recordings = 0
        windows = 0
        rejections = np.zeros(4, dtype=int)
        for cycle in (0, 1):
            for run_id, path, _ in health.logged_sources("M02", cycle):
                with self.subTest(run=run_id):
                    summary, actual = self.run_host("".join(host_input(path)))
                    model = self.model
                    table, _ = health.extract_recording(run_id, path, model["search_band_hz"])
                    _, expected = health.distances(
                        table, model["feature_names"], np.asarray(model["mu"]),
                        np.asarray(model["sigma"]), np.asarray(model["R_inv"]),
                    )
                    np.testing.assert_array_equal(actual[:, 0], table.window)
                    np.testing.assert_allclose(actual[:, 1:3], expected, rtol=0.01, atol=1e-10)
                    np.testing.assert_allclose(actual[:, 3], table.rpm_est, rtol=0.01)
                    medians = np.median(expected, axis=0)
                    threshold = model["thresholds"]["mahalanobis"]
                    unhealthy = medians[1] > threshold or (expected[:, 1] > threshold).mean() > 0.5
                    self.assertEqual(summary[0], "UNHEALTHY" if unhealthy else "HEALTHY")
                    np.testing.assert_allclose(
                        [float(value) for value in summary[1:4]],
                        [*medians, table.rpm_est.median()], rtol=0.01,
                    )
                    worst = np.maximum(worst, np.max(np.abs(actual[:, 1:3] / expected - 1), axis=0))
                    rejections += np.asarray(summary[4:], dtype=int)
                    windows += len(table)
                    recordings += 1
        print(f"{recordings} M02 recordings, {windows} matched windows. "
              f"Max relative error: Euclidean {100 * worst[0]:.3g}%, "
              f"Mahalanobis {100 * worst[1]:.3g}%. "
              f"C++ rejections (gap, knock, no peak, off-speed): {rejections.tolist()}")

    def test_no_data_no_speed_and_five_window_limit(self):
        summary, _ = self.run_host("")
        self.assertEqual(summary[0], "NO_DATA")
        flat = "".join(f"{i * 1000} 1 1400\n" for i in range(12000))
        summary, _ = self.run_host(flat, 5)
        self.assertEqual(summary[0], "NO_SPEED")
        self.assertEqual(int(summary[6]), 5)
        path = health.DATA / "runs/M02_C0_V10_R1.csv"
        summary, windows = self.run_host("".join(host_input(path)), 5)
        self.assertEqual(len(windows), 5)
        self.assertEqual(summary[0], "HEALTHY")


if __name__ == "__main__":
    unittest.main()
