#!/usr/bin/env python3
"""Local MAVLink + RTSP dashboard with no web-framework dependency."""

from __future__ import annotations

import argparse
import json
import logging
import math
import mimetypes
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse, urlunparse


ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
LOG = logging.getLogger("mavdeck")


def clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def public_url(value: str | None) -> str | None:
    """Return a URL safe to expose in the dashboard (without credentials)."""
    if not value:
        return None
    parsed = urlparse(value)
    if not parsed.scheme:
        return value
    hostname = parsed.hostname or ""
    if parsed.port:
        hostname = f"{hostname}:{parsed.port}"
    return urlunparse((parsed.scheme, hostname, parsed.path, "", "", ""))


class TelemetryState:
    """Thread-safe, browser-ready MAVLink state."""

    def __init__(self, motor_channels: list[int]) -> None:
        self._condition = threading.Condition()
        self._version = 0
        self._started_at = time.time()
        self._last_packet_mono: float | None = None
        self._last_attitude_at: float | None = None
        self._last_motors_at: float | None = None
        self._link_status = "starting"
        self._link_note = "Menyiapkan penerima UDP"
        self._attitude = {
            "roll": 0.0,
            "pitch": 0.0,
            "yaw": 0.0,
            "roll_rate": 0.0,
            "pitch_rate": 0.0,
            "yaw_rate": 0.0,
        }
        self._motor_channels = motor_channels
        self._servo_values: dict[int, int] = {}
        self._motor_source = "SERVO_OUTPUT_RAW"

    def _changed(self) -> None:
        self._version += 1
        self._condition.notify_all()

    def set_link(self, status: str, note: str) -> None:
        with self._condition:
            if (status, note) != (self._link_status, self._link_note):
                self._link_status = status
                self._link_note = note
                self._changed()

    def mark_packet(self) -> None:
        with self._condition:
            self._last_packet_mono = time.monotonic()

    def update_attitude(
        self,
        roll: float,
        pitch: float,
        yaw: float,
        roll_rate: float = 0.0,
        pitch_rate: float = 0.0,
        yaw_rate: float = 0.0,
    ) -> None:
        with self._condition:
            self._attitude = {
                "roll": round(math.degrees(roll), 2),
                "pitch": round(math.degrees(pitch), 2),
                "yaw": round(math.degrees(yaw) % 360, 2),
                "roll_rate": round(math.degrees(roll_rate), 2),
                "pitch_rate": round(math.degrees(pitch_rate), 2),
                "yaw_rate": round(math.degrees(yaw_rate), 2),
            }
            self._last_attitude_at = time.time()
            self._changed()

    def update_servos(self, values: dict[int, int]) -> None:
        with self._condition:
            self._servo_values.update(values)
            self._motor_source = "SERVO_OUTPUT_RAW"
            self._last_motors_at = time.time()
            self._changed()

    def update_actuators(self, values: list[float]) -> None:
        """Fallback for autopilots publishing normalized actuator outputs."""
        with self._condition:
            self._servo_values = {
                channel: int(round(clamp(values[channel - 1], 0.0, 1.0) * 1000 + 1000))
                for channel in self._motor_channels
                if channel <= len(values)
            }
            self._motor_source = "ACTUATOR_OUTPUT_STATUS"
            self._last_motors_at = time.time()
            self._changed()

    def wait_for_change(self, version: int, timeout: float) -> None:
        with self._condition:
            if self._version == version:
                self._condition.wait(timeout)

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            packet_age = (
                None
                if self._last_packet_mono is None
                else round(time.monotonic() - self._last_packet_mono, 2)
            )
            status = self._link_status
            note = self._link_note
            if self._last_packet_mono is not None:
                if packet_age is not None and packet_age <= 2.5:
                    if status != "simulated":
                        status = "live"
                        note = "Data MAVLink diterima"
                elif status not in {"error", "stopped", "simulated"}:
                    status = "stale"
                    note = "Tidak ada paket baru"

            motors = []
            for channel in self._motor_channels:
                value = self._servo_values.get(channel, 0)
                percent = clamp((value - 1000) / 10, 0, 100) if value else 0
                motors.append(
                    {
                        "channel": channel,
                        "value": value,
                        "unit": "µs",
                        "percent": round(percent, 1),
                    }
                )

            return {
                "version": self._version,
                "timestamp": round(time.time() * 1000),
                "uptime": round(time.time() - self._started_at),
                "link": {"status": status, "note": note, "packet_age": packet_age},
                "attitude": dict(self._attitude),
                "motors": motors,
                "motor_source": self._motor_source,
                "updated": {
                    "attitude": self._last_attitude_at,
                    "motors": self._last_motors_at,
                },
            }


