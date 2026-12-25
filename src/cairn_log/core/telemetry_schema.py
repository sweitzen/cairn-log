"""
cairn-log :: SQLite Telemetry Schema v1 DDL & Views (`telemetry_schema.py`)
===========================================================================

Defines ``SCHEMA_VERSION``, SQLite ``STRICT`` table support detection, and the
complete DDL for all 9 telemetry tables and 4 human-readable ISO-8601 UTC
inspection views managed by ``TelemetryDB``.
"""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 1
SUPPORTS_STRICT = sqlite3.sqlite_version_info >= (3, 37, 0)


def build_schema_sql() -> str:
    """Return DDL for all 9 Schema v1 tables and 4 human-readable ISO-8601 UTC views."""
    strict_kw = " STRICT" if SUPPORTS_STRICT else ""
    return f"""
    CREATE TABLE IF NOT EXISTS devices (
        device_id TEXT PRIMARY KEY,
        label TEXT NOT NULL,
        domain TEXT NOT NULL,
        vendor TEXT,
        model TEXT,
        meta_json TEXT
    ){strict_kw};

    CREATE TABLE IF NOT EXISTS ingest_log (
        file_sha256 TEXT PRIMARY KEY,
        source_path TEXT NOT NULL,
        adapter TEXT NOT NULL,
        ingested_at_utc TEXT NOT NULL,
        row_count INTEGER NOT NULL,
        min_ts_ms INTEGER,
        max_ts_ms INTEGER
    ){strict_kw};

    CREATE TABLE IF NOT EXISTS weather_samples (
        device_id TEXT NOT NULL,
        ts_ms INTEGER NOT NULL,
        temp_f REAL NOT NULL,
        rh_pct REAL NOT NULL,
        PRIMARY KEY (device_id, ts_ms)
    ){strict_kw};
    CREATE INDEX IF NOT EXISTS idx_weather_ts ON weather_samples (ts_ms);

    CREATE TABLE IF NOT EXISTS bio_steps (
        start_ms INTEGER NOT NULL,
        end_ms INTEGER NOT NULL,
        source TEXT NOT NULL,
        steps INTEGER NOT NULL,
        PRIMARY KEY (start_ms, end_ms, source)
    ){strict_kw};
    CREATE INDEX IF NOT EXISTS idx_bio_steps_end ON bio_steps (end_ms);

    CREATE TABLE IF NOT EXISTS bio_samples (
        ts_ms INTEGER NOT NULL,
        source TEXT NOT NULL,
        metric TEXT NOT NULL,
        value REAL NOT NULL,
        PRIMARY KEY (ts_ms, source, metric)
    ){strict_kw};
    CREATE INDEX IF NOT EXISTS idx_bio_samples_metric_ts ON bio_samples (metric, ts_ms);

    CREATE TABLE IF NOT EXISTS bio_sleep (
        start_ms INTEGER NOT NULL,
        end_ms INTEGER NOT NULL,
        source TEXT NOT NULL,
        stage TEXT NOT NULL,
        PRIMARY KEY (start_ms, source)
    ){strict_kw};
    CREATE INDEX IF NOT EXISTS idx_bio_sleep_end ON bio_sleep (end_ms);

    CREATE TABLE IF NOT EXISTS bio_activities (
        activity_id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        start_ms INTEGER NOT NULL,
        end_ms INTEGER NOT NULL,
        sport TEXT,
        sub_sport TEXT,
        pack_weight_kg REAL,
        distance_m REAL,
        ascent_m REAL,
        descent_m REAL,
        active_kcal INTEGER,
        avg_hr INTEGER,
        max_hr INTEGER,
        avg_cadence_spm REAL,
        avg_power_w REAL,
        aerobic_te REAL,
        anaerobic_te REAL,
        training_load REAL,
        gpx_exported TEXT
    ){strict_kw};
    CREATE INDEX IF NOT EXISTS idx_bio_activities_start ON bio_activities (start_ms);

    CREATE TABLE IF NOT EXISTS bio_activity_records (
        activity_id TEXT NOT NULL,
        ts_ms INTEGER NOT NULL,
        lat REAL,
        lon REAL,
        ele_m REAL,
        hr_bpm INTEGER,
        cadence_spm REAL,
        speed_mps REAL,
        power_w REAL,
        grade_pct REAL,
        temp_c REAL,
        stamina_pct REAL,
        PRIMARY KEY (activity_id, ts_ms),
        FOREIGN KEY (activity_id) REFERENCES bio_activities(activity_id) ON DELETE CASCADE
    ){strict_kw};

    CREATE TABLE IF NOT EXISTS bio_daily (
        date_local TEXT NOT NULL,
        source TEXT NOT NULL,
        resting_hr INTEGER,
        hrv_avg_ms REAL,
        hrv_status TEXT,
        sleep_score INTEGER,
        bb_min INTEGER,
        bb_max INTEGER,
        stress_avg INTEGER,
        training_readiness INTEGER,
        vo2_max REAL,
        active_kcal INTEGER,
        bmr_kcal INTEGER,
        PRIMARY KEY (date_local, source)
    ){strict_kw};

    CREATE VIEW IF NOT EXISTS v_weather_samples AS
    SELECT
        strftime('%Y-%m-%dT%H:%M:%SZ', ts_ms / 1000, 'unixepoch') AS ts_utc,
        ts_ms,
        device_id,
        temp_f,
        rh_pct
    FROM weather_samples;

    CREATE VIEW IF NOT EXISTS v_bio_steps AS
    SELECT
        strftime('%Y-%m-%dT%H:%M:%SZ', start_ms / 1000, 'unixepoch') AS start_utc,
        strftime('%Y-%m-%dT%H:%M:%SZ', end_ms / 1000, 'unixepoch') AS end_utc,
        start_ms,
        end_ms,
        source,
        steps
    FROM bio_steps;

    CREATE VIEW IF NOT EXISTS v_bio_samples AS
    SELECT
        strftime('%Y-%m-%dT%H:%M:%SZ', ts_ms / 1000, 'unixepoch') AS ts_utc,
        ts_ms,
        source,
        metric,
        value
    FROM bio_samples;

    CREATE VIEW IF NOT EXISTS v_bio_sleep AS
    SELECT
        strftime('%Y-%m-%dT%H:%M:%SZ', start_ms / 1000, 'unixepoch') AS start_utc,
        strftime('%Y-%m-%dT%H:%M:%SZ', end_ms / 1000, 'unixepoch') AS end_utc,
        start_ms,
        end_ms,
        source,
        stage
    FROM bio_sleep;
    """


__all__ = ["SCHEMA_VERSION", "SUPPORTS_STRICT", "build_schema_sql"]
