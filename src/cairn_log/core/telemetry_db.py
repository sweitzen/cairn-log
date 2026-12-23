"""
cairn-log :: Unified SQLite Telemetry Database (`shared/telemetry.sqlite`)
==========================================================================

Pure standard-library SQLite persistence layer shared by weather/microclimate
telemetry (``weather_samples``) and Fenix-9-shaped biometrics tables
(``bio_steps``, ``bio_samples``, ``bio_sleep``, ``bio_activities``,
``bio_activity_records``, ``bio_daily``), alongside a ``devices`` registry
and SHA-256 ``ingest_log`` for idempotent imports.

All timestamps are stored as ``INTEGER`` Unix epoch milliseconds in UTC.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Sequence

SCHEMA_VERSION = 1
VALID_JOURNAL_MODES = frozenset({"WAL", "DELETE"})


# =============================================================================
# Timestamp & Hashing Helpers
# =============================================================================

def dt_to_utc_ms(dt: datetime) -> int:
    """Convert an aware ``datetime`` to integer Unix epoch milliseconds (UTC)."""
    if dt.tzinfo is None:
        raise ValueError("dt_to_utc_ms requires a timezone-aware datetime.")
    utc_dt = dt.astimezone(timezone.utc)
    return int(round(utc_dt.timestamp() * 1000.0))


def utc_ms_to_dt(ts_ms: int, tz: tzinfo = timezone.utc) -> datetime:
    """Convert integer Unix epoch milliseconds (UTC) to an aware ``datetime`` in ``tz``."""
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone(tz)


def utc_ms_to_iso(ts_ms: int, omit_zero_ms: bool = False) -> str:
    """Format integer Unix epoch milliseconds (UTC) as ISO-8601 UTC."""
    sec, rem_ms = divmod(int(ts_ms), 1000)
    stamp = datetime.fromtimestamp(sec, tz=timezone.utc)
    if omit_zero_ms and rem_ms == 0:
        return f"{stamp.strftime('%Y-%m-%dT%H:%M:%S')}Z"
    return f"{stamp.strftime('%Y-%m-%dT%H:%M:%S')}.{rem_ms:03d}Z"


def compute_file_sha256(path: Path) -> str:
    """Compute the lowercase hex SHA-256 digest of ``path`` in streaming 1 MiB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


# =============================================================================
# Canonical Row & Summary Dataclasses
# =============================================================================

@dataclass(frozen=True)
class DeviceRecord:
    """Metadata row in the ``devices`` registry table."""

    device_id: str
    display_name: str
    domain: str  # 'weather' | 'biometrics' | 'gps'
    vendor: str
    model: str | None = None
    notes: str | None = None


@dataclass(frozen=True)
class IngestLogRecord:
    """Metadata row in ``ingest_log`` recording one imported source file."""

    file_sha256: str
    filename: str
    adapter: str
    ingested_ts_ms: int
    row_count: int
    min_ts_ms: int | None = None
    max_ts_ms: int | None = None


@dataclass(frozen=True)
class WeatherRow:
    """One UTC thermo-hygrometer sample in the tall ``weather_samples`` table."""

    ts_ms: int
    device_id: str
    temp_f: float
    rh_pct: float


@dataclass(frozen=True)
class BioStepRow:
    """One variable-length step interval in ``bio_steps`` (UTC epoch ms, no distance_m)."""

    start_ms: int
    end_ms: int
    source: str
    steps: int


@dataclass(frozen=True)
class BioSampleRow:
    """One point-in-time biometric observation in the tall ``bio_samples`` table."""

    metric: str
    ts_ms: int
    source: str
    value: float
    quality: int | None = None


@dataclass(frozen=True)
class BioSleepRow:
    """One sleep stage interval in ``bio_sleep`` (UTC epoch ms)."""

    start_ms: int
    end_ms: int
    source: str
    stage: str  # 'awake' | 'light' | 'deep' | 'rem' | 'nap' | 'unknown'


@dataclass(frozen=True)
class BioActivityRow:
    """One recorded workout/hike session header in ``bio_activities``."""

    activity_id: str
    source: str
    start_ms: int
    end_ms: int
    sport: str
    sub_sport: str | None = None
    pack_weight_kg: float | None = None
    active_kcal: int | None = None
    avg_hr_bpm: float | None = None
    max_hr_bpm: int | None = None
    avg_cadence_spm: float | None = None
    ascent_m: float | None = None
    descent_m: float | None = None
    gpx_exported: str | None = None


@dataclass(frozen=True)
class BioActivityRecordRow:
    """One 1 Hz physiological trail sample in ``bio_activity_records``."""

    activity_id: str
    ts_ms: int
    hr_bpm: int | None = None
    cadence_spm: float | None = None
    baro_ele_m: float | None = None
    temp_c: float | None = None
    stamina_pct: int | None = None
    power_w: int | None = None


