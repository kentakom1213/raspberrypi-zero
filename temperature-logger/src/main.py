import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import tomllib
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from sensor_dht22 import DHT22Reader

import storage
from notifications import Reading, create_worker

ROOT_DIR = Path(__file__).resolve().parent.parent
JST = ZoneInfo("Asia/Tokyo")
load_dotenv(ROOT_DIR / ".env")

with open(ROOT_DIR / "config.toml", "rb") as f:
    config = tomllib.load(f)

DHT_PIN = config["dht22"].get("pin", "D4")
DHT_RETRIES = int(config["dht22"].get("retries", 3))
DHT_RETRY_DELAY_SECONDS = float(config["dht22"].get("retry_delay_seconds", 3.0))
MEASUREMENT_INTERVAL_SECONDS = int(
    config.get("measurement", config.get("sender", {})).get("interval_seconds", 60)
)
SERVER_HOST = config["server"].get("host", "0.0.0.0")
SERVER_PORT = int(config["server"].get("port", 8000))
MAX_READINGS = int(config.get("chart", {}).get("max_points", 300))
DB_PATH = ROOT_DIR / config.get("storage", {}).get("path", "data/readings.db")

app = Flask(__name__, static_folder=None)
sensor = DHT22Reader(
    pin_name=DHT_PIN, retries=DHT_RETRIES, delay_seconds=DHT_RETRY_DELAY_SECONDS
)
lock = threading.Lock()
latest_data = {
    "temperature": None,
    "humidity": None,
    "sent_at": None,
    "last_error": None,
}


def jst_string(measured_at_ms):
    return datetime.fromtimestamp(measured_at_ms / 1000, JST).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def measurement_loop(notifier=None):
    global latest_data
    next_read = time.monotonic()
    while True:
        sensor_ok = False
        storage_ok = None
        reading = None
        try:
            temperature, humidity = sensor.read()
            storage.validate_values(temperature, humidity)
            sensor_ok = True
            storage_ok = False
            measured_at_ms = time.time_ns() // 1_000_000
            storage.insert(DB_PATH, measured_at_ms, temperature, humidity)
            storage_ok = True
            reading = Reading(measured_at_ms, temperature, humidity)
            with lock:
                latest_data = {
                    "temperature": temperature,
                    "humidity": humidity,
                    "sent_at": jst_string(measured_at_ms),
                    "last_error": None,
                }
            print(f"read: temperature={temperature}, humidity={humidity}", flush=True)
        except Exception as error:
            message = f"DHT22 read or SQLite save failed: {error}"
            with lock:
                latest_data["last_error"] = message
            print(f"error: {message}", flush=True)

        if notifier is not None:
            try:
                notifier.observe(sensor_ok, storage_ok, reading)
            except Exception:
                # Notifications must never interrupt measurement or persistence.
                print("ntfy: failed to update notification state", flush=True)

        next_read += MEASUREMENT_INTERVAL_SECONDS
        time.sleep(max(0, next_read - time.monotonic()))


def query_parameters():
    def integer(name, default):
        value = request.args.get(name)
        return default if value is None else int(value)

    try:
        start_ms = integer("start_ms", 0)
        end_ms = integer("end_ms", 2**63 - 1)
        if start_ms < 0 or end_ms <= start_ms:
            raise ValueError("start_ms must be nonnegative and less than end_ms")
        return start_ms, end_ms
    except ValueError as error:
        raise ValueError(f"invalid time range: {error}") from error


def iso_to_bound_ms(value):
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("from and to must include a time zone")
    duration = moment.astimezone(timezone.utc) - datetime(
        1970, 1, 1, tzinfo=timezone.utc
    )
    microseconds = (
        duration.days * 86400 + duration.seconds
    ) * 1_000_000 + duration.microseconds
    # A reading is stored at millisecond precision; round the bound upward.
    return (microseconds + 999) // 1000


@app.after_request
def add_cache_headers(response):
    # The API is private to the Raspberry Pi and Workers VPC. Cloudflare
    # Worker handles public caching independently.
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/health")
def health():
    with lock:
        return jsonify(dict(latest_data))


