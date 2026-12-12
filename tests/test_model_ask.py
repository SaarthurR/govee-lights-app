"""New-model popup record: kept by the server, counts real use, survives a restart."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ["GOVEE_DRY"] = "1"
import server as app


class ModelAsk(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.save = patch.object(app, "SAVE", Path(self.tmp.name) / "state.json"); self.save.start()
        self.saved = {n: getattr(app, n) for n in ("lights", "st", "schedule", "found", "model_ask")}
        app.lights, app.st, app.schedule, app.found, app.model_ask = {}, {}, {}, {}, {}
        app.add_light("tree", "Tree", "H9990", "192.0.2.1")
        app.add_light("desk", "Desk", "H805D", "192.0.2.2")

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(app, n, v)
        self.save.stop(); self.tmp.cleanup()

    def test_counts_use_resets_on_ask_and_survives_restart(self):
        app.set_model_ask("H9990", "shown")
        for c in ([255, 0, 0], [0, 255, 0], [0, 0, 255]):
            app.push("tree", {"colors": [c]})
            app.push("desk", {"colors": [c]})
        app.push("tree", {"on": False})  # on/off taps are not looks
        self.assertEqual(app.model_ask, {"H9990": {"asks": 1, "uses": 3}})  # tested H805D never counted
        app.set_model_ask("H9990", "shown")
        self.assertEqual(app.model_ask["H9990"], {"asks": 2, "uses": 0})
        app.set_model_ask("H9990", "told")
        app.model_ask = {}
        app.load()
        self.assertEqual(app.model_ask, {"H9990": {"asks": 2, "uses": 0, "done": True}})
        with self.assertRaises(ValueError):
            app.set_model_ask("H9990", "delete")


if __name__ == "__main__":
    unittest.main()
