"""MODIP server: receives ESP32 health reports, stores them and serves the dashboard.

What it does, in three parts:
  1. MQTT   : listen for health reports the ESP32 publishes to motors/<motor>/health
  2. SQLite : save every report in a database file, and work out alerts and statistics
  3. Web    : answer the dashboard's questions (JSON over HTTP) and serve the dashboard page

Run:   python server.py                      (set MQTT_SERVER_PASS first)
       python server.py --db data/M04_restart_wed.sqlite3
       python server.py --no-mqtt            (dashboard only, no broker needed)
Then open http://127.0.0.1:8000
"""
import argparse
import csv
import io
import json
import math
import os
import sqlite3
import statistics
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import paho.mqtt.client as mqtt
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

HERE = Path(__file__).resolve().parent
MODELS = HERE.parent / "data/models"            # healthy baselines, one JSON file per motor
CONFIG = json.loads((HERE / "config.json").read_text())["motors"]  # baseline rpm and label per motor
DB_FILE = HERE / "data/messages.sqlite3"        # can be changed with --db

BROKER, PORT = "localhost", 1883                # Mosquitto runs on this Mac
TOPIC = "motors/+/health"                       # "+" = any motor name
SILENT_AFTER_MS = 3 * 60 * 1000                 # no report for 3 minutes -> motor counts as silent
FIELDS = ["boot", "seq", "sent_ms", "verdict", "distance", "threshold", "rpm", "valid_windows"]
VERDICTS = ["HEALTHY", "UNHEALTHY", "NO_SPEED", "NO_DATA"]


def now_ms():
    """Current time as milliseconds since 1 Jan 1970 (UTC)."""
    return time.time_ns() // 1_000_000


STARTED_MS = now_ms()


