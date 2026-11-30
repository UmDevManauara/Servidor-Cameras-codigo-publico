#!/usr/bin/env python3
import argparse
import csv
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np


PROJECT_DIR = Path(__file__).resolve().parents[2]
RUN_DIR = PROJECT_DIR / "teste_nvdec" / "motion_gate_plugin"
LOG_DIR = RUN_DIR / "logs"
IMAGE = "nvcr.io/nvidia/deepstream:9.0-triton-multiarch"
CONTAINER = "ds_monitor_window_allcams"
YOLO_CONFIG = "/workspace/youmart/teste_nvdec/motion_gate_plugin/configs/yolo11_person_1280x720_infer.txt"
TRITON_CONFIG = "/workspace/youmart/teste_nvdec/motion_gate_plugin/triton_dynamic/config_yolo11_dynamic.txt"
TRITON_ENGINE = (
    RUN_DIR
    / "triton_dynamic"
    / "model_repository"
    / "yolo11_person_dynamic"
    / "1"
    / "model.plan"
)
AUDIT_DIR = LOG_DIR / "yolo_frames"
AUDIT_INDEX = LOG_DIR / "yolo_audit.csv"
AUDIT_MAX_FRAMES_PER_CAMERA = 600
RTMP_CAMERAS_FILE = PROJECT_DIR / "RTMP" / "cameras.json"
RUNTIME_CAMERAS_FILE = RUN_DIR / "triton_dynamic" / "runtime_cameras.tsv"
RUNTIME_CAMERAS_CONTAINER = (
    "/workspace/youmart/teste_nvdec/motion_gate_plugin/triton_dynamic/runtime_cameras.tsv"
)

def load_rtmp_cameras() -> list[tuple[str, str]]:
    with RTMP_CAMERAS_FILE.open("r", encoding="utf-8") as handle:
        raw_cameras = json.load(handle)
    cameras: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in raw_cameras:
        name = str(item.get("nome", "")).strip()
        url = str(item.get("url", "")).strip()
        if not name or not url or name in seen:
            continue
        seen.add(name)
        cameras.append((name, url))
    if not cameras:
        raise RuntimeError(f"Nenhuma camera RTMP encontrada em {RTMP_CAMERAS_FILE}")
    return cameras


def write_runtime_cameras(cameras: list[tuple[str, str]]) -> None:
    RUNTIME_CAMERAS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with RUNTIME_CAMERAS_FILE.open("w", encoding="utf-8") as handle:
        handle.write("# source_id\tname\turi\n")
        for source_id, (name, url) in enumerate(cameras):
            safe_name = name.replace("\t", "_").replace("\n", "_")
            safe_url = url.replace("\t", "%09").replace("\n", "")
            handle.write(f"{source_id}\t{safe_name}\t{safe_url}\n")

MOTION_RE = re.compile(r"MOTION_GATE_APPROVED camera=(?P<camera>\S+).*score=(?P<score>[0-9.]+)")
PERSON_RE = re.compile(
    r"PERSON_GATE_DETECTED camera=(?P<camera>\S+).*persons=(?P<persons>\d+).*max_confidence=(?P<conf>[0-9.]+)"
)
RECORD_START_RE = re.compile(
    r"(?:RECORD_REAL_START|RECORD_START) camera=(?P<camera>\S+) source=\d+(?P<tail>.*)"
)
RECORD_STOP_RE = re.compile(
    r"(?:RECORD_REAL_STOP|RECORD_STOP) camera=(?P<camera>\S+) source=\d+.*reason=(?P<reason>\S+)"
)
RECORD_STATUS_RE = re.compile(
    r"RECORD_GATE_STATUS camera=(?P<camera>\S+).*remaining_no_person_sec=(?P<remaining>\d+)"
)
YOLO_FRAME_RE = re.compile(
    r"YOLO_FRAME camera=(?P<camera>\S+).*frame=(?P<frame>\d+).*persons=(?P<persons>\d+).*"
    r"frame_width=(?P<width>\d+) frame_height=(?P<height>\d+)"
)
YOLO_TRACK_RE = re.compile(
    r"YOLO_TRACK camera=(?P<camera>\S+).*frame=(?P<frame>\d+).*left=(?P<left>[0-9.]+) "
    r"top=(?P<top>[0-9.]+) width=(?P<width>[0-9.]+) height=(?P<height>[0-9.]+) "
    r"confidence=(?P<conf>[0-9.]+)"
)
YOLO_SNAPSHOT_RE = re.compile(
    r"YOLO_SNAPSHOT camera=(?P<camera>\S+) frame=(?P<frame>\d+) file=(?P<file>\S+)"
)
AV1_DONE_RE = re.compile(
    r"AV1_TRANSCODE_DONE camera=(?P<camera>\S+).*output_bytes=(?P<bytes>\d+).*file=(?P<file>.+?) original_preserved="
)
AV1_FAILED_RE = re.compile(r"AV1_TRANSCODE_FAILED camera=(?P<camera>\S+).*error=(?P<error>.+?) original_preserved=")
RECORD_DONE_RE = re.compile(
    r"RECORD_DONE camera=(?P<camera>\S+).*duration_ms=(?P<duration>\d+).*file=(?P<file>.+)$"
)
RTSP_PRECHECK_RE = re.compile(
    r"RTSP_PRECHECK_(?P<status>OK|OFFLINE) camera=(?P<camera>\S+).*?(?:reason=(?P<reason>\S+))?"
)
RTSP_RUNTIME_RE = re.compile(r"RTSP_RUNTIME_ERROR element=rtspsrc(?P<source>\d+)")
DYNAMIC_BATCH_RE = re.compile(
    r"DYNAMIC_BATCH_READY batch=(?P<batch>\d+).*total_batches=(?P<total>\d+).*avg_batch=(?P<avg>[0-9.]+)"
)