class MavlinkWorker(threading.Thread):
    def __init__(self, state: TelemetryState, connection_string: str) -> None:
        super().__init__(name="mavlink", daemon=True)
        self.state = state
        self.connection_string = connection_string
        self.stop_event = threading.Event()
        self.connection: Any = None

    def stop(self) -> None:
        self.stop_event.set()
        if self.connection is not None:
            try:
                self.connection.close()
            except Exception:
                pass

    def run(self) -> None:
        try:
            from pymavlink import mavutil
        except ImportError:
            self.state.set_link("error", "pymavlink belum terpasang")
            LOG.error("pymavlink is not installed; run: pip install -r requirements.txt")
            return

        while not self.stop_event.is_set():
            try:
                self.state.set_link("listening", f"Menunggu di {self.connection_string}")
                self.connection = mavutil.mavlink_connection(
                    self.connection_string,
                    autoreconnect=True,
                    robust_parsing=True,
                )
                while not self.stop_event.is_set():
                    message = self.connection.recv_match(blocking=True, timeout=1)
                    if message is None:
                        continue
                    self._handle_message(message)
            except Exception as exc:
                if self.stop_event.is_set():
                    break
                LOG.warning("MAVLink receiver error: %s", exc)
                self.state.set_link("error", f"UDP error: {exc}")
                self.stop_event.wait(2)
            finally:
                if self.connection is not None:
                    try:
                        self.connection.close()
                    except Exception:
                        pass
                    self.connection = None
        self.state.set_link("stopped", "Penerima MAVLink berhenti")

    def _handle_message(self, message: Any) -> None:
        message_type = message.get_type()
        if message_type == "BAD_DATA":
            return
        self.state.mark_packet()

        if message_type == "ATTITUDE":
            self.state.update_attitude(
                float(message.roll),
                float(message.pitch),
                float(message.yaw),
                float(getattr(message, "rollspeed", 0.0)),
                float(getattr(message, "pitchspeed", 0.0)),
                float(getattr(message, "yawspeed", 0.0)),
            )
            return

        if message_type == "SERVO_OUTPUT_RAW":
            port = int(getattr(message, "port", 0) or 0)
            values: dict[int, int] = {}
            for index in range(1, 17):
                raw = getattr(message, f"servo{index}_raw", None)
                if raw is None:
                    continue
                channel = index + (port * 8 if port and index <= 8 else 0)
                values[channel] = int(raw)
            if values:
                self.state.update_servos(values)
            return

        if message_type == "ACTUATOR_OUTPUT_STATUS":
            outputs = list(getattr(message, "actuator", []) or [])
            if outputs:
                self.state.update_actuators([float(value) for value in outputs])


class SimulatorWorker(threading.Thread):
    def __init__(self, state: TelemetryState) -> None:
        super().__init__(name="simulator", daemon=True)
        self.state = state
        self.stop_event = threading.Event()

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        started = time.monotonic()
        self.state.set_link("simulated", "Mode simulasi aktif")
        while not self.stop_event.is_set():
            elapsed = time.monotonic() - started
            roll = math.radians(math.sin(elapsed * 0.75) * 18)
            pitch = math.radians(math.sin(elapsed * 0.48) * 9)
            yaw = math.radians((elapsed * 12) % 360)
            self.state.mark_packet()
            self.state.update_attitude(roll, pitch, yaw)
            base = 1280 + math.sin(elapsed * 0.8) * 120
            self.state.update_servos(
                {
                    channel: int(base + math.sin(elapsed * 1.4 + i * 1.2) * 95)
                    for i, channel in enumerate(self.state._motor_channels)
                }
            )
            self.stop_event.wait(0.1)


