"""
cairn-log :: Unified SQLite Telemetry Store (`telemetry_db.py`)
===============================================================

Manages ``shared/telemetry.sqlite`` (``SCHEMA_VERSION = 1``) storing UTC-epoch
millisecond weather sensor observations, step intervals, scalar biometrics
samples, sleep stages, recorded activity sessions, per-second activity streams,
and daily readiness summaries across 9 tables and 4 ISO-8601 inspection views.

Read-only queries (``create=False``) never create an empty database file on disk.
"""

from __future__ import annotations

import math
from pathlib import Path
import sqlite3
from typing import Iterable

from cairn_log.domain.telemetry_models import (
    BioActivityRecordRow,
    BioActivityRow,
    BioDailyRow,
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
    DeviceRecord,
    IngestLogRecord,
    TelemetryDbStats,
    WeatherRow,
    compute_file_sha256,
    dt_to_utc_ms,
    iso_to_utc_ms,
    utc_ms_to_dt,
    utc_ms_to_iso,
)

SCHEMA_VERSION = 1
SUPPORTS_STRICT = sqlite3.sqlite_version_info >= (3, 37, 0)


def _build_schema_sql() -> str:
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


class TelemetryDB:
    """Context-managed SQLite store for multi-trip weather and biometrics telemetry."""

    def __init__(self, db_path: Path, *, create: bool = False) -> None:
        self.db_path = db_path
        self.create = create
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> TelemetryDB:
        if not self.create and not self.db_path.is_file():
            raise FileNotFoundError(f"Telemetry database does not exist: {self.db_path}")
        if self.create:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path))
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(_build_schema_sql())
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()
        else:
            esc_p = self.db_path.resolve().as_posix().replace("%", "%25").replace("?", "%3f").replace("#", "%23")
            uri = f"file:{esc_p}?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
        self._conn = conn
        return self

    def __exit__(self, exc_type: object, _exc: object, _tb: object) -> None:
        if self._conn is not None:
            if self.create:
                if exc_type is None:
                    self._conn.commit()
                else:
                    self._conn.rollback()
            self._conn.close()
            self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        """Return active SQLite connection or raise ``RuntimeError`` outside context."""
        if self._conn is None:
            raise RuntimeError("TelemetryDB must be opened via 'with TelemetryDB(...) as db:'.")
        return self._conn

    def has_ingested_sha256(self, file_sha256: str) -> bool:
        """Return ``True`` if ``file_sha256`` is already recorded in ``ingest_log``."""
        row = self.conn.execute(
            "SELECT 1 FROM ingest_log WHERE file_sha256 = ? LIMIT 1", (file_sha256,)
        ).fetchone()
        return row is not None

    def get_ingested_sha256s(self) -> set[str]:
        """Return the set of all ``file_sha256`` digests recorded in ``ingest_log``."""
        rows = self.conn.execute("SELECT file_sha256 FROM ingest_log").fetchall()
        return {str(r[0]) for r in rows}

    def record_ingest(self, rec: IngestLogRecord) -> None:
        """Upsert an idempotent file-import audit row into ``ingest_log``."""
        self.conn.execute(
            """
            INSERT INTO ingest_log (file_sha256, source_path, adapter, ingested_at_utc, row_count, min_ts_ms, max_ts_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_sha256) DO UPDATE SET
                source_path = excluded.source_path,
                adapter = excluded.adapter,
                ingested_at_utc = excluded.ingested_at_utc,
                row_count = excluded.row_count,
                min_ts_ms = excluded.min_ts_ms,
                max_ts_ms = excluded.max_ts_ms
            """,
            (rec.file_sha256, rec.source_path, rec.adapter, rec.ingested_at_utc, rec.row_count, rec.min_ts_ms, rec.max_ts_ms),
        )

    def register_device(self, dev: DeviceRecord) -> None:
        """Upsert a sensor or biometrics device metadata record into ``devices``."""
        self.conn.execute(
            """
            INSERT INTO devices (device_id, label, domain, vendor, model, meta_json)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                label = excluded.label,
                domain = excluded.domain,
                vendor = COALESCE(excluded.vendor, devices.vendor),
                model = COALESCE(excluded.model, devices.model),
                meta_json = COALESCE(excluded.meta_json, devices.meta_json)
            """,
            (dev.device_id, dev.label, dev.domain, dev.vendor, dev.model, dev.meta_json),
        )

    def upsert_weather_samples(self, rows: Iterable[WeatherRow]) -> int:
        """Batch-upsert ``WeatherRow`` items into ``weather_samples``."""
        payload = [
            (r.device_id, int(r.ts_ms), float(r.temp_f), float(r.rh_pct))
            for r in rows
            if math.isfinite(float(r.temp_f)) and math.isfinite(float(r.rh_pct))
        ]
        if not payload:
            return 0
        self.conn.executemany(
            """
            INSERT INTO weather_samples (device_id, ts_ms, temp_f, rh_pct)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(device_id, ts_ms) DO UPDATE SET
                temp_f = excluded.temp_f,
                rh_pct = excluded.rh_pct
            """,
            payload,
        )
        return len(payload)

    def delete_weather_device_samples(self, device_id: str) -> int:
        """Delete ``weather_samples``, ``devices``, and matching ``ingest_log`` rows for ``device_id``."""
        dev_low = device_id.strip().lower()
        cur = self.conn.execute("DELETE FROM weather_samples WHERE device_id = ?", (device_id,))
        self.conn.execute("DELETE FROM devices WHERE device_id = ? AND domain = 'weather'", (device_id,))
        self.conn.execute(
            "DELETE FROM ingest_log WHERE lower(adapter) IN (?, ?) "
            "OR (adapter IN ('govee_csv', 'govee_zip') AND (lower(source_path) LIKE ? "
            "OR NOT EXISTS (SELECT 1 FROM devices WHERE domain = 'weather')))",
            (f"govee_csv:{dev_low}", f"govee_zip:{dev_low}", f"%{dev_low}%"),
        )
        return cur.rowcount

    def query_weather_samples(
        self,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        device_ids: Iterable[str] | None = None,
    ) -> list[WeatherRow]:
        """Query ``weather_samples`` ordered by ``(device_id, ts_ms)``."""
        clauses: list[str] = []
        params: list[object] = []
        if start_ms is not None:
            clauses.append("ts_ms >= ?")
            params.append(int(start_ms))
        if end_ms is not None:
            clauses.append("ts_ms <= ?")
            params.append(int(end_ms))
        if device_ids is not None:
            devs = list(device_ids)
            if not devs:
                return []
            placeholders = ",".join("?" for _ in devs)
            clauses.append(f"device_id IN ({placeholders})")
            params.extend(devs)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = self.conn.execute(
            f"SELECT device_id, ts_ms, temp_f, rh_pct FROM weather_samples {where} ORDER BY device_id, ts_ms",
            params,
        )
        return [WeatherRow(str(r[0]), int(r[1]), float(r[2]), float(r[3])) for r in cur.fetchall()]

    def query_devices(self, *, domain: str | None = None) -> list[DeviceRecord]:
        """Return registered ``DeviceRecord`` rows optionally filtered by ``domain``."""
        if domain:
            cur = self.conn.execute(
                "SELECT device_id, label, domain, vendor, model, meta_json FROM devices WHERE domain = ? ORDER BY device_id",
                (domain,),
            )
        else:
            cur = self.conn.execute(
                "SELECT device_id, label, domain, vendor, model, meta_json FROM devices ORDER BY device_id"
            )
        return [DeviceRecord(r[0], r[1], r[2], r[3], r[4], r[5]) for r in cur.fetchall()]

    def upsert_bio_steps(self, rows: Iterable[BioStepRow]) -> int:
        """Batch-upsert ``BioStepRow`` intervals into ``bio_steps``."""
        payload = [(int(r.start_ms), int(r.end_ms), r.source, int(r.steps)) for r in rows]
        if not payload:
            return 0
        self.conn.executemany(
            """
            INSERT INTO bio_steps (start_ms, end_ms, source, steps)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(start_ms, end_ms, source) DO UPDATE SET steps = excluded.steps
            """,
            payload,
        )
        return len(payload)

    def upsert_bio_samples(self, rows: Iterable[BioSampleRow]) -> int:
        """Batch-upsert scalar ``BioSampleRow`` observations into ``bio_samples``."""
        payload = [(int(r.ts_ms), r.source, r.metric, float(r.value)) for r in rows if math.isfinite(float(r.value))]
        if not payload:
            return 0
        self.conn.executemany(
            """
            INSERT INTO bio_samples (ts_ms, source, metric, value)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(ts_ms, source, metric) DO UPDATE SET value = excluded.value
            """,
            payload,
        )
        return len(payload)

    def upsert_bio_sleep(self, rows: Iterable[BioSleepRow]) -> int:
        """Batch-upsert ``BioSleepRow`` intervals into ``bio_sleep``."""
        payload = [(int(r.start_ms), int(r.end_ms), r.source, r.stage) for r in rows]
        if not payload:
            return 0
        self.conn.executemany(
            """
            INSERT INTO bio_sleep (start_ms, end_ms, source, stage)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(start_ms, source) DO UPDATE SET end_ms = excluded.end_ms, stage = excluded.stage
            """,
            payload,
        )
        return len(payload)

    def upsert_bio_activities(self, rows: Iterable[BioActivityRow]) -> int:
        """Upsert ``BioActivityRow`` headers in place without cascading child deletes."""
        payload = [
            (
                r.activity_id,
                r.source,
                int(r.start_ms),
                int(r.end_ms),
                r.sport,
                r.sub_sport,
                float(r.pack_weight_kg) if r.pack_weight_kg is not None else None,
                float(r.distance_m) if r.distance_m is not None else None,
                float(r.ascent_m) if r.ascent_m is not None else None,
                float(r.descent_m) if r.descent_m is not None else None,
                int(round(r.active_kcal)) if r.active_kcal is not None else None,
                int(r.avg_hr) if r.avg_hr is not None else None,
                int(r.max_hr) if r.max_hr is not None else None,
                float(r.avg_cadence_spm) if r.avg_cadence_spm is not None else None,
                float(r.avg_power_w) if r.avg_power_w is not None else None,
                float(r.aerobic_te) if r.aerobic_te is not None else None,
                float(r.anaerobic_te) if r.anaerobic_te is not None else None,
                float(r.training_load) if r.training_load is not None else None,
                r.gpx_exported,
            )
            for r in rows
        ]
        if not payload:
            return 0
        self.conn.executemany(
            """
            INSERT INTO bio_activities (
                activity_id, source, start_ms, end_ms, sport, sub_sport, pack_weight_kg,
                distance_m, ascent_m, descent_m, active_kcal, avg_hr, max_hr,
                avg_cadence_spm, avg_power_w, aerobic_te, anaerobic_te, training_load, gpx_exported
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(activity_id) DO UPDATE SET
                source = excluded.source,
                start_ms = excluded.start_ms,
                end_ms = excluded.end_ms,
                sport = COALESCE(excluded.sport, bio_activities.sport),
                sub_sport = COALESCE(excluded.sub_sport, bio_activities.sub_sport),
                pack_weight_kg = COALESCE(excluded.pack_weight_kg, bio_activities.pack_weight_kg),
                distance_m = COALESCE(excluded.distance_m, bio_activities.distance_m),
                ascent_m = COALESCE(excluded.ascent_m, bio_activities.ascent_m),
                descent_m = COALESCE(excluded.descent_m, bio_activities.descent_m),
                active_kcal = COALESCE(excluded.active_kcal, bio_activities.active_kcal),
                avg_hr = COALESCE(excluded.avg_hr, bio_activities.avg_hr),
                max_hr = COALESCE(excluded.max_hr, bio_activities.max_hr),
                avg_cadence_spm = COALESCE(excluded.avg_cadence_spm, bio_activities.avg_cadence_spm),
                avg_power_w = COALESCE(excluded.avg_power_w, bio_activities.avg_power_w),
                aerobic_te = COALESCE(excluded.aerobic_te, bio_activities.aerobic_te),
                anaerobic_te = COALESCE(excluded.anaerobic_te, bio_activities.anaerobic_te),
                training_load = COALESCE(excluded.training_load, bio_activities.training_load),
                gpx_exported = COALESCE(excluded.gpx_exported, bio_activities.gpx_exported)
            """,
            payload,
        )
        return len(payload)

    def upsert_bio_activity_records(self, rows: Iterable[BioActivityRecordRow]) -> int:
        """Batch-upsert per-second ``BioActivityRecordRow`` stream records."""
        payload = [
            (
                r.activity_id, int(r.ts_ms), r.lat, r.lon, r.ele_m, r.hr_bpm,
                r.cadence_spm, r.speed_mps, r.power_w, r.grade_pct, r.temp_c, r.stamina_pct,
            )
            for r in rows
        ]
        if not payload:
            return 0
        self.conn.executemany(
            """
            INSERT INTO bio_activity_records (
                activity_id, ts_ms, lat, lon, ele_m, hr_bpm, cadence_spm,
                speed_mps, power_w, grade_pct, temp_c, stamina_pct
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(activity_id, ts_ms) DO UPDATE SET
                lat = COALESCE(excluded.lat, bio_activity_records.lat),
                lon = COALESCE(excluded.lon, bio_activity_records.lon),
                ele_m = COALESCE(excluded.ele_m, bio_activity_records.ele_m),
                hr_bpm = COALESCE(excluded.hr_bpm, bio_activity_records.hr_bpm),
                cadence_spm = COALESCE(excluded.cadence_spm, bio_activity_records.cadence_spm),
                speed_mps = COALESCE(excluded.speed_mps, bio_activity_records.speed_mps),
                power_w = COALESCE(excluded.power_w, bio_activity_records.power_w),
                grade_pct = COALESCE(excluded.grade_pct, bio_activity_records.grade_pct),
                temp_c = COALESCE(excluded.temp_c, bio_activity_records.temp_c),
                stamina_pct = COALESCE(excluded.stamina_pct, bio_activity_records.stamina_pct)
            """,
            payload,
        )
        return len(payload)

    def upsert_bio_daily(self, rows: Iterable[BioDailyRow]) -> int:
        """Batch-upsert ``BioDailyRow`` physiological summary rows."""
        payload = [
            (
                r.date_local, r.source, r.resting_hr, r.hrv_avg_ms, r.hrv_status, r.sleep_score,
                r.bb_min, r.bb_max, r.stress_avg, r.training_readiness, r.vo2_max, r.active_kcal, r.bmr_kcal,
            )
            for r in rows
        ]
        if not payload:
            return 0
        self.conn.executemany(
            """
            INSERT INTO bio_daily (
                date_local, source, resting_hr, hrv_avg_ms, hrv_status, sleep_score,
                bb_min, bb_max, stress_avg, training_readiness, vo2_max, active_kcal, bmr_kcal
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date_local, source) DO UPDATE SET
                resting_hr = COALESCE(excluded.resting_hr, bio_daily.resting_hr),
                hrv_avg_ms = COALESCE(excluded.hrv_avg_ms, bio_daily.hrv_avg_ms),
                hrv_status = COALESCE(excluded.hrv_status, bio_daily.hrv_status),
                sleep_score = COALESCE(excluded.sleep_score, bio_daily.sleep_score),
                bb_min = COALESCE(excluded.bb_min, bio_daily.bb_min),
                bb_max = COALESCE(excluded.bb_max, bio_daily.bb_max),
                stress_avg = COALESCE(excluded.stress_avg, bio_daily.stress_avg),
                training_readiness = COALESCE(excluded.training_readiness, bio_daily.training_readiness),
                vo2_max = COALESCE(excluded.vo2_max, bio_daily.vo2_max),
                active_kcal = COALESCE(excluded.active_kcal, bio_daily.active_kcal),
                bmr_kcal = COALESCE(excluded.bmr_kcal, bio_daily.bmr_kcal)
            """,
            payload,
        )
        return len(payload)

    def query_bio_steps(self, *, start_ms: int | None = None, end_ms: int | None = None) -> list[BioStepRow]:
        """Query ``bio_steps`` intervals overlapping ``[start_ms, end_ms]``."""
        clauses, params = [], []
        if start_ms is not None:
            clauses.append("end_ms > ?")
            params.append(int(start_ms))
        if end_ms is not None:
            clauses.append("start_ms < ?")
            params.append(int(end_ms))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = self.conn.execute(
            f"SELECT start_ms, end_ms, source, steps FROM bio_steps {where} ORDER BY start_ms, end_ms, source",
            params,
        )
        return [BioStepRow(int(r[0]), int(r[1]), str(r[2]), int(r[3])) for r in cur.fetchall()]

    def query_bio_samples(
        self,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        metrics: Iterable[str] | None = None,
    ) -> list[BioSampleRow]:
        """Query scalar ``bio_samples`` rows within ``[start_ms, end_ms]``."""
        clauses: list[str] = []
        params: list[object] = []
        if start_ms is not None:
            clauses.append("ts_ms >= ?")
            params.append(int(start_ms))
        if end_ms is not None:
            clauses.append("ts_ms <= ?")
            params.append(int(end_ms))
        if metrics is not None:
            mlist = list(metrics)
            if not mlist:
                return []
            clauses.append(f"metric IN ({','.join('?' for _ in mlist)})")
            params.extend(mlist)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = self.conn.execute(
            f"SELECT ts_ms, source, metric, value FROM bio_samples {where} ORDER BY ts_ms, metric, source",
            params,
        )
        return [BioSampleRow(int(r[0]), str(r[1]), str(r[2]), float(r[3])) for r in cur.fetchall()]

    def query_bio_sleep(self, *, start_ms: int | None = None, end_ms: int | None = None) -> list[BioSleepRow]:
        """Query ``bio_sleep`` intervals overlapping ``[start_ms, end_ms]``."""
        clauses, params = [], []
        if start_ms is not None:
            clauses.append("end_ms > ?")
            params.append(int(start_ms))
        if end_ms is not None:
            clauses.append("start_ms < ?")
            params.append(int(end_ms))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = self.conn.execute(
            f"SELECT start_ms, end_ms, source, stage FROM bio_sleep {where} ORDER BY start_ms, source",
            params,
        )
        return [BioSleepRow(int(r[0]), int(r[1]), str(r[2]), str(r[3])) for r in cur.fetchall()]

    def query_bio_activities(self, *, start_ms: int | None = None, end_ms: int | None = None) -> list[BioActivityRow]:
        """Query ``bio_activities`` sessions overlapping ``[start_ms, end_ms]``."""
        clauses, params = [], []
        if start_ms is not None:
            clauses.append("end_ms >= ?")
            params.append(int(start_ms))
        if end_ms is not None:
            clauses.append("start_ms <= ?")
            params.append(int(end_ms))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = self.conn.execute(
            f"""
            SELECT activity_id, source, start_ms, end_ms, sport, sub_sport, pack_weight_kg,
                   distance_m, ascent_m, descent_m, active_kcal, avg_hr, max_hr,
                   avg_cadence_spm, avg_power_w, aerobic_te, anaerobic_te, training_load, gpx_exported
            FROM bio_activities {where} ORDER BY start_ms
            """,
            params,
        )
        return [BioActivityRow(*row) for row in cur.fetchall()]

    def query_bio_activity_records(self, activity_id: str) -> list[BioActivityRecordRow]:
        """Query per-second ``bio_activity_records`` rows for ``activity_id``."""
        cur = self.conn.execute(
            """
            SELECT activity_id, ts_ms, lat, lon, ele_m, hr_bpm, cadence_spm,
                   speed_mps, power_w, grade_pct, temp_c, stamina_pct
            FROM bio_activity_records WHERE activity_id = ? ORDER BY ts_ms
            """,
            (activity_id,),
        )
        return [BioActivityRecordRow(*row) for row in cur.fetchall()]