@dataclass
class CameraState:
    name: str
    status: str = "precheck"
    last_motion_at: float = 0.0
    last_person_at: float = 0.0
    analyze_until: float = 0.0
    motion_count: int = 0
    person_count: int = 0
    last_score: float = 0.0
    last_confidence: float = 0.0
    last_event: str = "aguardando pre-check RTSP"
    recording: bool = False
    recording_session: int = 0
    record_remaining_sec: int = 30
    last_frame_at: float = 0.0
    connected: bool = False
    frame: np.ndarray | None = field(default=None, repr=False)
    yolo_frame_number: int = -1
    yolo_frame_at: float = 0.0
    yolo_source_size: tuple[int, int] = (1280, 720)
    yolo_boxes: list[tuple[float, float, float, float, float]] = field(default_factory=list)
    audit_files: deque[Path] = field(default_factory=deque, repr=False)


@dataclass
class ResourceSnapshot:
    cpu_percent: float = 0.0
    gpu_percent: float = -1.0
    gpu_mem_used_mb: float = -1.0
    gpu_mem_total_mb: float = -1.0
    gpu_decoder_percent: float = -1.0
    gpu_encoder_percent: float = -1.0
    gpu_temp_c: float = -1.0
    gpu_power_w: float = -1.0
    container_cpu_percent: float = -1.0
    timestamp: float = 0.0


@dataclass
class StageCounters:
    rtsp_online: int = 0
    rtsp_offline: int = 0
    motion_approved: int = 0
    yolo_frames: int = 0
    person_detected: int = 0
    dynamic_batches: int = 0
    dynamic_batch_items: int = 0
    record_started: int = 0
    record_done: int = 0
    av1_queued: int = 0
    av1_done: int = 0
    av1_failed: int = 0

    def copy(self) -> "StageCounters":
        return StageCounters(**self.__dict__)


class PerfTracker:
    def __init__(self, log_path: Path):
        self.log_path = log_path
        self.lock = threading.Lock()
        self.total = StageCounters()
        self.last = StageCounters()

    def note_line(self, line: str):
        with self.lock:
            precheck = RTSP_PRECHECK_RE.search(line)
            if precheck:
                if precheck.group("status") == "OK":
                    self.total.rtsp_online += 1
                else:
                    self.total.rtsp_offline += 1
                return
            if MOTION_RE.search(line):
                self.total.motion_approved += 1
                return
            if YOLO_FRAME_RE.search(line):
                self.total.yolo_frames += 1
                return
            if PERSON_RE.search(line):
                self.total.person_detected += 1
                return
            dynamic_batch = DYNAMIC_BATCH_RE.search(line)
            if dynamic_batch:
                self.total.dynamic_batches += 1
                self.total.dynamic_batch_items += int(dynamic_batch.group("batch"))
                return
            if RECORD_START_RE.search(line):
                self.total.record_started += 1
                return
            if RECORD_DONE_RE.search(line):
                self.total.record_done += 1
                return
            if line.startswith("AV1_QUEUED"):
                self.total.av1_queued += 1
                return
            if AV1_DONE_RE.search(line):
                self.total.av1_done += 1
                return
            if AV1_FAILED_RE.search(line):
                self.total.av1_failed += 1

    def emit_summary(self, resource: ResourceSnapshot):
        with self.lock:
            total = self.total.copy()
            last = self.last.copy()
            self.last = total.copy()

        delta = StageCounters(
            **{
                key: getattr(total, key) - getattr(last, key)
                for key in total.__dict__
            }
        )
        avg_batch_delta = (
            delta.dynamic_batch_items / delta.dynamic_batches
            if delta.dynamic_batches
            else 0.0
        )
        line = (
            f"PERF_STAGE_SUMMARY ts={time.time():.3f} "
            f"cpu={resource.cpu_percent:.1f} gpu={resource.gpu_percent:.1f} "
            f"gpu_dec={resource.gpu_decoder_percent:.1f} gpu_enc={resource.gpu_encoder_percent:.1f} "
            f"gpu_mem={resource.gpu_mem_used_mb:.0f}/{resource.gpu_mem_total_mb:.0f}MB "
            f"container_cpu={resource.container_cpu_percent:.1f} "
            f"delta_motion={delta.motion_approved} delta_yolo={delta.yolo_frames} "
            f"delta_person={delta.person_detected} delta_batches={delta.dynamic_batches} "
            f"delta_avg_batch={avg_batch_delta:.2f} delta_record_start={delta.record_started} "
            f"delta_record_done={delta.record_done} delta_av1_done={delta.av1_done} "
            f"total_motion={total.motion_approved} total_yolo={total.yolo_frames} "
            f"total_person={total.person_detected} total_batches={total.dynamic_batches} "
            f"total_record_start={total.record_started} total_av1_done={total.av1_done}"
        )
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def read_cpu_times() -> tuple[int, int]:
    parts = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0].split()[1:]
    values = [int(part) for part in parts]
    idle = values[3] + values[4]
    total = sum(values)
    return idle, total


