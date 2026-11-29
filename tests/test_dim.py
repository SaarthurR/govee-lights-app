"""Extra dim: brightness under 1% darkens the streamed colors; the light itself stays at 1."""
import os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

os.environ["GOVEE_DRY"] = "1"
import server as app


class ExtraDim(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_save, app.SAVE = app.SAVE, Path(self.tmp.name) / "state.json"
        for d in (app.lights, app.st, app.found):
            d.clear()
        app.paused.clear(); app.extra_dim = False
        app.add_light("a", "Strip", "H805D"); app.add_light("b", "Bulb", "H6008")

    def tearDown(self):
        app.SAVE, app.extra_dim = self.old_save, False
        self.tmp.cleanup()

    def test_off_keeps_one_percent_floor(self):
        app.push("a", {"brightness": 0.3})
        self.assertEqual(app.st["a"]["brightness"], 1)

    def test_on_goes_under_one_and_light_gets_1(self):
        app.set_extra_dim(True)
        with patch.object(app, "send") as send:
            app.push("a", {"brightness": 0})
        self.assertEqual(app.st["a"]["brightness"], 0)
        send.assert_any_call("a", "brightness", {"value": 1})

    def test_dim_darkens_but_stays_on(self):
        self.assertEqual(app.dim([[255, 100, 0]], 1), [[255, 100, 0]])
        self.assertEqual(app.dim([[255, 100, 0]], 0), [[26, 10, 0]])
        self.assertEqual(app.dim([[3, 1, 0]], 0), [[1, 1, 0]])  # lit channels never go dark
        self.assertEqual(app.dim([[200, 200, 200]], 0.5), [[110, 110, 110]])

    def test_one_color_light_dims_its_color(self):
        app.set_extra_dim(True)
        with patch.object(app, "send") as send:
            app.push("b", {"colors": [[200, 0, 0]], "brightness": 0, "on": True})
        send.assert_any_call("b", "colorwc", {"color": {"r": 20, "g": 0, "b": 0}, "colorTemInKelvin": 0})

    def test_turning_off_restores_one_percent(self):
        app.set_extra_dim(True)
        app.push("a", {"brightness": 0.4})
        app.set_extra_dim(False)
        self.assertEqual(app.st["a"]["brightness"], 1)

    def test_setting_survives_restart(self):
        app.set_extra_dim(True)
        app.extra_dim = False
        app.load()
        self.assertTrue(app.extra_dim)

    def test_claude_can_switch_it(self):
        app.apply_answer({"say": "ok", "actions": [{"type": "extra_dim", "use": True}]}, ["a"])
        self.assertTrue(app.extra_dim)
        app.apply_answer({"say": "ok", "actions": [{"type": "set", "settings": {"brightness": 0.2}}]}, ["a"])
        self.assertEqual(app.st["a"]["brightness"], 0.2)


if __name__ == "__main__":
    unittest.main()
