
import csv
import time
import serial
from pathlib import Path

PORT = "/dev/cu.usbserial-0001"  # Replace with your ESP32 port
BAUD = 115200

# Store CSV relative to the project directory
project_dir = Path(__file__).resolve().parent.parent
output = project_dir / "data" / "imu_data.csv"
output.parent.mkdir(exist_ok=True)

with serial.Serial(PORT, BAUD, timeout=2) as ser:
    time.sleep(2)  # ESP32 may reset when port opens
    ser.reset_input_buffer()

    print("Recording data...")

    with open(output, "w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow([
            "time_ms", "ax", "ay", "az",
            "gx", "gy", "gz"
        ])

        count = 0

        while count < 50:
            line = ser.readline().decode(
                errors="ignore"
            ).strip()

            parts = line.split(",")

            if len(parts) != 7:
                continue

            try:
                values = [float(x) for x in parts]
            except ValueError:
                continue

            writer.writerow(values)
            count += 1

            print(f"Saved {count}/50")

print(f"CSV saved to: {output}")
