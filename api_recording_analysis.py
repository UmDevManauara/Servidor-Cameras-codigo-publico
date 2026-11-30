"""Low-priority YOLO analysis and guarded retention of API recordings."""

from __future__ import annotations

import fcntl
import gc
import logging
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from api_recording_events import connection, record_event


LOG = logging.getLogger("youmart.api_analysis")
MODEL = Path(__file__).resolve().parent / "RTMP" / "yolo11n.pt"
LOCK = Path("/tmp/youmart-api-analysis.lock")
SAMPLE_FPS = 5
CHUNK_SECONDS = 20
NEIGHBOR_GAP_SECONDS = 30
DELETE_AFTER_HOURS = 24
ROOT = Path("/mnt/Monitoramento/API Youmart")
MIN_FREE_VRAM_START_MB = 3000
MIN_FREE_VRAM_RUNNING_MB = 1200
MAX_GPU_UTIL_PERCENT = 35
MAX_DECODER_UTIL_PERCENT = 25
MAX_ENCODER_UTIL_PERCENT = 30


def _activity(camera: str, state: str, day: str | None = None,
              clock: str | None = None, detail: str | None = None) -> None:
    try:
        record_event(camera, "analyze", state, clip_day=day, clip_time=clock, detail=detail)
    except Exception:
        LOG.warning("Historico da analise indisponivel")


def _audit(camera: str, action: str, state: str, **fields) -> None:
    try:
        record_event(camera, action, state, **fields)
    except Exception:
        LOG.warning("Historico da API indisponivel")


