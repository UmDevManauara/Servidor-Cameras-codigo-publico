"""Opt-in Intelbras SD-card importer; uses Motor C's publication queue."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import statistics
import os
import sqlite3
import subprocess
import sys
import threading
import time
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path

from api_recording_events import connection, record_event


LOG = logging.getLogger("youmart.api_recordings")
LAB = Path("/opt/servidor-cameras")
CATALOG = LAB / "state" / "cameras.json"
LEGACY_CREDENTIALS = LAB / "state" / "recording.json.disabled"
ROOT = Path("/mnt/Monitoramento/API Youmart")
RUNTIME_DB = Path("/tmp/youmart-plan-c/state.sqlite3")
MAX_SCANS_PER_PASS = 3
MAX_ATTEMPTS = 4
MAX_DOWNLOAD_SECONDS = 30
HISTORY_DAYS = 90
ABSENCE_GRACE_DAYS = 7
ABSENCE_CONFIRM_HOURS = 24
FAILED_RETRY_BASE_SECONDS = 6 * 3600
FAILED_RETRY_MAX_SECONDS = 7 * 86400
_stop = threading.Event()
_thread: threading.Thread | None = None
_active_downloads: dict[str, dict] = {}
_active_lock = threading.Lock()
_workers: dict[str, threading.Thread] = {}
_phases: dict[str, dict] = {}
_recovery_lock = threading.Lock()


def _failed_retry_delay(attempts: int) -> int:
    """Space repeated recovery passes without permanently abandoning a clip."""
    return min(FAILED_RETRY_MAX_SECONDS,
               FAILED_RETRY_BASE_SECONDS * 2 ** min(5, max(0, attempts - MAX_ATTEMPTS)))


def _network_retry_delay(streak: int) -> int:
    """Back off repeated connection failures without abandoning the video."""
    delays = (30, 300, 900, 1800, 3600)
    return delays[streak - 1] if 1 <= streak <= len(delays) else 21600


def _transient_download_failure(error: Exception) -> bool:
    from p2p_bridge import BridgeError
    return (isinstance(error, (BridgeError, OSError, TimeoutError, subprocess.TimeoutExpired))
            or str(error) in {"Download incompleto", "Arquivo DAV vazio ou incompleto"})


def _phase(serial: str, phase: str, day: date | None = None) -> None:
    with _active_lock:
        _phases[serial] = {"phase": phase, "day": day.isoformat() if day else None,
                           "at": datetime.now().astimezone().isoformat(timespec="seconds")}


def _paused() -> bool:
    with connection() as db:
        return bool(db.execute("SELECT paused FROM api_collector_control WHERE id=1").fetchone()[0])


def set_all_paused(paused: bool) -> None:
    """Persist a global pause; resuming also enables every registered camera."""
    with connection() as db:
        db.execute("UPDATE api_collector_control SET paused=? WHERE id=1", (int(paused),))
        if not paused:
            db.execute("UPDATE api_recording_cameras SET enabled=1")


def _camera_enabled(serial: str) -> bool:
    with connection() as db:
        row = db.execute("SELECT enabled FROM api_recording_cameras WHERE serial=?", (serial,)).fetchone()
        paused = db.execute("SELECT paused FROM api_collector_control WHERE id=1").fetchone()[0]
    return bool(row and row[0] and not paused and not _stop.is_set())


def _activity(name: str, action: str, state: str, **fields) -> None:
    try:
        record_event(name, action, state, **fields)
    except Exception:
        LOG.warning("Historico da API indisponivel")


def _camera_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= 80 or name in {".", ".."} or any(
        char in name for char in "/\\\x00\n\r"
    ) or name.startswith(".") or name.endswith((" ", ".")) or any(
        char in name for char in '<>:"|?*'
    ):
        raise ValueError("Nome de camera invalido")
    return name


def _display_name(value: str) -> str:
    value = value.strip()
    if len(value) > 80 or any(ord(char) < 32 for char in value):
        raise ValueError("Apelido invalido")
    return value


def configure(serial: str, name: str, apelido: str = "") -> None:
    name = _camera_name(name)
    apelido = _display_name(apelido)
    # Keep the legacy column for compatibility. Discovery itself uses the
    # rolling 90-day window in _days_to_scan().
    since_day = (date.today() - timedelta(days=HISTORY_DAYS)).isoformat()
    catalog = _catalog()
    if serial not in catalog:
        raise ValueError("Camera nao consta na Conta Intelbras")
    with connection() as db:
        previous = db.execute("SELECT name FROM api_recording_cameras WHERE serial=?", (serial,)).fetchone()
        if previous and previous["name"] != name and db.execute(
            "SELECT 1 FROM api_recording_clips WHERE serial=? LIMIT 1", (serial,)
        ).fetchone():
            raise ValueError("Nome ja vinculado a filmagens; pause e mantenha o nome original")
        conflict = db.execute("SELECT serial FROM api_recording_cameras WHERE name=? AND serial<>?",
                              (name, serial)).fetchone()
        if conflict:
            raise ValueError("Este nome ja foi usado por outra camera")
        db.execute("""INSERT INTO api_recording_cameras(serial,name,since_day,enabled,apelido)
            VALUES(?,?,?,1,?) ON CONFLICT(serial) DO UPDATE SET
            name=excluded.name,since_day=excluded.since_day,enabled=1,
            apelido=excluded.apelido""",
            (serial, name, since_day, apelido))


def set_apelido(serial: str, apelido: str) -> None:
    apelido = _display_name(apelido)
    with connection() as db:
        changed = db.execute("UPDATE api_recording_cameras SET apelido=? WHERE serial=?",
                             (apelido, serial))
        if changed.rowcount != 1:
            raise ValueError("Camera nao cadastrada")


def set_details_by_name(name: str, apelido: str | None, condominio: str) -> None:
    """Update the shared display label without changing storage identity."""
    if apelido is not None:
        apelido = _display_name(apelido)
    condominio = condominio.strip()
    if len(condominio) > 100 or any(ord(char) < 32 for char in condominio):
        raise ValueError("Condominio invalido")
    with connection() as db:
        previous = db.execute("SELECT apelido FROM api_recording_cameras WHERE name=?",
                              (name,)).fetchone()
        if not previous:
            raise ValueError("Camera API nao encontrada")
        changed = db.execute("""UPDATE api_recording_cameras
            SET apelido=?,condominio=? WHERE name=?""",
            (previous["apelido"] if apelido is None else apelido, condominio, name))
        if changed.rowcount != 1:
            raise ValueError("Camera API nao encontrada")


def disable(serial: str) -> None:
    with connection() as db:
        db.execute("UPDATE api_recording_cameras SET enabled=0 WHERE serial=?", (serial,))


def status() -> dict:
    history_start = (date.today() - timedelta(days=HISTORY_DAYS)).isoformat()
    with connection() as db:
        rows = db.execute("""SELECT c.serial,c.name,c.apelido,c.since_day,c.enabled,
            (SELECT COUNT(*) FROM api_recording_days d WHERE d.serial=c.serial AND d.day >= ?) AS days_scanned,
            (SELECT MAX(d.scanned_at) FROM api_recording_days d WHERE d.serial=c.serial) AS last_scan_at,
            (SELECT MAX(d.day) FROM api_recording_days d WHERE d.serial=c.serial) AS last_scan_day,
            (SELECT MAX(d.day) FROM api_recording_days d WHERE d.serial=c.serial AND d.day < date('now','-1 day')) AS historical_day,
            (SELECT COUNT(*) FROM api_recording_clips x WHERE x.serial=c.serial AND x.state='done') AS done,
            (SELECT COUNT(*) FROM api_recording_clips x WHERE x.serial=c.serial AND x.state IN ('pending','queued','downloaded','retry')) AS pending,
            (SELECT COUNT(*) FROM api_recording_clips x WHERE x.serial=c.serial AND x.state IN ('failed','abandoned')) AS failed,
            (SELECT COUNT(*) FROM api_recording_clips x WHERE x.serial=c.serial AND x.state='unavailable') AS unavailable
            FROM api_recording_cameras c ORDER BY c.name""", (history_start,)).fetchall()
        paused = bool(db.execute("SELECT paused FROM api_collector_control WHERE id=1").fetchone()[0])
    # IDs are needed only on the configuration form; the activity log never contains them.
    with _active_lock:
        active = [item.copy() for item in _active_downloads.values()]
        phases = {serial: value.copy() for serial, value in _phases.items()}
    for item in active:
        source = Path(item.pop("part_path"))
        try:
            item["bytes_received"] = source.stat().st_size
        except OSError:
            item["bytes_received"] = 0
        item["elapsed_seconds"] = max(0, int(time.monotonic() - item.pop("started_monotonic")))
    cameras = []
    with connection() as db:
        for row in rows:
            camera = dict(row)
            camera["history_complete"] = camera["days_scanned"] >= HISTORY_DAYS + 1
            camera["activity"] = phases.get(camera["serial"]) if _workers.get(camera["serial"]) and _workers[camera["serial"]].is_alive() else None
            last = db.execute("""SELECT at,action,state,detail FROM api_recording_events
                WHERE camera=? AND action IN ('connect','scan') ORDER BY id DESC LIMIT 1""",
                (camera["name"],)).fetchone()
            camera["last_connection_event"] = dict(last) if last else None
            cameras.append(camera)
    return {"cameras": cameras,
            "credentials_available": LEGACY_CREDENTIALS.is_file(),
            "collector_running": bool(_thread and _thread.is_alive()),
            "collector_paused": paused,
            "active_downloads": active,
            "active_download": active[0] if active else None}


def _catalog() -> dict[str, dict]:
    data = json.loads(CATALOG.read_text(encoding="utf-8"))
    return {c["serial"]: c for c in data.get("cameras", []) if c.get("serial")}


def _credentials() -> tuple[str, str]:
    # Read the existing, server-side credential file. Never copy it to the web client.
    data = json.loads(LEGACY_CREDENTIALS.read_text(encoding="utf-8"))
    if not data.get("username") or not data.get("password"):
        raise RuntimeError("Credenciais de gravacao indisponiveis")
    return data["username"], data["password"]


def _bridge():
    if str(LAB) not in sys.path:
        sys.path.insert(0, str(LAB))
    from p2p_bridge import bridge
    return bridge


def _query_interval(bridge, port: int, start: datetime, end: datetime,
                    user: str, password: str, depth: int = 0) -> list[tuple[datetime, datetime]]:
    lines = bridge.recording_command("query", port, start.isoformat(), end.isoformat(), user, password)
    events = []
    count = None
    for line in lines:
        parts = line.split("|")
        if len(parts) == 4 and parts[0] == "EVENT":
            began, finished = datetime.fromisoformat(parts[1]), datetime.fromisoformat(parts[2])
            if finished > began:
                events.append((began, finished))
        elif len(parts) == 2 and parts[0] == "END":
            count = int(parts[1])
    if count is None:
        raise RuntimeError("Consulta ao cartao incompleta")
    if count >= 2048:
        if depth >= 7:
            raise RuntimeError("Muitos trechos no intervalo; consulta incompleta")
        middle = start + (end - start) / 2
        return _query_interval(bridge, port, start, middle, user, password, depth + 1) + \
            _query_interval(bridge, port, middle + timedelta(seconds=1), end, user, password, depth + 1)
    return events


def _scan_day(bridge, port: int, serial: str, name: str, day: date,
              user: str, password: str) -> None:
    _activity(name, "scan", "started", clip_day=day.isoformat())
    start = datetime.combine(day, datetime.min.time())
    end = datetime.combine(day, datetime.max.time()).replace(microsecond=0)
    events = sorted(set(_query_interval(bridge, port, start, end, user, password)))
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with connection() as db:
        for began, finished in events:
            if began.year == 2000 or finished.year == 2000:
                continue
            # Camera SDK may expose a segment still being written; never ingest it.
            if day == date.today() and (datetime.now() - finished).total_seconds() < 120:
                continue
            clip_id = "api-" + hashlib.sha256(
                f"{serial}|{began.isoformat()}|{finished.isoformat()}".encode()
            ).hexdigest()[:32]
            prior = db.execute("SELECT state,output_path FROM api_recording_clips WHERE id=?",
                               (clip_id,)).fetchone()
            if prior:
                if prior["state"] == "done" and (
                    not prior["output_path"] or not Path(prior["output_path"]).is_file()
                ):
                    db.execute("""UPDATE api_recording_clips SET state='pending',output_path=NULL
                        WHERE id=?""", (clip_id,))
                continue
            final = ROOT / name / began.strftime("%Y-%m-%d") / began.strftime("%H-%M-%S.mp4")
            already_saved = _existing_final(final, (finished - began).total_seconds())
            db.execute("""INSERT OR IGNORE INTO api_recording_clips
                (id,serial,start_at,end_at,state,output_path) VALUES(?,?,?,?,?,?)""",
                (clip_id, serial, began.isoformat(), finished.isoformat(),
                 "done" if already_saved else "pending", str(final) if already_saved else None))
        db.execute("""INSERT INTO api_recording_days(serial,day,scanned_at) VALUES(?,?,?)
            ON CONFLICT(serial,day) DO UPDATE SET scanned_at=excluded.scanned_at""",
            (serial, day.isoformat(), now))
    _activity(name, "scan", "done", clip_day=day.isoformat())


def _confirm_missing_video(bridge, port: int, serial: str, name: str,
                           user: str, password: str) -> None:
    """Retire a failed download only after two successful, separated card queries."""
    now = datetime.now().astimezone()
    cutoff = (now - timedelta(days=ABSENCE_GRACE_DAYS)).isoformat()
    old_day = (now.date() - timedelta(days=HISTORY_DAYS)).isoformat()
    check_before = (now - timedelta(hours=ABSENCE_CONFIRM_HOURS)).isoformat()
    with connection() as db:
        row = db.execute("""SELECT start_at FROM api_recording_clips
            WHERE serial=? AND state IN ('retry','failed') AND source_path IS NULL
              AND attempts<? AND first_download_failure_at IS NOT NULL
              AND (first_download_failure_at<=? OR substr(start_at,1,10)<?)
              AND (last_presence_check_at IS NULL OR last_presence_check_at<=?)
            ORDER BY start_at LIMIT 1""",
            (serial, MAX_ATTEMPTS, cutoff, old_day, check_before)).fetchone()
    if row is None:
        return
    day = date.fromisoformat(row["start_at"][:10])
    start = datetime.combine(day, datetime.min.time())
    end = datetime.combine(day, datetime.max.time()).replace(microsecond=0)
    # An unsuccessful SDK query must never be interpreted as absence.
    events = _query_interval(bridge, port, start, end, user, password)
    checked_at = datetime.now().astimezone().isoformat(timespec="seconds")
    confirmed = []
    with connection() as db:
        clips = db.execute("""SELECT id,start_at,end_at,first_absent_at FROM api_recording_clips
            WHERE serial=? AND substr(start_at,1,10)=?
              AND state IN ('retry','failed') AND source_path IS NULL
              AND attempts<? AND first_download_failure_at IS NOT NULL
              AND (first_download_failure_at<=? OR substr(start_at,1,10)<?)
              AND (last_presence_check_at IS NULL OR last_presence_check_at<=?)""",
            (serial, day.isoformat(), MAX_ATTEMPTS, cutoff, old_day, check_before)).fetchall()
        for clip in clips:
            began = datetime.fromisoformat(clip["start_at"])
            finished = datetime.fromisoformat(clip["end_at"])
            present = any(event_start < finished and event_end > began
                          for event_start, event_end in events)
            if present:
                db.execute("""UPDATE api_recording_clips SET last_presence_check_at=?,
                    first_absent_at=NULL WHERE id=?""", (checked_at, clip["id"]))
            elif clip["first_absent_at"] and datetime.fromisoformat(
                    clip["first_absent_at"]) <= now - timedelta(hours=ABSENCE_CONFIRM_HOURS):
                db.execute("""UPDATE api_recording_clips SET state='unavailable',
                    last_presence_check_at=?,retry_at=0 WHERE id=?""", (checked_at, clip["id"]))
                confirmed.append(clip["start_at"])
            else:
                db.execute("""UPDATE api_recording_clips SET last_presence_check_at=?,
                    first_absent_at=? WHERE id=?""",
                    (checked_at, clip["first_absent_at"] or checked_at, clip["id"]))
    for started in confirmed:
        _activity(name, "retry", "skipped", clip_day=started[:10],
                  clip_time=started[11:19], detail="missing_on_card_confirmed")


def _existing_final(path: Path, expected_seconds: float) -> bool:
    if not path.is_file() or path.stat().st_size <= 1024:
        return False
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=15, check=True,
        )
        actual = float(result.stdout.strip())
        return expected_seconds * 0.9 <= actual <= expected_seconds * 1.1 + 5
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _days_to_scan(serial: str) -> list[date]:
    today = date.today()
    history_start = today - timedelta(days=HISTORY_DAYS)
    with connection() as db:
        scanned = {row[0]: row[1] for row in db.execute(
            "SELECT day,scanned_at FROM api_recording_days WHERE serial=?", (serial,))}
    now = datetime.now().astimezone()
    result = []
    day = history_start
    while day <= today and len(result) < MAX_SCANS_PER_PASS:
        previous = scanned.get(day.isoformat())
        if not previous or (day >= today - timedelta(days=1) and
                            (now - datetime.fromisoformat(previous)).total_seconds() >= 300):
            result.append(day)
        day += timedelta(days=1)
    return result[:MAX_SCANS_PER_PASS]


def _verify_dav(path: Path, expected_seconds: float | None = None,
                decode: bool = True) -> dict:
    if not path.is_file() or path.stat().st_size < 1024:
        raise RuntimeError("Arquivo DAV vazio ou incompleto")
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,duration:format=duration", "-of", "json", str(path)],
        capture_output=True, timeout=45, check=True,
    )
    metadata = json.loads(probe.stdout)
    streams = metadata.get("streams", [])
    if not any(s.get("codec_type") == "video" and s.get("codec_name") == "h264" for s in streams):
        raise RuntimeError("DAV sem video H.264")
    packets_probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
         "-show_entries", "packet=pts_time,dts_time", "-of", "json", str(path)],
        capture_output=True, timeout=90, check=True,
    )
    packets = json.loads(packets_probe.stdout).get("packets", [])
    timestamps = []
    for packet in packets:
        raw = packet.get("dts_time", packet.get("pts_time"))
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            timestamps.append(value)
    if len(timestamps) < 2:
        raise RuntimeError("DAV sem quadros suficientes")
    deltas = [b - a for a, b in zip(timestamps, timestamps[1:])]
    # A timestamp regression is not proof of corrupt media. The SDK can
    # return fully decodable DAVs with one out-of-order packet; the publisher
    # remuxes them and validates the resulting MP4 timeline before release.
    # Keep the observation in the profile, but do not spend a media attempt
    # or discard the source solely for this condition.
    regressions = sum(delta < -0.001 for delta in deltas)
    if timestamps[-1] - timestamps[0] < 2.8:
        raise RuntimeError("DAV com menos de 3 segundos")
    positive = [delta for delta in deltas if delta > 0]
    cadence = statistics.median(positive) if positive else 0
    # Use a conservative threshold: ordinary dropped frames and variable frame
    # rate are not proof of an incomplete SDK transfer.
    gaps = tuple(round(timestamps[index] - timestamps[0], 2)
                 for index, delta in enumerate(deltas) if delta > max(4.0, cadence * 20))
    profile = {"packets": len(packets), "gaps": gaps,
               "timestamp_regressions": regressions,
               "max_gap": max(deltas), "span": timestamps[-1] - timestamps[0]}
    if expected_seconds and expected_seconds >= 2:
        video = next(s for s in streams if s.get("codec_type") == "video")
        try:
            duration = float(video.get("duration") or metadata.get("format", {}).get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0
        # The SDK may legitimately return only the occupied part of a requested
        # time window. Successful historical MP4s prove that duration<window
        # is not by itself evidence of a truncated download.
        if duration <= 0:
            raise RuntimeError("DAV sem duracao valida")
    if not decode:
        return profile
    decode = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror",
         "-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-i", str(path),
         "-map", "0:v:0", "-an", "-f", "null", "-"],
        capture_output=True, timeout=660,
    )
    if decode.returncode:
        raise RuntimeError("DAV corrompido na decodificacao")
    return profile


def _same_gaps(first: dict, second: dict) -> bool:
    """Repeated discontinuities at the same offsets suggest a card/source gap."""
    return (bool(first["gaps"]) and len(first["gaps"]) == len(second["gaps"])
            and all(abs(a - b) <= 1.0 for a, b in zip(first["gaps"], second["gaps"]))
            and abs(first["packets"] - second["packets"]) <= max(5, first["packets"] * 0.1))


def _better_copy(candidate: dict, previous: dict) -> bool:
    """Prefer fewer gaps, then more decoded packets in the same SDK window."""
    return ((len(candidate["gaps"]), -candidate["packets"], candidate["max_gap"]) <
            (len(previous["gaps"]), -previous["packets"], previous["max_gap"]))


def _hold_suspect_copy(clip: sqlite3.Row, name: str, source: Path,
                       temporary: Path, candidate: dict, attempt: int,
                       expected_seconds: float) -> None:
    """Compare independent SDK copies; never publish or delete an unresolved gap."""
    previous = None
    if source.is_file():
        try:
            previous = _verify_dav(source, expected_seconds, decode=False)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass
    same = previous is not None and _same_gaps(previous, candidate)
    if previous is None or _better_copy(candidate, previous):
        os.replace(temporary, source)
    else:
        temporary.unlink(missing_ok=True)
    review = attempt >= MAX_ATTEMPTS or (same and attempt >= 3)
    day, moment = clip["start_at"][:10], clip["start_at"][11:19]
    _activity(name, "validate", "failed", clip_day=day, clip_time=moment,
              attempt=attempt, detail="dav_gap")
    _activity(name, "retry", "skipped" if review else "started",
              clip_day=day, clip_time=moment, attempt=attempt,
              detail="dav_gap_review" if review else "dav_gap_recopy")
    with connection() as db:
        db.execute("""UPDATE api_recording_clips SET state=?,attempts=?,retry_at=?,
            source_path=?,network_attempts=0,integrity_review=? WHERE id=?""",
            ("failed" if review else "retry", attempt,
             0 if review else time.time() + 300 * attempt,
             str(source), int(review), clip["id"]))


def _output_for(name: str, began: datetime, clip_id: str) -> Path:
    folder = ROOT / name / began.strftime("%Y-%m-%d")
    preferred = folder / began.strftime("%H-%M-%S.mp4")
    with connection() as db:
        reserved = db.execute("SELECT 1 FROM api_recording_clips WHERE output_path=? LIMIT 1",
                              (str(preferred),)).fetchone()
    if not preferred.exists() and not reserved:
        return preferred
    # Two SDK clips can start in the same second. Never overwrite either.
    return folder / f"{began:%H-%M-%S}_{clip_id[-8:]}.mp4"


def _enqueue(clip: sqlite3.Row, name: str, source: Path) -> None:
    began = datetime.fromisoformat(clip["start_at"])
    output = (Path(clip["output_path"]) if clip["output_path"] and
              not Path(clip["output_path"]).exists() else
              _output_for(name, began, clip["id"]))
    if not RUNTIME_DB.is_file():
        raise RuntimeError("Fila do Motor C indisponivel")
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with sqlite3.connect(RUNTIME_DB, timeout=30) as db:
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("""INSERT OR IGNORE INTO recordings
            (recording_id,camera,started_at,finished_at,state,path,start_epoch_ms)
            VALUES(?,?,?,?,?,?,?)""",
            (clip["id"], name, now, now, "finished", str(source), int(began.timestamp() * 1000)))
        db.execute("UPDATE recordings SET state='finished',path=? WHERE recording_id=?",
                   (str(source), clip["id"]))
        db.execute("""INSERT INTO publication_jobs
            (recording_id,camera,source_path,start_epoch_ms,state,attempts,next_attempt_at,output_path,updated_at)
            VALUES(?,?,?,?,'pending',0,0,?,?)
            ON CONFLICT(recording_id) DO UPDATE SET
            source_path=excluded.source_path,output_path=excluded.output_path,
            state='pending',attempts=0,next_attempt_at=0,error=NULL,updated_at=excluded.updated_at""",
            (clip["id"], name, str(source), int(began.timestamp() * 1000), str(output), now))
    with connection() as db:
        db.execute("""UPDATE api_recording_clips SET state='queued',source_path=?,output_path=? WHERE id=?""",
                   (str(source), str(output), clip["id"]))


def _split_long_clip(clip: sqlite3.Row) -> bool:
    """Replace only an unstarted long SDK job with short, lossless time windows."""
    began = datetime.fromisoformat(clip["start_at"])
    finished = datetime.fromisoformat(clip["end_at"])
    if (finished - began).total_seconds() <= MAX_DOWNLOAD_SECONDS:
        return False
    with connection() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT state,attempts,source_path FROM api_recording_clips WHERE id=?",
                             (clip["id"],)).fetchone()
        if not current or not (current["state"] in {"pending", "retry"} or
                               (current["state"] == "failed" and not current["source_path"])):
            return True
        cursor = began
        while cursor < finished:
            end = min(cursor + timedelta(seconds=MAX_DOWNLOAD_SECONDS), finished)
            child_id = "api-" + hashlib.sha256(
                f"{clip['serial']}|{cursor.isoformat()}|{end.isoformat()}".encode()
            ).hexdigest()[:32]
            db.execute("""INSERT OR IGNORE INTO api_recording_clips
                (id,serial,start_at,end_at,state) VALUES(?,?,?,?,'pending')""",
                (child_id, clip["serial"], cursor.isoformat(), end.isoformat()))
            cursor = end
        db.execute("UPDATE api_recording_clips SET state='split' WHERE id=?",
                   (clip["id"],))
    return True


def _download_one(bridge, port: int, serial: str, name: str,
                  user: str, password: str) -> bool:
    while True:
        with connection() as db:
            # Retry an older failed time window once its backoff expires, without
            # re-fetching the successful windows of the same original recording.
            clip = db.execute("""SELECT * FROM api_recording_clips WHERE serial=?
                AND (state='pending' OR (state='retry' AND attempts<? AND retry_at<=?)
                     OR (state='failed' AND source_path IS NULL AND attempts<? AND retry_at<=?))
                ORDER BY CASE WHEN state='failed' THEN 1 ELSE 0 END,
                    start_at ASC,end_at ASC LIMIT 1""",
                (serial, MAX_ATTEMPTS, time.time(), MAX_ATTEMPTS, time.time())).fetchone()
        if clip is None or not _split_long_clip(clip):
            break
    if clip is None:
        return False
    if shutil.disk_usage(ROOT).free < 10 * 1024**3:
        _activity(name, "download", "skipped", detail="disk_space_low")
        return False
    began = datetime.fromisoformat(clip["start_at"])
    staging = ROOT / ".staging" / name / began.strftime("%Y-%m-%d")
    staging.mkdir(parents=True, exist_ok=True)
    source = staging / f"{clip['id']}.dav"
    temporary = staging / f"{clip['id']}.dav.part"
    attempt = clip["attempts"] + 1
    network_attempt = clip["network_attempts"] + 1
    expected_seconds = (datetime.fromisoformat(clip["end_at"]) - began).total_seconds()
    _activity(name, "download", "started", clip_day=began.date().isoformat(),
              clip_time=began.strftime("%H:%M:%S"), attempt=attempt)
    try:
        if source.exists() and clip["state"] not in {"retry", "failed"}:
            _activity(name, "validate", "started", clip_day=began.date().isoformat(),
                      clip_time=began.strftime("%H:%M:%S"), attempt=attempt)
            profile = _verify_dav(source, expected_seconds)
            if profile["gaps"]:
                review = attempt >= MAX_ATTEMPTS
                with connection() as db:
                    db.execute("""UPDATE api_recording_clips SET state=?,attempts=?,
                        retry_at=?,source_path=?,integrity_review=? WHERE id=?""",
                        ("failed" if review else "retry", attempt,
                         0 if review else time.time() + 300, str(source),
                         int(review), clip["id"]))
                _activity(name, "validate", "failed", clip_day=began.date().isoformat(),
                          clip_time=began.strftime("%H:%M:%S"), attempt=attempt,
                          detail="dav_gap_review" if review else "dav_gap_recopy")
                return True
        else:
            temporary.unlink(missing_ok=True)
            with _active_lock:
                _active_downloads[serial] = {"camera": name, "clip_day": began.date().isoformat(),
                                             "clip_time": began.strftime("%H:%M:%S"),
                                             "attempt": attempt,
                                             "part_path": str(temporary), "started_monotonic": time.monotonic()}
            try:
                lines = bridge.recording_command("download", port, clip["start_at"], clip["end_at"],
                                                 user, password, temporary)
            finally:
                with _active_lock:
                    _active_downloads.pop(serial, None)
            if not any(line.startswith("SAVED|") for line in lines):
                raise RuntimeError("Download incompleto")
            _activity(name, "validate", "started", clip_day=began.date().isoformat(),
                      clip_time=began.strftime("%H:%M:%S"), attempt=attempt)
            profile = _verify_dav(temporary, expected_seconds)
            if profile["gaps"]:
                _hold_suspect_copy(clip, name, source, temporary, profile,
                                   attempt, expected_seconds)
                return True
            os.replace(temporary, source)
        _activity(name, "download", "done", clip_day=began.date().isoformat(),
                  clip_time=began.strftime("%H:%M:%S"), attempt=attempt,
                  size_bytes=source.stat().st_size)
        _activity(name, "validate", "done", clip_day=began.date().isoformat(),
                  clip_time=began.strftime("%H:%M:%S"))
    except Exception as error:
        LOG.warning("Falha no trecho %s: %s", clip["id"], type(error).__name__)
        transient = _transient_download_failure(error)
        detail = ("dav_gap" if "DAV com lacuna de quadros" in str(error) else
                  "dav_timestamps" if "DAV com horarios fora de ordem" in str(error) else
                  "dav_too_short" if "DAV com menos de 3 segundos" in str(error) else
                  "dav_incomplete" if "DAV sem duracao valida" in str(error) else
                  "dav_invalid" if isinstance(error, (subprocess.SubprocessError, ValueError)) or
                  "DAV" in str(error) else "download_incomplete" if "incompleto" in str(error).lower()
                  else "download_failed")
        if transient:
            detail = "network_unavailable"
        _activity(name, "download", "failed", clip_day=began.date().isoformat(),
                  clip_time=began.strftime("%H:%M:%S"),
                  attempt=network_attempt if transient else attempt, detail=detail)
        if transient:
            # Move on to the next video. Network/SDK failure is not a bad copy.
            with connection() as db:
                db.execute("""UPDATE api_recording_clips
                    SET state='retry',network_attempts=?,retry_at=?,
                    first_download_failure_at=COALESCE(first_download_failure_at,?) WHERE id=?""",
                    (network_attempt, time.time() + _network_retry_delay(network_attempt),
                     datetime.now().astimezone().isoformat(timespec="seconds"), clip["id"]))
            temporary.unlink(missing_ok=True)
            _activity(name, "retry", "started", clip_day=began.date().isoformat(),
                      clip_time=began.strftime("%H:%M:%S"), attempt=network_attempt,
                      detail="network_retry_scheduled")
            return True
        if detail in {"dav_invalid", "dav_incomplete", "dav_gap", "dav_timestamps", "dav_too_short"}:
            _activity(name, "validate", "failed", clip_day=began.date().isoformat(),
                      clip_time=began.strftime("%H:%M:%S"), attempt=attempt, detail=detail)
        if attempt >= MAX_ATTEMPTS:
            _activity(name, "retry", "skipped", clip_day=began.date().isoformat(),
                      clip_time=began.strftime("%H:%M:%S"), attempt=attempt,
                      detail="max_attempts")
        else:
            _activity(name, "retry", "started",
                      clip_day=began.date().isoformat(), clip_time=began.strftime("%H:%M:%S"),
                      attempt=attempt, detail="retry_scheduled")
        with connection() as db:
            db.execute("""UPDATE api_recording_clips SET state=?,attempts=?,retry_at=?,
                first_download_failure_at=COALESCE(first_download_failure_at,?) WHERE id=?""",
                       ("abandoned" if attempt >= MAX_ATTEMPTS else "retry", attempt,
                        0 if attempt >= MAX_ATTEMPTS else time.time() + 300 * attempt,
                        datetime.now().astimezone().isoformat(timespec="seconds"), clip["id"]))
        temporary.unlink(missing_ok=True)
        if attempt >= MAX_ATTEMPTS:
            _discard_failed_clip(clip["id"], name)
            return True
        # A staged file that failed validation must not poison later attempts.
        if source.exists():
            try:
                _verify_dav(source, expected_seconds)
            except Exception:
                # Preserve the old DAV for diagnosis; the next attempt downloads
                # to .part and replaces it only after passing validation.
                pass
        return True
    with connection() as db:
        db.execute("""UPDATE api_recording_clips SET state='downloaded',source_path=?,
            attempts=?,network_attempts=0 WHERE id=?""", (str(source), attempt, clip["id"]))
    try:
        _activity(name, "queue", "started", clip_day=began.date().isoformat(),
                  clip_time=began.strftime("%H:%M:%S"))
        _enqueue(clip, name, source)
        _activity(name, "queue", "done", clip_day=began.date().isoformat(),
                  clip_time=began.strftime("%H:%M:%S"))
    except (OSError, sqlite3.Error, RuntimeError) as error:
        LOG.warning("Trecho baixado, mas fila indisponivel: %s", type(error).__name__)
        _activity(name, "queue", "failed", clip_day=began.date().isoformat(),
                  clip_time=began.strftime("%H:%M:%S"), detail="queue_unavailable")
    return True


def _discard_failed_clip(clip_id: str, name: str) -> None:
    """Delete only the exact API staging DAV after four failed attempts.

    Keep the database record and failure history; never touch a final MP4.
    """
    with connection() as db:
        clip = db.execute("""SELECT id,start_at,state,attempts,source_path,output_path,integrity_review
            FROM api_recording_clips WHERE id=?""", (clip_id,)).fetchone()
    if (not clip or clip["attempts"] < MAX_ATTEMPTS or clip["integrity_review"]
            or clip["state"] not in {"failed", "abandoned"}):
        return
    day, moment = clip["start_at"][:10], clip["start_at"][11:19]
    if clip["output_path"] and Path(clip["output_path"]).is_file():
        _activity(name, "delete", "skipped", clip_day=day, clip_time=moment,
                  detail="max_attempts")
        return
    source = ROOT / ".staging" / name / day / f"{clip_id}.dav"
    stored = Path(clip["source_path"]) if clip["source_path"] else source
    if (stored != source or source.is_symlink() or source.parent.is_symlink() or
            source.parent.parent.is_symlink() or source.parent.parent.parent.is_symlink()):
        _activity(name, "delete", "failed", clip_day=day, clip_time=moment,
                  detail="unsafe_path")
        return
    if source.is_file():
        try:
            if _verify_dav(source, decode=False)["gaps"]:
                with connection() as db:
                    db.execute("UPDATE api_recording_clips SET integrity_review=1 WHERE id=?",
                               (clip_id,))
                _activity(name, "validate", "failed", clip_day=day,
                          clip_time=moment, detail="dav_gap_review")
                return
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass
    try:
        size = source.stat().st_size if source.is_file() else 0
        source.unlink(missing_ok=True)
        source.with_name(source.name + ".part").unlink(missing_ok=True)
    except OSError:
        _activity(name, "delete", "failed", clip_day=day, clip_time=moment,
                  detail="delete_failed")
        return
    with connection() as db:
        db.execute("""UPDATE api_recording_clips
            SET state='abandoned',source_path=NULL,retry_at=0
            WHERE id=? AND state IN ('failed','abandoned') AND attempts>=?""",
            (clip_id, MAX_ATTEMPTS))
    _activity(name, "delete", "done", clip_day=day, clip_time=moment,
              attempt=clip["attempts"], size_bytes=size, detail="max_attempts")


def _sync_publications() -> None:
    if not RUNTIME_DB.is_file():
        return
    with sqlite3.connect(RUNTIME_DB, timeout=15) as motor, connection() as db:
        motor.row_factory = sqlite3.Row
        # Legacy counters included connection failures, so they cannot prove
        # that four actual media copies failed. Grandfather these once.
        migration = "separate_network_media_attempts_v1"
        if not db.execute("SELECT 1 FROM api_recording_migrations WHERE name=?", (migration,)).fetchone():
            db.execute("""UPDATE api_recording_clips SET state='retry',
                network_attempts=MAX(network_attempts,attempts),attempts=0,
                retry_at=?+(ABS(RANDOM()) % 1800)
                WHERE state='failed' AND attempts>=?""",
                (time.time() + 30, MAX_ATTEMPTS))
            db.execute("INSERT INTO api_recording_migrations(name,applied_at) VALUES(?,?)",
                       (migration, datetime.now().astimezone().isoformat(timespec="seconds")))
        migration = "track_missing_card_video_v1"
        if not db.execute("SELECT 1 FROM api_recording_migrations WHERE name=?", (migration,)).fetchone():
            db.execute("""UPDATE api_recording_clips SET first_download_failure_at=?
                WHERE state IN ('retry','failed') AND source_path IS NULL
                  AND first_download_failure_at IS NULL""",
                (datetime.now().astimezone().isoformat(timespec="seconds"),))
            db.execute("INSERT INTO api_recording_migrations(name,applied_at) VALUES(?,?)",
                       (migration, datetime.now().astimezone().isoformat(timespec="seconds")))
        rows = motor.execute("""SELECT recording_id,state,source_path,output_path FROM publication_jobs
            WHERE recording_id LIKE 'api-%' AND state IN ('done','failed')""").fetchall()
        for row in rows:
            if row["state"] == "done" and row["output_path"] and Path(row["output_path"]).is_file():
                db.execute("""UPDATE api_recording_clips SET state='done' WHERE id=?
                    AND state IN ('queued','downloaded','done')""", (row["recording_id"],))
            elif row["state"] == "failed":
                db.execute("""UPDATE api_recording_clips SET state='failed' WHERE id=?
                    AND state IN ('queued','downloaded')""", (row["recording_id"],))
        exhausted = db.execute("""SELECT x.id,c.name FROM api_recording_clips x
            JOIN api_recording_cameras c ON c.serial=x.serial
            WHERE x.state='failed' AND x.attempts>=? AND x.source_path IS NOT NULL""",
            (MAX_ATTEMPTS,)).fetchall()
    for clip in exhausted:
        _discard_failed_clip(clip["id"], clip["name"])


def _recover_unqueued() -> None:
    """Rebuild API queue entries lost with Motor C's /tmp runtime database."""
    if not RUNTIME_DB.is_file():
        return
    with connection() as db:
        clips = db.execute("""SELECT x.*,c.name FROM api_recording_clips x
            JOIN api_recording_cameras c ON c.serial=x.serial
            WHERE x.state IN ('queued','downloaded')
            ORDER BY CASE WHEN x.state='downloaded' THEN 0 ELSE 1 END,x.start_at LIMIT 100""").fetchall()
    with sqlite3.connect(RUNTIME_DB, timeout=15) as motor:
        existing = {row[0] for row in motor.execute(
            "SELECT recording_id FROM publication_jobs WHERE recording_id LIKE 'api-%'")}
    for clip in clips:
        if clip["id"] in existing:
            continue
        if clip["output_path"] and Path(clip["output_path"]).is_file():
            with connection() as db:
                db.execute("UPDATE api_recording_clips SET state='done' WHERE id=?",
                           (clip["id"],))
            continue
        source = Path(clip["source_path"]) if clip["source_path"] else None
        if source and source.is_file():
            try:
                _enqueue(clip, clip["name"], source)
                _activity(clip["name"], "queue", "done", clip_day=clip["start_at"][:10],
                          clip_time=clip["start_at"][11:19], detail="queue_recovered")
            except (OSError, sqlite3.Error, RuntimeError):
                LOG.warning("Falha ao restaurar trabalho da API")
                _activity(clip["name"], "queue", "failed", clip_day=clip["start_at"][:10],
                          clip_time=clip["start_at"][11:19], detail="queue_unavailable")
        else:
            with connection() as db:
                db.execute("UPDATE api_recording_clips SET state='retry',retry_at=0 WHERE id=?",
                           (clip["id"],))
            _activity(clip["name"], "queue", "failed", clip_day=clip["start_at"][:10],
                      clip_time=clip["start_at"][11:19], detail="source_missing")


