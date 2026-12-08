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
        for k, sku in (("on", "H805D"), ("solid", "H805D"), ("off", "H805D"), ("white", "H805D"), ("bulb", "H6008")):
            app.add_light(k, k, sku)
        app.push("on", {"effect": "wave", "colors": [[255, 0, 0], [0, 0, 255]], "on": True, "brightness": 50})
        app.push("solid", {"effect": "breathe", "colors": [[0, 160, 40]], "on": True, "brightness": 50})
        app.push("off", {"on": False})
        app.push("white", {"effect": "white", "on": True})
        app.push("bulb", {"colors": [[0, 255, 0]], "on": True})

    def tearDown(self):
        app.resting = False
        app.SAVE = self.old_save
        self.tmp.cleanup()

    def test_rest_holds_one_color_looks_and_turns_the_rest_off(self):
        with patch.object(app, "send") as send:
            app.rest()
        self.assertEqual(send.call_args_list, [
            call("on", "turn", {"value": 0}),  # a red/blue wave held as plain red looked like a random old color
            call("solid", "colorwc", {"color": {"r": 0, "g": 160, "b": 40}, "colorTemInKelvin": 0}),
            call("off", "turn", {"value": 0})])  # white and the one-color bulb already hold their look

    def test_wake_and_reconnect_never_turn_an_off_light_on(self):
        with patch.object(app, "send") as send:
            app.reconnect("off")  # wake() and reconnect_tick both do this
            app.push("off", {"brightness": 30})
        self.assertEqual(send.call_args_list, [call("off", "turn", {"value": 0})])  # a brightness command turns an off H805D on
        with patch.object(app, "send") as send:
            app.push("off", {"on": True})
        self.assertEqual(send.call_args_list[:2], [call("off", "turn", {"value": 1}), call("off", "brightness", {"value": 30})])

    def test_no_status_checks_or_retries_while_resting(self):
        app.rest()
        app.st["on"]["error"] = "no answer"
        with patch.object(app, "discover") as discover:
            app.reconnect_tick(10 ** 6)
        discover.assert_not_called()  # a retry would turn the light back on while the Mac sleeps

    def test_arm_waits_for_a_power_command(self):
        with patch.object(app, "DRY", False), patch.object(app, "send"), patch.object(app, "razer") as razer, patch.object(app.threading, "Timer") as timer:
            app.push("on", {"on": True})
            timer.assert_called_once_with(app.ARM_WAIT, app.arm, ("on",))
            razer.assert_not_called()  # not before the light has finished powering on
            app.arm("on")
            razer.assert_called_once_with("on", app.ARM)
            razer.reset_mock(); timer.reset_mock()
            app.push("on", {"effect": "chase"})
            timer.assert_not_called()
            razer.assert_called_once_with("on", app.ARM)  # no power change: per-bulb mode goes on at once
            razer.reset_mock()
            app.push("on", {"on": False}); app.arm("on")
            razer.assert_not_called()  # turned off before the wait ended

    def test_no_stream_while_resting_until_resume(self):
        app.rest()
        with patch.object(app, "sock") as sock, patch.object(app, "DRY", False), patch.object(app, "lan_gate"):
            app.send("on", "razer", {"pt": "AAAA"})
            sock.sendto.assert_not_called()
            app.resting = False
            app.send("on", "razer", {"pt": "AAAA"})
            sock.sendto.assert_called_once()  # the same frame goes out once resting ends
            app.resting = True
        ip = {k: f"10.0.0.{i}" for i, k in enumerate(app.lights)}
        for k, a in ip.items():
            app.lights[k]["ip"] = a
        replies = iter([OSError("no network yet"), [(ip["on"], False)], [(ip[k], False) for k in ("solid", "off", "white")]])
        def statuses(addrs):
            r = next(replies, [])
            if isinstance(r, Exception):
                raise r
            return r
        with patch.object(app, "statuses", statuses), patch.object(app, "restore") as restore, patch.object(app.time, "sleep"):
            app.resume(wait=0.5)
        self.assertFalse(app.resting)
        self.assertEqual([c.args[0] for c in restore.call_args_list], ["on", "solid", "off", "white"])  # each as it answers
        self.assertEqual(app.st["bulb"]["error"], "no answer")  # never answered: reconnect_tick scans for it

    @unittest.skipUnless(sys.platform == "darwin", "macOS power notifications")
    def test_sleep_watch_registers(self):
        import threading, time
        with patch("builtins.print") as out:
            threading.Thread(target=app.watch_sleep, daemon=True).start()
            time.sleep(0.5)
        self.assertNotIn(call("sleep watch: could not register"), out.call_args_list)


if __name__ == "__main__":
    unittest.main()
