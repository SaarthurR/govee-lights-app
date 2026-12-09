"""H705B drawing protocol and backend routing, without light traffic."""
import base64
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ["GOVEE_DRY"] = "1"
import server as app


class DrawingChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.save = patch.object(app, "SAVE", Path(self.tmp.name) / "state.json")
        self.save.start()
        self.saved = {name: getattr(app, name) for name in ("lights", "st", "schedule", "found", "paused")}
        for name in self.saved:
            setattr(app, name, set() if name == "paused" else {})
        app.add_light("device", "Test light", "H705B", "192.0.2.1")

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(app, name, value)
        self.save.stop()
        self.tmp.cleanup()

    @staticmethod
    def frames(commands):
        return [base64.b64decode(command, validate=True) for command in commands]

    def test_short_drawing_has_final_and_activation_frames(self):
        frames = self.frames(app.encode_drawing([((255, 0, 0), [5])], 24, (0, 255, 0)))
        self.assertEqual(len(frames), 3)
        self.assertEqual([frame[:2] for frame in frames], [b"\xa3\x00", b"\xa3\xff", b"\x33\x05"])
        self.assertEqual(frames[0][:17], bytes.fromhex("a30001020302006400ff000101ff000005"))
        self.assertEqual(frames[2][:7], bytes.fromhex("33050a20030000"))
        for frame in frames:
            self.assertEqual(len(frame), 20)
            self.assertEqual(app.checksum(frame), 0)

    def test_grouped_72_bulb_pattern_spans_multiple_frames(self):
        colors = [[255, 0, 0], [255, 255, 255], [0, 0, 255]] * 24
        frames = self.frames(app.drawing_from_colors(colors))
        self.assertEqual(len(frames), 5)
        self.assertEqual(frames[0][:5], bytes.fromhex("a300010403"))
        self.assertEqual([frame[1] for frame in frames[1:-1]], [1, 2, 255])
        body = (frames[0][5:19] + b"".join(frame[2:19] for frame in frames[1:-1]))[:63]
        self.assertEqual(body[:7], bytes([2, 0, 100, 255, 0, 0, 2]))
        self.assertEqual(body[7:35], bytes([24, 255, 255, 255, *range(1, 72, 3)]))
        self.assertEqual(body[35:63], bytes([24, 0, 0, 255, *range(2, 72, 3)]))
        self.assertTrue(all(len(frame) == 20 and app.checksum(frame) == 0 for frame in frames))

    def test_invalid_indices_and_colors_are_rejected(self):
        for groups, count in [([((1, 2, 3), [24])], 24), ([((1, 2, 3), [-1])], 24),
                              ([((1, 2, 3), [1, 1])], 24),
                              ([((1, 2, 3), [1]), ((4, 5, 6), [1])], 24),
                              ([((256, 2, 3), [1])], 24)]:
            with self.assertRaises(ValueError):
                app.encode_drawing(groups, count)
        with self.assertRaises(ValueError):
            app.drawing_from_colors([])

    def test_h705b_static_drawings_are_one_shot_and_animations_are_allowed(self):
        self.assertEqual(app.capability("device"), {"bulbs": 72, "razer": False, "drawing": True, "segment_size": 12})
        self.assertEqual(app.st["device"]["effect"], "wave")
        with patch.object(app, "send") as send:
            app.push("device", {"effect": "pattern", "colors": [[255, 0, 0], [255, 255, 255], [0, 0, 255]]})
            send.assert_called_once()
            self.assertEqual(send.call_args.args[:2], ("device", "ptReal"))
            self.assertEqual(len(app.st["device"]["frame"]), 72)
            with patch.object(app.time, "sleep", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    app.streamer()
            send.assert_called_once()
            app.push("device", {"effect": "paint", "bulbs": [[1, 2, 3]] * 72})
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[1], "ptReal")
            app.flash("device", step=0)
            self.assertEqual(send.call_args.args[1], "ptReal")
            app.push("device", {"effect": "white", "kelvin": 2700})
            self.assertEqual(send.call_args.args[1], "colorwc")
        with patch.object(app, "send") as send:
            app.push("device", {"effect": "wave"})
            self.assertEqual(send.call_args.args[:2], ("device", "ptReal"))
            self.assertEqual(len(app.st["device"]["frame"]), 72)

    def test_variable_count_and_reconnect(self):
        with patch.object(app, "send") as send:
            app.save_lights([{"id": "device", "name": "Test light", "bulbs": 24}])
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1], "ptReal")
        self.assertEqual(app.capability("device")["bulbs"], 24)
        with patch.object(app, "send") as send:
            app.push("device", {"effect": "pattern", "colors": [[255, 0, 0], [0, 0, 255]]})
            self.assertEqual(len(app.st["device"]["frame"]), 24)
            app.reconnect("device")
            self.assertEqual([call.args[1] for call in send.call_args_list],
                             ["ptReal", "turn", "brightness", "ptReal"])

    def test_h705b_animation_look_and_history_survive_restart(self):
        app.st["device"]["effect"] = "wave"
        app.st["device"]["history"] = [dict(app.DEFAULT, effect="wave")]
        app.save()
        app.lights.clear(); app.st.clear(); app.schedule.clear()
        app.load()
        self.assertEqual(app.st["device"]["effect"], "wave")
        self.assertEqual([h["effect"] for h in app.st["device"]["history"]], ["wave"])


if __name__ == "__main__":
    unittest.main()