def _retry_failed_conversion(serial: str, name: str) -> None:
    """Retry one preserved DAV when downloads are idle and publication has room."""
    with _recovery_lock:
        _retry_failed_conversion_locked(serial, name)


def _retry_failed_conversion_locked(serial: str, name: str) -> None:
    now = time.time()
    with _active_lock:
        if _active_downloads:
            return
    if not _camera_enabled(serial):
        return
    if not RUNTIME_DB.is_file() or shutil.disk_usage(ROOT).free < 10 * 1024**3:
        return
    with connection() as db:
        new_video = db.execute("""SELECT 1 FROM api_recording_clips WHERE serial=?
            AND (state='pending' OR state IN ('queued','downloaded') OR
            (state='retry' AND attempts<? AND retry_at<=?) OR
            (state='failed' AND source_path IS NULL AND attempts<? AND retry_at<=?)) LIMIT 1""",
            (serial, MAX_ATTEMPTS, now, MAX_ATTEMPTS, now)).fetchone()
        if new_video:
            return
        clip = db.execute("""SELECT * FROM api_recording_clips
            WHERE serial=? AND state='failed' AND source_path IS NOT NULL
            AND attempts<? AND integrity_review=0
            AND retry_at<=? ORDER BY start_at LIMIT 1""", (serial, MAX_ATTEMPTS, now)).fetchone()
    if clip is None:
        return
    if clip["attempts"] >= MAX_ATTEMPTS:
        with connection() as db:
            db.execute("UPDATE api_recording_clips SET state='abandoned' WHERE id=? AND state='failed'",
                       (clip["id"],))
        _activity(name, "retry", "skipped", clip_day=clip["start_at"][:10],
                  clip_time=clip["start_at"][11:19], attempt=clip["attempts"],
                  detail="max_attempts")
        return
    # The publisher prioritizes RTMP. Keep at most one API recovery in flight
    # across all cameras, so an idle camera cannot flood the shared queue.
    with sqlite3.connect(RUNTIME_DB, timeout=15) as motor:
        occupied = motor.execute("""SELECT 1 FROM publication_jobs
            WHERE recording_id LIKE 'api-%' AND state IN ('pending','processing')
            LIMIT 1""").fetchone()
    if occupied:
        return
    with sqlite3.connect(RUNTIME_DB, timeout=15) as motor:
        last_job = motor.execute("SELECT error FROM publication_jobs WHERE recording_id=?",
                                 (clip["id"],)).fetchone()
    source_failure = bool(last_job and last_job[0] in {
        "convert_source_duration", "convert_short_video", "convert_video_timeline",
        "convert_keyframes", "convert_invalid_media",
    })
    if source_failure and clip["attempts"] <= 1:
        # One fresh SDK transfer is worthwhile; repeating the same remux is not.
        # The original DAV stays in place until the replacement passes checks.
        with connection() as db:
            db.execute("""UPDATE api_recording_clips SET state='retry',retry_at=?
                WHERE id=? AND state='failed'""", (now + 300, clip["id"]))
        _activity(name, "retry", "started", clip_day=clip["start_at"][:10],
                  clip_time=clip["start_at"][11:19], attempt=clip["attempts"] + 1,
                  detail="retry_scheduled")
        return
    source = Path(clip["source_path"])
    if not source.resolve().is_relative_to(ROOT.resolve()) or not source.is_file():
        # The source is gone: make this a camera download retry instead.
        with connection() as db:
            db.execute("""UPDATE api_recording_clips SET source_path=NULL,retry_at=?
                WHERE id=? AND state='failed'""", (now + FAILED_RETRY_BASE_SECONDS, clip["id"]))
        _activity(name, "retry", "started", clip_day=clip["start_at"][:10],
                  clip_time=clip["start_at"][11:19], detail="source_missing")
        return
    try:
        expected_seconds = (datetime.fromisoformat(clip["end_at"]) -
                            datetime.fromisoformat(clip["start_at"])).total_seconds()
        _verify_dav(source, expected_seconds, decode=False)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        # A damaged/short source cannot be repaired by remuxing it again.
        # Preserve it and fetch a new copy into .part on the next camera cycle.
        with connection() as db:
            db.execute("""UPDATE api_recording_clips SET state='retry',retry_at=?
                WHERE id=? AND state='failed'""",
                (now + 300, clip["id"]))
        _activity(name, "retry", "started", clip_day=clip["start_at"][:10],
                  clip_time=clip["start_at"][11:19], attempt=clip["attempts"] + 1,
                  detail="dav_incomplete")
        return
    try:
        _enqueue(clip, name, source)
    except (OSError, sqlite3.Error, RuntimeError) as error:
        LOG.warning("Falha ao reagendar conversao da API: %s", type(error).__name__)
        with connection() as db:
            db.execute("UPDATE api_recording_clips SET retry_at=? WHERE id=? AND state='failed'",
                       (now + FAILED_RETRY_BASE_SECONDS, clip["id"]))
        _activity(name, "queue", "failed", clip_day=clip["start_at"][:10],
                  clip_time=clip["start_at"][11:19], detail="queue_unavailable")
        return
    attempts = clip["attempts"] + 1
    with connection() as db:
        db.execute("""UPDATE api_recording_clips SET attempts=?,retry_at=?
            WHERE id=? AND state='queued'""",
            (attempts, now + _failed_retry_delay(MAX_ATTEMPTS + attempts - 1), clip["id"]))
    _activity(name, "retry", "started", clip_day=clip["start_at"][:10],
              clip_time=clip["start_at"][11:19], attempt=attempts,
              detail="queue_recovered")


