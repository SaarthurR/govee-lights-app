"""A light that does not answer must never look changed, take a command, or replay one hours later."""
import datetime as dt
import errno
import json
import os
import unittest
from unittest.mock import MagicMock, patch
os.environ.update(GOVEE_DRY="1", GOVEE_FAKE_LIGHTS="2")
import server as app
import test_fixes
from fake_lights import FakeLights


class Unreachable(unittest.TestCase):
    tearDown, post, state = test_fixes.FixChecks.tearDown, test_fixes.FixChecks.post, test_fixes.FixChecks.state

    def setUp(self):
        test_fixes.FixChecks.setUp(self)
        for i, k in enumerate("ab"):
            app.lights[k]["ip"] = f"127.0.0.{i + 1}"
        self.fake = FakeLights(app, "ab")
        self.fake.on = {k: app.st[k]["on"] for k in "ab"}
        self.addCleanup(self.fake.patches().close)
        timer = patch.object(app.threading, "Timer")
        timer.start(); self.addCleanup(timer.stop)
        app.discover()
        for k in "ab":
            app.alive[k] -= 1  # Windows clocks move in 16 ms steps: this answer must be older than the test's first check

    def set(self, light="a", **settings):
        return self.post("/api/set", dict(light=light, settings=settings))

    def lose(self, *keys):
        self.fake.gone.update(keys)
        for k in keys:
            app.lose(k)
        self.fake.heard.clear()

    def test_a_reachable_light_changes_at_once_and_is_then_confirmed(self):
        code, body = self.set(on=False)
        self.assertEqual(code, 200)
        self.assertFalse(body["lights"]["a"]["on"])
        self.assertTrue(body["lights"]["a"]["unconfirmed"])
        app.status_tick(quick=True)
        view = self.state("a")
        self.assertEqual((view["on"], view["unconfirmed"], view["reachable"], view["error"]), (False, False, True, None))

    def test_no_command_reaches_a_lost_light_or_changes_its_saved_look(self):
        self.lose("a")
        app.st["a"]["history"] = [app.look_snapshot(app.st["a"]) | {"effect": "fire"}]
        before = json.dumps(app.st["a"])
        answer = dict(say="Done", actions=[dict(type="set", target="a", settings=dict(on=False))])
        with patch.object(app, "ask_claude", return_value=answer) as claude, patch.object(app, "scene_catalog"):
            for path, body in (("/api/set", dict(settings=dict(on=False))), ("/api/set", dict(toggle=True)), ("/api/undo", {}),
                               ("/api/play-scene", dict(scene="Forest")), ("/api/ask", dict(text="off")),
                               ("/api/light/flash", dict(id="a"))):
                with self.subTest(path=path, body=body):
                    code, reply = self.post(path, dict(light="a", **body))
                    self.assertEqual(code, 400, reply)
                    self.assertEqual(json.dumps(app.st["a"]), before)
            claude.assert_not_called()
            self.assertEqual(self.post("/api/ask", dict(light="b", text="turn First off"))[0], 400)  # named from the other light
        self.assertEqual(json.dumps(app.st["a"]), before)
        view = self.state("a")
        self.assertEqual((view["reachable"], view["reconnecting"], view["error"]), (False, True, "no answer"))

    def test_all_changes_the_light_that_answers_only(self):
        self.lose("a")
        code, body = self.set("all", on=False)
        self.assertEqual((code, list(body["lights"])), (200, ["b"]))
        self.assertTrue(app.st["a"]["on"])
        self.assertEqual({k for k, *_ in self.fake.heard}, {"b"})
        answer = dict(say="Lights on.", actions=[dict(type="set", target="all", settings=dict(on=True))])
        with patch.object(app, "ask_claude", return_value=answer), patch.object(app, "settled", return_value=[]):
            code, reply = self.post("/api/ask", dict(light="all", text="on"))
        self.assertEqual((code, reply["say"]), (200, "Lights on. Can’t reach First."))
        self.assertTrue(app.st["b"]["on"])

    def test_a_light_that_drops_mid_use_goes_back_and_never_replays_the_tap(self):
        app.push("a", dict(effect="wave", brightness=40))
        history = list(app.st["a"]["history"])
        self.fake.gone.add("a")
        self.assertEqual(self.set(effect="fire", brightness=90)[0], 200)
        self.assertEqual(self.set(on=False)[0], 200)
        app.status_tick(quick=True)
        view = self.state("a")
        self.assertEqual((view["on"], view["effect"], view["brightness"], view["reachable"]), (True, "wave", 40, False))
        self.assertEqual(app.st["a"]["history"], history)
        self.assertTrue(json.loads(app.SAVE.read_text())["a"]["look"]["on"])
        self.fake.gone.clear(); self.fake.heard.clear()
        app.status_tick()
        app.reconnect_tick(app.time.monotonic())
        self.assertEqual([(c, d["value"]) for k, c, d in self.fake.heard if k == "a"], [("turn", 1), ("brightness", 40)])
        self.assertEqual((self.state("a")["reachable"], self.state("a")["error"]), (True, None))

    def test_ask_does_not_claim_a_change_the_light_never_confirmed(self):
        self.fake.gone.add("a")
        answer = dict(say="Off.", actions=[dict(type="set", settings=dict(on=False))])
        def lost(keys):
            app.status_tick(quick=True)
            return ["First"]
        with patch.object(app, "ask_claude", return_value=answer), patch.object(app, "settled", side_effect=lost):
            code, reply = self.post("/api/ask", dict(light="a", text="off"))
        self.assertEqual(code, 400)
        self.assertIn("First stopped answering", reply["error"])
        self.assertTrue(app.st["a"]["on"])

    def test_one_or_two_lost_packets_change_nothing(self):
        self.set(on=False)
        self.fake.drop = 2
        app.status_tick(quick=True)
        view = self.state("a")
        self.assertEqual((view["reachable"], view["on"], view["unconfirmed"]), (True, False, False))
        self.fake.drop = 2
        app.status_tick()  # an idle round
        self.assertTrue(self.state("a")["reachable"])
        self.assertIsNone(app.st["a"]["error"])

    def test_a_sent_command_does_not_clear_the_lost_state(self):
        self.lose("a")
        app.push("a", dict(on=False))  # what a timer does
        self.assertEqual(app.st["a"]["error"], "no answer")
        self.assertFalse(self.state("a")["reachable"])
        app.wake()
        self.assertFalse(self.state("a")["reachable"])

    def test_a_timer_still_sets_the_wanted_look_of_a_lost_light(self):
        self.lose("a")
        now = dt.datetime(2026, 12, 24, 18, 0, 10)
        app.schedule["a"]["timers"] = [dict(id="x", time="18:00", action="off", days=list(range(7)), enabled=True)]
        app.schedule_tick(now - dt.timedelta(seconds=20), now)
        self.fake.gone.clear()
        app.status_tick()
        app.reconnect_tick(app.time.monotonic())
        self.assertFalse(self.fake.on["a"])
        self.assertTrue(self.state("a")["reachable"])

    def test_nothing_is_claimed_before_the_first_answer(self):
        app.alive.clear()  # a server that just started, or a Mac that just woke
        view = self.state("a")
        self.assertEqual((view["reachable"], view["reconnecting"], bool(view["error"])), (False, True, True))
        self.assertEqual(self.set(on=False)[0], 400)
        app.status_tick()
        self.assertTrue(self.state("a")["reachable"])

    def test_silence_loses_a_light_after_30_seconds(self):
        self.fake.gone.add("a")
        app.status_tick()
        self.assertTrue(self.state("a")["reachable"])  # one quiet round is not proof
        app.alive["a"] -= 31
        app.status_tick()
        self.assertFalse(self.state("a")["reachable"])
        self.assertTrue(self.state("b")["reachable"])

    def test_a_light_that_only_answers_scans_stays_usable(self):
        with patch.object(app, "statuses", return_value=[]):
            self.set(on=False)
            app.status_tick(quick=True)
        view = self.state("a")
        self.assertEqual((view["reachable"], view["on"], view["unconfirmed"]), (True, False, False))

    def test_a_paused_lost_light_gives_up_and_comes_back_paused(self):
        self.lose("a")
        app.paused.add("a")
        for i in range(len(app.BACKOFF) + 1):
            app.reconnect_tick(i * 1000)
        self.assertFalse(self.state("a")["reconnecting"])
        self.fake.gone.clear()
        app.status_tick()
        app.reconnect_tick(app.time.monotonic())
        self.assertIsNone(app.st["a"]["error"])
        self.assertIn("a", app.paused)
        self.assertEqual(self.fake.heard, [])

    def test_away_only_when_no_network_holds_the_address(self):
        self.assertFalse(app.off_network("127.0.0.1"))
        for code, away in ((errno.ENETUNREACH, True), (errno.EACCES, False)):
            sock = MagicMock()
            sock.__enter__.return_value.connect.side_effect = OSError(code, "")
            with patch.object(app.socket, "socket", return_value=sock):
                self.assertEqual(app.off_network("192.168.0.20"), away)
        self.lose("a")
        with patch.object(app, "off_network", return_value=True):
            self.assertTrue(self.state("a")["away"])
            self.assertFalse(self.state("b")["away"])


class StatusSocket(unittest.TestCase):
    def test_a_dead_address_does_not_hide_the_other_lights(self):
        sock = MagicMock()
        def sendto(raw, target):
            if target[0] == "10.0.0.1":
                raise OSError(errno.EHOSTDOWN, "Host is down")
        sock.sendto.side_effect = sendto
        sock.recvfrom.return_value = (b'{"msg":{"cmd":"devStatus","data":{"onOff":1}}}', ("10.0.0.2", 4003))
        with patch.object(app, "DRY", False), patch.object(app, "lan_gate"), patch.object(app.socket, "socket", return_value=sock):
            self.assertEqual(list(app.statuses(["10.0.0.1", "10.0.0.2"], timeout=0.01)), [("10.0.0.2", True)])


if __name__ == "__main__":
    unittest.main()
