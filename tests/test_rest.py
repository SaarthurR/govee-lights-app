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
        app.sent_at.clear()
        app.resting = False
        app.SAVE = self.old_save
        self.tmp.cleanup()

    def test_power_logs_omit_names_and_network_errors(self):
        app.lights["on"].update(name="Private room", ip="127.0.0.1")
        with patch("builtins.print") as log, patch.object(app, "transmit", side_effect=OSError("127.0.0.1")), \
                patch.object(app, "statuses", side_effect=lambda addrs: [(a, False) for a in addrs]):
            app.rest()
            app.resume()
        for event in ("rest", "resume"):
            detail, = [c.args[-1] for c in log.call_args_list if c.args[1] == event]
            self.assertNotIn("Private room", detail)
            self.assertNotIn("127.0.0.1", detail)
            self.assertIn("failed", detail)

    def test_rest_holds_one_color_looks_and_turns_the_rest_off(self):
        with patch.object(app, "transmit") as send:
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

    def test_retry_only_unconfirmed_and_match_exact_color(self):
        app.push("solid", {"effect": "paint", "bulbs": [[10, 20, 30]]})
        for k in app.lights:
            app.lights[k]["ip"] = "127.0.0.1"
        app.paused.update({"on", "off"})

        def status(addrs, timeout, colors):
            colors["127.0.0.1"] = {"r": 10, "g": 20, "b": 30 if send.call_count == 3 else 0}
            return [("127.0.0.1", True)]

        with patch.object(app, "DRY", False), patch.object(app, "transmit") as send, \
                patch.object(app, "statuses", status), patch.object(app.time, "sleep"):
            app.rest()
        self.assertEqual(send.call_count, 3)
        self.assertEqual(send.call_args.args[2]["color"], {"r": 10, "g": 20, "b": 30})

    def test_no_reply_is_bounded_and_late_wake_cannot_restart_streams(self):
        app.paused.update({"solid", "off"})
        app.lights["on"]["ip"] = "127.0.0.1"
        previous = app.sleep_id
        with patch.object(app, "DRY", False), patch.object(app, "transmit") as send, \
                patch.object(app, "statuses", return_value=[]), patch.object(app.time, "sleep"):
            app.rest()
            self.assertEqual(send.call_count, 4)
            app.resume(cycle=previous)
            app.send("on", "brightness", {"value": 50})
            self.assertTrue(app.resting)
            self.assertEqual(send.call_count, 4)

    def test_off_during_wake_reaches_already_restored_light(self):
        import threading
        addr = app.lights["on"]["ip"] = "127.0.0.1"
        app.rest()
        restore = app.restore

        def restore_then_tap(k):
            restore(k)
            tap = threading.Thread(target=app.push, args=(k, {"on": False}))
            tap.start()
            tap.join(1)

        with patch.object(app, "lights", {"on": app.lights["on"]}), \
                patch.object(app, "statuses", return_value=[(addr, False)]), \
                patch.object(app, "restore", side_effect=restore_then_tap), patch.object(app, "transmit") as sent:
            app.resume()
        self.assertEqual(sent.call_args, call("on", "turn", {"value": 0}))

    def test_wake_restarts_cone_motion(self):
        addr = "127.0.0.1"
        app.add_light("tree", "Tree", "H6840", addr)
        app.push("tree", {"effect": "wave", "on": True})
        app.rest()
        with patch.object(app, "statuses", return_value=[(addr, True)]), \
                patch.object(app, "lights", {"tree": app.lights["tree"]}), patch.object(app, "transmit") as sent:
            app.resume()
        self.assertEqual([c.args[1] for c in sent.call_args_list], ["turn", "brightness", "ptReal", "ptReal"])

    def test_wake_arms_both_streams_after_both_power_commands(self):
        for k in ("off", "white", "bulb"):
            del app.lights[k], app.st[k]
        for i, k in enumerate(app.lights, 1):
            app.lights[k]["ip"] = f"127.0.0.{i}"
        app.rest()
        replies = [[("127.0.0.1", on), ("127.0.0.2", on)] for on in (False, True)]
        with patch.object(app, "statuses", side_effect=replies), patch("builtins.print") as log, \
                patch.object(app, "transmit") as send, patch.object(app, "DRY", False), \
                patch.object(app.time, "sleep") as sleep, patch.object(app.threading, "Timer") as timer:
            app.resume()
        self.assertEqual(log.call_args.args[-1].count("power confirmed"), 2)
        timer.assert_not_called()
        sleep.assert_any_call(app.ARM_WAIT)
        self.assertEqual([c.args[:2] for c in send.call_args_list],
                         [("on", "turn"), ("on", "brightness"), ("solid", "turn"), ("solid", "brightness"),
                          ("on", "razer"), ("solid", "razer")])
        self.assertFalse(app.resting)

    @unittest.skipUnless(sys.platform == "darwin", "macOS power notifications")
    def test_sleep_callback_retries_lost_off_and_blocks_late_frame(self):
        import ctypes, ctypes.util, json, socket, threading
        from unittest.mock import Mock

        # Capture the actual ctypes callback, without asking the Mac to sleep.
        io = Mock()
        cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
        with patch("ctypes.util.find_library"), patch("ctypes.CDLL", side_effect=[io, cf]), \
                patch.object(cf, "CFRunLoopAddSource"), patch.object(cf, "CFRunLoopRun"):
            app.watch_sleep()
        callback = io.IORegisterForSystemPower.call_args.args[2]
        app.paused.update({"solid", "off"})
        addr = app.lights["on"]["ip"] = "127.0.0.1"
        packets = []
        udp = app.sock
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as light:
            light.bind((addr, 0))
            light.settimeout(1)

            def deliver(raw, target):
                if target != (addr, 4003):
                    raise AssertionError(target)
                udp.sendto(raw, light.getsockname())
                packets.append(json.loads(light.recv(4096))["msg"])

            # Run the real devStatus exchange on ephemeral loopback ports.
            socket_type = socket.socket
            class Receiver(socket_type):
                def bind(self, target):
                    super().bind((addr, 0))

                def sendto(self, raw, target):
                    super().sendto(raw, light.getsockname())
                    query, sender = light.recvfrom(4096)
                    if json.loads(query)["msg"]["cmd"] != "devStatus":
                        raise AssertionError(query)
                    # Ignore the first off, then report the fake light's actual power.
                    reply = {"msg": {"cmd": "devStatus", "data": {"onOff": int(len(packets) < 2)}}}
                    light.sendto(json.dumps(reply).encode(), sender)

            with patch.object(app, "sock") as sock, patch.object(app, "DRY", False), \
                    patch.object(app, "lan_asked", True), patch.object(socket, "socket", Receiver), \
                    patch("builtins.print") as log:
                sock.sendto.side_effect = deliver
                with app.lock:
                    frame = threading.Thread(target=app.razer, args=("on", [1]))
                    frame.start()  # already rendered, waiting at the final send gate
                    callback(None, 0, 0xE0000280, 42)
                frame.join(1)
        io.IOAllowPowerChange.assert_called_once_with(ANY, 42)
        self.assertFalse(frame.is_alive())
        self.assertEqual(packets, [{"cmd": "turn", "data": {"value": 0}}] * 2)
        self.assertIn("off attempt 2 confirmed", log.call_args.args[-1])

    @unittest.skipUnless(sys.platform == "darwin", "macOS power notifications")
    def test_sleep_watch_registers(self):
        import threading, time
        with patch("builtins.print") as out:
            threading.Thread(target=app.watch_sleep, daemon=True).start()
            time.sleep(0.5)
        self.assertNotIn(call("sleep watch: could not register", flush=True), out.call_args_list)


if __name__ == "__main__":
    unittest.main()