def parse_percent(value: str) -> float:
    cleaned = value.strip().replace("%", "").replace("MiB", "").split()[0]
    try:
        return float(cleaned)
    except (ValueError, IndexError):
        return -1.0


class ResourceMonitor(threading.Thread):
    def __init__(self, stop_event: threading.Event, csv_path: Path, interval_sec: float = 1.0):
        super().__init__(daemon=True)
        self.stop_event = stop_event
        self.csv_path = csv_path
        self.interval_sec = interval_sec
        self.lock = threading.Lock()
        self.snapshot = ResourceSnapshot()
        self.previous_cpu = read_cpu_times()

    def current(self) -> ResourceSnapshot:
        with self.lock:
            return ResourceSnapshot(**self.snapshot.__dict__)

    def cpu_percent(self) -> float:
        idle, total = read_cpu_times()
        previous_idle, previous_total = self.previous_cpu
        self.previous_cpu = (idle, total)
        total_delta = total - previous_total
        idle_delta = idle - previous_idle
        if total_delta <= 0:
            return 0.0
        return max(0.0, min(100.0, 100.0 * (1.0 - idle_delta / total_delta)))

    def gpu_snapshot(self) -> dict[str, float]:
        command = [
            "nvidia-smi",
            "--query-gpu=utilization.gpu,utilization.decoder,utilization.encoder,"
            "memory.used,memory.total,temperature.gpu,power.draw",
            "--format=csv,noheader,nounits",
        ]
        try:
            output = subprocess.check_output(command, text=True, stderr=subprocess.DEVNULL, timeout=2)
            values = [parse_percent(part) for part in output.splitlines()[0].split(",")]
            return {
                "gpu_percent": values[0],
                "gpu_decoder_percent": values[1],
                "gpu_encoder_percent": values[2],
                "gpu_mem_used_mb": values[3],
                "gpu_mem_total_mb": values[4],
                "gpu_temp_c": values[5],
                "gpu_power_w": values[6],
            }
        except Exception:
            return {}

    def container_cpu_percent(self) -> float:
        try:
            output = subprocess.check_output(
                [
                    "docker",
                    "stats",
                    "--no-stream",
                    "--format",
                    "{{.CPUPerc}}",
                    CONTAINER,
                ],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            ).strip()
            return parse_percent(output) if output else -1.0
        except Exception:
            return -1.0

    def run(self):
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        new_file = not self.csv_path.exists()
        with self.csv_path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            if new_file:
                writer.writerow(
                    [
                        "timestamp",
                        "cpu_percent",
                        "container_cpu_percent",
                        "gpu_percent",
                        "gpu_decoder_percent",
                        "gpu_encoder_percent",
                        "gpu_mem_used_mb",
                        "gpu_mem_total_mb",
                        "gpu_temp_c",
                        "gpu_power_w",
                    ]
                )
            while not self.stop_event.is_set():
                snap = ResourceSnapshot(
                    timestamp=time.time(),
                    cpu_percent=self.cpu_percent(),
                    container_cpu_percent=self.container_cpu_percent(),
                )
                for key, value in self.gpu_snapshot().items():
                    setattr(snap, key, value)
                with self.lock:
                    self.snapshot = snap
                writer.writerow(
                    [
                        f"{snap.timestamp:.3f}",
                        f"{snap.cpu_percent:.2f}",
                        f"{snap.container_cpu_percent:.2f}",
                        f"{snap.gpu_percent:.2f}",
                        f"{snap.gpu_decoder_percent:.2f}",
                        f"{snap.gpu_encoder_percent:.2f}",
                        f"{snap.gpu_mem_used_mb:.0f}",
                        f"{snap.gpu_mem_total_mb:.0f}",
                        f"{snap.gpu_temp_c:.0f}",
                        f"{snap.gpu_power_w:.2f}",
                    ]
                )
                handle.flush()
                self.stop_event.wait(self.interval_sec)


class CameraReader(threading.Thread):
    def __init__(self, name: str, uri: str, state: CameraState, stop_event: threading.Event):
        super().__init__(daemon=True)
        self.name = name
        self.uri = uri
        self.state = state
        self.stop_event = stop_event

    def run(self):
        while not self.stop_event.is_set():
            cap = cv2.VideoCapture(self.uri, cv2.CAP_FFMPEG)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 2)
            if not cap.isOpened():
                self.state.connected = False
                time.sleep(2)
                continue

            self.state.connected = True
            while not self.stop_event.is_set():
                ok, frame = cap.read()
                if not ok or frame is None:
                    self.state.connected = False
                    break
                self.state.frame = frame
                self.state.last_frame_at = time.time()
                time.sleep(0.01)

            cap.release()
            time.sleep(1)


class EventReader(threading.Thread):
    def __init__(self, proc: subprocess.Popen, event_queue: queue.Queue, log_path: Path):
        super().__init__(daemon=True)
        self.proc = proc
        self.event_queue = event_queue
        self.log_path = log_path

    def run(self):
        with self.log_path.open("a", encoding="utf-8") as log:
            for line in self.proc.stdout:
                log.write(line)
                log.flush()
                self.event_queue.put((time.time(), line.rstrip()))


