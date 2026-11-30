"""Per-camera storage quota for completed Intelbras API recordings only."""

from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime, timedelta
from pathlib import Path

from api_recording_analysis import ROOT, _delete_files, _groups, _owned_file
from api_recording_events import connection, record_event

LOG = logging.getLogger("youmart.api_quota")
LIMITS = Path(__file__).resolve().parent / "limites.json"
GB = 1024 ** 3
START_RATIO = 0.95
STOP_RATIO = 0.90
MIN_AGE_HOURS = 24


def _audit(camera: str, state: str, detail: str | None = None) -> None:
    try:
        record_event(camera, "quota", state, detail=detail)
    except Exception:
        LOG.warning("Historico da cota API indisponivel")


def _camera_folder(root: Path, name: str) -> Path:
    if not name or name in {".", ".."} or Path(name).name != name or "/" in name or "\\" in name:
        raise ValueError("Invalid API camera folder")
    folder = root / name
    if folder.is_symlink() or not folder.resolve(strict=False).is_relative_to(root.resolve(strict=False)):
        raise ValueError("Unsafe API camera folder")
    return folder


def _bytes_under(folder: Path) -> int:
    if not folder.exists():
        return 0
    if folder.is_symlink() or folder.is_mount():
        raise ValueError("Unsafe API storage folder")
    total = 0
    for base, dirs, files in os.walk(folder, followlinks=False):
        for name in dirs + files:
            entry = Path(base) / name
            if entry.is_symlink() or entry.is_mount():
                raise ValueError("Unsafe API storage entry")
            if entry.is_file():
                total += entry.stat().st_size
    return total


def usage_bytes(name: str, root: Path | None = None) -> int:
    root = ROOT if root is None else root
    return (_bytes_under(_camera_folder(root, name)) +
            _bytes_under(_camera_folder(root / ".staging", name)))


def configured_cameras() -> list[dict]:
    with connection() as db:
        return [dict(row) for row in db.execute(
            "SELECT name,apelido,condominio,enabled FROM api_recording_cameras ORDER BY name")]


def _limits() -> dict:
    try:
        data = json.loads(LIMITS.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _valid_limit(value) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 1 else None
    except (TypeError, ValueError):
        return None


def enforce_quotas() -> int:
    """At 95%, remove oldest settled groups until 90%; never touch live work."""
    if not ROOT.parent.is_mount():
        return 0
    limits = _limits()
    default = _valid_limit(limits.get("__padrao__", 128))
    if default is None:
        return 0
    with connection() as db:
        rows = db.execute("""SELECT x.id,x.serial,x.start_at,x.end_at,x.state,
            x.source_path,x.output_path,a.state AS analysis_state,c.name
            FROM api_recording_clips x JOIN api_recording_cameras c ON c.serial=x.serial
            LEFT JOIN api_clip_analysis a ON a.clip_id=x.id
            WHERE x.state != 'split'
            ORDER BY x.serial,x.start_at""").fetchall()
    by_name = {}
    for group in _groups(rows):
        by_name.setdefault(group[0]["name"], []).append(group)
    now = datetime.now().astimezone()
    deleted = 0
    for camera in configured_cameras():
        name = camera["name"]
        limit_gb = _valid_limit(limits.get(f"api:{name}", default))
        if limit_gb is None:
            continue
        try:
            used = usage_bytes(name)
        except (OSError, ValueError):
            LOG.warning("Cota API bloqueada por pasta insegura")
            _audit(name, "failed", "unsafe_path")
            continue
        groups = by_name.get(name, [])
        latest_day = max((row["start_at"][:10] for group in groups for row in group), default="")
        cleaning = used >= limit_gb * GB * START_RATIO
        if cleaning:
            _audit(name, "started")
        for group in groups:
            deleting = [row for row in group if row["state"] == "deleting"]
            if deleting:
                candidates = deleting
            else:
                if not cleaning or used <= limit_gb * GB * STOP_RATIO:
                    continue
                if any(row["state"] != "done" or row["analysis_state"] not in {"person", "none"}
                       for row in group):
                    continue
                ended = max(datetime.fromisoformat(row["end_at"]).astimezone() for row in group)
                if now - ended < timedelta(hours=MIN_AGE_HOURS):
                    continue
                if any(row["start_at"][:10] in {now.date().isoformat(), latest_day} for row in group):
                    continue
                candidates = group
            try:
                # Validate all paths before deleting any member of the group.
                for row in candidates:
                    _owned_file(row["output_path"], ".mp4")
                    _owned_file(row["source_path"], ".dav")
                freed = sum((Path(row["output_path"]).stat().st_size if Path(row["output_path"]).exists() else 0)
                            + (Path(row["source_path"]).stat().st_size if Path(row["source_path"]).exists() else 0)
                            for row in candidates)
            except (OSError, ValueError):
                LOG.warning("Cota API bloqueada por arquivo inseguro")
                _audit(name, "failed", "unsafe_path")
                continue
            count = _delete_files(candidates, "per_camera_quota_95_percent", now)
            deleted += count
            if count == len(candidates):
                used = max(0, used - freed)
        if cleaning:
            _audit(name, "done" if used <= limit_gb * GB * STOP_RATIO else "skipped")
    return deleted
