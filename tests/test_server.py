import math
import io
import unittest

from server import MavlinkWorker, RtspBridge, TelemetryState, parse_motor_channels, public_url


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

    def test_rtsp_bridge_extracts_latest_jpeg(self):
        bridge = RtspBridge(None)
        first = b"\xff\xd8first-frame\xff\xd9"
        second = b"\xff\xd8second-frame\xff\xd9"
        bridge._read_frames(io.BytesIO(b"noise" + first + second))
        sequence, frame = bridge.wait_for_frame(-1, timeout=0)
        self.assertEqual(sequence, 2)
        self.assertEqual(frame, second)
        self.assertEqual(bridge.status()["status"], "live")


if __name__ == "__main__":
    unittest.main()
