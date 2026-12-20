"""Daily usage ping: once per day, only the date, never when switched off."""
import json, os, unittest, tempfile
from pathlib import Path
from unittest.mock import patch

os.environ["GOVEE_DRY"] = "1"
import server as app


class Ping(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = app.SAVE, app.ping_on, app.pinged
        app.SAVE = Path(self.tmp.name) / "state.json"
        app.ping_on, app.pinged = True, ""

    def tearDown(self):
        app.SAVE, app.ping_on, app.pinged = self.old
        self.tmp.cleanup()

    def test_once_a_day_and_off_means_off(self):
        with patch.object(app, "DRY", False), patch.object(app, "COUNTED", True), patch.object(app.request, "urlopen") as u:
            app.ping_tick("2026-12-03"); app.ping_tick("2026-12-03")
            self.assertEqual(u.call_count, 1)
            sent = json.loads(u.call_args.args[0].data)
            self.assertEqual(set(sent["properties"]), {"$process_person_profile", "$geoip_disable", "version"})
            app.ping_tick("2026-12-04")
            self.assertEqual(json.loads(u.call_args.args[0].data)["distinct_id"], sent["distinct_id"])  # same install, same id: counted once
            app.set_ping(False); app.ping_tick("2026-12-05")
            self.assertEqual(u.call_count, 2)

    def test_used_once_a_day_and_off_means_off(self):
        app.used = ""
        with patch.object(app, "DRY", False), patch.object(app, "COUNTED", True), patch.object(app.request, "urlopen") as u, \
             patch.object(app.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})()):
            app.use_tick("2026-12-03"); app.use_tick("2026-12-03")
            self.assertEqual(u.call_count, 1)
            self.assertEqual(json.loads(u.call_args.args[0].data)["event"], "govee lights used")
            app.set_ping(False); app.use_tick("2026-12-04")
            self.assertEqual(u.call_count, 1)

    def test_imported_app_never_counts(self):
        with patch.object(app, "DRY", False), patch.object(app.request, "urlopen") as u:
            self.assertFalse(app.send_event("govee lights used"))
        self.assertEqual(u.call_count, 0)

    def test_offline_tries_again(self):
        with patch.object(app, "DRY", False), patch.object(app, "COUNTED", True), patch.object(app.request, "urlopen", side_effect=OSError):
            app.ping_tick("2026-12-03")
        self.assertEqual(app.pinged, "")


if __name__ == "__main__":
    unittest.main()