def _close_session(session: dict) -> None:
    bridge, port, process = session.get("bridge"), session.get("port"), session.get("process")
    session.clear()
    # A bridge restart invalidates every old tunnel. Never send DEL for an old
    # port to the new process: that port may now belong to another camera.
    if bridge is not None and port is not None and bridge.process is process:
        try:
            bridge.close(port)
        except Exception:
            LOG.warning("Falha ao fechar tunel SDK")


def collect_pass(serial: str, session: dict) -> None:
    if not _camera_enabled(serial):
        return
    _phase(serial, "preparing")
    if not os.path.ismount(ROOT.parent):
        _close_session(session)
        _activity("Sistema", "scan", "skipped", detail="missing_storage")
        return
    try:
        ROOT.mkdir(exist_ok=True)
        if ROOT.is_symlink() or not ROOT.is_dir():
            raise ValueError("Invalid API recording destination")
    except (OSError, ValueError) as error:
        _close_session(session)
        LOG.warning("Destino da API indisponivel: %s", type(error).__name__)
        _activity("Sistema", "download", "failed", detail="missing_storage")
        return
    if not LEGACY_CREDENTIALS.is_file():
        _close_session(session)
        _activity("Sistema", "scan", "skipped", detail="missing_credentials")
        return
    catalog = _catalog()
    user, password = _credentials()
    with connection() as db:
        row = db.execute("SELECT name FROM api_recording_cameras WHERE serial=?", (serial,)).fetchone()
    if not row:
        _close_session(session)
        return
    name = row[0]
    device = catalog.get(serial)
    if not device:
        _close_session(session)
        _activity(name, "scan", "failed", detail="camera_not_in_catalog")
        return
    bridge = _bridge()
    if session.get("process") is not bridge.process or bridge.process is None:
        _close_session(session)
    phase = "connect"
    invalid_session = False
    try:
        if session.get("port") is None:
            _phase(serial, "connecting")
            _activity(name, "connect", "started")
            port = bridge.open_sdk(serial, int(device.get("service_port") or 37777))
            session.update(bridge=bridge, port=port, process=bridge.process)
            _activity(name, "connect", "done")
        else:
            port = session["port"]
        phase = "scan"
        for day in _days_to_scan(serial):
            if not _camera_enabled(serial):
                break
            try:
                _phase(serial, "scanning", day)
                _scan_day(bridge, port, serial, name, day, user, password)
            except Exception as error:
                LOG.warning("Falha ao consultar cartao: %s", type(error).__name__)
                _activity(name, "scan", "failed", clip_day=day.isoformat(), detail="card_query_failed")
                invalid_session = True
                return
        phase = "download"
        if _camera_enabled(serial):
            _phase(serial, "downloading")
            if not _download_one(bridge, port, serial, name, user, password):
                _retry_failed_conversion(serial, name)
                # Historical absence checks must not delay a ready new download.
                try:
                    _confirm_missing_video(bridge, port, serial, name, user, password)
                except Exception as error:
                    LOG.warning("Falha ao confirmar disponibilidade no cartao: %s", type(error).__name__)
                    _activity(name, "scan", "failed", detail="card_query_failed")
    except Exception as error:
        invalid_session = True
        LOG.warning("Coleta da camera indisponivel: %s", type(error).__name__)
        _activity(name, phase, "failed", detail={
            "connect": "sdk_unavailable", "scan": "card_query_failed",
            "download": "download_failed",
        }[phase])
    finally:
        _phase(serial, "waiting")
        if invalid_session:
            _close_session(session)