# =====================================================================
# Part 2a: the database
# =====================================================================
# messages:    one row for every message that arrives, good or bad
# motor_state: one row per motor, pointing at its latest accepted report
SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, topic TEXT NOT NULL, motor TEXT,
    received_ms INTEGER NOT NULL, payload_size INTEGER NOT NULL,
    raw_payload BLOB NOT NULL, qos INTEGER, retained INTEGER,
    error TEXT, boot TEXT, seq INTEGER, sent_ms INTEGER,
    verdict TEXT, distance REAL, threshold REAL, rpm REAL,
    valid_windows INTEGER, latency_ms INTEGER, clock_error INTEGER DEFAULT 0,
    ground_truth TEXT, is_new INTEGER DEFAULT 0, accepted INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS motor_state (
    motor TEXT PRIMARY KEY, boot TEXT, seq INTEGER, message_id INTEGER,
    unhealthy_streak INTEGER NOT NULL DEFAULT 0
);
"""


def database():
    """Open the database file. Rows come back as dict-like objects."""
    con = sqlite3.connect(DB_FILE, timeout=10)
    con.row_factory = sqlite3.Row
    return closing(con)  # "with database() as con:" closes it afterwards


def query(sql, *params):
    """Run a SELECT and return a list of rows."""
    with database() as con:
        return con.execute(sql, params).fetchall()


def as_dict(row):
    """Row -> plain dict for JSON, without the raw bytes of the message."""
    data = dict(row)
    data.pop("raw_payload", None)
    return data


# =====================================================================
# Part 2b: saving one MQTT message
# =====================================================================
def motor_from_topic(topic):
    """"motors/M04/health" -> "M04". Raises ValueError for any other topic."""
    parts = topic.split("/")
    if len(parts) != 3 or parts[0] != "motors" or parts[2] != "health" or not parts[1]:
        raise ValueError("unexpected topic")
    return parts[1]


def read_report(payload):
    """Check the JSON report and return its eight fields. Raises ValueError if it is bad."""
    report = json.loads(payload)
    if not isinstance(report, dict) or any(key not in report for key in FIELDS):
        raise ValueError("expected all eight health fields")
    if report["verdict"] not in VERDICTS:
        raise ValueError("unknown verdict")
    if not isinstance(report["boot"], str) or not report["boot"] or type(report["seq"]) is not int:
        raise ValueError("bad boot or seq")
    for key in ["sent_ms", "valid_windows", "distance", "threshold", "rpm"]:
        value = report[key]  # each must be missing (null) or a real, finite number of at least 0
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            raise ValueError(f"invalid {key}")
    return {key: report[key] for key in FIELDS}


def save_message(topic, payload, retained=False, qos=0, received_ms=None):
    """Store one message. Every message gets a row; only good, new, in-order ones become 'latest'."""
    row = dict(topic=topic, received_ms=received_ms or now_ms(), payload_size=len(payload),
               raw_payload=payload, qos=qos, retained=int(retained))
    try:
        row["motor"] = motor_from_topic(topic)
        row.update(read_report(payload))
    except (ValueError, UnicodeError) as problem:
        row["error"] = str(problem)          # keep it anyway, marked as an error

    with database() as con, con:             # second "con": commit when the block ends
        state = None
        if "error" not in row:
            state = con.execute("SELECT * FROM motor_state WHERE motor=?", (row["motor"],)).fetchone()
            row["ground_truth"] = CONFIG.get(row["motor"], {}).get("ground_truth", "unknown")

            # Delay = time the Mac received it - time the ESP32 sent it (needs both clocks right).
            if row["sent_ms"] is not None:
                delay = row["received_ms"] - row["sent_ms"]
                row["clock_error"] = int(delay < 0)
                row["latency_ms"] = delay if delay >= 0 and not retained else None

            # New = not a repeat of a report we already have (same motor, boot and sequence number).
            seen = con.execute("SELECT 1 FROM messages WHERE motor=? AND boot=? AND seq=? "
                               "AND error IS NULL AND retained=0",
                               (row["motor"], row["boot"], row["seq"])).fetchone()
            row["is_new"] = int(not seen and not retained)

            # Accepted = new, and newer than the latest one (or the first after an ESP32 restart).
            row["accepted"] = int(row["is_new"] and (
                state is None or row["boot"] != state["boot"] or row["seq"] > state["seq"]))

        columns = ", ".join(row)
        holes = ", ".join("?" for _ in row)
        message_id = con.execute(f"INSERT INTO messages ({columns}) VALUES ({holes})",
                                 list(row.values())).lastrowid

        if row.get("accepted"):
            # Count UNHEALTHY reports in a row. A missing sequence number or a restart starts again.
            follows_on = state is not None and state["boot"] == row["boot"] and row["seq"] == state["seq"] + 1
            if row["verdict"] != "UNHEALTHY":
                streak = 0
            elif follows_on:
                streak = state["unhealthy_streak"] + 1
            else:
                streak = 1
            con.execute("INSERT OR REPLACE INTO motor_state VALUES (?, ?, ?, ?, ?)",
                        (row["motor"], row["boot"], row["seq"], message_id, streak))


# =====================================================================
# Part 1: MQTT
# =====================================================================
def start_mqtt():
    """Log in to the broker, subscribe, and save every message that arrives (in a background thread)."""
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="modip-python-server")
    client.username_pw_set("server", os.environ["MQTT_SERVER_PASS"])

    def on_connect(client, userdata, flags, reason, properties):
        print("MQTT:", reason)
        client.subscribe(TOPIC, qos=1)       # subscribe again after every reconnect

    def on_message(client, userdata, message):
        try:
            save_message(message.topic, message.payload, message.retain, message.qos)
        except Exception as problem:         # never let one bad message stop the listener
            print("Could not save message:", problem)

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect_async(BROKER, PORT, keepalive=60)
    client.loop_start()                      # paho now reconnects by itself if the link drops
    return client


# =====================================================================
# Part 2c: answers for the dashboard (alerts and statistics)
# =====================================================================
def motor_status(motor):
    """Latest report of one motor, how old it is, and its alerts."""
    rows = query("SELECT m.*, s.unhealthy_streak FROM motor_state s "
                 "JOIN messages m ON m.id = s.message_id WHERE s.motor=?", motor)
    if rows:
        data = as_dict(rows[0])
    elif motor in CONFIG:                     # listed in config.json but never heard from
        data = dict(motor=motor, verdict=None, received_ms=None, distance=None,
                    threshold=None, rpm=None, unhealthy_streak=0)
    else:
        return None

    now, seen = now_ms(), data["received_ms"]
    data["age_seconds"] = max(0, (now - seen) / 1000) if seen is not None else None
    data["silent"] = now - (seen if seen is not None else STARTED_MS) > SILENT_AFTER_MS
    baseline = CONFIG.get(motor, {}).get("baseline_rpm")
    data["baseline_rpm"] = baseline
    data["rpm_change_percent"] = (100 * (data["rpm"] - baseline) / baseline
                                  if data["rpm"] is not None and baseline else None)
    data["alerts"] = []
    if data["silent"]:
        data["alerts"].append("SILENT")               # nothing heard for 3 minutes
    if data["unhealthy_streak"] >= 3:
        data["alerts"].append("THREE_UNHEALTHY")      # 3 UNHEALTHY reports in a row
    if data["verdict"] == "NO_SPEED":
        data["alerts"].append("NO_SPEED")             # could not measure the motor speed
    return data


def percentile(values, fraction):
    """e.g. percentile(delays, 0.95): 95% of values are at or below the result."""
    values = sorted(values)
    position = (len(values) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def network_stats(motor):
    """How well the network delivered: delay, lost reports, data volume, false alarms."""
    rows = [dict(r) for r in query("SELECT * FROM messages WHERE motor=? ORDER BY id", motor)]
    if not rows and motor not in CONFIG:
        return None
    good = [r for r in rows if not r["error"] and not r["retained"] and r["is_new"]]
    delays = [r["latency_ms"] for r in good if r["latency_ms"] is not None]

    # Lost: within each ESP32 power-on (boot), sequence numbers that never arrived.
    # Example: seq 1, 2, 4, 5 received -> highest 5 - lowest 1 + 1 = 5 expected, 4 received, 1 lost.
    seqs = {}
    for r in good:
        seqs.setdefault(r["boot"], set()).add(r["seq"])
    lost = {boot: max(s) - min(s) + 1 - len(s) for boot, s in seqs.items()}

    bytes_per_day = {}
    for r in rows:
        day = datetime.fromtimestamp(r["received_ms"] / 1000, timezone.utc).date().isoformat()
        bytes_per_day[day] = bytes_per_day.get(day, 0) + r["payload_size"]

    labelled_healthy = [r for r in good if r["ground_truth"] == "healthy"]
    return dict(
        motor=motor,
        received_messages=len(rows),
        valid_unique_messages=len(good),
        invalid_messages=sum(1 for r in rows if r["error"]),
        latency_samples=len(delays),
        latency_median_ms=statistics.median(delays) if delays else None,
        latency_p95_ms=percentile(delays, 0.95) if delays else None,
        clock_error_samples=sum(r["clock_error"] for r in rows),
        lost_messages=sum(lost.values()),
        lost_messages_per_boot=lost,
        bytes_per_day=bytes_per_day,
        payload_bytes=sum(r["payload_size"] for r in rows),
        labelled_healthy_messages=len(labelled_healthy),
        false_alarm_count=(sum(r["verdict"] == "UNHEALTHY" for r in labelled_healthy)
                           if labelled_healthy else None),
    )


def diagnostics(motor):
    """Latest feature values from the ESP32 next to the healthy baseline, for the Diagnostics page."""
    model_file = MODELS / f"{motor}_baseline.json"
    if not model_file.is_file():
        return []
    model = json.loads(model_file.read_text())
    names = model["feature_names"]
    rows = query("SELECT m.raw_payload FROM motor_state s JOIN messages m ON m.id = s.message_id "
                 "WHERE s.motor=?", motor)
    sent = json.loads(rows[0]["raw_payload"]).get("features") if rows else None
    if not isinstance(sent, list) or len(sent) != len(names):
        sent = [None] * len(names)

    labels = {"az_rms": "Vibration RMS", "current_log_energy_6X": "Current at 6×",
              "current_log_energy_12X": "Current at 12×", "current_rms": "Current RMS"}
    result = []
    for name, value, mean, spread in zip(names, sent, model["mu"], model["sigma"]):
        def readable(x):
            # Energies are stored as log10(mean square): undo the log, take the root -> RMS.
            if x is not None and "log_energy" in name:
                x = math.sqrt(10 ** x)
            if x is not None and name.startswith("az_"):
                x = 1000 * x                  # g -> mg
            return x
        order = int(name[-2]) if name.startswith("az_log_energy") else None   # "az_log_energy_3X" -> 3
        result.append(dict(
            name=f"Vibration at {order}×" if order else labels.get(name, name),
            order=order, unit="mg" if name.startswith("az_") else "counts",
            measured=readable(value), baseline=readable(mean),
            deviation=None if value is None else (value - mean) / spread))   # in standard deviations
    return result


# =====================================================================
# Part 3: the web server (FastAPI)
# =====================================================================
app = FastAPI(title="MODIP monitoring", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


@app.middleware("http")
async def security_headers(request, call_next):
    """Only allow this server's own files to run in the page; never cache data."""
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
    return response


