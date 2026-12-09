"""Compile the firmware scorer on the host and compare it with the Python reference.

Run with .venv/bin/python -m unittest discover -s tests -p test_health_math.py.
Set HEALTH_MODEL to select another baseline JSON. Set HEALTH_MATH_REFERENCE
to a saved health_math.h to require identical old and new output.
"""

import csv
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import numpy as np
import pandas as pd

from analysis.core import health_index as health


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
        cls.work = Path(cls.scratch.name)
        cls.model_path = Path(os.environ.get("HEALTH_MODEL", health.DATA / "models/M04_baseline.json"))
        cls.model = json.loads(cls.model_path.read_text())
        cls.generated = cls.work / "model.h"
        subprocess.run([
            sys.executable, str(ROOT / "analysis/core/export_model.py"),
            "--model", str(cls.model_path), "--output", str(cls.generated),
        ], check=True)
        cls.host = cls.compile_host("current", ROOT / "include/health_math.h")
        cls.integer_host = cls.compile_host("integer", ROOT / "include/health_math.h",
                                            "-DHEALTH_INTEGER_TIMESTAMPS")
        old_header = os.environ.get("HEALTH_MATH_REFERENCE")
        cls.reference = cls.compile_host("reference", Path(old_header)) if old_header else None

    @classmethod
    def compile_host(cls, name, scorer, *flags):
        folder = cls.work / name
        folder.mkdir()
        shutil.copyfile(scorer, folder / "health_math.h")
        shutil.copyfile(cls.generated, folder / "model.h")
        host = folder / "health_math_host"
        subprocess.run([
            os.environ.get("CXX", "c++"), "-std=c++11", "-O2", "-Wall", "-Wextra",
            *flags, "-I", str(folder), str(ROOT / "tests/health_math_host.cpp"),
            "-o", str(host),
        ], check=True)
        return host

    def run_host(self, samples, max_windows=None, *, binary=None, compare_reference=False):
        options = [] if max_windows is None else [str(max_windows)]
        result = subprocess.run([str(binary or self.host), *options], input=samples,
                                text=True, capture_output=True, check=True)
        if compare_reference and self.reference:
            previous = subprocess.run([str(self.reference), *options], input=samples,
                                      text=True, capture_output=True, check=True)
            self.assertEqual(result.stdout, previous.stdout)
        summary, *rows = result.stdout.splitlines()
        values = np.array([[float(value) for value in row.split()] for row in rows]).reshape(-1, 4)
        return summary.split(), values

    def test_recorded_windows_match_python(self):
        runs = pd.read_csv(health.DATA / "runs.csv")
        selected = runs[runs.motor.isin(("M02", "M03", "M04")) & (runs.probe_v == 1.0)]
        self.assertEqual(set(selected.motor), {"M02", "M03", "M04"})
        model = self.model
        parameters = [np.asarray(model[key]) for key in ("mu", "sigma", "R_inv")]
        for motor, group in selected.groupby("motor"):
            worst = np.zeros(2)
            windows = 0
            for run_id in group.run_id:
                with self.subTest(run=run_id):
                    path = health.DATA / "runs" / f"{run_id}.csv"
                    summary, actual = self.run_host("".join(host_input(path)), compare_reference=True)
                    table, _ = health.extract_recording(run_id, path, model["search_band_hz"])
                    _, expected = health.distances(table, model["feature_names"], *parameters)
                    np.testing.assert_array_equal(actual[:, 0], table.window)
                    np.testing.assert_allclose(actual[:, 1:3], expected, rtol=0.01, atol=1e-10)
                    np.testing.assert_allclose(actual[:, 3], table.rpm_est, rtol=0.01)
                    if table.empty:
                        self.assertIn(summary[0], ("NO_DATA", "NO_SPEED"))
                        continue
                    medians = np.median(expected, axis=0)
                    threshold = model["thresholds"]["mahalanobis"]
                    unhealthy = medians[1] > threshold or (expected[:, 1] > threshold).mean() > 0.5
                    self.assertEqual(summary[0], "UNHEALTHY" if unhealthy else "HEALTHY")
                    np.testing.assert_allclose(
                        [float(value) for value in summary[1:4]],
                        [*medians, table.rpm_est.median()], rtol=0.01,
                    )
                    nonzero = expected != 0
                    relative = np.divide(np.abs(actual[:, 1:3] - expected), np.abs(expected),
                                         out=np.zeros_like(expected), where=nonzero)
                    worst = np.maximum(worst, relative.max(axis=0))
                    windows += len(table)
            comparison = " Identical before and after." if self.reference else ""
            print(f"{motor} with {model['motor']} baseline: {len(group)} recordings, "
                  f"{windows} matched windows. Max relative error: Euclidean {100 * worst[0]:.3g}%, "
                  f"Mahalanobis {100 * worst[1]:.3g}%.{comparison}")

    def test_integer_timestamp_scratch_matches_double_with_long_gap(self):
        path = health.DATA / "runs/M02_C0_V10_R1.csv"
        samples = []
        # Use integral device-style timestamps and inject one gap above uint16_t range.
        for index, line in enumerate(host_input(path)):
            _, az, adc = line.split()
            time_us = index * 1000 + (70000 if index >= 3500 else 0)
            samples.append(f"{time_us} {az} {adc}\n")
        samples = "".join(samples)
        expected_summary, expected = self.run_host(samples, 5)
        actual_summary, actual = self.run_host(samples, 5, binary=self.integer_host)
        self.assertEqual(expected_summary[4], "1")
        self.assertEqual(actual_summary, expected_summary)
        np.testing.assert_array_equal(actual, expected)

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


if __name__ == "__main__":
    unittest.main()