def _camera_loop(serial: str) -> None:
    session: dict = {}
    try:
        while _camera_enabled(serial):
            try:
                collect_pass(serial, session)
            except Exception as error:
                _close_session(session)
                LOG.warning("Ciclo da camera falhou: %s", type(error).__name__)
                _activity("Sistema", "scan", "failed", detail="collector_failed")
            try:
                with connection() as db:
                    backlog = db.execute("""SELECT 1 FROM api_recording_clips
                    WHERE serial=? AND (state='pending' OR
                    (state='retry' AND attempts<? AND retry_at<=?) OR
                    (state='failed' AND source_path IS NULL AND attempts<? AND retry_at<=?)) LIMIT 1""",
                    (serial, MAX_ATTEMPTS, time.time(), MAX_ATTEMPTS, time.time())).fetchone()
                    scanned_days = db.execute("""SELECT COUNT(*) FROM api_recording_days
                    WHERE serial=? AND day BETWEEN ? AND ?""", (
                    serial, (date.today() - timedelta(days=HISTORY_DAYS)).isoformat(),
                    date.today().isoformat())).fetchone()[0]
                    last_connection = db.execute("""SELECT state FROM api_recording_events
                    WHERE camera=(SELECT name FROM api_recording_cameras WHERE serial=?)
                    AND action IN ('connect','scan') ORDER BY id DESC LIMIT 1""",
                    (serial,)).fetchone()
            except sqlite3.Error:
                backlog = None
                scanned_days = 0
                last_connection = None
            # Keep the tunnel only while initial discovery or ready downloads
            # remain. Failed connections/queries back off for five minutes.
            scan_failed = bool(last_connection and last_connection[0] == "failed")
            history_pending = scanned_days < HISTORY_DAYS + 1
            busy = not scan_failed and (bool(backlog) or history_pending)
            if not busy:
                _close_session(session)
            deadline = time.monotonic() + (2 if busy else 300)
            while time.monotonic() < deadline and _camera_enabled(serial):
                _stop.wait(min(2, max(0, deadline - time.monotonic())))
    finally:
        _close_session(session)