@app.route("/api/readings")
def readings_json():
    if not request.args:
        return jsonify(
            [storage.chart_row(row) for row in storage.latest(DB_PATH, MAX_READINGS)]
        )
    try:
        start_ms, end_ms = query_parameters()
        limit = int(request.args.get("limit", 1000))
        if not 1 <= limit <= 10000:
            raise ValueError("limit must be between 1 and 10000")
        if set(request.args) - {"start_ms", "end_ms", "limit"}:
            raise ValueError("unknown query parameter")
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    rows = storage.range_readings(DB_PATH, start_ms, end_ms, limit)
    return jsonify(
        [
            {"measured_at_ms": row["measured_at_ms"], **storage.chart_row(row)}
            for row in rows
        ]
    )


@app.route("/api/stats")
def stats_json():
    try:
        interval = request.args.get("interval")
        group_by = request.args.get("group_by")
        if interval not in (None, "hour", "day"):
            raise ValueError("interval must be hour or day")
        if group_by not in (None, "hour", "day", "week", "month"):
            raise ValueError("group_by must be hour, day, week or month")
        if interval and group_by:
            raise ValueError("interval and group_by cannot be combined")
        if set(request.args) - {
            "start_ms",
            "end_ms",
            "interval",
            "group_by",
            "from",
            "to",
        }:
            raise ValueError("unknown query parameter")
        if "from" in request.args or "to" in request.args:
            if "start_ms" in request.args or "end_ms" in request.args:
                raise ValueError("from/to cannot be combined with start_ms/end_ms")
            if "from" not in request.args or "to" not in request.args:
                raise ValueError("from and to are both required")
            start_ms = iso_to_bound_ms(request.args["from"])
            end_ms = iso_to_bound_ms(request.args["to"])
        else:
            start_ms, end_ms = query_parameters()
            if group_by and (
                "start_ms" not in request.args or "end_ms" not in request.args
            ):
                raise ValueError("group_by requires from/to or start_ms/end_ms")
        if start_ms < 0 or end_ms <= start_ms:
            raise ValueError("start must be nonnegative and less than end")
        buckets = None
        if group_by:
            # Validate the number of calendar periods before querying SQLite.
            buckets = storage.empty_buckets(start_ms, end_ms, group_by)
    except (ValueError, OverflowError, OSError) as error:
        return jsonify({"error": str(error)}), 400
    result = {
        "start_ms": start_ms,
        "end_ms": end_ms,
        "summary": storage.summary(
            DB_PATH,
            start_ms,
            end_ms,
            use_daily=group_by != "hour" and interval != "hour",
            use_hourly=group_by == "hour" or interval == "hour",
        ),
    }
    if interval:
        result["interval"] = interval
        result["buckets"] = storage.grouped(DB_PATH, start_ms, end_ms, interval)
    elif group_by:
        result["group_by"] = group_by
        rows = storage.grouped(DB_PATH, start_ms, end_ms, group_by)
        by_start = {row["bucket_start_ms"]: row for row in rows}
        result["buckets"] = [
            by_start.get(bucket["bucket_start_ms"], bucket) for bucket in buckets
        ]
    return jsonify(result)


def start_background_measurement():
    storage.initialize(DB_PATH)
    rows = storage.latest(DB_PATH, 1)
    initial_reading = None
    if rows:
        row = rows[-1]
        initial_reading = Reading(
            row["measured_at_ms"], row["temperature"], row["humidity"]
        )
        with lock:
            latest_data.update(
                temperature=row["temperature"],
                humidity=row["humidity"],
                sent_at=jst_string(row["measured_at_ms"]),
            )
    notifier = create_worker(
        config.get("notification", {}), MEASUREMENT_INTERVAL_SECONDS, initial_reading
    )
    if notifier is not None:
        try:
            notifier.start()
        except Exception:
            print("ntfy: publisher could not start; disabled", flush=True)
            notifier = None
    thread = threading.Thread(target=measurement_loop, args=(notifier,), daemon=True)
    thread.start()


if __name__ == "__main__":
    start_background_measurement()
    app.run(host=SERVER_HOST, port=SERVER_PORT, debug=False, use_reloader=False)
