"""True white: the light's own white LEDs via colorwc + kelvin, no per-bulb stream."""
import os, unittest
from unittest.mock import patch, call
from pathlib import Path
import tempfile

os.environ["GOVEE_DRY"] = "1"
import server as app


class White(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_save, app.SAVE = app.SAVE, Path(self.tmp.name) / "state.json"
        for d in (app.lights, app.st, app.found):
            d.clear()
        app.paused.clear()
        app.add_light("a", "Strip", "H805D"); app.add_light("b", "Bulb", "H6008")

    def tearDown(self):
        app.SAVE = self.old_save
        self.tmp.cleanup()

    def test_white_sends_kelvin_and_stops_stream(self):
        with patch.object(app, "send") as send:
            app.push("a", {"effect": "white", "kelvin": 2700, "on": True})
        send.assert_any_call("a", "colorwc", {"color": dict(zip("rgb", app.kelvin_rgb(2700))), "colorTemInKelvin": 2700})
        self.assertNotIn(call("a", "razer", unittest.mock.ANY), send.call_args_list)
        self.assertIn("a", app.paused)
        self.assertEqual(app.st["a"]["frame"][0], app.kelvin_rgb(2700))

    def test_color_tap_leaves_white(self):
        app.push("a", {"effect": "white", "kelvin": 6500})
        app.push("a", {"colors": [[255, 0, 0]]})
        self.assertEqual(app.st["a"]["effect"], "solid")
        self.assertNotIn("a", app.paused)

    def test_brightness_keeps_white(self):
        app.push("a", {"effect": "white", "kelvin": 4000})
        app.push("a", {"brightness": 40})
        self.assertEqual(app.st["a"]["effect"], "white")
        self.assertIn("a", app.paused)

    def test_one_color_light_gets_white(self):
        with patch.object(app, "send") as send:
            app.push("b", {"effect": "white", "kelvin": 3000, "on": True})
        self.assertEqual(app.st["b"]["effect"], "white")
        send.assert_any_call("b", "colorwc", {"color": dict(zip("rgb", app.kelvin_rgb(3000))), "colorTemInKelvin": 3000})

    def test_state_says_what_white_turns_off_to(self):
        app.push("a", {"effect": "smoothwave"})
        app.push("a", {"effect": "white", "kelvin": 2700})
        app.push("a", {"kelvin": 4000})
        app.st["a"]["history"] += [dict(app.look(app.st["a"]), effect=e) for e in ("scene", "white")]
        self.assertEqual(app.light_view("a")["before_white"], "smoothwave")
        app.st["a"]["history"] = []
        self.assertEqual(app.light_view("a")["before_white"], "solid")
        app.push("a", {"effect": "smoothwave"})
        self.assertNotIn("a", app.paused)

    def test_bad_kelvin(self):
        for k in (1000, 20000, "warm", True):
            with self.assertRaises(ValueError):
                app.clean({"kelvin": k})

    def test_preview_runs_warm_to_cool(self):
        warm, cool = app.kelvin_rgb(2000), app.kelvin_rgb(6500)
        self.assertGreater(warm[0] - warm[2], 100)
        self.assertLess(abs(cool[0] - cool[2]), 20)


if __name__ == "__main__":
    unittest.main()
