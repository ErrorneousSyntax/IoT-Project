"""Store received reports; calculate delivery statistics, never motor scores."""
import csv
import io
import json
import math
import re
import sqlite3
import statistics
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

FIELDS = ("boot", "seq", "sent_ms", "verdict", "distance", "threshold", "rpm", "valid_windows")
VERDICTS = {"HEALTHY", "UNHEALTHY", "NO_SPEED", "NO_DATA"}


def now_ms():
    return time.time_ns() // 1_000_000


def percentile(values, fraction):
    """Linear percentile, like NumPy's default, without requiring NumPy."""
    if not values:
        return None
    values = sorted(values)
    index = (len(values) - 1) * fraction
    low = int(index)
    return values[low] + (values[min(low + 1, len(values) - 1)] - values[low]) * (index - low)


def parse_payload(raw):
    def reject_nonfinite(value):
        raise ValueError("nonfinite JSON")
    data = json.loads(raw.decode("utf-8"), parse_constant=reject_nonfinite)
    if not isinstance(data, dict) or not all(key in data for key in FIELDS):
        raise ValueError("expected all eight health fields")
    if not isinstance(data["boot"], str) or not 1 <= len(data["boot"]) <= 128:
        raise ValueError("boot must be a nonempty string")
    if type(data["seq"]) is not int or not 0 <= data["seq"] <= 2**32 - 1:
        raise ValueError("seq must be uint32")
    if data["verdict"] not in VERDICTS:
        raise ValueError("unknown verdict")
    for key in ("sent_ms", "valid_windows"):
        value = data[key]
        if value is not None and (type(value) is not int or not 0 <= value < 2**53):
            raise ValueError(f"invalid {key}")
    for key in ("distance", "threshold", "rpm"):
        value = data[key]
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            raise ValueError(f"invalid {key}")
    if data["threshold"] == 0:
        raise ValueError("threshold must be positive or null")
    return {key: data[key] for key in FIELDS}


