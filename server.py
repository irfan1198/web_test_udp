#!/usr/bin/env python3
"""Local MAVLink + RTSP dashboard with no web-framework dependency."""

from __future__ import annotations

import argparse
import json
import logging
import math
import mimetypes
import os
import re
import shutil
import signal
import socket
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


class MediaMTXBridge(threading.Thread):
    """Run MediaMTX and optionally normalize RTSP video with FFmpeg."""

    def __init__(
        self,
        url: str | None,
        binary: str,
        config_path: Path,
        path_name: str = "camera",
        transport: str = "tcp",
        http_port: int = 8889,
        udp_port: int = 8189,
        additional_hosts: list[str] | None = None,
        public_url_value: str | None = None,
        mode: str = "passthrough",
        ffmpeg_binary: str = "ffmpeg",
        rtsp_publish_port: int = 8554,
        transcode_preset: str = "ultrafast",
        transcode_crf: int = 23,
        transcode_gop: int = 30,
    ) -> None:
        super().__init__(name="mediamtx", daemon=True)
        self.url = url
        self.binary = binary
        self.config_path = config_path
        self.path_name = path_name
        self.transport = transport
        self.http_port = http_port
        self.udp_port = udp_port
        self.additional_hosts = additional_hosts or []
        self.public_url_value = public_url_value
        self.mode = mode
        self.ffmpeg_binary = ffmpeg_binary
        self.rtsp_publish_port = rtsp_publish_port
        self.transcode_preset = transcode_preset
        self.transcode_crf = transcode_crf
        self.transcode_gop = transcode_gop
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._process: subprocess.Popen[Any] | None = None
        self._ffmpeg_process: subprocess.Popen[Any] | None = None
        self._status = "off" if not url else "starting"
        self._note = (
            "RTSP_URL belum diatur"
            if not url
            else f"Menyiapkan video {self.mode}"
        )

    def stop(self) -> None:
        self.stop_event.set()
        with self._lock:
            process = self._process
            ffmpeg_process = self._ffmpeg_process
        self._terminate_process(ffmpeg_process)
        self._terminate_process(process)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"status": self._status, "note": self._note}

    def browser_config(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.url),
            "source": public_url(self.url),
            "whep_url": self.public_url_value,
            "path": self.path_name,
            "port": self.http_port,
            "mode": self.mode,
            "gateway": self.status(),
        }

    def _environment(self, base: dict[str, str] | None = None) -> dict[str, str]:
        environment = dict(os.environ if base is None else base)
        path_key = re.sub(r"[^A-Za-z0-9]", "_", self.path_name).upper()
        environment[f"MTX_PATHS_{path_key}_SOURCE"] = (
            "publisher" if self.mode == "transcode" else self.url or "publisher"
        )
        environment[f"MTX_PATHS_{path_key}_RTSPTRANSPORT"] = self.transport
        environment["MTX_WEBRTCADDRESS"] = f":{self.http_port}"
        environment["MTX_WEBRTCLOCALUDPADDRESS"] = f":{self.udp_port}"
        environment["MTX_RTSP"] = "true" if self.mode == "transcode" else "false"
        if self.mode == "transcode":
            environment["MTX_RTSPADDRESS"] = f"127.0.0.1:{self.rtsp_publish_port}"
            environment["MTX_RTSPTRANSPORTS"] = "tcp"
        if self.additional_hosts:
            environment["MTX_WEBRTCADDITIONALHOSTS"] = ",".join(self.additional_hosts)
        return environment

    def _ffmpeg_command(self, executable: str) -> list[str]:
        output_url = f"rtsp://127.0.0.1:{self.rtsp_publish_port}/{self.path_name}"
        return [
            executable,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-nostdin",
            "-rtsp_transport",
            self.transport,
            "-i",
            self.url or "",
            "-map",
            "0:v:0",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            self.transcode_preset,
            "-tune",
            "zerolatency",
            "-profile:v",
            "baseline",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            str(self.transcode_crf),
            "-bf",
            "0",
            "-g",
            str(self.transcode_gop),
            "-keyint_min",
            str(self.transcode_gop),
            "-sc_threshold",
            "0",
            "-f",
            "rtsp",
            "-rtsp_transport",
            "tcp",
            output_url,
        ]

    def _wait_for_rtsp_listener(
        self,
        process: subprocess.Popen[Any],
        timeout: float = 5.0,
    ) -> bool:
        deadline = time.monotonic() + timeout
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            if process.poll() is not None:
                return False
            try:
                with socket.create_connection(
                    ("127.0.0.1", self.rtsp_publish_port),
                    timeout=0.25,
                ):
                    return True
            except OSError:
                self.stop_event.wait(0.1)
        return False

    def _rtsp_publish_port_available(self) -> bool:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", self.rtsp_publish_port))
            return True
        except OSError:
            return False

    @staticmethod
    def _terminate_process(process: subprocess.Popen[Any] | None) -> None:
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)

    def run(self) -> None:
        if not self.url:
            return
        executable = shutil.which(self.binary)
        if not executable:
            self._set_status("error", f"MediaMTX tidak ditemukan: {self.binary}")
            return
        if not self.config_path.is_file():
            self._set_status("error", f"Konfigurasi tidak ditemukan: {self.config_path}")
            return
        ffmpeg_executable = None
        if self.mode == "transcode":
            ffmpeg_executable = shutil.which(self.ffmpeg_binary)
            if not ffmpeg_executable:
                self._set_status("error", f"FFmpeg tidak ditemukan: {self.ffmpeg_binary}")
                return
            if not self._rtsp_publish_port_available():
                self._set_status(
                    "error",
                    (
                        f"Port RTSP internal {self.rtsp_publish_port} sudah digunakan; "
                        "ubah --mediamtx-rtsp-port"
                    ),
                )
                return

        while not self.stop_event.is_set():
            process: subprocess.Popen[Any] | None = None
            ffmpeg_process: subprocess.Popen[Any] | None = None
            try:
                note = (
                    "FFmpeg menormalkan H.264 untuk WebRTC"
                    if self.mode == "transcode"
                    else "MediaMTX meneruskan RTSP ke WebRTC"
                )
                self._set_status("connecting", note)
                process = subprocess.Popen(
                    [executable, str(self.config_path)],
                    env=self._environment(),
                    start_new_session=True,
                )
                with self._lock:
                    self._process = process

                if self.mode == "transcode":
                    if not self._wait_for_rtsp_listener(process):
                        raise RuntimeError("listener RTSP MediaMTX gagal aktif")
                    assert ffmpeg_executable is not None
                    ffmpeg_process = subprocess.Popen(
                        self._ffmpeg_command(ffmpeg_executable),
                        start_new_session=True,
                    )
                    with self._lock:
                        self._ffmpeg_process = ffmpeg_process

                while not self.stop_event.is_set():
                    return_code = process.poll()
                    if return_code is not None:
                        self._set_status("error", f"MediaMTX berhenti (kode {return_code})")
                        break
                    if ffmpeg_process is not None:
                        ffmpeg_code = ffmpeg_process.poll()
                        if ffmpeg_code is not None:
                            self._set_status("error", f"FFmpeg berhenti (kode {ffmpeg_code})")
                            break
                    self.stop_event.wait(0.5)
            except Exception as exc:
                if not self.stop_event.is_set():
                    LOG.warning("Video bridge error: %s", exc)
                    self._set_status("error", f"Video bridge error: {exc}")
            finally:
                self._terminate_process(ffmpeg_process)
                self._terminate_process(process)
                with self._lock:
                    self._process = None
                    self._ffmpeg_process = None
            self.stop_event.wait(3)

    def _set_status(self, status: str, note: str) -> None:
        with self._lock:
            self._status = status
            self._note = note


