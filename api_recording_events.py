"""Persistent, sanitized activity history for SD-card recording imports."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path


DATABASE = Path(__file__).resolve().parent / "state" / "api_recording.sqlite3"
ALLOWED_ACTIONS = {"connect", "scan", "download", "validate", "queue", "convert", "publish", "retry", "analyze", "delete", "quota"}
ALLOWED_STATES = {"started", "done", "failed", "skipped"}
ALLOWED_DETAILS = {
    "missing_credentials", "missing_storage", "missing_catalog", "camera_not_in_catalog",
    "sdk_unavailable", "card_query_failed", "disk_space_low", "download_incomplete",
    "dav_invalid", "dav_incomplete", "dav_gap", "dav_gap_recopy",
    "dav_gap_review", "dav_timestamps", "dav_too_short",
    "download_failed", "network_unavailable",
    "network_retry_scheduled", "max_attempts", "retry_scheduled", "missing_on_card_confirmed",
    "queue_unavailable", "queue_recovered", "source_missing", "convert_failed",
    "convert_timeout", "convert_io_failed", "convert_source_missing",
    "convert_source_codec", "convert_source_duration", "convert_output_exists",
    "convert_output_codec", "convert_short_video", "convert_video_timeline",
    "convert_container_timeline", "convert_audio_timeline",
    "convert_missing_frames", "convert_keyframes", "convert_container_invalid",
    "convert_timestamps", "convert_invalid_media", "convert_mux_failed",
    "analysis_missing_file", "analysis_failed", "gpu_unavailable", "unsafe_path",
    "delete_failed", "quota_check_failed", "collector_failed", "analysis_cycle_failed",
}


def _connection() -> sqlite3.Connection:
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATABASE, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=15000")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("""CREATE TABLE IF NOT EXISTS api_recording_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        camera TEXT NOT NULL,
        action TEXT NOT NULL,
        state TEXT NOT NULL,
        clip_day TEXT,
        clip_time TEXT,
        attempt INTEGER,
        bytes INTEGER
    )""")
    event_columns = {row[1] for row in db.execute("PRAGMA table_info(api_recording_events)")}
    if "detail" not in event_columns:
        db.execute("ALTER TABLE api_recording_events ADD COLUMN detail TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS api_recording_cameras (
        serial TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        since_day TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS api_collector_control (
        id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL DEFAULT 0
    )""")
    db.execute("""INSERT OR IGNORE INTO api_collector_control(id,paused)
        SELECT 1, CASE WHEN EXISTS(SELECT 1 FROM api_recording_cameras)
            AND NOT EXISTS(SELECT 1 FROM api_recording_cameras WHERE enabled=1)
            THEN 1 ELSE 0 END""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(api_recording_cameras)")}
    if "condominio" not in columns:
        db.execute("ALTER TABLE api_recording_cameras ADD COLUMN condominio TEXT NOT NULL DEFAULT ''")
    if "apelido" not in columns:
        db.execute("ALTER TABLE api_recording_cameras ADD COLUMN apelido TEXT NOT NULL DEFAULT ''")
    db.execute("""CREATE TABLE IF NOT EXISTS api_recording_days (
        serial TEXT NOT NULL,
        day TEXT NOT NULL,
        scanned_at TEXT NOT NULL,
        PRIMARY KEY(serial,day)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS api_recording_clips (
        id TEXT PRIMARY KEY,
        serial TEXT NOT NULL,
        start_at TEXT NOT NULL,
        end_at TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        retry_at REAL NOT NULL DEFAULT 0,
        source_path TEXT,
        output_path TEXT,
        UNIQUE(serial,start_at,end_at)
    )""")
    clip_columns = {row[1] for row in db.execute("PRAGMA table_info(api_recording_clips)")}
    if "network_attempts" not in clip_columns:
        db.execute("ALTER TABLE api_recording_clips ADD COLUMN network_attempts INTEGER NOT NULL DEFAULT 0")
    if "integrity_review" not in clip_columns:
        db.execute("ALTER TABLE api_recording_clips ADD COLUMN integrity_review INTEGER NOT NULL DEFAULT 0")
    for column in ("first_download_failure_at", "last_presence_check_at", "first_absent_at"):
        if column not in clip_columns:
            db.execute(f"ALTER TABLE api_recording_clips ADD COLUMN {column} TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS api_recording_migrations (
        name TEXT PRIMARY KEY, applied_at TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS api_clip_analysis (
        clip_id TEXT PRIMARY KEY,
        state TEXT NOT NULL,
        sampled_frames INTEGER NOT NULL DEFAULT 0,
        person_hits INTEGER NOT NULL DEFAULT 0,
        max_confidence REAL NOT NULL DEFAULT 0,
        model TEXT,
        updated_at TEXT NOT NULL,
        error_code TEXT
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS api_clip_deletions (
        clip_id TEXT PRIMARY KEY,
        deleted_at TEXT NOT NULL,
        video_bytes INTEGER NOT NULL,
        source_bytes INTEGER NOT NULL,
        reason TEXT NOT NULL
    )""")
    # Schema setup (including INSERT/ALTER migrations) can start an implicit
    # transaction. Callers such as _split_long_clip need a clean connection
    # before issuing BEGIN IMMEDIATE for their own atomic operation.
    db.commit()
    return db


def connection() -> sqlite3.Connection:
    return _connection()


def record_event(camera: str, action: str, state: str, *, clip_day: str | None = None,
                 clip_time: str | None = None, attempt: int | None = None,
                 size_bytes: int | None = None, detail: str | None = None) -> None:
    """Record only allowlisted fields; never accept SDK errors or credentials."""
    if action not in ALLOWED_ACTIONS or state not in ALLOWED_STATES or (detail is not None and detail not in ALLOWED_DETAILS):
        raise ValueError("Invalid API recording event")
    with _connection() as db:
        db.execute("""INSERT INTO api_recording_events
            (at,camera,action,state,clip_day,clip_time,attempt,bytes,detail)
            VALUES (?,?,?,?,?,?,?,?,?)""", (
                datetime.now().astimezone().isoformat(timespec="seconds"), camera[:100],
                action, state, clip_day, clip_time, attempt, size_bytes, detail,
            ))


def recent_events(limit: int = 200) -> list[dict]:
    with _connection() as db:
        rows = db.execute("""SELECT at,camera,action,state,clip_day,clip_time,attempt,bytes,detail
            FROM api_recording_events ORDER BY id DESC LIMIT ?""",
            (max(1, min(int(limit), 500)),)).fetchall()
    return [dict(row) for row in rows]