@dataclass(frozen=True)
class BioDailyRow:
    """One daily/nightly wellness rollup in ``bio_daily``."""

    date_local: str
    source: str
    resting_hr: int | None = None
    hrv_avg_ms: float | None = None
    sleep_score: int | None = None
    bb_min: int | None = None
    bb_max: int | None = None
    readiness: int | None = None
    vo2_max: float | None = None
    active_kcal: int | None = None
    bmr_kcal: int | None = None


@dataclass(frozen=True)
class TelemetryDbStats:
    """Lightweight read-only inventory snapshot of ``shared/telemetry.sqlite``."""

    path: Path
    exists: bool
    size_bytes: int = 0
    schema_version: int = 0
    journal_mode: str = ""
    weather_device_count: int = 0
    weather_row_count: int = 0
    weather_min_ms: int | None = None
    weather_max_ms: int | None = None
    bio_source_count: int = 0
    bio_step_rows: int = 0
    bio_sample_rows: int = 0
    bio_sleep_rows: int = 0
    bio_activity_rows: int = 0
    bio_daily_rows: int = 0
    ingest_count: int = 0


# =============================================================================
# Schema DDL (Version 1)
# =============================================================================

def _build_schema_v1_ddl(use_strict: bool = True) -> str:
    """Return Schema v1 DDL statements, optionally omitting ``STRICT`` for SQLite < 3.37."""
    strict_only = " STRICT" if use_strict else ""
    strict_wor = " STRICT, WITHOUT ROWID" if use_strict else " WITHOUT ROWID"

    return f"""
CREATE TABLE IF NOT EXISTS devices (
    device_id    TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    domain       TEXT NOT NULL CHECK (domain IN ('weather', 'biometrics', 'gps')),
    vendor       TEXT NOT NULL,
    model        TEXT,
    notes        TEXT
){strict_only};

CREATE TABLE IF NOT EXISTS ingest_log (
    file_sha256     TEXT PRIMARY KEY,
    filename        TEXT NOT NULL,
    adapter         TEXT NOT NULL,
    ingested_ts_ms  INTEGER NOT NULL,
    row_count       INTEGER NOT NULL,
    min_ts_ms       INTEGER,
    max_ts_ms       INTEGER
){strict_only};

CREATE TABLE IF NOT EXISTS weather_samples (
    ts_ms      INTEGER NOT NULL,
    device_id  TEXT NOT NULL REFERENCES devices(device_id),
    temp_f     REAL NOT NULL,
    rh_pct     REAL NOT NULL CHECK (rh_pct >= 0.0 AND rh_pct <= 100.0),
    PRIMARY KEY (ts_ms, device_id)
){strict_wor};

CREATE INDEX IF NOT EXISTS idx_weather_device_ts
    ON weather_samples (device_id, ts_ms);

CREATE TABLE IF NOT EXISTS bio_steps (
    start_ms   INTEGER NOT NULL,
    end_ms     INTEGER NOT NULL CHECK (end_ms >= start_ms),
    source     TEXT NOT NULL REFERENCES devices(device_id),
    steps      INTEGER NOT NULL CHECK (steps >= 0),
    PRIMARY KEY (start_ms, end_ms, source)
){strict_wor};

CREATE INDEX IF NOT EXISTS idx_bio_steps_end
    ON bio_steps (end_ms, start_ms);

CREATE INDEX IF NOT EXISTS idx_bio_steps_source_start
    ON bio_steps (source, start_ms);

CREATE TABLE IF NOT EXISTS bio_samples (
    metric     TEXT NOT NULL,
    ts_ms      INTEGER NOT NULL,
    source     TEXT NOT NULL REFERENCES devices(device_id),
    value      REAL NOT NULL,
    quality    INTEGER,
    PRIMARY KEY (metric, ts_ms, source)
){strict_wor};

CREATE INDEX IF NOT EXISTS idx_bio_samples_ts
    ON bio_samples (ts_ms, metric);

CREATE TABLE IF NOT EXISTS bio_sleep (
    start_ms   INTEGER NOT NULL,
    end_ms     INTEGER NOT NULL CHECK (end_ms > start_ms),
    source     TEXT NOT NULL REFERENCES devices(device_id),
    stage      TEXT NOT NULL CHECK (stage IN ('awake', 'light', 'deep', 'rem', 'nap', 'unknown')),
    PRIMARY KEY (start_ms, end_ms, source)
){strict_wor};

CREATE INDEX IF NOT EXISTS idx_bio_sleep_end
    ON bio_sleep (end_ms, start_ms);

CREATE TABLE IF NOT EXISTS bio_activities (
    activity_id     TEXT PRIMARY KEY,
    source          TEXT NOT NULL REFERENCES devices(device_id),
    start_ms        INTEGER NOT NULL,
    end_ms          INTEGER NOT NULL CHECK (end_ms >= start_ms),
    sport           TEXT NOT NULL,
    sub_sport       TEXT,
    pack_weight_kg  REAL,
    active_kcal     INTEGER,
    avg_hr_bpm      REAL,
    max_hr_bpm      INTEGER,
    avg_cadence_spm REAL,
    ascent_m        REAL,
    descent_m       REAL,
    gpx_exported    TEXT
){strict_only};

CREATE INDEX IF NOT EXISTS idx_bio_activities_time
    ON bio_activities (start_ms, end_ms);

CREATE TABLE IF NOT EXISTS bio_activity_records (
    activity_id  TEXT NOT NULL REFERENCES bio_activities(activity_id) ON DELETE CASCADE,
    ts_ms        INTEGER NOT NULL,
    hr_bpm       INTEGER,
    cadence_spm  REAL,
    baro_ele_m   REAL,
    temp_c       REAL,
    stamina_pct  INTEGER,
    power_w      INTEGER,
    PRIMARY KEY (activity_id, ts_ms)
){strict_wor};

CREATE INDEX IF NOT EXISTS idx_bio_actrec_ts
    ON bio_activity_records (ts_ms);

CREATE TABLE IF NOT EXISTS bio_daily (
    date_local   TEXT NOT NULL,
    source       TEXT NOT NULL REFERENCES devices(device_id),
    resting_hr   INTEGER,
    hrv_avg_ms   REAL,
    sleep_score  INTEGER,
    bb_min       INTEGER,
    bb_max       INTEGER,
    readiness    INTEGER,
    vo2_max      REAL,
    active_kcal  INTEGER,
    bmr_kcal     INTEGER,
    PRIMARY KEY (date_local, source)
){strict_wor};

CREATE VIEW IF NOT EXISTS v_weather_samples AS
SELECT
    strftime('%Y-%m-%dT%H:%M:%S', ts_ms / 1000, 'unixepoch') ||
        printf('.%03dZ', ts_ms % 1000) AS ts_utc,
    ts_ms,
    device_id,
    temp_f,
    rh_pct
FROM weather_samples;

CREATE VIEW IF NOT EXISTS v_bio_steps AS
SELECT
    strftime('%Y-%m-%dT%H:%M:%S', start_ms / 1000, 'unixepoch') ||
        printf('.%03dZ', start_ms % 1000) AS start_time_utc,
    strftime('%Y-%m-%dT%H:%M:%S', end_ms / 1000, 'unixepoch') ||
        printf('.%03dZ', end_ms % 1000) AS end_time_utc,
    ROUND((end_ms - start_ms) / 1000.0, 3) AS duration_s,
    steps,
    source
FROM bio_steps;

CREATE VIEW IF NOT EXISTS v_bio_samples AS
SELECT
    strftime('%Y-%m-%dT%H:%M:%S', ts_ms / 1000, 'unixepoch') ||
        printf('.%03dZ', ts_ms % 1000) AS ts_utc,
    metric,
    value,
    quality,
    source
FROM bio_samples;

CREATE VIEW IF NOT EXISTS v_bio_sleep AS
SELECT
    strftime('%Y-%m-%dT%H:%M:%S', start_ms / 1000, 'unixepoch') ||
        printf('.%03dZ', start_ms % 1000) AS start_time_utc,
    strftime('%Y-%m-%dT%H:%M:%S', end_ms / 1000, 'unixepoch') ||
        printf('.%03dZ', end_ms % 1000) AS end_time_utc,
    ROUND((end_ms - start_ms) / 60000.0, 1) AS duration_min,
    stage,
    source
FROM bio_sleep;
"""


