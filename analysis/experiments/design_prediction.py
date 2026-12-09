"""Design-stage prediction versus measurement.

(a) Predicted response of the 10k/10k + 100 nF anti-aliasing filter.
(b) Predicted 6X ripple frequency (rpm / 10) against the 6X peaks measured on
    the encoder-fitted M02 runs. Writes data/plots/design_prediction.png.
"""

from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np

from validate_speed import collect_windows

DATA = Path(__file__).resolve().parents[2] / "data"
FC = 1 / (2 * np.pi * 5e3 * 100e-9)  # Thevenin 5 kOhm with 100 nF: about 318 Hz
NYQUIST = 500                         # Hz, half the 1 kHz sample rate
RATED_RPM = (6250, 12200)             # datasheet speed range

fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.2), layout="constrained")

# (a) First-order low-pass: |H| = 1 / sqrt(1 + (f / fc)^2), in dB.
f = np.logspace(1, 3, 400)
ax1.semilogx(f, -10 * np.log10(1 + (f / FC) ** 2), color="tab:blue", label="Predicted RC response")
ax1.axvspan(350, 495, color="tab:orange", alpha=0.2, label="6X search band at 1 V")
ax1.axvline(FC, color="0.4", linestyle=":", label=f"$f_c$ = {FC:.0f} Hz")
ax1.axvline(NYQUIST, color="tab:red", linestyle="--", label="Nyquist (500 Hz)")
ax1.set(title="(a) Anti-aliasing filter", xlabel="Frequency (Hz)", ylabel="Gain (dB)")
ax1.legend(fontsize=8)

# (b) 6X = 6 commutation events x (rpm / 60) = rpm / 10.
table, _ = collect_windows(DATA / "encoder_baseline", include_refit=False)
table = table.dropna(subset=["rpm_est"])
rpm = np.linspace(0, RATED_RPM[1], 2)
ax2.plot(rpm, rpm / 10, color="0.3", label="Predicted 6X = rpm / 10")
ax2.scatter(table.rpm_enc, table.rpm_est / 10, s=12, color="tab:orange",
            label=f"Measured 6X peak, M02 ({len(table)} windows)")
ax2.axhline(NYQUIST, color="tab:red", linestyle="--", label="Nyquist (500 Hz)")
ax2.axvspan(*RATED_RPM, color="0.85", label="Rated speed range")
ax2.set(title="(b) Commutation ripple frequency", xlabel="Encoder speed (rpm)",
        ylabel="6X frequency (Hz)")
ax2.legend(fontsize=8)

fig.savefig(DATA / "plots" / "design_prediction.png", dpi=200)
print(f"fc = {FC:.1f} Hz, gain at 500 Hz = {-10 * np.log10(1 + (NYQUIST / FC) ** 2):.1f} dB, "
      f"{len(table)} measured windows")