class RtspBridge(threading.Thread):
    """Decode RTSP with FFmpeg and publish the latest frame as local MJPEG."""

    def __init__(
        self,
        url: str | None,
        transport: str = "tcp",
        fps: int = 12,
        width: int = 1280,
    ) -> None:
        super().__init__(name="rtsp", daemon=True)
        self.url = url
        self.transport = transport
        self.fps = fps
        self.width = width
        self.stop_event = threading.Event()
        self._condition = threading.Condition()
        self._frame: bytes | None = None
        self._sequence = 0
        self._status = "off" if not url else "starting"
        self._note = "RTSP_URL belum diatur" if not url else "Menyiapkan FFmpeg"
        self._last_frame_mono: float | None = None
        self._process: subprocess.Popen[bytes] | None = None

    def stop(self) -> None:
        self.stop_event.set()
        process = self._process
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
        with self._condition:
            self._condition.notify_all()

    def status(self) -> dict[str, Any]:
        with self._condition:
            frame_age = (
                None
                if self._last_frame_mono is None
                else round(time.monotonic() - self._last_frame_mono, 2)
            )
            status = self._status
            note = self._note
            if status == "live" and frame_age is not None and frame_age > 3:
                status = "stale"
                note = "Frame RTSP terhenti"
            return {
                "status": status,
                "note": note,
                "frame_age": frame_age,
                "sequence": self._sequence,
            }

    def wait_for_frame(self, sequence: int, timeout: float = 5) -> tuple[int, bytes | None]:
        with self._condition:
            if self._sequence == sequence and not self.stop_event.is_set():
                self._condition.wait(timeout)
            return self._sequence, self._frame

    def run(self) -> None:
        if not self.url:
            return
        if not shutil.which("ffmpeg"):
            self._set_status("error", "FFmpeg tidak ditemukan")
            return

        while not self.stop_event.is_set():
            command = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-rtsp_transport",
                self.transport,
                "-i",
                self.url,
                "-an",
                "-vf",
                f"fps={self.fps},scale={self.width}:-2:force_original_aspect_ratio=decrease",
                "-q:v",
                "5",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "pipe:1",
            ]
            try:
                self._set_status("connecting", "Menghubungkan ke kamera")
                self._process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                )
                assert self._process.stdout is not None
                self._read_frames(self._process.stdout)
                return_code = self._process.poll()
                if not self.stop_event.is_set():
                    self._set_status("error", f"FFmpeg berhenti (kode {return_code})")
            except Exception as exc:
                if not self.stop_event.is_set():
                    LOG.warning("RTSP bridge error: %s", exc)
                    self._set_status("error", f"RTSP error: {exc}")
            finally:
                if self._process and self._process.poll() is None:
                    self._process.terminate()
                self._process = None
            self.stop_event.wait(3)

    def _read_frames(self, stream: Any) -> None:
        buffer = bytearray()
        while not self.stop_event.is_set():
            chunk = stream.read(65536)
            if not chunk:
                break
            buffer.extend(chunk)
            while True:
                start = buffer.find(b"\xff\xd8")
                if start < 0:
                    if len(buffer) > 2:
                        del buffer[:-2]
                    break
                end = buffer.find(b"\xff\xd9", start + 2)
                if end < 0:
                    if start:
                        del buffer[:start]
                    if len(buffer) > 12_000_000:
                        buffer.clear()
                    break
                frame = bytes(buffer[start : end + 2])
                del buffer[: end + 2]
                with self._condition:
                    self._frame = frame
                    self._sequence += 1
                    self._last_frame_mono = time.monotonic()
                    self._status = "live"
                    self._note = "Video RTSP aktif"
                    self._condition.notify_all()

    def _set_status(self, status: str, note: str) -> None:
        with self._condition:
            self._status = status
            self._note = note
            self._condition.notify_all()