def _loop() -> None:
    next_maintenance = 0.0
    while not _stop.is_set():
        try:
            if time.monotonic() >= next_maintenance:
                _sync_publications()
                _recover_unqueued()
                next_maintenance = time.monotonic() + 30
            if not _paused():
                with connection() as db:
                    cameras = [(row[0], row[1]) for row in db.execute(
                        "SELECT serial,name FROM api_recording_cameras WHERE enabled=1")]
                for serial, name in cameras:
                    if serial not in _workers or not _workers[serial].is_alive():
                        worker = threading.Thread(target=_camera_loop, args=(serial,),
                                                  name="youmart-api-camera", daemon=True)
                        _workers[serial] = worker
                        worker.start()
                # Recovery must not depend on the SDK scan finishing: a camera
                # can be stuck in a card query while other cameras are idle.
                for serial, name in cameras:
                    _retry_failed_conversion(serial, name)
            for serial, worker in list(_workers.items()):
                if not worker.is_alive():
                    _workers.pop(serial, None)
        except Exception as error:
            LOG.warning("Supervisao de coleta falhou: %s", type(error).__name__)
            _activity("Sistema", "scan", "failed", detail="collector_failed")
        _stop.wait(5)


def start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="youmart-api-recording", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
    if _thread:
        _thread.join(timeout=5)
    for worker in list(_workers.values()):
        worker.join(timeout=5)