# =============================================================================
# TelemetryDB Connection & Repository Wrapper
# =============================================================================

class TelemetryDB:
    """Manages connections, schema migrations, and queries for ``shared/telemetry.sqlite``.

    Pass ``create=False`` for read-only callers (such as ``cairn status`` or
    silent opt-in analysis) so a missing database file is never created on disk.
    """

    def __init__(
        self,
        db_path: Path,
        journal_mode: str = "WAL",
        create: bool = True,
    ) -> None:
        """Open (or optionally skip creating) the SQLite telemetry database at ``db_path``."""
        self.db_path = Path(db_path)
        jm = journal_mode.strip().upper()
        if jm not in VALID_JOURNAL_MODES:
            raise ValueError(f"Unsupported SQLite journal_mode {journal_mode!r}; use WAL or DELETE.")
        self.journal_mode = jm
        self.create = create
        self._conn: sqlite3.Connection | None = None

        if not create and not self.db_path.is_file():
            return

        if create:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path))
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute(f"PRAGMA journal_mode = {self.journal_mode};")
            if self.journal_mode == "WAL":
                conn.execute("PRAGMA synchronous = NORMAL;")
            self._conn = conn
            self._ensure_schema()
        else:
            conn = sqlite3.connect(str(self.db_path))
            conn.execute("PRAGMA foreign_keys = ON;")
            self._conn = conn

    @property
    def is_open(self) -> bool:
        """Return ``True`` when an active SQLite connection is open."""
        return self._conn is not None

    def _require_conn(self) -> sqlite3.Connection:
        """Return the open SQLite connection or raise ``FileNotFoundError``."""
        if self._conn is None:
            raise FileNotFoundError(f"Telemetry database does not exist: {self.db_path}")
        return self._conn

    def _ensure_schema(self) -> None:
        """Run sequential ``PRAGMA user_version`` migrations up to ``SCHEMA_VERSION``."""
        conn = self._require_conn()
        cur_ver = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        if cur_ver > SCHEMA_VERSION:
            raise RuntimeError(
                f"Telemetry DB {self.db_path} has schema version {cur_ver}, "
                f"newer than supported version {SCHEMA_VERSION}."
            )
        if cur_ver < 1:
            use_strict = sqlite3.sqlite_version_info >= (3, 37, 0)
            ddl = _build_schema_v1_ddl(use_strict=use_strict)
            with conn:
                conn.executescript(ddl)
                conn.execute("PRAGMA user_version = 1;")

    def close(self) -> None:
        """Close the underlying SQLite connection cleanly."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> TelemetryDB:
        """Enter context manager."""
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        """Exit context manager and close connection."""
        self.close()

    # -------------------------------------------------------------------------
    # Devices & Ingest Log
    # -------------------------------------------------------------------------

    def register_device(self, device: DeviceRecord) -> None:
        """Insert or update a device row in the ``devices`` registry."""
        conn = self._require_conn()
        with conn:
            conn.execute(
                """
                INSERT INTO devices (device_id, display_name, domain, vendor, model, notes)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    domain       = excluded.domain,
                    vendor       = excluded.vendor,
                    model        = COALESCE(excluded.model, devices.model),
                    notes        = COALESCE(excluded.notes, devices.notes)
                """,
                (
                    device.device_id,
                    device.display_name,
                    device.domain,
                    device.vendor,
                    device.model,
                    device.notes,
                ),
            )

    def list_devices(self, domain: str | None = None) -> list[DeviceRecord]:
        """Return registered devices, optionally filtered by ``domain``."""
        if self._conn is None:
            return []
        if domain is not None:
            rows = self._conn.execute(
                "SELECT device_id, display_name, domain, vendor, model, notes "
                "FROM devices WHERE domain = ? ORDER BY device_id ASC",
                (domain,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT device_id, display_name, domain, vendor, model, notes "
                "FROM devices ORDER BY domain ASC, device_id ASC"
            ).fetchall()
        return [DeviceRecord(*r) for r in rows]

    def is_ingested(self, file_sha256: str) -> IngestLogRecord | None:
        """Look up ``file_sha256`` in ``ingest_log``; return ``None`` if not yet imported."""
        if self._conn is None:
            return None
        row = self._conn.execute(
            "SELECT file_sha256, filename, adapter, ingested_ts_ms, row_count, min_ts_ms, max_ts_ms "
            "FROM ingest_log WHERE file_sha256 = ?",
            (file_sha256,),
        ).fetchone()
        return IngestLogRecord(*row) if row is not None else None

    def record_ingest(self, entry: IngestLogRecord) -> None:
        """Record or update an imported source file entry in ``ingest_log``."""
        conn = self._require_conn()
        with conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO ingest_log
                    (file_sha256, filename, adapter, ingested_ts_ms, row_count, min_ts_ms, max_ts_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.file_sha256,
                    entry.filename,
                    entry.adapter,
                    entry.ingested_ts_ms,
                    entry.row_count,
                    entry.min_ts_ms,
                    entry.max_ts_ms,
                ),
            )

    # -------------------------------------------------------------------------
    # Weather Samples
    # -------------------------------------------------------------------------

    def upsert_weather_samples(self, rows: Sequence[WeatherRow]) -> tuple[int, int, int]:
        """Batch-upsert ``weather_samples`` in a single transaction.

        Returns ``(new_rows, duplicate_rows, total_device_rows)`` where
        ``total_device_rows`` is the post-upsert row count across the affected
        device ID(s).
        """
        conn = self._require_conn()
        if not rows:
            return 0, 0, 0

        dev_ids = sorted({r.device_id for r in rows})
        placeholders = ",".join("?" for _ in dev_ids)
        params = [(r.ts_ms, r.device_id, r.temp_f, r.rh_pct) for r in rows]

        with conn:
            before = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM weather_samples WHERE device_id IN ({placeholders})",
                    dev_ids,
                ).fetchone()[0]
            )
            conn.executemany(
                """
                INSERT OR REPLACE INTO weather_samples (ts_ms, device_id, temp_f, rh_pct)
                VALUES (?, ?, ?, ?)
                """,
                params,
            )
            after = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM weather_samples WHERE device_id IN ({placeholders})",
                    dev_ids,
                ).fetchone()[0]
            )

        new_rows = max(0, after - before)
        dup_rows = max(0, len(rows) - new_rows)
        return new_rows, dup_rows, after

    def delete_weather_device_samples(self, device_id: str) -> int:
        """Delete all ``weather_samples`` rows for ``device_id`` and return deleted count."""
        conn = self._require_conn()
        with conn:
            cur = conn.execute("DELETE FROM weather_samples WHERE device_id = ?", (device_id,))
        return int(cur.rowcount or 0)

    def query_weather_samples(
        self,
        start_ms: int | None = None,
        end_ms: int | None = None,
        device_ids: Sequence[str] | None = None,
    ) -> dict[str, list[WeatherRow]]:
        """Query ``weather_samples`` over an optional UTC ms window, grouped by ``device_id``."""
        if self._conn is None:
            return {}

        clauses: list[str] = []
        args: list[object] = []
        if start_ms is not None:
            clauses.append("ts_ms >= ?")
            args.append(int(start_ms))
        if end_ms is not None:
            clauses.append("ts_ms <= ?")
            args.append(int(end_ms))
        if device_ids:
            placeholders = ",".join("?" for _ in device_ids)
            clauses.append(f"device_id IN ({placeholders})")
            args.extend(device_ids)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT ts_ms, device_id, temp_f, rh_pct FROM weather_samples "
            f"{where_sql} ORDER BY ts_ms ASC, device_id ASC"
        )
        grouped: dict[str, list[WeatherRow]] = {}
        for ts_ms, dev_id, temp_f, rh_pct in self._conn.execute(sql, args):
            grouped.setdefault(str(dev_id), []).append(
                WeatherRow(ts_ms=int(ts_ms), device_id=str(dev_id), temp_f=float(temp_f), rh_pct=float(rh_pct))
            )
        return grouped

    def get_weather_device_summary(self) -> dict[str, tuple[int, int, int]]:
        """Return ``{device_id: (row_count, min_ts_ms, max_ts_ms)}`` for all populated weather devices."""
        if self._conn is None:
            return {}
        rows = self._conn.execute(
            "SELECT device_id, COUNT(*), MIN(ts_ms), MAX(ts_ms) "
            "FROM weather_samples GROUP BY device_id ORDER BY device_id ASC"
        ).fetchall()
        return {str(d): (int(cnt), int(mn), int(mx)) for d, cnt, mn, mx in rows if cnt}

    # -------------------------------------------------------------------------
    # Biometrics Tables (Steps, Samples, Sleep, Activities, Daily)
    # -------------------------------------------------------------------------

    def upsert_bio_steps(self, rows: Sequence[BioStepRow]) -> tuple[int, int, int]:
        """Batch-upsert ``bio_steps`` in a single transaction.

        Returns ``(new_rows, duplicate_rows, total_source_rows)``.
        """
        conn = self._require_conn()
        if not rows:
            return 0, 0, 0
        sources = sorted({r.source for r in rows})
        placeholders = ",".join("?" for _ in sources)
        params = [(r.start_ms, r.end_ms, r.source, r.steps) for r in rows]
        with conn:
            before = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM bio_steps WHERE source IN ({placeholders})",
                    sources,
                ).fetchone()[0]
            )
            conn.executemany(
                "INSERT OR REPLACE INTO bio_steps (start_ms, end_ms, source, steps) VALUES (?, ?, ?, ?)",
                params,
            )
            after = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM bio_steps WHERE source IN ({placeholders})",
                    sources,
                ).fetchone()[0]
            )
        new_rows = max(0, after - before)
        dup_rows = max(0, len(rows) - new_rows)
        return new_rows, dup_rows, after

    def query_bio_steps(
        self,
        start_ms: int | None = None,
        end_ms: int | None = None,
        sources: Sequence[str] | None = None,
    ) -> list[BioStepRow]:
        """Query ``bio_steps`` intervals overlapping ``[start_ms, end_ms]``."""
        if self._conn is None:
            return []
        clauses: list[str] = []
        args: list[object] = []
        if start_ms is not None:
            clauses.append("end_ms >= ?")
            args.append(int(start_ms))
        if end_ms is not None:
            clauses.append("start_ms <= ?")
            args.append(int(end_ms))
        if sources:
            placeholders = ",".join("?" for _ in sources)
            clauses.append(f"source IN ({placeholders})")
            args.extend(sources)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT start_ms, end_ms, source, steps FROM bio_steps "
            f"{where_sql} ORDER BY start_ms ASC, end_ms ASC, source ASC"
        )
        return [
            BioStepRow(start_ms=int(s), end_ms=int(e), source=str(src), steps=int(st))
            for s, e, src, st in self._conn.execute(sql, args)
        ]

    def upsert_bio_samples(self, rows: Sequence[BioSampleRow]) -> tuple[int, int, int]:
        """Batch-upsert point-in-time rows into ``bio_samples`` in a single transaction."""
        conn = self._require_conn()
        if not rows:
            return 0, 0, 0
        metrics = sorted({r.metric for r in rows})
        placeholders = ",".join("?" for _ in metrics)
        params = [(r.metric, r.ts_ms, r.source, r.value, r.quality) for r in rows]
        with conn:
            before = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM bio_samples WHERE metric IN ({placeholders})",
                    metrics,
                ).fetchone()[0]
            )
            conn.executemany(
                "INSERT OR REPLACE INTO bio_samples (metric, ts_ms, source, value, quality) VALUES (?, ?, ?, ?, ?)",
                params,
            )
            after = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM bio_samples WHERE metric IN ({placeholders})",
                    metrics,
                ).fetchone()[0]
            )
        new_rows = max(0, after - before)
        dup_rows = max(0, len(rows) - new_rows)
        return new_rows, dup_rows, after

    def query_bio_samples(
        self,
        start_ms: int | None = None,
        end_ms: int | None = None,
        metrics: Sequence[str] | None = None,
        sources: Sequence[str] | None = None,
    ) -> list[BioSampleRow]:
        """Query ``bio_samples`` over an optional UTC ms window, metrics, and sources."""
        if self._conn is None:
            return []
        clauses: list[str] = []
        args: list[object] = []
        if start_ms is not None:
            clauses.append("ts_ms >= ?")
            args.append(int(start_ms))
        if end_ms is not None:
            clauses.append("ts_ms <= ?")
            args.append(int(end_ms))
        if metrics:
            placeholders = ",".join("?" for _ in metrics)
            clauses.append(f"metric IN ({placeholders})")
            args.extend(metrics)
        if sources:
            placeholders = ",".join("?" for _ in sources)
            clauses.append(f"source IN ({placeholders})")
            args.extend(sources)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT metric, ts_ms, source, value, quality FROM bio_samples "
            f"{where_sql} ORDER BY ts_ms ASC, metric ASC, source ASC"
        )
        return [
            BioSampleRow(
                metric=str(m),
                ts_ms=int(ts),
                source=str(src),
                value=float(val),
                quality=int(q) if q is not None else None,
            )
            for m, ts, src, val, q in self._conn.execute(sql, args)
        ]

    def upsert_bio_sleep(self, rows: Sequence[BioSleepRow]) -> tuple[int, int, int]:
        """Batch-upsert sleep stage intervals into ``bio_sleep`` in a single transaction."""
        conn = self._require_conn()
        if not rows:
            return 0, 0, 0
        sources = sorted({r.source for r in rows})
        placeholders = ",".join("?" for _ in sources)
        params = [(r.start_ms, r.end_ms, r.source, r.stage) for r in rows]
        with conn:
            before = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM bio_sleep WHERE source IN ({placeholders})",
                    sources,
                ).fetchone()[0]
            )
            conn.executemany(
                "INSERT OR REPLACE INTO bio_sleep (start_ms, end_ms, source, stage) VALUES (?, ?, ?, ?)",
                params,
            )
            after = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM bio_sleep WHERE source IN ({placeholders})",
                    sources,
                ).fetchone()[0]
            )
        new_rows = max(0, after - before)
        dup_rows = max(0, len(rows) - new_rows)
        return new_rows, dup_rows, after

    def query_bio_sleep(
        self,
        start_ms: int | None = None,
        end_ms: int | None = None,
        sources: Sequence[str] | None = None,
    ) -> list[BioSleepRow]:
        """Query ``bio_sleep`` intervals overlapping ``[start_ms, end_ms]``."""
        if self._conn is None:
            return []
        clauses: list[str] = []
        args: list[object] = []
        if start_ms is not None:
            clauses.append("end_ms >= ?")
            args.append(int(start_ms))
        if end_ms is not None:
            clauses.append("start_ms <= ?")
            args.append(int(end_ms))
        if sources:
            placeholders = ",".join("?" for _ in sources)
            clauses.append(f"source IN ({placeholders})")
            args.extend(sources)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT start_ms, end_ms, source, stage FROM bio_sleep "
            f"{where_sql} ORDER BY start_ms ASC, end_ms ASC, source ASC"
        )
        return [
            BioSleepRow(start_ms=int(s), end_ms=int(e), source=str(src), stage=str(stg))
            for s, e, src, stg in self._conn.execute(sql, args)
        ]

    def upsert_bio_activities(self, rows: Sequence[BioActivityRow]) -> int:
        """Batch-upsert ``bio_activities`` session headers and return rows processed."""
        conn = self._require_conn()
        if not rows:
            return 0
        params = [
            (
                r.activity_id, r.source, r.start_ms, r.end_ms, r.sport, r.sub_sport,
                r.pack_weight_kg, r.active_kcal, r.avg_hr_bpm, r.max_hr_bpm,
                r.avg_cadence_spm, r.ascent_m, r.descent_m, r.gpx_exported,
            )
            for r in rows
        ]
        with conn:
            conn.executemany(
                """
                INSERT INTO bio_activities (
                    activity_id, source, start_ms, end_ms, sport, sub_sport,
                    pack_weight_kg, active_kcal, avg_hr_bpm, max_hr_bpm,
                    avg_cadence_spm, ascent_m, descent_m, gpx_exported
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(activity_id) DO UPDATE SET
                    source          = excluded.source,
                    start_ms        = excluded.start_ms,
                    end_ms          = excluded.end_ms,
                    sport           = excluded.sport,
                    sub_sport       = excluded.sub_sport,
                    pack_weight_kg  = excluded.pack_weight_kg,
                    active_kcal     = excluded.active_kcal,
                    avg_hr_bpm      = excluded.avg_hr_bpm,
                    max_hr_bpm      = excluded.max_hr_bpm,
                    avg_cadence_spm = excluded.avg_cadence_spm,
                    ascent_m        = excluded.ascent_m,
                    descent_m       = excluded.descent_m,
                    gpx_exported    = COALESCE(excluded.gpx_exported, bio_activities.gpx_exported)
                """,
                params,
            )
        return len(rows)

    def query_bio_activities(
        self,
        start_ms: int | None = None,
        end_ms: int | None = None,
        sources: Sequence[str] | None = None,
    ) -> list[BioActivityRow]:
        """Query ``bio_activities`` session headers overlapping ``[start_ms, end_ms]``."""
        if self._conn is None:
            return []
        clauses: list[str] = []
        args: list[object] = []
        if start_ms is not None:
            clauses.append("end_ms >= ?")
            args.append(int(start_ms))
        if end_ms is not None:
            clauses.append("start_ms <= ?")
            args.append(int(end_ms))
        if sources:
            placeholders = ",".join("?" for _ in sources)
            clauses.append(f"source IN ({placeholders})")
            args.extend(sources)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT activity_id, source, start_ms, end_ms, sport, sub_sport, "
            "pack_weight_kg, active_kcal, avg_hr_bpm, max_hr_bpm, "
            "avg_cadence_spm, ascent_m, descent_m, gpx_exported "
            f"FROM bio_activities {where_sql} ORDER BY start_ms ASC, end_ms ASC, activity_id ASC"
        )
        return [
            BioActivityRow(
                activity_id=str(aid),
                source=str(src),
                start_ms=int(s_ms),
                end_ms=int(e_ms),
                sport=str(sp),
                sub_sport=str(ssp) if ssp is not None else None,
                pack_weight_kg=float(pw) if pw is not None else None,
                active_kcal=int(ak) if ak is not None else None,
                avg_hr_bpm=float(ahr) if ahr is not None else None,
                max_hr_bpm=int(mhr) if mhr is not None else None,
                avg_cadence_spm=float(acad) if acad is not None else None,
                ascent_m=float(asc) if asc is not None else None,
                descent_m=float(dsc) if dsc is not None else None,
                gpx_exported=str(gpx) if gpx is not None else None,
            )
            for aid, src, s_ms, e_ms, sp, ssp, pw, ak, ahr, mhr, acad, asc, dsc, gpx in self._conn.execute(sql, args)
        ]

    def upsert_bio_activity_records(self, rows: Sequence[BioActivityRecordRow]) -> int:
        """Batch-upsert 1 Hz physiological records into ``bio_activity_records``."""
        conn = self._require_conn()
        if not rows:
            return 0
        params = [
            (r.activity_id, r.ts_ms, r.hr_bpm, r.cadence_spm, r.baro_ele_m, r.temp_c, r.stamina_pct, r.power_w)
            for r in rows
        ]
        with conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO bio_activity_records (
                    activity_id, ts_ms, hr_bpm, cadence_spm, baro_ele_m, temp_c, stamina_pct, power_w
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                params,
            )
        return len(rows)

    def query_bio_activity_records(
        self,
        activity_id: str,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> list[BioActivityRecordRow]:
        """Query 1 Hz ``bio_activity_records`` for ``activity_id`` over an optional UTC ms window."""
        if self._conn is None:
            return []
        clauses = ["activity_id = ?"]
        args: list[object] = [activity_id]
        if start_ms is not None:
            clauses.append("ts_ms >= ?")
            args.append(int(start_ms))
        if end_ms is not None:
            clauses.append("ts_ms <= ?")
            args.append(int(end_ms))
        sql = (
            "SELECT activity_id, ts_ms, hr_bpm, cadence_spm, baro_ele_m, temp_c, stamina_pct, power_w "
            f"FROM bio_activity_records WHERE {' AND '.join(clauses)} ORDER BY ts_ms ASC"
        )
        return [
            BioActivityRecordRow(
                activity_id=str(aid),
                ts_ms=int(ts),
                hr_bpm=int(hr) if hr is not None else None,
                cadence_spm=float(cad) if cad is not None else None,
                baro_ele_m=float(ele) if ele is not None else None,
                temp_c=float(tc) if tc is not None else None,
                stamina_pct=int(st) if st is not None else None,
                power_w=int(pw) if pw is not None else None,
            )
            for aid, ts, hr, cad, ele, tc, st, pw in self._conn.execute(sql, args)
        ]

    def upsert_bio_daily(self, rows: Sequence[BioDailyRow]) -> int:
        """Batch-upsert daily/nightly rollups into ``bio_daily``."""
        conn = self._require_conn()
        if not rows:
            return 0
        params = [
            (
                r.date_local, r.source, r.resting_hr, r.hrv_avg_ms, r.sleep_score,
                r.bb_min, r.bb_max, r.readiness, r.vo2_max, r.active_kcal, r.bmr_kcal,
            )
            for r in rows
        ]
        with conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO bio_daily (
                    date_local, source, resting_hr, hrv_avg_ms, sleep_score,
                    bb_min, bb_max, readiness, vo2_max, active_kcal, bmr_kcal
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                params,
            )
        return len(rows)

    def get_bio_source_summary(self) -> dict[str, tuple[int, int, int, int | None, int | None]]:
        """Return ``{source: (step_rows, sample_rows, sleep_rows, min_ts_ms, max_ts_ms)}``."""
        if self._conn is None:
            return {}
        summary: dict[str, list[int | None]] = {}

        def _upd(src: str, idx: int, cnt: int, mn: int | None, mx: int | None) -> None:
            """Merge row count and timestamp bounds for ``src`` into ``summary``."""
            rec = summary.setdefault(src, [0, 0, 0, None, None])
            rec[idx] = int(cnt)
            if mn is not None and (rec[3] is None or mn < rec[3]):
                rec[3] = int(mn)
            if mx is not None and (rec[4] is None or mx > rec[4]):
                rec[4] = int(mx)

        for src, cnt, mn, mx in self._conn.execute(
            "SELECT source, COUNT(*), MIN(start_ms), MAX(end_ms) FROM bio_steps GROUP BY source"
        ):
            _upd(str(src), 0, int(cnt), mn, mx)
        for src, cnt, mn, mx in self._conn.execute(
            "SELECT source, COUNT(*), MIN(ts_ms), MAX(ts_ms) FROM bio_samples GROUP BY source"
        ):
            _upd(str(src), 1, int(cnt), mn, mx)
        for src, cnt, mn, mx in self._conn.execute(
            "SELECT source, COUNT(*), MIN(start_ms), MAX(end_ms) FROM bio_sleep GROUP BY source"
        ):
            _upd(str(src), 2, int(cnt), mn, mx)
        for src, _cnt, mn, mx in self._conn.execute(
            "SELECT source, COUNT(*), MIN(start_ms), MAX(end_ms) FROM bio_activities GROUP BY source"
        ):
            rec = summary.setdefault(str(src), [0, 0, 0, None, None])
            if mn is not None and (rec[3] is None or mn < rec[3]):
                rec[3] = int(mn)
            if mx is not None and (rec[4] is None or mx > rec[4]):
                rec[4] = int(mx)

        return {
            src: (int(v[0] or 0), int(v[1] or 0), int(v[2] or 0), v[3], v[4])
            for src, v in sorted(summary.items())
        }

    # -------------------------------------------------------------------------
    # Database Inventory / Diagnostics
    # -------------------------------------------------------------------------

    def get_stats(self) -> TelemetryDbStats:
        """Collect lightweight table counts and spans for ``cairn status``."""
        if self._conn is None or not self.db_path.is_file():
            return TelemetryDbStats(path=self.db_path, exists=False)

        size_bytes = self.db_path.stat().st_size
        schema_ver = int(self._conn.execute("PRAGMA user_version;").fetchone()[0])
        jmode = str(self._conn.execute("PRAGMA journal_mode;").fetchone()[0]).upper()

        w_row = self._conn.execute(
            "SELECT COUNT(DISTINCT device_id), COUNT(*), MIN(ts_ms), MAX(ts_ms) FROM weather_samples"
        ).fetchone()
        b_step_cnt = int(self._conn.execute("SELECT COUNT(*) FROM bio_steps").fetchone()[0])
        b_samp_cnt = int(self._conn.execute("SELECT COUNT(*) FROM bio_samples").fetchone()[0])
        b_sleep_cnt = int(self._conn.execute("SELECT COUNT(*) FROM bio_sleep").fetchone()[0])
        b_act_cnt = int(self._conn.execute("SELECT COUNT(*) FROM bio_activities").fetchone()[0])
        b_daily_cnt = int(self._conn.execute("SELECT COUNT(*) FROM bio_daily").fetchone()[0])
        ing_cnt = int(self._conn.execute("SELECT COUNT(*) FROM ingest_log").fetchone()[0])

        bio_sources = int(
            self._conn.execute(
                """
                SELECT COUNT(DISTINCT src) FROM (
                    SELECT source AS src FROM bio_steps
                    UNION SELECT source AS src FROM bio_samples
                    UNION SELECT source AS src FROM bio_sleep
                    UNION SELECT source AS src FROM bio_activities
                    UNION SELECT source AS src FROM bio_daily
                )
                """
            ).fetchone()[0]
        )

        return TelemetryDbStats(
            path=self.db_path,
            exists=True,
            size_bytes=size_bytes,
            schema_version=schema_ver,
            journal_mode=jmode,
            weather_device_count=int(w_row[0] or 0),
            weather_row_count=int(w_row[1] or 0),
            weather_min_ms=int(w_row[2]) if w_row[2] is not None else None,
            weather_max_ms=int(w_row[3]) if w_row[3] is not None else None,
            bio_source_count=bio_sources,
            bio_step_rows=b_step_cnt,
            bio_sample_rows=b_samp_cnt,
            bio_sleep_rows=b_sleep_cnt,
            bio_activity_rows=b_act_cnt,
            bio_daily_rows=b_daily_cnt,
            ingest_count=ing_cnt,
        )


def read_telemetry_db_stats(db_path: Path) -> TelemetryDbStats:
    """Return read-only ``TelemetryDbStats`` without creating ``db_path`` if absent."""
    if not db_path.is_file():
        return TelemetryDbStats(path=db_path, exists=False)
    with TelemetryDB(db_path, create=False) as db:
        return db.get_stats()