@dataclass
class AppContext:
    telemetry: TelemetryState
    rtsp: RtspBridge
    mavlink_url: str
    rtsp_url: str | None
    simulated: bool

    def snapshot(self) -> dict[str, Any]:
        payload = self.telemetry.snapshot()
        payload["video"] = self.rtsp.status()
        return payload

    def config(self) -> dict[str, Any]:
        return {
            "mavlink": self.mavlink_url,
            "rtsp": public_url(self.rtsp_url),
            "simulated": self.simulated,
        }


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "MavDeck/1.0"
    protocol_version = "HTTP/1.1"
    app: AppContext

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.debug("HTTP %s - %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)
        if path == "/api/telemetry":
            self._send_json(self.app.snapshot())
        elif path == "/api/config":
            self._send_json(self.app.config())
        elif path == "/events":
            self._serve_events()
        elif path == "/stream.mjpg":
            self._serve_mjpeg()
        else:
            self._serve_static(path)

    def do_HEAD(self) -> None:  # noqa: N802
        path = unquote(urlparse(self.path).path)
        self._serve_static(path, head_only=True)

    def _send_json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_events(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        version = -1
        try:
            while True:
                payload = self.app.snapshot()
                version = int(payload["version"])
                body = json.dumps(payload, separators=(",", ":"))
                self.wfile.write(f"data: {body}\n\n".encode())
                self.wfile.flush()
                self.app.telemetry.wait_for_change(version, 0.5)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return

    def _serve_mjpeg(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        sequence = -1
        try:
            while True:
                next_sequence, frame = self.app.rtsp.wait_for_frame(sequence)
                if frame is None or next_sequence == sequence:
                    continue
                sequence = next_sequence
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n")
                self.wfile.write(f"Content-Length: {len(frame)}\r\n\r\n".encode())
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return

    def _serve_static(self, request_path: str, head_only: bool = False) -> None:
        relative = "index.html" if request_path == "/" else request_path.lstrip("/")
        candidate = (STATIC_DIR / relative).resolve()
        if STATIC_DIR not in candidate.parents and candidate != STATIC_DIR:
            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return
        if not candidate.is_file():
            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return
        mime = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        body = candidate.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{mime}; charset=utf-8" if mime.startswith("text/") else mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)


def parse_motor_channels(value: str) -> list[int]:
    try:
        channels = [int(part.strip()) for part in value.split(",") if part.strip()]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("channel motor harus berupa angka") from exc
    if not channels or len(channels) > 12 or any(channel < 1 or channel > 16 for channel in channels):
        raise argparse.ArgumentTypeError("gunakan 1-12 channel unik dalam rentang 1..16")
    if len(set(channels)) != len(channels):
        raise argparse.ArgumentTypeError("channel motor tidak boleh duplikat")
    return channels


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Dashboard lokal MAVLink UDP + RTSP")
    parser.add_argument("--host", default=os.getenv("WEB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("WEB_PORT", "8080")))
    parser.add_argument(
        "--mavlink",
        default=os.getenv("MAVLINK_URL", "udpin:0.0.0.0:14550"),
        help="connection string pymavlink",
    )
    parser.add_argument("--rtsp-url", default=os.getenv("RTSP_URL") or None)
    parser.add_argument(
        "--rtsp-transport",
        choices=("tcp", "udp"),
        default=os.getenv("RTSP_TRANSPORT", "tcp"),
    )
    parser.add_argument("--video-fps", type=int, default=int(os.getenv("VIDEO_FPS", "12")))
    parser.add_argument("--video-width", type=int, default=int(os.getenv("VIDEO_WIDTH", "1280")))
    parser.add_argument(
        "--motor-channels",
        type=parse_motor_channels,
        default=parse_motor_channels(os.getenv("MOTOR_CHANNELS", "1,2,3,4")),
    )
    parser.add_argument(
        "--simulate",
        action="store_true",
        default=os.getenv("SIMULATE", "").lower() in {"1", "true", "yes"},
        help="generate dummy attitude and motor values",
    )
    parser.add_argument("--debug", action="store_true")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    telemetry = TelemetryState(args.motor_channels)
    telemetry_worker: MavlinkWorker | SimulatorWorker
    if args.simulate:
        telemetry_worker = SimulatorWorker(telemetry)
    else:
        telemetry_worker = MavlinkWorker(telemetry, args.mavlink)

    rtsp = RtspBridge(args.rtsp_url, args.rtsp_transport, args.video_fps, args.video_width)
    app = AppContext(telemetry, rtsp, args.mavlink, args.rtsp_url, args.simulate)
    DashboardHandler.app = app
    httpd = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    httpd.daemon_threads = True

    shutdown_started = threading.Event()

    def shutdown(_signum: int, _frame: Any) -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        LOG.info("Stopping dashboard...")
        telemetry_worker.stop()
        rtsp.stop()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    telemetry_worker.start()
    rtsp.start()
    LOG.info("Dashboard: http://%s:%s", "localhost" if args.host == "0.0.0.0" else args.host, args.port)
    LOG.info("MAVLink: %s%s", args.mavlink, " (simulation)" if args.simulate else "")
    LOG.info("RTSP: %s", public_url(args.rtsp_url) or "not configured")
    try:
        httpd.serve_forever(poll_interval=0.25)
    finally:
        telemetry_worker.stop()
        rtsp.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