class Database:
    def __init__(self, path, config):
        self.path = str(path)
        self.config = config
        self.started_ms = now_ms()
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY, topic TEXT NOT NULL, motor TEXT,
                    received_ms INTEGER NOT NULL, payload_size INTEGER NOT NULL,
                    raw_payload BLOB NOT NULL, qos INTEGER, retained INTEGER,
                    error TEXT, boot TEXT, seq INTEGER, sent_ms INTEGER,
                    verdict TEXT, distance REAL, threshold REAL, rpm REAL,
                    valid_windows INTEGER, latency_ms INTEGER, clock_error INTEGER DEFAULT 0,
                    ground_truth TEXT, is_new INTEGER DEFAULT 0, accepted INTEGER DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS motor_received ON messages(motor,received_ms,id);
                CREATE INDEX IF NOT EXISTS boot_sequence ON messages(motor,boot,seq);
                CREATE TABLE IF NOT EXISTS motor_state (
                    motor TEXT PRIMARY KEY, boot TEXT, seq INTEGER, message_id INTEGER,
                    unhealthy_streak INTEGER NOT NULL DEFAULT 0
                );
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def ingest(self, topic, raw, *, received_ms=None, qos=0, retained=False):
        """Every arrival gets a row, including duplicates and malformed messages."""
        record = dict(topic=topic, motor=None, received_ms=now_ms() if received_ms is None else received_ms,
                      payload_size=len(raw), raw_payload=raw, qos=qos, retained=int(retained), error=None)
        try:
            match = re.fullmatch(r"motors/([A-Za-z0-9_-]+)/health", topic)
            if not match:
                raise ValueError("unexpected topic")
            record["motor"] = match[1]
            record.update(parse_payload(raw))
        except (ValueError, TypeError, UnicodeError, OverflowError) as error:
            record["error"] = str(error)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            state = None
            if not record["error"]:
                settings = self.config.get("motors", {}).get(record["motor"], {})
                record["ground_truth"] = settings.get("ground_truth", "unknown")
                delta = record["received_ms"] - record["sent_ms"] if record["sent_ms"] is not None else None
                record["latency_ms"] = delta if delta is not None and delta >= 0 and not retained else None
                record["clock_error"] = int(delta is not None and delta < 0)
                duplicate = db.execute("SELECT 1 FROM messages WHERE motor=? AND boot=? AND seq=? AND error IS NULL AND retained=0",
                                       (record["motor"], record["boot"], record["seq"])).fetchone()
                old_boot = db.execute("SELECT 1 FROM messages WHERE motor=? AND boot=? AND error IS NULL AND retained=0",
                                      (record["motor"], record["boot"])).fetchone()
                state = db.execute("SELECT * FROM motor_state WHERE motor=?", (record["motor"],)).fetchone()
                record["is_new"] = int(not duplicate and not retained)
                # A delayed packet from a known old boot cannot replace the current one.
                record["accepted"] = int(record["is_new"] and (
                    state is None or (record["boot"] == state["boot"] and record["seq"] > state["seq"])
                    or (record["boot"] != state["boot"] and not old_boot)))
            keys = list(record)
            row = db.execute(f"INSERT INTO messages ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})", tuple(record.values()))
            if record.get("accepted"):
                consecutive = bool(state and state["boot"] == record["boot"] and record["seq"] == state["seq"] + 1)
                streak = (state["unhealthy_streak"] + 1 if consecutive else 1) if record["verdict"] == "UNHEALTHY" else 0
                db.execute("INSERT OR REPLACE INTO motor_state VALUES(?,?,?,?,?)",
                           (record["motor"], record["boot"], record["seq"], row.lastrowid, streak))
            return row.lastrowid

    @staticmethod
    def public(row):
        if row is None:
            return None
        data = dict(row)
        data.pop("raw_payload", None)
        return data

    def latest(self, motor, current_ms=None):
        current_ms = now_ms() if current_ms is None else current_ms
        with self.connection() as db:
            row = db.execute("""SELECT m.*, s.unhealthy_streak FROM motor_state s
                JOIN messages m ON m.id=s.message_id WHERE s.motor=?""", (motor,)).fetchone()
        settings = self.config.get("motors", {}).get(motor, {})
        data = self.public(row)
        if data is None:
            if motor not in self.config.get("motors", {}):
                return None
            data = dict(motor=motor, verdict=None, received_ms=None, distance=None,
                        threshold=None, rpm=None, unhealthy_streak=0)
        seen = data["received_ms"]
        data["age_seconds"] = max(0, (current_ms-seen)/1000) if seen is not None else None
        data["silent"] = current_ms-(seen if seen is not None else self.started_ms) > 180_000
        baseline = settings.get("baseline_rpm")
        data["baseline_rpm"] = baseline
        data["rpm_change_percent"] = 100*(data["rpm"]-baseline)/baseline if data.get("rpm") is not None and baseline else None
        data["alerts"] = []
        if data["silent"]:
            data["alerts"].append("SILENT")
        if data["unhealthy_streak"] >= 3:
            data["alerts"].append("THREE_UNHEALTHY")
        if data["verdict"] == "NO_SPEED":
            data["alerts"].append("NO_SPEED")
        return data

    def motors(self, current_ms=None):
        with self.connection() as db:
            known = {r[0] for r in db.execute("SELECT motor FROM motor_state")}
        known.update(self.config.get("motors", {}))
        return [self.latest(motor, current_ms) for motor in sorted(known)]

    def history(self, motor, since=0, limit=1000, after_id=0):
        with self.connection() as db:
            rows = db.execute("""SELECT * FROM messages WHERE motor=? AND received_ms>=? AND id>?
                ORDER BY id LIMIT ?""", (motor, since, after_id, limit)).fetchall()
        return [self.public(row) for row in rows]

    def recent(self, motor, limit=200):
        with self.connection() as db:
            rows = db.execute("SELECT * FROM messages WHERE motor=? AND accepted=1 ORDER BY id DESC LIMIT ?",
                              (motor, limit)).fetchall()
        return [self.public(row) for row in reversed(rows)]

    def diagnostics(self, motor, model_path):
        """Compare the device's latest feature values with the motor's saved healthy baseline."""
        if not model_path.is_file():
            return []
        model = json.loads(model_path.read_text())
        with self.connection() as db:
            row = db.execute("""SELECT m.raw_payload FROM motor_state s
                JOIN messages m ON m.id=s.message_id WHERE s.motor=?""", (motor,)).fetchone()
        # The optional "features" list follows the model's feature order.
        sent = json.loads(row["raw_payload"]).get("features") if row else None
        names = model["feature_names"]
        if not isinstance(sent, list) or len(sent) != len(names):
            sent = [None] * len(names)
        rows = []
        for name, value, mean, spread in zip(names, sent, model["mu"], model["sigma"]):
            def readable(x):
                # Band energies are log10(mean square). Undo the log, then take the root for RMS.
                x = x if x is None or "log_energy" not in name else math.sqrt(10 ** x)
                return x if x is None or not name.startswith("az_") else 1000 * x
            order = int(name[-2]) if name.startswith("az_log_energy") else None
            rows.append(dict(
                name=(f"Vibration at {order}\u00d7" if order else
                      {"az_rms": "Vibration RMS", "current_log_energy_6X": "Current at 6\u00d7",
                       "current_log_energy_12X": "Current at 12\u00d7",
                       "current_rms": "Current RMS"}.get(name, name)),
                order=order, unit="mg" if name.startswith("az_") else "counts",
                measured=readable(value), baseline=readable(mean),
                deviation=None if value is None else (value - mean) / spread))
        return rows

    def stats(self, motor):
        with self.connection() as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM messages WHERE motor=? ORDER BY id", (motor,))]
        if not rows and motor not in self.config.get("motors", {}):
            return None
        valid = [r for r in rows if not r["error"] and not r["retained"] and r["is_new"]]
        lags = [r["latency_ms"] for r in valid if r["latency_ms"] is not None]
        boots = {}
        for r in valid:
            boots.setdefault(r["boot"], set()).add(r["seq"])
        lost = {boot: max(seqs)-min(seqs)+1-len(seqs) for boot, seqs in boots.items()}
        daily = {}
        for r in rows:
            day = datetime.fromtimestamp(r["received_ms"]/1000, timezone.utc).date().isoformat()
            daily[day] = daily.get(day, 0)+r["payload_size"]
        healthy = [r for r in valid if r["ground_truth"] == "healthy"]
        return dict(motor=motor, received_messages=len(rows), valid_unique_messages=len(valid),
                    invalid_messages=sum(bool(r["error"]) for r in rows),
                    latency_samples=len(lags), latency_median_ms=statistics.median(lags) if lags else None,
                    latency_p95_ms=percentile(lags, .95), clock_error_samples=sum(r["clock_error"] for r in rows),
                    lost_messages=sum(lost.values()), lost_messages_per_boot=lost,
                    bytes_per_day=daily, payload_bytes=sum(r["payload_size"] for r in rows),
                    labelled_healthy_messages=len(healthy),
                    false_alarm_count=sum(r["verdict"] == "UNHEALTHY" for r in healthy) if healthy else None)

    def export_csv(self, motor=None):
        with self.connection() as db:
            fields = [r[1] for r in db.execute("PRAGMA table_info(messages)") if r[1] != "raw_payload"]
            rows = db.execute("SELECT * FROM messages"+ (" WHERE motor=?" if motor else "")+" ORDER BY id",
                              (motor,) if motor else ()).fetchall()
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(self.public(row) for row in rows)
        return output.getvalue()
