import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
import numpy as np

spec = importlib.util.spec_from_file_location('dashboard', Path(__file__).parents[1] / 'analysis/experiments/dashboard.py')
dashboard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dashboard)


class DashboardTests(unittest.TestCase):
    def test_measured_rate_and_amplitude(self):
        t = np.arange(2000) / 800
        result, _ = dashboard.spectrum(t, [2 * np.sin(2 * np.pi * 40 * t)])
        freq, amplitude = result
        peak = np.argmax(amplitude[0])
        self.assertAlmostEqual(freq[peak], 40, places=5)
        self.assertAlmostEqual(amplitude[0, peak], 2, places=3)

    def test_gap_and_duplicate_withhold_fft(self):
        t = np.arange(100) / 1000
        for broken in (np.delete(t, 50), np.insert(t, 50, t[49])):
            self.assertIsNone(dashboard.spectrum(broken, [np.ones(len(broken))])[0])

    def test_reader_records_both_sensors_and_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'input.csv'
            output = Path(folder) / 'output.csv'
            source.write_text('time_us,ax,ay,az,gx,gy,gz,adc_raw\n1000,0,0,1,0,0,0,2048\n2000,0,0,1,0,0,0,2049\n')
            args = SimpleNamespace(input=str(source), record=str(output), time_unit='us', duration=None)
            reader = dashboard.Reader(args)
            reader.run()
            self.assertEqual(reader.samples.qsize(), 2)
            self.assertEqual(reader.samples.get()[0], .001)
            saved = output.read_bytes()
            self.assertIn(b'adc_raw', saved)
            reader = dashboard.Reader(args)
            reader.run()
            self.assertIn('Input stopped', reader.message)
            self.assertEqual(output.read_bytes(), saved)


if __name__ == '__main__':
    unittest.main()
