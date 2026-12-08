"""FastAPI routes and process lifecycle. MQTT and HTTP share one SQLite store."""
import argparse
from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
import uvicorn

from db import Database
from messaging import start_subscriber

ROOT = Path(__file__).resolve().parent


def load_config(path):
    config = json.loads(Path(path).read_text())
    motors = config.get("motors", {})
    if not isinstance(motors, dict):
        raise ValueError("config.motors must be an object")
    import math
    import re
    for motor, settings in motors.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", motor) or not isinstance(settings, dict):
            raise ValueError("invalid motor configuration")
        rpm = settings.get("baseline_rpm")
        if rpm is not None and (type(rpm) not in (float, int) or not math.isfinite(rpm) or rpm <= 0):
            raise ValueError("baseline_rpm must be positive or null")
        if settings.get("ground_truth", "unknown") not in ("healthy", "aged", "unknown"):
            raise ValueError("ground_truth must be healthy, aged, or unknown")
    return config


def create_app(database, *, mqtt_enabled=True, broker="localhost", broker_port=1883):
    status = dict(connected=False, subscribed=False, reason="Starting", storage_error=False)

    @asynccontextmanager
    async def lifespan(app):
        client = start_subscriber(database, status, broker, broker_port) if mqtt_enabled else None
        if not mqtt_enabled:
            status["reason"] = "MQTT disabled for testing"
        try:
            yield
        finally:
            if client:
                client.disconnect()
                client.loop_stop()

    app = FastAPI(title="MODIP monitoring", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.database = database
    app.state.mqtt_status = status
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    @app.middleware("http")
    async def security(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'"
        return response

    @app.get("/")
    def index():
        return FileResponse(ROOT / "static/index.html")

    @app.get("/status")
    def server_status():
        return dict(status)

    @app.get("/motors")
    def motors():
        return database.motors()

    @app.get("/motors/{motor}/latest")
    def latest(motor: str):
        result = database.latest(motor)
        if result is None:
            raise HTTPException(404, "Unknown motor")
        return result

    @app.get("/motors/{motor}/history")
    def history(motor: str, since: int = Query(0, ge=0), limit: int = Query(1000, ge=1, le=10000),
                after_id: int = Query(0, ge=0)):
        return database.history(motor, since, limit, after_id)

    @app.get("/motors/{motor}/recent")
    def recent(motor: str, limit: int = Query(200, ge=1, le=10000)):
        return database.recent(motor, limit)

    @app.get("/motors/{motor}/diagnostics")
    def diagnostics(motor: str):
        if database.latest(motor) is None:
            raise HTTPException(404, "Unknown motor")
        return database.diagnostics(motor, ROOT.parent / f"data/models/{motor}_baseline.json")

    @app.get("/motors/{motor}/stats")
    def stats(motor: str):
        result = database.stats(motor)
        if result is None:
            raise HTTPException(404, "Unknown motor")
        return result

    @app.get("/export.csv")
    def export(motor: str | None = None):
        return Response(database.export_csv(motor), media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=modip_messages.csv"})

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--db", type=Path, default=ROOT / "data/messages.sqlite3")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--broker", default="localhost")
    parser.add_argument("--broker-port", type=int, default=1883)
    parser.add_argument("--no-mqtt", action="store_true", help="UI/API tests only, no broker subscription")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or not 1 <= args.broker_port <= 65535:
        parser.error("invalid port")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config(args.config)
        database = Database(args.db, config)
        app = create_app(database, mqtt_enabled=not args.no_mqtt, broker=args.broker, broker_port=args.broker_port)
        # One process, no reloader: exactly one MQTT subscriber. HTTP is loopback only.
        uvicorn.run(app, host="127.0.0.1", port=args.port, workers=1, log_level="info")
    except (ValueError, OSError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
