
import serial
import numpy as np
import matplotlib.pyplot as plt
from matplotlib.animation import FuncAnimation
from collections import deque

# ─── Configuration ─────────────────────────────
PORT = "/dev/cu.usbserial-0001"
BAUD = 115200

FS = 1000             # Sampling frequency (Hz)
WINDOW = 1000         # 1 second of data
FFT_MIN_FREQ = 5      # Ignore frequencies below 5 Hz

# ─── Data storage ──────────────────────────────
times = deque(maxlen=WINDOW)
values = deque(maxlen=WINDOW)

ser = serial.Serial(PORT, BAUD, timeout=0.01)
ser.reset_input_buffer()

# ─── Plot setup ────────────────────────────────
fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 7))

# Time-domain plot
line_time, = ax1.plot([], [], linewidth=1)

ax1.set_title("ACS712 Current Sensor - Live Data")
ax1.set_xlabel("Time (s)")
ax1.set_ylabel("ADC Reading")
ax1.set_xlim(-1, 0)
ax1.set_ylim(0, 4095)
ax1.grid(True)

# FFT plot
freqs = np.fft.rfftfreq(WINDOW, d=1 / FS)

line_fft, = ax2.plot(
    freqs,
    np.zeros(len(freqs)),
    linewidth=1
)

ax2.set_title("Live FFT - Current Signature")
ax2.set_xlabel("Frequency (Hz)")
ax2.set_ylabel("Amplitude (ADC counts)")
ax2.set_xlim(0, FS / 2)
ax2.grid(True)

peak_text = ax2.text(
    0.98, 0.95, "",
    transform=ax2.transAxes,
    ha="right",
    va="top",
    fontsize=11
)

plt.tight_layout()

# ─── Update function ───────────────────────────
def update(frame):

    # Read serial data
    for _ in range(200):
        if ser.in_waiting == 0:
            break

        raw = ser.readline().decode(
            errors="ignore"
        ).strip()

        try:
            t, adc = raw.split(",")
            times.append(int(t) / 1e6)
            values.append(int(adc))
        except (ValueError, UnicodeError):
            continue

    if not times:
        return line_time, line_fft, peak_text

    # ─── Time-domain plot ──────────────────────
    t0 = times[-1]

    line_time.set_data(
        [t - t0 for t in times],
        list(values)
    )

    # ─── FFT ───────────────────────────────────
    if len(values) == WINDOW:

        signal = np.array(values, dtype=float)

        # Remove DC offset
        signal -= np.mean(signal)

        # Apply Hann window
        window = np.hanning(WINDOW)
        signal_windowed = signal * window

        # FFT
        fft_values = np.fft.rfft(signal_windowed)

        # Single-sided amplitude spectrum
        amplitude = (
            2 * np.abs(fft_values) / np.sum(window)
        )

        # DC and Nyquist bins should not double
        amplitude[0] /= 2
        amplitude[-1] /= 2

        line_fft.set_ydata(amplitude)

        # Automatically scale amplitude axis
        ax2.set_ylim(
            0,
            max(np.max(amplitude) * 1.2, 1)
        )

        # Find dominant frequency above 5 Hz
        mask = freqs >= FFT_MIN_FREQ

        valid_freqs = freqs[mask]
        valid_amplitudes = amplitude[mask]

        peak_index = np.argmax(valid_amplitudes)
        peak_freq = valid_freqs[peak_index]
        peak_amp = valid_amplitudes[peak_index]

        peak_text.set_text(
            f"Peak: {peak_freq:.1f} Hz\n"
            f"Amplitude: {peak_amp:.1f} ADC"
        )

    return line_time, line_fft, peak_text


# ─── Start animation ───────────────────────────
ani = FuncAnimation(
    fig,
    update,
    interval=50,
    blit=False,
    cache_frame_data=False
)

try:
    plt.show()
finally:
    ser.close()
