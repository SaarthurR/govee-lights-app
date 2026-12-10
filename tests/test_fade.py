"""Fading timers: on rises from 1% over 15 min, off dims then turns off and keeps the old brightness; a hand change stops it."""
import os, unittest, tempfile, datetime as dt, time
from pathlib import Path
from unittest.mock import patch

os.environ["GOVEE_DRY"] = "1"
import server as app


class Fade(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_save, app.SAVE = app.SAVE, Path(self.tmp.name) / "state.json"
        for d in (app.lights, app.st, app.found, app.schedule, app.fades):
            d.clear()
        app.fired.clear()
        app.add_light("a", "a", "H805D")

    def tearDown(self):
        app.SAVE = self.old_save
        self.tmp.cleanup()

    def fire(self, action):
        app.schedule["a"] = {"use": True, "timers": [app.clean_timer({"time": "18:00", "action": action, "fade": True})]}
        app.schedule_tick(dt.datetime(2026, 12, 2, 17, 59), dt.datetime(2026, 12, 2, 18, 0))
        return app.fades["a"]["t0"]

    def test_once_runs_then_goes_away(self):
        app.push("a", {"on": True})
        app.schedule["a"] = {"use": True, "timers": [app.clean_timer({"time": "23:45", "action": "off", "once": True}), app.clean_timer({"time": "18:00", "action": "on"})]}
        app.schedule_tick(dt.datetime(2026, 12, 8, 23, 44), dt.datetime(2026, 12, 8, 23, 46))
        self.assertFalse(app.st["a"]["on"])
        self.assertEqual([t["time"] for t in app.schedule["a"]["timers"]], ["18:00"])

    def test_fade_on_rises(self):
        app.push("a", {"on": False, "brightness": 80})
        t0 = self.fire("on")
        self.assertEqual((app.st["a"]["on"], app.st["a"]["brightness"]), (True, 1))
        app.fade_tick(t0 + app.FADE / 2)
        self.assertEqual(app.st["a"]["brightness"], 40)
        app.fade_tick(t0 + app.FADE)
        self.assertEqual(app.st["a"]["brightness"], 80)
        self.assertNotIn("a", app.fades)

    def test_fade_off_dims_then_off_keeps_brightness(self):
        app.push("a", {"on": True, "brightness": 60})
        t0 = self.fire("off")
        self.assertTrue(app.st["a"]["on"])
        app.fade_tick(t0 + app.FADE / 2)
        self.assertEqual(app.st["a"]["brightness"], 30)
        app.fade_tick(t0 + app.FADE)
        self.assertEqual((app.st["a"]["on"], app.st["a"]["brightness"]), (False, 60))

    def test_hand_change_stops_fade(self):
        app.push("a", {"on": False, "brightness": 80})
        t0 = self.fire("on")
        app.push("a", {"brightness": 55})
        app.fade_tick(t0 + app.FADE / 2)
        self.assertEqual(app.st["a"]["brightness"], 55)
        self.assertNotIn("a", app.fades)

    def test_timer_keeps_fade_flag(self):
        self.assertEqual(app.clean_timer({"time": "07:00", "action": "on", "fade": True})["fade"], True)
        self.assertNotIn("fade", app.clean_timer({"time": "07:00", "action": "on", "fade": False}))
        with self.assertRaises(ValueError):
            app.clean_timer({"time": "07:00", "action": "on", "fade": "yes"})


if __name__ == "__main__":
    unittest.main()