def gpu_has_headroom(*, running: bool = False) -> bool:
    """Conservative admission check; run before and between video chunks."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,utilization.decoder,utilization.encoder,memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, check=True,
        )
        first = result.stdout.splitlines()[0]
        gpu, decoder, encoder, free_mb = [int(item.strip()) for item in first.split(",")[:4]]
        minimum_free = MIN_FREE_VRAM_RUNNING_MB if running else MIN_FREE_VRAM_START_MB
        return (gpu <= MAX_GPU_UTIL_PERCENT and decoder <= MAX_DECODER_UTIL_PERCENT
                and encoder <= MAX_ENCODER_UTIL_PERCENT
                and free_mb >= minimum_free)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return False


def _video_duration(path: Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, timeout=20, check=True,
    )
    duration = float(result.stdout.strip())
    if not 0 < duration <= 24 * 3600:
        raise ValueError("Invalid video duration")
    return duration


def _frames(path: Path, offset: int, length: float):
    """NVDEC + CUDA resize; only the sampled 640x360 frames reach system RAM."""
    import cv2
    import numpy as np

    width, height = 640, 360
    frame_bytes = width * height * 3 // 2
    command = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
        "-ss", str(offset), "-t", str(length), "-hwaccel", "cuda",
        "-hwaccel_output_format", "cuda", "-c:v", "h264_cuvid",
        "-i", str(path), "-vf",
        f"scale_cuda={width}:{height},hwdownload,format=nv12,fps={SAMPLE_FPS}",
        "-an", "-f", "rawvideo", "-pix_fmt", "nv12", "-",
    ]
    result = subprocess.run(command, capture_output=True, timeout=90)
    if result.returncode or len(result.stdout) % frame_bytes:
        raise RuntimeError("GPU video decode failed")
    if not result.stdout:
        raise RuntimeError("No video frames sampled")
    for position in range(0, len(result.stdout), frame_bytes):
        nv12 = np.frombuffer(result.stdout[position:position + frame_bytes],
                             dtype=np.uint8).reshape((height * 3 // 2, width))
        yield cv2.cvtColor(nv12, cv2.COLOR_YUV2BGR_NV12)


def _claim(newest: bool = False) -> sqlite3.Row | None:
    with connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(f"""SELECT x.id,x.serial,x.start_at,x.output_path,c.name
            FROM api_recording_clips x JOIN api_recording_cameras c ON c.serial=x.serial
            LEFT JOIN api_clip_analysis a ON a.clip_id=x.id
            WHERE x.state='done' AND c.enabled=1 AND
                  (a.clip_id IS NULL OR a.state='pending')
            ORDER BY x.start_at {'DESC' if newest else 'ASC'} LIMIT 1""").fetchone()
        if row:
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            db.execute("""INSERT INTO api_clip_analysis(clip_id,state,updated_at)
                VALUES(?,'processing',?) ON CONFLICT(clip_id) DO UPDATE SET
                state='processing',updated_at=excluded.updated_at,error_code=NULL""",
                (row["id"], now))
        return row


def _complete(clip_id: str, state: str, frames: int, hits: int,
              confidence: float, error_code: str | None = None) -> None:
    if state not in {"person", "none", "uncertain"}:
        raise ValueError("Invalid analysis result")
    with connection() as db:
        db.execute("""UPDATE api_clip_analysis SET state=?,sampled_frames=?,person_hits=?,
            max_confidence=?,model=?,updated_at=?,error_code=? WHERE clip_id=?""",
            (state, frames, hits, round(confidence, 4), MODEL.name,
             datetime.now().astimezone().isoformat(timespec="seconds"),
             error_code, clip_id))


def _analyze(row: sqlite3.Row) -> None:
    path = Path(row["output_path"]) if row["output_path"] else None
    started = datetime.fromisoformat(row["start_at"])
    day, clock = started.date().isoformat(), started.strftime("%H:%M:%S")
    name = row["name"]
    _activity(name, "started", day, clock)
    frames = hits = 0
    maximum = 0.0
    model = None
    torch = None
    try:
        from ultralytics import YOLO
        import torch
        if path is None or not path.is_file():
            raise FileNotFoundError("Published MP4 missing")
        duration = _video_duration(path)
        model = YOLO(str(MODEL))
        for offset in range(0, int(duration) + 1, CHUNK_SECONDS):
            if offset >= duration:
                break
            # Live RTMP always wins. Keep waiting; do not misclassify a clip.
            while not gpu_has_headroom(running=True):
                time.sleep(15)
            batch = []
            for image in _frames(path, offset, min(CHUNK_SECONDS, duration - offset)):
                batch.append(image)
                if len(batch) == 4:
                    count, best = _predict(model, batch, torch)
                    frames += len(batch)
                    hits += count
                    maximum = max(maximum, best)
                    batch.clear()
            if batch:
                count, best = _predict(model, batch, torch)
                frames += len(batch)
                hits += count
                maximum = max(maximum, best)
            # A positive is enough to preserve the whole clip and its neighbors.
            if hits:
                break
        if not frames:
            raise RuntimeError("No frames analyzed")
        _complete(row["id"], "person" if hits else "none", frames, hits, maximum)
        _activity(name, "done", day, clock)
    except FileNotFoundError:
        _complete(row["id"], "uncertain", frames, hits, maximum, "missing_file")
        _activity(name, "failed", day, clock, "analysis_missing_file")
    except Exception as error:
        _complete(row["id"], "uncertain", frames, hits, maximum, type(error).__name__)
        _activity(name, "failed", day, clock, "analysis_failed")
        LOG.warning("Analise inconclusiva: %s", type(error).__name__)
    finally:
        if model is not None:
            del model
        gc.collect()
        if torch is not None and torch.cuda.is_available():
            torch.cuda.empty_cache()


def _predict(model, images, torch) -> tuple[int, float]:
    with torch.inference_mode():
        results = model.predict(images, device=0, half=True, classes=[0],
                                conf=0.30, imgsz=640, verbose=False)
    hits = 0
    maximum = 0.0
    for result in results:
        confidences = result.boxes.conf
        if len(confidences):
            hits += 1
            maximum = max(maximum, float(confidences.max().item()))
    return hits, maximum


def _groups(rows):
    groups, current = [], []
    previous_serial = previous_end = None
    for row in rows:
        began, ended = datetime.fromisoformat(row["start_at"]), datetime.fromisoformat(row["end_at"])
        if current and (row["serial"] != previous_serial or
                        (began - previous_end).total_seconds() > NEIGHBOR_GAP_SECONDS):
            groups.append(current)
            current = []
        previous_end = max(previous_end, ended) if current and row["serial"] == previous_serial else ended
        current.append(row)
        previous_serial = row["serial"]
    if current:
        groups.append(current)
    return groups


def _owned_file(value: str | None, suffix: str) -> Path:
    if not value:
        raise ValueError("Missing API recording path")
    path = Path(value)
    if not path.is_absolute() or path.suffix.lower() != suffix or path.is_symlink():
        raise ValueError("Invalid API recording path")
    if not path.resolve(strict=False).is_relative_to(ROOT.resolve(strict=True)):
        raise ValueError("File outside API recording root")
    return path


def _delete_files(rows, reason: str, now: datetime) -> int:
    """Mark first; a restart can finish an interrupted deletion safely."""
    try:
        files = [(row, _owned_file(row["output_path"], ".mp4"),
                  _owned_file(row["source_path"], ".dav")) for row in rows]
    except (OSError, ValueError):
        LOG.warning("Descarte API bloqueado por caminho invalido")
        _audit("Sistema", "delete", "failed", detail="unsafe_path")
        return 0
    with connection() as db:
        db.execute("BEGIN IMMEDIATE")
        for row, _, _ in files:
            if row["state"] == "done":
                db.execute("UPDATE api_recording_clips SET state='deleting' WHERE id=? AND state='done'",
                           (row["id"],))
    deleted = 0
    for row, video, source in files:
        try:
            video_size = video.stat().st_size if video.exists() else 0
            source_size = source.stat().st_size if source.exists() else 0
            video.unlink(missing_ok=True)
            source.unlink(missing_ok=True)
            with connection() as db:
                db.execute("""INSERT OR IGNORE INTO api_clip_deletions
                    (clip_id,deleted_at,video_bytes,source_bytes,reason) VALUES(?,?,?,?,?)""",
                    (row["id"], now.isoformat(timespec="seconds"), video_size,
                     source_size, reason))
                db.execute("UPDATE api_recording_clips SET state='deleted' WHERE id=? AND state='deleting'",
                           (row["id"],))
            deleted += 1
            _audit("Sistema", "delete", "done", clip_day=row["start_at"][:10],
                   clip_time=row["start_at"][11:19], size_bytes=video_size + source_size)
        except OSError:
            LOG.warning("Falha ao descartar trecho API; sera tentado novamente")
            _audit("Sistema", "delete", "failed", clip_day=row["start_at"][:10],
                   clip_time=row["start_at"][11:19], detail="delete_failed")
    return deleted


def delete_no_person_groups() -> int:
    """Delete only complete, settled API-only groups; keep durable tombstones."""
    if not ROOT.is_mount() and not ROOT.parent.is_mount():
        return 0
    with connection() as db:
        rows = db.execute("""SELECT x.id,x.serial,x.start_at,x.end_at,x.state,
            x.source_path,x.output_path,a.state AS analysis_state,a.sampled_frames,
            c.enabled
            FROM api_recording_clips x JOIN api_recording_cameras c ON c.serial=x.serial
            LEFT JOIN api_clip_analysis a ON a.clip_id=x.id
            WHERE x.state != 'split'
            ORDER BY x.serial,x.start_at""").fetchall()
        scanned = {(r["serial"], r["day"]): datetime.fromisoformat(r["scanned_at"])
                   for r in db.execute("SELECT serial,day,scanned_at FROM api_recording_days")}
    now = datetime.now().astimezone()
    deleted = 0
    for group in _groups(rows):
        if any(row["enabled"] != 1 or row["analysis_state"] != "none" or
               (row["sampled_frames"] or 0) < 2 or
               row["state"] not in {"done", "deleting", "deleted"} for row in group):
            continue
        if any(row["state"] == "deleting" for row in group):
            candidates = [row for row in group if row["state"] == "deleting"]
        else:
            candidates = [row for row in group if row["state"] == "done"]
            if not candidates:
                continue
            last_end = max(datetime.fromisoformat(row["end_at"]).astimezone() for row in group)
            if now - last_end < timedelta(hours=DELETE_AFTER_HOURS):
                continue
            # A later catalog scan must have seen the full neighboring window.
            days = {row["start_at"][:10] for row in group} | {row["end_at"][:10] for row in group}
            days.add((last_end + timedelta(seconds=NEIGHBOR_GAP_SECONDS)).date().isoformat())
            if any((group[0]["serial"], day) not in scanned or
                   scanned[(group[0]["serial"], day)] <
                   last_end + timedelta(seconds=NEIGHBOR_GAP_SECONDS) for day in days):
                continue
        deleted += _delete_files(candidates, "no_person_complete_group_24h", now)
    return deleted


def analysis_view(limit: int = 200) -> dict:
    """Group neighboring clips only within the same camera, never across stores."""
    with connection() as db:
        rows = db.execute("""SELECT x.id,x.serial,x.start_at,x.end_at,x.state,x.output_path,
            c.name,a.state AS analysis_state,a.sampled_frames,a.person_hits,
            a.max_confidence,a.updated_at,a.error_code
            FROM api_recording_clips x JOIN api_recording_cameras c ON c.serial=x.serial
            LEFT JOIN api_clip_analysis a ON a.clip_id=x.id
            WHERE x.state = 'done'
            ORDER BY x.serial,x.start_at""").fetchall()
    groups = _groups(rows)
    output = []
    for group in groups:
        has_person = any(row["analysis_state"] == "person" for row in group)
        complete_none = all(row["state"] == "done" and row["analysis_state"] == "none"
                            for row in group)
        for row in group:
            if has_person:
                decision = "person" if row["analysis_state"] == "person" else "context"
            elif complete_none:
                decision = "review_no_person"
            else:
                decision = "pending"
            output.append({
                "camera": row["name"], "start_at": row["start_at"],
                "end_at": row["end_at"], "state": row["state"],
                "analysis": row["analysis_state"] or "pending",
                "decision": decision, "frames": row["sampled_frames"] or 0,
                "hits": row["person_hits"] or 0,
                "confidence": round(row["max_confidence"] or 0, 3),
                "error_code": row["error_code"],
            })
    counts = {key: sum(item["decision"] == key for item in output)
              for key in ("person", "context", "review_no_person", "pending")}
    counts["ready"] = len(output)
    counts["analyzed"] = sum(item["analysis"] in {"person", "none", "uncertain"} for item in output)
    counts["analyzing"] = sum(item["analysis"] == "processing" for item in output)
    counts["waiting"] = sum(item["analysis"] == "pending" for item in output)
    return {"clips": sorted(output, key=lambda item: item["start_at"], reverse=True)[:limit],
            "counts": counts, "mode": "auto_delete_guarded", "neighbor_seconds": NEIGHBOR_GAP_SECONDS,
            "delete_after_hours": DELETE_AFTER_HOURS}


def main() -> None:
    from api_recording_quota import enforce_quotas
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with LOCK.open("w") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with connection() as db:
            db.execute("UPDATE api_clip_analysis SET state='pending' WHERE state='processing'")
        claims = 0
        next_quota_at = 0.0
        while True:
            try:
                if time.monotonic() >= next_quota_at:
                    enforce_quotas()
                    next_quota_at = time.monotonic() + 300
                if not gpu_has_headroom():
                    delete_no_person_groups()
                    time.sleep(20)
                    continue
                row = _claim(newest=claims % 4 == 3)
                if row is None:
                    delete_no_person_groups()
                    time.sleep(20)
                    continue
                claims += 1
                _analyze(row)
                delete_no_person_groups()
            except Exception as error:
                LOG.warning("Ciclo de analise falhou: %s", type(error).__name__)
                _activity("Sistema", "failed", detail="analysis_cycle_failed")
                time.sleep(30)


if __name__ == "__main__":
    main()