def read_telemetry_db_stats(db_path: Path) -> TelemetryDbStats:
    """Inspect ``db_path`` without creating it on disk and summarize table row counts."""
    if not db_path.is_file():
        return TelemetryDbStats(exists=False, db_path=db_path)
    try:
        with TelemetryDB(db_path, create=False) as db:
            ver = int(db.conn.execute("PRAGMA user_version").fetchone()[0])
            ing_cnt = int(db.conn.execute("SELECT COUNT(*) FROM ingest_log").fetchone()[0])
            wx_devs = tuple(
                r[0] for r in db.conn.execute("SELECT DISTINCT device_id FROM weather_samples ORDER BY device_id")
            )
            wx_agg = db.conn.execute("SELECT COUNT(*), MIN(ts_ms), MAX(ts_ms) FROM weather_samples").fetchone()

            st_agg = db.conn.execute("SELECT COUNT(*), MIN(start_ms), MAX(end_ms) FROM bio_steps").fetchone()
            sm_agg = db.conn.execute("SELECT COUNT(*), MIN(ts_ms), MAX(ts_ms) FROM bio_samples").fetchone()
            sl_agg = db.conn.execute("SELECT COUNT(*), MIN(start_ms), MAX(end_ms) FROM bio_sleep").fetchone()
            act_cnt = int(db.conn.execute("SELECT COUNT(*) FROM bio_activities").fetchone()[0])
            day_cnt = int(db.conn.execute("SELECT COUNT(*) FROM bio_daily").fetchone()[0])

            bio_srcs = sorted(
                {r[0] for r in db.conn.execute("SELECT DISTINCT source FROM bio_steps")}
                | {r[0] for r in db.conn.execute("SELECT DISTINCT source FROM bio_samples")}
                | {r[0] for r in db.conn.execute("SELECT DISTINCT source FROM bio_sleep")}
                | {r[0] for r in db.conn.execute("SELECT DISTINCT source FROM bio_activities")}
            )
            bio_mets = tuple(
                r[0] for r in db.conn.execute("SELECT DISTINCT metric FROM bio_samples ORDER BY metric")
            )
            bio_mins = [v for v in (st_agg[1], sm_agg[1], sl_agg[1]) if v is not None]
            bio_maxs = [v for v in (st_agg[2], sm_agg[2], sl_agg[2]) if v is not None]

            return TelemetryDbStats(
                exists=True,
                db_path=db_path,
                schema_version=ver,
                ingest_count=ing_cnt,
                weather_device_count=len(wx_devs),
                weather_devices=wx_devs,
                weather_row_count=int(wx_agg[0]),
                weather_min_ms=wx_agg[1],
                weather_max_ms=wx_agg[2],
                bio_step_rows=int(st_agg[0]),
                bio_sample_rows=int(sm_agg[0]),
                bio_sleep_rows=int(sl_agg[0]),
                bio_activity_rows=act_cnt,
                bio_daily_rows=day_cnt,
                bio_sources=tuple(bio_srcs),
                bio_metrics=bio_mets,
                bio_min_ms=min(bio_mins) if bio_mins else None,
                bio_max_ms=max(bio_maxs) if bio_maxs else None,
            )
    except (OSError, sqlite3.Error):
        return TelemetryDbStats(exists=False, db_path=db_path)


__all__ = [
    "BioActivityRecordRow", "BioActivityRow", "BioDailyRow", "BioSampleRow", "BioSleepRow",
    "BioStepRow", "DeviceRecord", "IngestLogRecord", "SCHEMA_VERSION", "TelemetryDB",
    "TelemetryDbStats", "WeatherRow", "compute_file_sha256", "dt_to_utc_ms",
    "iso_to_utc_ms", "read_telemetry_db_stats", "utc_ms_to_dt", "utc_ms_to_iso",
]
