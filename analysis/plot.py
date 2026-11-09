import pandas as pd
import matplotlib.pyplot as plt
from pathlib import Path

# Locate CSV in project folder
project_dir = Path(__file__).resolve().parent.parent
csv_path = project_dir / "data" / "imu_data.csv"

df = pd.read_csv(csv_path)

# Convert timestamps to seconds, starting at zero
time = (df["time_ms"] - df["time_ms"].iloc[0]) / 1000

# Plot acceleration
plt.figure(figsize=(10, 5))

plt.plot(time, df["ax"], label="X")
plt.plot(time, df["ay"], label="Y")
plt.plot(time, df["az"], label="Z")

plt.xlabel("Time (s)")
plt.ylabel("Acceleration (g)")
plt.title("MPU6050 Accelerometer Data")
plt.legend()
plt.grid(True)

plt.show()