@dataclass
class AppContext:
    telemetry: TelemetryState
    video: MediaMTXBridge
    mavlink_url: str
    simulated: bool

    def snapshot(self) -> dict[str, Any]:
        return self.telemetry.snapshot()

    def config(self) -> dict[str, Any]:
        return {
            "mavlink": self.mavlink_url,
            "video": self.video.browser_config(),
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


def parse_hosts(value: str) -> list[str]:
    return [host.strip() for host in value.split(",") if host.strip()]


def parse_transcode_crf(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("CRF harus berupa angka") from exc
    if parsed < 0 or parsed > 51:
        raise argparse.ArgumentTypeError("CRF harus berada dalam rentang 0..51")
    return parsed


def parse_transcode_gop(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("GOP harus berupa angka") from exc
    if parsed < 1 or parsed > 600:
        raise argparse.ArgumentTypeError("GOP harus berada dalam rentang 1..600")
    return parsed


def default_mediamtx_binary() -> str:
    local_binary = ROOT / "mediamtx"
    return str(local_binary) if local_binary.is_file() else "mediamtx"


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
    parser.add_argument(
        "--video-mode",
        choices=("passthrough", "transcode"),
        default=os.getenv("VIDEO_MODE", "passthrough"),
        help="pass RTSP through unchanged or normalize it with FFmpeg",
    )
    parser.add_argument("--ffmpeg-bin", default=os.getenv("FFMPEG_BIN", "ffmpeg"))
    parser.add_argument(
        "--mediamtx-rtsp-port",
        type=int,
        default=int(os.getenv("MEDIAMTX_RTSP_PORT", "8554")),
        help="loopback RTSP publish port used only in transcode mode",
    )
    parser.add_argument(
        "--transcode-preset",
        choices=(
            "ultrafast",
            "superfast",
            "veryfast",
            "faster",
            "fast",
            "medium",
        ),
        default=os.getenv("TRANSCODE_PRESET", "ultrafast"),
    )
    parser.add_argument(
        "--transcode-crf",
        type=parse_transcode_crf,
        default=parse_transcode_crf(os.getenv("TRANSCODE_CRF", "23")),
    )
    parser.add_argument(
        "--transcode-gop",
        type=parse_transcode_gop,
        default=parse_transcode_gop(os.getenv("TRANSCODE_GOP", "30")),
    )
    parser.add_argument(
        "--mediamtx-bin",
        default=os.getenv("MEDIAMTX_BIN", default_mediamtx_binary()),
    )
    parser.add_argument(
        "--mediamtx-config",
        type=Path,
        default=Path(os.getenv("MEDIAMTX_CONFIG", ROOT / "mediamtx.yml")),
    )
    parser.add_argument("--webrtc-path", default=os.getenv("WEBRTC_PATH", "camera"))
    parser.add_argument(
        "--webrtc-port",
        type=int,
        default=int(os.getenv("WEBRTC_PORT", "8889")),
    )
    parser.add_argument(
        "--webrtc-udp-port",
        type=int,
        default=int(os.getenv("WEBRTC_UDP_PORT", "8189")),
    )
    parser.add_argument(
        "--webrtc-additional-hosts",
        type=parse_hosts,
        default=parse_hosts(os.getenv("WEBRTC_ADDITIONAL_HOSTS", "")),
    )
    parser.add_argument(
        "--webrtc-public-url",
        default=os.getenv("WEBRTC_PUBLIC_URL") or None,
        help="WHEP URL exposed to browsers; inferred from the dashboard host when omitted",
    )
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
    parser = build_parser()
    args = parser.parse_args()
    if args.video_mode not in {"passthrough", "transcode"}:
        parser.error("VIDEO_MODE harus passthrough atau transcode")
    if args.transcode_preset not in {
        "ultrafast",
        "superfast",
        "veryfast",
        "faster",
        "fast",
        "medium",
    }:
        parser.error("TRANSCODE_PRESET tidak valid")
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

    mediamtx_config = args.mediamtx_config
    if not mediamtx_config.is_absolute():
        mediamtx_config = ROOT / mediamtx_config

    video = MediaMTXBridge(
        args.rtsp_url,
        args.mediamtx_bin,
        mediamtx_config,
        args.webrtc_path,
        args.rtsp_transport,
        args.webrtc_port,
        args.webrtc_udp_port,
        args.webrtc_additional_hosts,
        args.webrtc_public_url,
        mode=args.video_mode,
        ffmpeg_binary=args.ffmpeg_bin,
        rtsp_publish_port=args.mediamtx_rtsp_port,
        transcode_preset=args.transcode_preset,
        transcode_crf=args.transcode_crf,
        transcode_gop=args.transcode_gop,
    )
    app = AppContext(telemetry, video, args.mavlink, args.simulate)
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
        video.stop()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    telemetry_worker.start()
    video.start()
    LOG.info("Dashboard: http://%s:%s", "localhost" if args.host == "0.0.0.0" else args.host, args.port)
    LOG.info("MAVLink: %s%s", args.mavlink, " (simulation)" if args.simulate else "")
    LOG.info("RTSP: %s", public_url(args.rtsp_url) or "not configured")
    if args.rtsp_url:
        LOG.info(
            "Video: %s, WebRTC/WHEP port %s, path /%s/whep",
            args.video_mode,
            args.webrtc_port,
            args.webrtc_path,
        )
    try:
        httpd.serve_forever(poll_interval=0.25)
    finally:
        telemetry_worker.stop()
        video.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