def found(answer):
    if answer is None:
        raise HTTPException(404, "Unknown motor")
    return answer


@app.get("/")
def page():
    return FileResponse(HERE / "static/index.html")


@app.get("/motors")
def all_motors():
    """Every motor seen or listed in config.json."""
    names = {r["motor"] for r in query("SELECT motor FROM motor_state")} | set(CONFIG)
    return [motor_status(name) for name in sorted(names)]


@app.get("/motors/{motor}/latest")
def latest(motor: str):
    return found(motor_status(motor))


@app.get("/motors/{motor}/recent")
def recent(motor: str, limit: int = 200):
    """The newest accepted reports, oldest first (for the charts)."""
    rows = query("SELECT * FROM messages WHERE motor=? AND accepted=1 ORDER BY id DESC LIMIT ?",
                 motor, max(1, min(limit, 10000)))
    return [as_dict(r) for r in reversed(rows)]


@app.get("/motors/{motor}/stats")
def stats(motor: str):
    return found(network_stats(motor))


@app.get("/motors/{motor}/diagnostics")
def features(motor: str):
    found(motor_status(motor))
    return diagnostics(motor)


@app.get("/export.csv")
def export(motor: str | None = None):
    """Every stored message as a spreadsheet (the data-publishing API)."""
    rows = query("SELECT * FROM messages" + (" WHERE motor=?" if motor else "") + " ORDER BY id",
                 *([motor] if motor else []))
    columns = [r["name"] for r in query("PRAGMA table_info(messages)") if r["name"] != "raw_payload"]
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=columns)
    writer.writeheader()
    writer.writerows(as_dict(r) for r in rows)
    return Response(text.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=modip_messages.csv"})


# =====================================================================
# Start everything
# =====================================================================
def setup_database(path):
    global DB_FILE
    DB_FILE = Path(path)
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    with database() as con:
        con.executescript(SCHEMA)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=DB_FILE, help="database file to use")
    parser.add_argument("--no-mqtt", action="store_true", help="dashboard only, do not connect to the broker")
    args = parser.parse_args()
    setup_database(args.db)
    if not args.no_mqtt:
        if "MQTT_SERVER_PASS" not in os.environ:
            raise SystemExit("Set MQTT_SERVER_PASS first, e.g.  export MQTT_SERVER_PASS=...")
        start_mqtt()
    uvicorn.run(app, host="127.0.0.1", port=8000)   # 127.0.0.1 = only this Mac can open it
