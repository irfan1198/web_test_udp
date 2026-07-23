import math
import unittest
from pathlib import Path

from server import (
    MediaMTXBridge,
    MavlinkWorker,
    TelemetryState,
    parse_motor_channels,
    parse_transcode_crf,
    parse_transcode_gop,
    public_url,
)


class Message:
    def __init__(self, message_type, **values):
        self.message_type = message_type
        for key, value in values.items():
            setattr(self, key, value)

    def get_type(self):
        return self.message_type


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.state = TelemetryState([1, 3, 5, 7])
        self.worker = MavlinkWorker(self.state, "udpin:0.0.0.0:14550")

    def test_attitude_is_converted_to_degrees(self):
        self.worker._handle_message(
            Message(
                "ATTITUDE",
                roll=math.pi / 2,
                pitch=-math.pi / 4,
                yaw=-math.pi / 2,
                rollspeed=0.1,
                pitchspeed=0.2,
                yawspeed=0.3,
            )
        )
        attitude = self.state.snapshot()["attitude"]
        self.assertEqual(attitude["roll"], 90.0)
        self.assertEqual(attitude["pitch"], -45.0)
        self.assertEqual(attitude["yaw"], 270.0)

    def test_selected_servo_channels_are_exposed_as_motors(self):
        self.worker._handle_message(
            Message(
                "SERVO_OUTPUT_RAW",
                port=0,
                servo1_raw=1000,
                servo3_raw=1500,
                servo5_raw=2000,
                servo7_raw=1250,
            )
        )
        motors = self.state.snapshot()["motors"]
        self.assertEqual([item["value"] for item in motors], [1000, 1500, 2000, 1250])
        self.assertEqual([item["percent"] for item in motors], [0, 50, 100, 25])

    def test_fresh_packet_marks_link_live(self):
        self.state.set_link("listening", "waiting")
        self.state.mark_packet()
        self.assertEqual(self.state.snapshot()["link"]["status"], "live")

    def test_public_url_removes_rtsp_credentials_and_query(self):
        value = public_url("rtsp://user:secret@camera.local:554/live?token=private")
        self.assertEqual(value, "rtsp://camera.local:554/live")

    def test_motor_channel_validation(self):
        self.assertEqual(parse_motor_channels("1, 4,8"), [1, 4, 8])
        with self.assertRaises(Exception):
            parse_motor_channels("1,1")

    def test_transcode_value_validation(self):
        self.assertEqual(parse_transcode_crf("23"), 23)
        self.assertEqual(parse_transcode_gop("30"), 30)
        with self.assertRaises(Exception):
            parse_transcode_crf("52")
        with self.assertRaises(Exception):
            parse_transcode_gop("0")

    def test_mediamtx_bridge_passes_rtsp_source_through_environment(self):
        bridge = MediaMTXBridge(
            "rtsp://user:secret@camera.local/live",
            "mediamtx",
            Path("mediamtx.yml"),
            additional_hosts=["192.168.1.10", "dashboard.local"],
        )
        environment = bridge._environment({})
        self.assertEqual(
            environment["MTX_PATHS_CAMERA_SOURCE"],
            "rtsp://user:secret@camera.local/live",
        )
        self.assertEqual(environment["MTX_PATHS_CAMERA_RTSPTRANSPORT"], "tcp")
        self.assertEqual(environment["MTX_WEBRTCADDRESS"], ":8889")
        self.assertEqual(environment["MTX_WEBRTCLOCALUDPADDRESS"], ":8189")
        self.assertEqual(environment["MTX_RTSP"], "false")
        self.assertEqual(
            environment["MTX_WEBRTCADDITIONALHOSTS"],
            "192.168.1.10,dashboard.local",
        )

    def test_transcode_mode_publishes_browser_safe_h264_to_mediamtx(self):
        bridge = MediaMTXBridge(
            "rtsp://camera.local/live",
            "mediamtx",
            Path("mediamtx.yml"),
            path_name="camera",
            mode="transcode",
            rtsp_publish_port=9554,
            transcode_preset="veryfast",
            transcode_crf=20,
            transcode_gop=25,
        )
        environment = bridge._environment({})
        self.assertEqual(environment["MTX_PATHS_CAMERA_SOURCE"], "publisher")
        self.assertEqual(environment["MTX_RTSP"], "true")
        self.assertEqual(environment["MTX_RTSPADDRESS"], "127.0.0.1:9554")
        self.assertEqual(environment["MTX_RTSPTRANSPORTS"], "tcp")

        command = bridge._ffmpeg_command("/usr/bin/ffmpeg")
        self.assertEqual(command[command.index("-profile:v") + 1], "baseline")
        self.assertEqual(command[command.index("-bf") + 1], "0")
        self.assertEqual(command[command.index("-preset") + 1], "veryfast")
        self.assertEqual(command[command.index("-crf") + 1], "20")
        self.assertEqual(command[command.index("-g") + 1], "25")
        self.assertEqual(command[-1], "rtsp://127.0.0.1:9554/camera")

    def test_browser_video_config_does_not_expose_rtsp_credentials(self):
        bridge = MediaMTXBridge(
            "rtsp://user:secret@camera.local:554/live?token=private",
            "mediamtx",
            Path("mediamtx.yml"),
        )
        browser_config = bridge.browser_config()
        self.assertEqual(browser_config["source"], "rtsp://camera.local:554/live")
        self.assertEqual(browser_config["mode"], "passthrough")
        self.assertNotIn("secret", str(browser_config))

    def test_mediamtx_bridge_status_can_be_updated(self):
        bridge = MediaMTXBridge(None, "mediamtx", Path("mediamtx.yml"))
        bridge._set_status("connecting", "WebRTC starting")
        self.assertEqual(
            bridge.status(),
            {"status": "connecting", "note": "WebRTC starting"},
        )


if __name__ == "__main__":
    unittest.main()