class Av1Transcoder:
    def __init__(self, event_queue: queue.Queue, log_path: Path):
        self.event_queue = event_queue
        self.log_path = log_path
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="av1-nvenc")
        self.log_lock = threading.Lock()

    @staticmethod
    def host_path(container_path: str) -> Path:
        prefix = "/workspace/youmart/"
        return (
            PROJECT_DIR / container_path[len(prefix) :]
            if container_path.startswith(prefix)
            else Path(container_path)
        )

    def emit(self, line: str):
        with self.log_lock:
            with self.log_path.open("a", encoding="utf-8") as log:
                log.write(line + "\n")
        self.event_queue.put((time.time(), line))

    @staticmethod
    def probe(path: Path) -> tuple[str, float, int, int]:
        metadata = json.loads(
            subprocess.check_output(
                [
                    "ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=codec_name:format=duration,size",
                    "-of", "json", str(path),
                ],
                text=True,
            )
        )
        codec = metadata["streams"][0]["codec_name"]
        duration = float(metadata["format"]["duration"])
        size = int(metadata["format"]["size"])
        packet_flags = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_packets", "-show_entries", "packet=flags",
                "-of", "csv=p=0", str(path),
            ],
            text=True,
        )
        keyframes = sum("K" in flags for flags in packet_flags.splitlines())
        return codec, duration, size, keyframes

    def submit(self, camera: str, container_path: str, expected_duration_ms: int):
        input_path = self.host_path(container_path)
        self.executor.submit(self.transcode, camera, input_path, expected_duration_ms)
        self.emit(f"AV1_QUEUED camera={camera} input={input_path} workers=2 backend=ffmpeg_nvenc")

    def transcode(self, camera: str, input_path: Path, expected_duration_ms: int):
        output_path = input_path.with_name(f"{input_path.stem}_av1.mp4")
        temporary_path = input_path.with_name(f"{input_path.stem}_av1.part.mp4")
        temporary_path.unlink(missing_ok=True)
        started_at = time.monotonic()
        self.emit(
            f"AV1_TRANSCODE_START camera={camera} input={input_path} "
            f"temporary={temporary_path} bitrate=1000000 maxbitrate=2000000 "
            "keyframe_interval_sec=2 backend=ffmpeg_nvenc"
        )
        command = [
            "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "warning",
            "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
            "-i", str(input_path), "-map", "0:v:0", "-an",
            "-c:v", "av1_nvenc", "-preset", "p1", "-tune", "hq",
            "-b:v", "1000k", "-maxrate", "2000k", "-bufsize", "4000k",
            "-g", "30", "-forced-idr", "1", "-r", "15", "-fps_mode", "cfr",
            "-movflags", "+faststart", str(temporary_path),
        ]
        try:
            failure_detail = ""
            encode_attempts = 0
            nvenc_waits = 0
            max_nvenc_waits = 20
            while encode_attempts < 3:
                completed = subprocess.run(command, text=True, capture_output=True)
                if completed.returncode == 0:
                    break
                failure_detail = (completed.stderr or completed.stdout or "sem detalhes")[-800:]
                temporary_path.unlink(missing_ok=True)
                if "incompatible client key" in failure_detail and nvenc_waits < max_nvenc_waits:
                    nvenc_waits += 1
                    self.emit(
                        f"AV1_NVENC_BUSY camera={camera} wait={nvenc_waits}/{max_nvenc_waits} "
                        f"retrying_in=30s"
                    )
                    time.sleep(30)
                    continue
                encode_attempts += 1
                if encode_attempts < 3:
                    self.emit(
                        f"AV1_TRANSCODE_RETRY camera={camera} attempt={encode_attempts + 1}/3 "
                        f"returncode={completed.returncode} error={failure_detail.replace(chr(10), ' ')}"
                    )
                    time.sleep(2)
            else:
                raise RuntimeError(
                    f"ffmpeg falhou apos {encode_attempts} tentativas: {failure_detail}"
                )
            codec, duration, size, keyframes = self.probe(temporary_path)
            minimum_duration = expected_duration_ms / 1000 * 0.90
            minimum_keyframes = max(1, int(duration // 4))
            if codec != "av1":
                raise RuntimeError(f"codec inesperado: {codec}")
            if duration < minimum_duration:
                raise RuntimeError(
                    f"duracao curta: {duration:.3f}s < {minimum_duration:.3f}s"
                )
            if keyframes < minimum_keyframes:
                raise RuntimeError(
                    f"poucos keyframes: {keyframes} < {minimum_keyframes}"
                )
            os.replace(temporary_path, output_path)
            elapsed = time.monotonic() - started_at
            self.emit(
                f"AV1_TRANSCODE_DONE camera={camera} input_bytes={input_path.stat().st_size} "
                f"output_bytes={size} duration_ms={int(duration * 1000)} "
                f"expected_duration_ms={expected_duration_ms} keyframes={keyframes} "
                f"elapsed_sec={elapsed:.3f} file={output_path} original_preserved=1"
            )
        except Exception as exc:
            temporary_path.unlink(missing_ok=True)
            detail = str(exc).replace("\n", " ")[-500:]
            self.emit(
                f"AV1_TRANSCODE_FAILED camera={camera} input={input_path} "
                f"error={detail} original_preserved=1"
            )

    def shutdown(self):
        self.executor.shutdown(wait=True)


def docker_cmd(shell_cmd: str, name: str | None = None) -> list[str]:
    cmd = [
        "docker",
        "run",
        "--rm",
        "--entrypoint",
        "/bin/bash",
        "--gpus",
        "all",
        "--network=host",
        "-e",
        "NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics",
        "-v",
        f"{PROJECT_DIR}:/workspace/youmart",
    ]
    if name:
        cmd[2:2] = ["--name", name]
    return cmd + [IMAGE, "-lc", shell_cmd]


def build_deepstream_bits():
    subprocess.run(
        docker_cmd(
            "cd /workspace/youmart/teste_nvdec/motion_gate_plugin && "
            "chmod +x build_motion_gate.sh triton_dynamic/build_dynamic_triton.sh && "
            "./build_motion_gate.sh && "
            "./triton_dynamic/build_dynamic_triton.sh"
        ),
        check=True,
        text=True,
    )


def start_deepstream(
    duration_sec: int,
    motion_threshold: float,
    person_threshold: float,
    legacy_nvinfer: bool,
) -> subprocess.Popen:
    subprocess.run(["docker", "rm", "-f", CONTAINER], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    prefix = (
        "cd /workspace/youmart/teste_nvdec/motion_gate_plugin && "
        "export GST_PLUGIN_PATH=/workspace/youmart/teste_nvdec/motion_gate_plugin:${GST_PLUGIN_PATH:-} && "
    )
    if legacy_nvinfer:
        runner = (
            f"./run_motion_person_3cams {duration_sec} {motion_threshold} "
            f"{person_threshold} 1280 720 '{YOLO_CONFIG}' 0"
        )
    else:
        if not TRITON_ENGINE.exists():
            raise FileNotFoundError(f"Engine Triton ausente: {TRITON_ENGINE}")
        runner = (
            f"./triton_dynamic/run_dynamic_triton_3cams {duration_sec} "
            f"{motion_threshold} {person_threshold} '{TRITON_CONFIG}' "
            f"'{RUNTIME_CAMERAS_CONTAINER}'"
        )
    shell = prefix + runner
    return subprocess.Popen(
        docker_cmd(shell, name=CONTAINER),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )


def handle_event(states: dict[str, CameraState], line: str, hold_sec: float, analyze_sec: float):
    now = time.time()
    runtime_error = RTSP_RUNTIME_RE.search(line)
    if runtime_error:
        source_id = int(runtime_error.group("source"))
        if 0 <= source_id < len(states):
            name = list(states.keys())[source_id]
            state = states.get(name)
            if state:
                state.status = "offline"
                state.connected = False
                state.recording = False
                state.last_event = "RTSP caiu durante o stream"
        return

    precheck = RTSP_PRECHECK_RE.search(line)
    if precheck:
        state = states.get(precheck.group("camera"))
        if state:
            if precheck.group("status") == "OK":
                state.status = "aguardando"
                state.connected = True
                state.last_event = "RTSP online | aguardando movimento"
            else:
                state.status = "offline"
                state.connected = False
                reason = precheck.group("reason") or "sem resposta RTSP"
                state.last_event = f"offline antes da GPU | {reason}"
        return

    motion = MOTION_RE.search(line)
    if motion:
        name = motion.group("camera")
        state = states.get(name)
        if state and state.status != "offline":
            state.motion_count += 1
            state.last_motion_at = now
            state.last_score = float(motion.group("score"))
            state.analyze_until = now + analyze_sec
            if now - state.last_person_at > hold_sec:
                state.status = "analisando"
                state.last_event = f"movimento suspeito | score={state.last_score:.2f}"
        return

    person = PERSON_RE.search(line)
    if person:
        name = person.group("camera")
        state = states.get(name)
        if state and state.status != "offline":
            state.person_count += 1
            state.last_person_at = now
            state.last_confidence = float(person.group("conf"))
            state.status = "pessoa"
            state.last_event = (
                f"pessoa detectada | pessoas={person.group('persons')} "
                f"conf={state.last_confidence:.2f}"
            )
        return

    record_start = RECORD_START_RE.search(line)
    if record_start:
        state = states.get(record_start.group("camera"))
        if state and state.status != "offline":
            state.recording = True
            state.record_remaining_sec = int(round(hold_sec))
            state.status = "pessoa"
            file_match = re.search(r"file=(\S+)", record_start.group("tail"))
            state.last_event = (
                f"gravando H.264 -> {Path(file_match.group(1)).name}"
                if file_match
                else "gravando com pre-buffer H.264; AV1 apos encerrar"
            )
        return

    record_stop = RECORD_STOP_RE.search(line)
    if record_stop:
        state = states.get(record_stop.group("camera"))
        if state and state.status != "offline":
            state.recording = False
            state.status = "aguardando"
            state.last_event = (
                f"gravacao encerrada ({record_stop.group('reason')}) | convertendo para AV1"
            )
        return

    av1_done = AV1_DONE_RE.search(line)
    if av1_done:
        state = states.get(av1_done.group("camera"))
        if state and state.status != "offline":
            size_mb = int(av1_done.group("bytes")) / (1024 * 1024)
            state.last_event = f"AV1 validado ({size_mb:.1f} MB) | aguardando movimento"
        return

    av1_failed = AV1_FAILED_RE.search(line)
    if av1_failed:
        state = states.get(av1_failed.group("camera"))
        if state and state.status != "offline":
            state.last_event = "falha no AV1; original H.264 preservado"
        return

    record_status = RECORD_STATUS_RE.search(line)
    if record_status:
        state = states.get(record_status.group("camera"))
        if state:
            state.record_remaining_sec = int(record_status.group("remaining"))
        return

    yolo_frame = YOLO_FRAME_RE.search(line)
    if yolo_frame:
        state = states.get(yolo_frame.group("camera"))
        if state:
            state.yolo_frame_number = int(yolo_frame.group("frame"))
            state.yolo_frame_at = now
            state.yolo_source_size = (
                int(yolo_frame.group("width")),
                int(yolo_frame.group("height")),
            )
            state.yolo_boxes = []
        return

    yolo_track = YOLO_TRACK_RE.search(line)
    if yolo_track:
        state = states.get(yolo_track.group("camera"))
        if state and state.yolo_frame_number == int(yolo_track.group("frame")):
            state.yolo_boxes.append(
                (
                    float(yolo_track.group("left")),
                    float(yolo_track.group("top")),
                    float(yolo_track.group("width")),
                    float(yolo_track.group("height")),
                    float(yolo_track.group("conf")),
                )
            )
        return

    yolo_snapshot = YOLO_SNAPSHOT_RE.search(line)
    if yolo_snapshot:
        state = states.get(yolo_snapshot.group("camera"))
        frame_number = int(yolo_snapshot.group("frame"))
        if state and state.yolo_frame_number == frame_number:
            container_path = yolo_snapshot.group("file")
            prefix = "/workspace/youmart/"
            image_path = (
                PROJECT_DIR / container_path[len(prefix):]
                if container_path.startswith(prefix)
                else Path(container_path)
            )
            state.audit_files.append(image_path)
            while len(state.audit_files) > AUDIT_MAX_FRAMES_PER_CAMERA:
                old_file = state.audit_files.popleft()
                old_file.unlink(missing_ok=True)
            boxes = ";".join(
                f"{left:.2f}:{top:.2f}:{width:.2f}:{height:.2f}:{confidence:.4f}"
                for left, top, width, height, confidence in state.yolo_boxes
            )
            with AUDIT_INDEX.open("a", encoding="utf-8") as audit:
                audit.write(
                    f"{time.time():.3f},{state.name},{frame_number},"
                    f"{image_path.name},{len(state.yolo_boxes)},\"{boxes}\"\n"
                )


def refresh_status(states: dict[str, CameraState], hold_sec: float):
    now = time.time()
    for state in states.values():
        if state.status in ("offline", "precheck"):
            continue
        if state.status == "pessoa":
            if now - state.last_person_at > hold_sec:
                state.status = "aguardando"
                state.last_event = "30s sem pessoa | aguardando movimento"
        elif state.status == "analisando":
            if now > state.analyze_until:
                state.status = "aguardando"
                state.last_event = "sem pessoa confirmada | aguardando movimento"


def status_style(state: CameraState, hold_sec: float) -> tuple[str, tuple[int, int, int], str]:
    now = time.time()
    if state.status == "pessoa":
        remaining = (
            state.record_remaining_sec
            if state.recording
            else max(0, int(round(hold_sec - (now - state.last_person_at))))
        )
        return (
            f"PESSOA DETECTADA (GRAVANDO) - {remaining}s"
            if state.recording
            else f"PESSOA CONFIRMADA - {remaining}s",
            (30, 30, 210),
            state.last_event,
        )
    if state.status == "analisando":
        return ("IDENTIFICANDO PESSOA...", (0, 185, 230), state.last_event)
    return ("AGUARDANDO MOVIMENTO", (75, 75, 75), state.last_event)


def fit_frame(frame: np.ndarray | None, width: int, height: int, name: str) -> np.ndarray:
    if frame is None:
        panel = np.zeros((height, width, 3), dtype=np.uint8)
        cv2.putText(panel, "sem imagem", (32, height // 2), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (180, 180, 180), 2)
        cv2.putText(panel, name, (32, 45), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
        return panel

    h, w = frame.shape[:2]
    scale = min(width / w, height / h)
    resized = cv2.resize(frame, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    panel = np.zeros((height, width, 3), dtype=np.uint8)
    y = (height - resized.shape[0]) // 2
    x = (width - resized.shape[1]) // 2
    panel[y : y + resized.shape[0], x : x + resized.shape[1]] = resized
    return panel


def draw_panel(
    state: CameraState,
    width: int,
    height: int,
    hold_sec: float,
) -> np.ndarray:
    panel = np.full((height, width, 3), (24, 24, 24), dtype=np.uint8)
    title_h = 42
    status_h = 92

    cv2.rectangle(panel, (0, 0), (width, title_h), (0, 0, 0), -1)
    cv2.putText(panel, state.name, (14, 29), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    if state.yolo_frame_number >= 0:
        cv2.putText(
            panel,
            f"YOLO FRAME {state.yolo_frame_number}",
            (width - 205, 29),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.48,
            (0, 220, 255),
            2,
        )

    label, color, detail = status_style(state, hold_sec)
    cv2.rectangle(panel, (0, title_h), (width, height), color, -1)
    cv2.putText(panel, label, (14, height // 2), cv2.FONT_HERSHEY_SIMPLEX, 0.70, (255, 255, 255), 2)
    cv2.putText(panel, detail[:72], (14, height // 2 + 38), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1)

    counters = f"motion={state.motion_count}  pessoa={state.person_count}"
    cv2.putText(panel, counters, (14, height - 20), cv2.FONT_HERSHEY_SIMPLEX, 0.50, (255, 255, 255), 2)

    return panel


def compose_grid(states: dict[str, CameraState], columns: int, panel_w: int, panel_h: int,
                 hold_sec: float) -> np.ndarray:
    panels = [draw_panel(states[name], panel_w, panel_h, hold_sec) for name, _ in CAMERAS]
    rows = (len(panels) + columns - 1) // columns
    blank = np.zeros((panel_h, panel_w, 3), dtype=np.uint8)
    while len(panels) < rows * columns:
        panels.append(blank.copy())

    row_imgs = []
    for row in range(rows):
        row_imgs.append(np.hstack(panels[row * columns : (row + 1) * columns]))
    return np.vstack(row_imgs)


def bgr_to_photoimage(frame: np.ndarray) -> tk.PhotoImage:
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    h, w = rgb.shape[:2]
    header = f"P6\n{w} {h}\n255\n".encode("ascii")
    return tk.PhotoImage(data=header + rgb.tobytes(), format="PPM")


def compact_status(state: CameraState, hold_sec: float) -> str:
    now = time.time()
    if state.status == "offline":
        return "offline"
    if state.status == "precheck":
        return "pre-check RTSP"
    if state.status == "pessoa":
        remaining = (
            state.record_remaining_sec
            if state.recording
            else max(0, int(round(hold_sec - (now - state.last_person_at))))
        )
        return f"gravando {remaining}s" if state.recording else f"pessoa {remaining}s"
    if state.status == "analisando":
        return "identificando pessoa"
    return "aguardando movimento"


def render_status_columns(
    states: dict[str, CameraState],
    cameras: list[tuple[str, str]],
    hold_sec: float,
    columns: int,
) -> str:
    columns = max(1, columns)
    rows = (len(cameras) + columns - 1) // columns
    lines: list[str] = []
    column_width = 42
    for row in range(rows):
        pieces: list[str] = []
        for col in range(columns):
            idx = col * rows + row
            if idx >= len(cameras):
                continue
            name, _ = cameras[idx]
            state = states[name]
            text = f"{name} - {compact_status(state, hold_sec)}"
            pieces.append(text[: column_width - 1].ljust(column_width))
        lines.append("".join(pieces).rstrip())
    return "\n".join(lines)


def status_tag(state: CameraState) -> str:
    if state.status == "offline":
        return "offline"
    if state.status == "pessoa" or state.recording:
        return "recording"
    if state.status == "analisando":
        return "analyzing"
    return "waiting"


def render_status_text(
    widget: tk.Text,
    states: dict[str, CameraState],
    cameras: list[tuple[str, str]],
    hold_sec: float,
    columns: int,
) -> None:
    columns = max(1, columns)
    rows = (len(cameras) + columns - 1) // columns
    column_width = 42
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    for row in range(rows):
        for col in range(columns):
            idx = col * rows + row
            if idx >= len(cameras):
                continue
            name, _ = cameras[idx]
            state = states[name]
            text = f"{name} - {compact_status(state, hold_sec)}"
            text = text[: column_width - 1].ljust(column_width)
            widget.insert("end", text, status_tag(state))
        widget.insert("end", "\n")
    widget.configure(state="disabled")


def status_counts(states: dict[str, CameraState], resource: ResourceSnapshot | None = None) -> str:
    values = list(states.values())
    offline = sum(1 for state in values if state.status == "offline")
    recording = sum(1 for state in values if state.recording)
    analyzing = sum(1 for state in values if state.status == "analisando")
    waiting = sum(1 for state in values if state.status == "aguardando")
    precheck = sum(1 for state in values if state.status == "precheck")
    base = (
        f"total={len(values)}  gravando={recording}  analisando={analyzing}  "
        f"aguardando={waiting}  offline={offline}  precheck={precheck}"
    )
    if not resource:
        return base
    gpu = "GPU=n/d" if resource.gpu_percent < 0 else f"GPU={resource.gpu_percent:.0f}%"
    dec = "DEC=n/d" if resource.gpu_decoder_percent < 0 else f"DEC={resource.gpu_decoder_percent:.0f}%"
    enc = "ENC=n/d" if resource.gpu_encoder_percent < 0 else f"ENC={resource.gpu_encoder_percent:.0f}%"
    temp = "TEMP=n/d" if resource.gpu_temp_c < 0 else f"TEMP={resource.gpu_temp_c:.0f}C"
    container = (
        "container=n/d"
        if resource.container_cpu_percent < 0
        else f"container={resource.container_cpu_percent:.0f}%"
    )
    return f"{base}  |  CPU={resource.cpu_percent:.0f}% {container} {gpu} {dec} {enc} {temp}"


def write_pid(pid_path: Path):
    pid_path.write_text(str(os.getpid()), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Janela de monitoramento motion -> YOLO para cameras RTMP")
    parser.add_argument("--duration-sec", type=int, default=24 * 60 * 60)
    parser.add_argument("--hold-sec", type=float, default=30.0)
    parser.add_argument("--analyze-sec", type=float, default=2.5)
    parser.add_argument("--motion-threshold", type=float, default=5.0)
    parser.add_argument("--person-threshold", type=float, default=0.50)
    parser.add_argument("--columns", type=int, default=3)
    parser.add_argument("--panel-width", type=int, default=480)
    parser.add_argument("--panel-height", type=int, default=330)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument(
        "--legacy-nvinfer",
        action="store_true",
        help="Usa o runner nvinfer anterior em vez do Triton dinamico",
    )
    args = parser.parse_args()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    cameras = load_rtmp_cameras()
    write_runtime_cameras(cameras)
    if not AUDIT_INDEX.exists():
        AUDIT_INDEX.write_text(
            "timestamp,camera,frame,file,box_count,boxes\n", encoding="utf-8"
        )
    log_path = LOG_DIR / "monitor_window_3cams_events.log"
    perf_csv_path = LOG_DIR / "monitor_window_perf_samples.csv"
    perf_stage_path = LOG_DIR / "monitor_window_perf_stages.log"
    pid_path = LOG_DIR / "monitor_window_3cams.pid"
    write_pid(pid_path)

    stop_event = threading.Event()
    states = {name: CameraState(name=name) for name, _ in cameras}
    for name, _ in cameras:
        existing = sorted(AUDIT_DIR.glob(f"{name}_*.jpg"), key=lambda path: path.stat().st_mtime)
        states[name].audit_files.extend(existing[-AUDIT_MAX_FRAMES_PER_CAMERA:])
        for old_file in existing[:-AUDIT_MAX_FRAMES_PER_CAMERA]:
            old_file.unlink(missing_ok=True)
    event_queue: queue.Queue = queue.Queue()
    transcoder = Av1Transcoder(event_queue, log_path)
    resource_monitor = ResourceMonitor(stop_event, perf_csv_path, interval_sec=1.0)
    perf_tracker = PerfTracker(perf_stage_path)

    def stop_handler(signum, frame):
        del signum, frame
        stop_event.set()

    signal.signal(signal.SIGINT, stop_handler)
    signal.signal(signal.SIGTERM, stop_handler)

    build_deepstream_bits()
    proc = start_deepstream(
        args.duration_sec,
        args.motion_threshold,
        args.person_threshold,
        args.legacy_nvinfer,
    )
    EventReader(proc, event_queue, log_path).start()
    resource_monitor.start()

    if not args.headless:
        root = tk.Tk()
        root.title("Youmart - Motion / YOLO - RTMP")
        header_var = tk.StringVar(value="iniciando...")
        text_var = tk.StringVar(value="")
        header = tk.Label(
            root,
            textvariable=header_var,
            bg="#151515",
            fg="#f2f2f2",
            anchor="w",
            font=("DejaVu Sans Mono", 10, "bold"),
            padx=8,
            pady=4,
        )
        header.pack(fill="x")
        status_text = tk.Text(
            root,
            bg="#050505",
            fg="#f2f2f2",
            font=("DejaVu Sans Mono", 8),
            padx=8,
            pady=6,
            bd=0,
            highlightthickness=0,
            wrap="none",
            state="disabled",
        )
        status_text.tag_configure("recording", foreground="#ff2b2b")
        status_text.tag_configure("analyzing", foreground="#ffd400")
        status_text.tag_configure("waiting", foreground="#b8b8b8")
        status_text.tag_configure("offline", foreground="#9fdcff")
        status_text.pack(fill="both", expand=True)

        def close_window():
            stop_event.set()

        root.protocol("WM_DELETE_WINDOW", close_window)

    else:
        root = None
        header_var = None
        text_var = None
        status_text = None

    try:
        last_perf_summary_at = 0.0
        while not stop_event.is_set():
            while True:
                try:
                    _, line = event_queue.get_nowait()
                except queue.Empty:
                    break
                perf_tracker.note_line(line)
                record_done = RECORD_DONE_RE.search(line)
                if record_done:
                    transcoder.submit(
                        record_done.group("camera"),
                        record_done.group("file"),
                        int(record_done.group("duration")),
                    )
                handle_event(states, line, args.hold_sec, args.analyze_sec)

            refresh_status(states, args.hold_sec)
            now = time.time()
            resource = resource_monitor.current()
            if now - last_perf_summary_at >= 5.0:
                perf_tracker.emit_summary(resource)
                last_perf_summary_at = now

            if proc.poll() is not None:
                stop_event.set()
                break

            if not args.headless:
                header_var.set(status_counts(states, resource))
                render_status_text(
                    status_text, states, cameras, args.hold_sec, args.columns
                )
                try:
                    root.update_idletasks()
                    root.update()
                except tk.TclError:
                    stop_event.set()
                    break
                time.sleep(0.03)
            else:
                time.sleep(0.2)
    finally:
        stop_event.set()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        transcoder.shutdown()
        subprocess.run(["docker", "rm", "-f", CONTAINER], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not args.headless:
            try:
                root.destroy()
            except tk.TclError:
                pass
        log_path.open("a", encoding="utf-8").write(f"\nMONITOR_EXIT returncode={proc.poll()}\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
