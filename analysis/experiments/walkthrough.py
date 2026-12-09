"""Study aid: follow ONE 2 s window from raw samples to a health distance.

Pipeline: not part of it. Same maths as health_index.py, written as one straight script. Run from the project folder:
    .venv/bin/python analysis/experiments/walkthrough.py data/runs/M02_C1_V10_R3.csv data/models/M02_baseline.json
"""

import json
import sys

import numpy as np
import pandas as pd

recording, model_file = sys.argv[1:3]

# 1. READ. Skip the first 2 s while the motor settles, then take 2000 samples (2 s at 1 kHz).
data = pd.read_csv(recording)
data = data[data.time_us >= data.time_us.iloc[0] + 2_000_000].iloc[:2000]
time_us, az, current = (data[name].to_numpy(float) for name in ("time_us", "az", "adc_raw"))
print(f"1. {len(az)} samples, az mean {az.mean():.3f} g (mostly gravity)")

# 2. CENTRE. Remove the average, so gravity and the sensor offset do not swamp the FFT.
az = az - az.mean()
current = current - current.mean()

# 3. SPECTRUM. Hann fades both ends to zero. The FFT then gives power every 0.5 Hz, up to 500 Hz.
hann = np.hanning(2000)
seconds_per_sample = np.median(np.diff(time_us)) / 1e6
frequency = np.fft.rfftfreq(2000, seconds_per_sample)


def spectrum(signal):
    """Turn 2000 samples into power at 1001 frequencies."""
    power = np.abs(np.fft.rfft(signal * hann)) ** 2 / (2000 * np.sum(hann**2))
    power[1:-1] *= 2  # Add back the mirrored negative frequencies.
    return power


az_power, current_power = spectrum(az), spectrum(current)
print(f"3. {len(frequency)} frequencies, {frequency[1]:.2f} Hz apart")

# 4. SPEED. The tallest current peak from 350 to 495 Hz is the ripple: 6 per turn.
band = np.flatnonzero((frequency >= 350) & (frequency <= 495))
peak = band[np.argmax(current_power[band])]
# Fit a parabola through the peak and its two neighbours, to place it between the 0.5 Hz steps.
left, middle, right = np.log(current_power[peak - 1:peak + 2])
shift = 0.5 * (left - right) / (left - 2 * middle + right)
ripple_hz = frequency[peak] + shift * frequency[1]
turns_per_second = ripple_hz / 6
print(f"4. Ripple {ripple_hz:.2f} Hz / 6 = {turns_per_second:.2f} turns/s = {60 * turns_per_second:.0f} rpm")


# 5. FEATURES. Add up the power close to 1X, 2X ... 6X of the motor's own speed.
def energy(power, order):
    """Add up the power (1001,) close to one multiple of motor speed, as log10."""
    if order * turns_per_second > 480:
        return np.nan  # Too close to the 500 Hz limit.
    low = (order - 0.1) * turns_per_second
    high = min((order + 0.1) * turns_per_second, 480)
    return np.log10(power[(frequency >= low) & (frequency <= high)].sum() + 1e-12)


az_rms = np.sqrt(np.mean(az**2))
features = {f"az_log_energy_{order}X": energy(az_power, order) for order in range(1, 7)}
features["az_rms"] = az_rms                              # Overall vibration size.
features["current_log_energy_6X"] = energy(current_power, 6)
features["current_log_energy_12X"] = energy(current_power, 12)
features["current_rms"] = np.sqrt(np.mean(current**2))

# 6. COMPARE. z = how many normal spreads each feature is from the healthy average.
model = json.load(open(model_file))
x = np.array([features[name] for name in model["feature_names"]])
z = np.nan_to_num((x - model["mu"]) / model["sigma"])  # A missing feature counts as normal.
for name, value, score in zip(model["feature_names"], x, z):
    print(f"   {name:24s} {value:9.4f}   z = {score:+.1f}")

# 7. ONE NUMBER. Mahalanobis also uses R_inv, so features that rise together are not double counted.
euclidean = np.sqrt(z @ z)
mahalanobis = np.sqrt(z @ np.array(model["R_inv"]) @ z)
limit = model["thresholds"]["mahalanobis"]
print(f"7. Euclidean {euclidean:.2f}, Mahalanobis {mahalanobis:.2f}, limit {limit:.2f}:",
      "UNHEALTHY" if mahalanobis > limit else "HEALTHY")
