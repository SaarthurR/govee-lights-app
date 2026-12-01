"""Sleep and quit: lights keep our look (or stay off) instead of falling back to Govee Home's last look."""
import os, sys, unittest
from unittest.mock import patch, call, ANY
from pathlib import Path
import tempfile

os.environ["GOVEE_DRY"] = "1"
import server as app


class Rest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_save, app.SAVE = app.SAVE, Path(self.tmp.name) / "state.json"
        for d in (app.lights, app.st, app.found):
            d.clear()
        app.paused.clear()
        for k, sku in (("on", "H805D"), ("off", "H805D"), ("white", "H805D"), ("bulb", "H6008")):
            app.add_light(k, k, sku)
        app.push("on", {"effect": "wave", "colors": [[255, 0, 0], [0, 0, 255]], "on": True, "brightness": 50})
        app.push("off", {"on": False})
        app.push("white", {"effect": "white", "on": True})
        app.push("bulb", {"colors": [[0, 255, 0]], "on": True})

    def tearDown(self):
        app.resting = False
        app.SAVE = self.old_save
        self.tmp.cleanup()

    def test_rest_holds_main_color_and_keeps_off_lights_off(self):
        with patch.object(app, "send") as send:
            app.rest()
        self.assertEqual(send.call_args_list, [
            call("on", "colorwc", {"color": {"r": 255, "g": 0, "b": 0}, "colorTemInKelvin": 0}),
            call("off", "turn", {"value": 0})])  # white and the one-color bulb already hold their look

    def test_no_stream_while_resting_until_resume(self):
        app.rest()
        with patch.object(app, "sock") as sock, patch.object(app, "DRY", False), patch.object(app, "lan_gate"):
            app.send("on", "razer", {"pt": "AAAA"})
            sock.sendto.assert_not_called()
            app.resting = False
            app.send("on", "razer", {"pt": "AAAA"})
            sock.sendto.assert_called_once()  # the same frame goes out once resting ends
            app.resting = True
        with patch.object(app, "wake") as wake:
            app.resume()
        self.assertFalse(app.resting)
        wake.assert_called_once()

    @unittest.skipUnless(sys.platform == "darwin", "macOS power notifications")
    def test_sleep_watch_registers(self):
        import threading, time
        with patch("builtins.print") as out:
            threading.Thread(target=app.watch_sleep, daemon=True).start()
            time.sleep(0.5)
        self.assertNotIn(call("sleep watch: could not register"), out.call_args_list)


if __name__ == "__main__":
    unittest.main()
