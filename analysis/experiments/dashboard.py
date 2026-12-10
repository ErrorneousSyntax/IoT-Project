"""Live serial plots and CSV replay, for checking the sensors on the bench.

Pipeline: side tool, not used for the M04 results. Reads src/main.cpp output over USB.
The web dashboard is separate, in server_simple/static/. Run with --help for options.
"""
import argparse
import csv
import queue
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np

SCHEMAS = {2: ('time_us', 'adc_raw'),
           7: ('time_us', 'ax', 'ay', 'az', 'gx', 'gy', 'gz'),
           8: ('time_us', 'ax', 'ay', 'az', 'gx', 'gy', 'gz', 'adc_raw'),
           9: ('time_us', 'ax', 'ay', 'az', 'gx', 'gy', 'gz', 'adc_raw', 'rpm')}


def spectrum(t, values):
    """Return Hann-windowed amplitude spectra, or None if the timing is too uneven.

    t is (samples,) in seconds and values is (channels, samples). Returns
    ((frequencies (bins,), amplitudes (channels, bins)), message).
    """
    if len(t) < 32:
        return None, 'Waiting for 32 samples'
    dt = np.diff(t)
    step = np.median(dt)
    if step <= 0 or np.any(dt <= 0):
        return None, 'FFT withheld: non-increasing timestamps'
    fs = (len(t) - 1) / (t[-1] - t[0])
    gaps = int(np.sum(dt > 1.5 * step))
    if gaps or np.max(np.abs(dt - step)) > 0.2 * step:
        return None, f'FFT withheld: {gaps} gaps / excessive jitter; rate {fs:.1f} Hz'
    uniform = np.linspace(t[0], t[-1], len(t))
    data = np.array([np.interp(uniform, t, v) for v in values])
    data -= data.mean(axis=1, keepdims=True)
    window = np.hanning(len(t))
    amplitude = 2 * np.abs(np.fft.rfft(data * window, axis=1)) / window.sum()
    amplitude[:, 0] /= 2
    if len(t) % 2 == 0:
        amplitude[:, -1] /= 2
    freq = np.fft.rfftfreq(len(t), 1 / fs)
    return (freq, amplitude), f'{fs:.1f} Hz; bins {fs / len(t):.2f} Hz'


class Reader:
    """Read serial lines or a CSV on a background thread, and optionally save them."""

    def __init__(self, args):
        self.args = args
        self.samples = queue.Queue(maxsize=20000)
        self.stop = threading.Event()
        self.message = 'Connecting'
        self.bad = 0
        self.dropped = 0

    def run(self):
        """Parse lines into the sample queue until stopped, finished or failed."""
        import serial
        try:
            source = (open(self.args.input, newline='') if self.args.input else
                      serial.Serial(self.args.port, self.args.baud, timeout=0.2))
            with source:
                output = None
                try:
                    if self.args.record:
                        path = Path(self.args.record)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        output = path.open('x', newline='')
                    writer = csv.writer(output) if output else None
                    schema = None
                    previous = None
                    offset = 0
                    last_flush = time.monotonic()
                    started = time.monotonic()

                    while not self.stop.is_set():
                        if (
                            self.args.duration is not None
                            and time.monotonic() - started >= self.args.duration
                        ):
                            self.message = 'Recording complete'
                            break
                        raw = source.readline()
                        if not raw:
                            if self.args.input:
                                self.message = 'Replay complete'
                                break
                            continue
                        if isinstance(raw, bytes):
                            try:
                                raw = raw.decode('ascii')
                            except UnicodeDecodeError:
                                self.bad += 1
                                continue
                        parts = raw.strip().split(',')
                        if parts[0].startswith('time_'):
                            header = tuple(parts)
                            expected = SCHEMAS.get(len(parts))
                            if expected is None or header[1:] != expected[1:]:
                                raise ValueError('Unsupported CSV header')
                            if not self.args.input and header[0] != 'time_us':
                                raise ValueError('Live firmware must send time_us')
                            if schema and schema != expected:
                                raise ValueError('Sensor schema changed; restart dashboard')
                            schema = expected
                            continue
                        try:
                            values = [float(p) for p in parts]
                            expected = SCHEMAS[len(values)]
                            if not all(np.isfinite(values)) or values[0] < 0:
                                raise ValueError()
                        except (ValueError, KeyError):
                            self.bad += 1
                            continue
                        if schema is None:
                            if self.args.input:
                                raise ValueError('CSV needs a supported header')
                            schema = expected  # Port may open after firmware header.
                        if expected != schema:
                            self.bad += 1
                            continue
                        if writer:
                            if output.tell() == 0:
                                writer.writerow((('time_' + self.args.time_unit,) + schema[1:])
                                                if self.args.input else schema)
                            writer.writerow(values)
                            if time.monotonic() - last_flush > 1:
                                output.flush()
                                last_flush = time.monotonic()
                        stamp = values[0]
                        reset = False
                        if previous is not None and stamp <= previous:
                            if previous > 0xF0000000 and stamp < 0x0FFFFFFF:
                                offset += 2**32
                            else:
                                offset = 0
                                reset = True
                        previous = stamp
                        scale = 1e-6 if not self.args.input or self.args.time_unit == 'us' else 1e-3
                        row = ((stamp + offset) * scale, dict(zip(schema[1:], values[1:])), reset)
                        try:
                            self.samples.put_nowait(row)
                        except queue.Full:
                            self.dropped += 1
                        self.message = 'Replaying' if self.args.input else 'Receiving'
                        if self.args.input:
                            self.stop.wait(0.001)
                finally:
                    if output:
                        output.close()
        except Exception as exc:
            self.message = f'Input stopped: {exc}'


