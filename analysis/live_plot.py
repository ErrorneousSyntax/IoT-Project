
import serial
import numpy as np
import matplotlib.pyplot as plt
from matplotlib.animation import FuncAnimation
from collections import deque

PORT = "/dev/cu.usbserial-0001"
BAUD = 921600

WINDOW_SECONDS = 1.0
MAX_FREQ = 250  # Hz
MAX_SAMPLES = 3000

ser = serial.Serial(PORT, BAUD, timeout=0.01)

times = deque(maxlen=MAX_SAMPLES)
ax_data = deque(maxlen=MAX_SAMPLES)
ay_data = deque(maxlen=MAX_SAMPLES)
az_data = deque(maxlen=MAX_SAMPLES)

fig, (ax_time, ax_fft) = plt.subplots(
    2, 1, figsize=(11, 8)
)

# Live acceleration plot
line_x, = ax_time.plot([], [], label="X")
line_y, = ax_time.plot([], [], label="Y")
line_z, = ax_time.plot([], [], label="Z")

ax_time.set_title("Live MPU6050 Acceleration")
ax_time.set_xlabel("Time relative to now (s)")
ax_time.set_ylabel("Acceleration (g)")
ax_time.legend()
ax_time.grid(True)

# FFT plot
fft_x, = ax_fft.plot([], [], label="X")
fft_y, = ax_fft.plot([], [], label="Y")
fft_z, = ax_fft.plot([], [], label="Z")

ax_fft.set_title("FFT - Last 1 Second")
ax_fft.set_xlabel("Frequency (Hz)")
ax_fft.set_ylabel("Amplitude (g)")
ax_fft.set_xlim(0, MAX_FREQ)
ax_fft.legend()
ax_fft.grid(True)

def update(frame):

    # Read serial data
    count = 0
    while ser.in_waiting and count < 2000:
        count += 1

        try:
            values = ser.readline().decode(
                errors="ignore"
            ).strip().split(",")

            if len(values) != 7:
                continue

            t, x, y, z, gx, gy, gz = map(float, values)

            times.append(t / 1_000_000)  # microseconds -> seconds
            ax_data.append(x)
            ay_data.append(y)
            az_data.append(z)

        except ValueError:
            continue

    if len(times) < 10:
        return

    t = np.array(times)
    signals = np.array([
        ax_data, ay_data, az_data
    ], dtype=float)

    # Select last 1 second
    mask = t >= t[-1] - WINDOW_SECONDS

    t_window = t[mask]
    data = signals[:, mask]

    # Update time-domain plot
    relative_time = t_window - t_window[-1]

    for line, signal in zip(
        [line_x, line_y, line_z], data
    ):
        line.set_data(relative_time, signal)

    ax_time.set_xlim(-WINDOW_SECONDS, 0)
    ax_time.relim()
    ax_time.autoscale_view(scalex=False)

    # Need enough samples for a meaningful FFT
    if len(t_window) < 20:
        return

    # Estimate actual sampling frequency
    dt = np.diff(t_window)
    dt = dt[dt > 0]

    if len(dt) == 0:
        return

    fs = 1.0 / np.median(dt)

    # FFT assumes uniform sampling.
    # Interpolate onto a regular time grid.
    uniform_t = np.arange(
        t_window[0], t_window[-1], 1.0 / fs
    )

    if len(uniform_t) < 20:
        return

    uniform_data = np.array([
        np.interp(uniform_t, t_window, signal)
        for signal in data
    ])

    N = len(uniform_t)

    # Remove DC offset (e.g. gravity)
    uniform_data -= np.mean(
        uniform_data, axis=1, keepdims=True
    )

    # Hann window reduces spectral leakage
    window = np.hanning(N)
    windowed = uniform_data * window

    # Real FFT along time axis
    spectrum = np.fft.rfft(windowed, axis=1)

    frequencies = np.fft.rfftfreq(
        N, d=1.0 / fs
    )

    # One-sided amplitude spectrum
    amplitudes = (
        2.0 * np.abs(spectrum) / np.sum(window)
    )
    amplitudes[:, 0] /= 2.0

    if N % 2 == 0:
        amplitudes[:, -1] /= 2.0

    # Update FFT curves
    for line, amplitude in zip(
        [fft_x, fft_y, fft_z], amplitudes
    ):
        line.set_data(frequencies, amplitude)

    ax_fft.relim()
    ax_fft.autoscale_view(scalex=False)

    ax_fft.set_title(
        f"FFT - Last 1 Second | "
        f"Sampling rate: {fs:.0f} Hz | "
        f"Resolution: {fs/N:.1f} Hz"
    )

animation = FuncAnimation(
    fig,
    update,
    interval=100,
    cache_frame_data=False
)

plt.tight_layout()

try:
    plt.show()
finally:
    ser.close()
