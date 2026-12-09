"""Record a warm healthy baseline: two sessions of four 32 s runs, with a motor stop between.

Pipeline: ESP32 running src/main.cpp (env:radio_on) -> USB serial -> [record_baseline.py]
-> data/runs/*.csv and data/runs.csv -> health_index.py fit

radio_on keeps Wi-Fi active, as in the live health firmware. Earlier cycle 0 runs for
the motor move to data/archive/ and are not deleted.
"""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import shutil
import time

HEADER = "time_us,ax,ay,az,gx,gy,gz,adc_raw,rpm"
ROOT = Path(__file__).resolve().parents[2]
SESSIONS, RUNS_PER_SESSION = 2, 4
WARMUP_S, GAP_S, COOLING_S, RECORD_S = 120, 60, 60, 32


def archive_old_runs(motor):
    """Move earlier cycle 0 runs aside so they cannot mix into the new baseline."""
    log = ROOT / "data/runs.csv"
    old = sorted((ROOT / "data/runs").glob(f"{motor}_C0_V10_R*.csv"))
    if not old:
        return
    folder = ROOT / "data/archive" / time.strftime(f"{motor}_C0_%m%d_%H%M%S")
    folder.mkdir(parents=True)
    shutil.copy(log, folder / "runs_backup.csv")
    for path in old:
        path.rename(folder / path.name)
    kept = [line for line in log.read_text().splitlines() if not line.startswith(f"{motor}_C0_")]
    log.write_text("\n".join(kept) + "\n")
    print(f"Moved {len(old)} earlier runs to {folder}")


def is_sample(line):
    """Return True for a complete line of nine numbers."""
    try:
        return len([float(value) for value in line.split(",")]) == 9
    except ValueError:
        return False


def read_lines(port, seconds):
    """Read continuously, then drop the partial first and last lines."""
    port.reset_input_buffer()
    data, end = bytearray(), time.monotonic() + seconds
    while time.monotonic() < end:
        data += port.read(max(1, port.in_waiting))
    return [line.strip() for line in data.decode(errors="ignore").split("\n")[1:-1]]


def main():
    """Wait for 1 kHz data, then prompt for and record each session."""
    import serial
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--motor", required=True)
    parser.add_argument("--port", default="/dev/cu.usbserial-0001")
    args = parser.parse_args()
    with serial.Serial(args.port, 921600, timeout=0.1) as port:
        # Opening the port can restart the ESP32, which joins Wi-Fi before it samples.
        print("Waiting for sensor data")
        for _ in range(25):
            if sum(map(is_sample, read_lines(port, 2))) >= 1500:
                break
        else:
            parser.exit(1, "No 1 kHz sensor data. Upload the radio_on firmware first.\n")
        archive_old_runs(args.motor)
        number = 0
        for session in range(SESSIONS):
            if session:
                input("\aSwitch the motor OFF, then press Enter ")
                print(f"Cooling for {COOLING_S} s")
                time.sleep(COOLING_S)
            input("\aMotor ON at 1.0 V, then press Enter and leave the rig alone ")
            for run in range(RUNS_PER_SESSION):
                wait = GAP_S if run else WARMUP_S
                print(f"Waiting {wait} s")
                time.sleep(wait)
                number += 1
                run_id = f"{args.motor}_C0_V10_R{number}"
                started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                rows = [line for line in read_lines(port, RECORD_S) if is_sample(line)]
                if len(rows) < 30000:
                    parser.exit(1, f"{run_id}: only {len(rows)} samples, stopped\n")
                path = ROOT / "data/runs" / f"{run_id}.csv"
                path.write_text("\n".join([HEADER, *rows]) + "\n")
                with (ROOT / "data/runs.csv").open("a") as log:
                    log.write(f"{run_id},{args.motor},0,1.0,0,{COOLING_S // 60 if session else 0},"
                              f"{started},warm healthy baseline session {session + 1}\n")
                print(f"{run_id}: {len(rows)} samples saved")


if __name__ == "__main__":
    main()