def main():
    """Parse the arguments, start the reader and draw the live plots."""
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--port', help='Serial device, e.g. /dev/cu.usbserial-0001 or COM3')
    source.add_argument('--input', help='Replay a CSV (requires --time-unit)')
    parser.add_argument('--time-unit', choices=['us', 'ms'], help='Explicit CSV timestamp interpretation')
    parser.add_argument('--baud', type=int, default=921600)
    parser.add_argument('--record', help='New CSV path; existing files are never overwritten')
    parser.add_argument('--window', type=float, default=2.0, help='Displayed window in seconds')
    parser.add_argument('--max-freq', type=float, default=500)
    parser.add_argument('--duration', type=float, help='Stop receiving after this many seconds')
    args = parser.parse_args()
    if args.duration is not None and args.duration <= 0:
        parser.error('--duration must be positive')
    if args.input and not args.time_unit:
        parser.error('--input requires --time-unit; verify timestamp provenance first')
    if args.window <= 0 or args.max_freq <= 0 or args.baud <= 0:
        parser.error('window, max-freq and baud must be positive')
    import matplotlib.pyplot as plt
    from matplotlib.animation import FuncAnimation
    reader = Reader(args)
    worker = threading.Thread(target=reader.run, daemon=True)
    worker.start()
    history = deque(maxlen=100000)
    fig = plt.figure(figsize=(13, 10))
    grid = fig.add_gridspec(4, 2)
    average_axis = fig.add_subplot(grid[0, :])
    average_axis.set(title='Motor speed (1-second moving average)', ylabel='RPM')
    average_axis.set_ylim(0, 10000)
    average_axis.set_yticks(range(0, 10001, 1000))
    average_axis.grid(True)
    average_line, = average_axis.plot([], [])
    time_axes = [fig.add_subplot(grid[i, 0]) for i in (1, 2)]
    fft_axes = [fig.add_subplot(grid[i, 1]) for i in (1, 2)]
    rpm_axis = fig.add_subplot(grid[3, :])
    rpm_axis.set(title='Motor speed', xlabel='Time relative to latest sample (s)', ylabel='RPM')
    rpm_axis.grid(True)
    rpm_line, = rpm_axis.plot([], [], drawstyle='steps-post')
    groups = [('ax', 'ay', 'az'), ('adc_raw',)]
    lines = []
    for i, (keys, unit) in enumerate(zip(groups, ['g', 'ADC counts'])):
        left, right = time_axes[i], fft_axes[i]
        left.set(title=['Acceleration', 'Current sensor'][i], xlabel='Time relative to latest sample (s)', ylabel=unit)
        right.set(xlabel='Frequency (Hz)', ylabel=f'Amplitude ({unit})')
        lines.append(([left.plot([], [], label=k)[0] for k in keys],
                      [right.plot([], [], label=k)[0] for k in keys]))
        for ax in (left, right):
            ax.grid(True)
            ax.legend(loc='upper right')
    status = fig.text(0.02, 0.02, '', fontsize=9)
    last_received = time.monotonic()

    def update(_):
        """Move queued samples into the history and redraw every plot."""
        nonlocal last_received
        for _ in range(20000):
            try:
                row = reader.samples.get_nowait()
            except queue.Empty:
                break
            if row[2]:
                history.clear()
            history.append(row)
            last_received = time.monotonic()
        if not history:
            status.set_text(f'{reader.message}; rejected lines: {reader.bad}')
            return
        latest = history[-1][0]
        cutoff = latest - args.window
        while len(history) > 1 and history[1][0] <= cutoff - 1.0:
            history.popleft()
        buffered_rows = list(history)
        buffered_times = np.array([r[0] for r in buffered_rows])
        visible_start = np.searchsorted(buffered_times, cutoff)
        visible_rows = buffered_rows[visible_start:]
        t = buffered_times[visible_start:]
        rpm_available = 'rpm' in history[-1][1]
        rpm_axis.set_title('Motor speed' if rpm_available else 'Motor speed (sensor absent)')
        if rpm_available:
            rpm = np.array([r[1]['rpm'] for r in buffered_rows])
            rpm_line.set_data(t - latest, rpm[visible_start:])
            # Each reported RPM holds until the next sample. Integrate that step signal.
            area = np.r_[0, np.cumsum(rpm[:-1] * np.diff(buffered_times))]
            complete = t - 1.0 >= buffered_times[0]
            starts = t[complete] - 1.0
            average = area[visible_start:][complete] - np.interp(starts, buffered_times, area)
            average_line.set_data(t[complete] - latest, average)
        else:
            rpm_line.set_data([], [])
            average_line.set_data([], [])
        average_axis.set_xlim(-args.window, 0)
        rpm_axis.set_xlim(-args.window, 0)
        rpm_axis.relim()
        rpm_axis.autoscale_view(scalex=False)
        warnings = []
        for i, keys in enumerate(groups):
            available = all(k in history[-1][1] for k in keys)
            data = np.array([[r[1].get(k, np.nan) for r in visible_rows] for k in keys])
            if i == 0:  # Acceleration display and FFT only
                data = data + np.array([0.0, 0.05, 0.125])[:, None]
            elif i == 1:  # Current sensor zero offset
                data = data - 1323.89
            result, info = spectrum(t, data) if available else (None, 'Sensor absent')
            for line, signal in zip(lines[i][0], data):
                line.set_data(t - latest, signal)
            for j, line in enumerate(lines[i][1]):
                line.set_data(result[0], result[1][j]) if result else line.set_data([], [])
            time_axes[i].set_xlim(-args.window, 0)
            fft_axes[i].set_xlim(0, min(args.max_freq, result[0][-1]) if result else args.max_freq)
            fft_axes[i].set_title(info)
            for ax in (time_axes[i], fft_axes[i]):
                ax.relim()
                ax.autoscale_view(scalex=False)
            if available and (np.any(np.abs(data) >= 1.98) if i == 0 else np.any((data <= 5) | (data >= 4090))):
                warnings.append(['Acceleration near ±2 g clipping', 'ADC near rail'][i])
        stale = time.monotonic() - last_received > 2
        if stale:
            warnings.append('No fresh samples')
            for pair in lines:
                for line in pair[1]:
                    line.set_data([], [])
        status.set_text(f'{reader.message}; rejected: {reader.bad}; display queue drops: {reader.dropped} | ' + '; '.join(warnings))
        status.set_color('red' if warnings or reader.dropped else 'black')

    animation = FuncAnimation(fig, update, interval=100, cache_frame_data=False)
    fig.tight_layout(rect=(0, 0.06, 1, 1))
    try:
        plt.show()
    finally:
        reader.stop.set()
        worker.join(timeout=3)


if __name__ == '__main__':
    main()
