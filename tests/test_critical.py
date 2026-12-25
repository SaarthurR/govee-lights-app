"""The two paths that must never break: the app reaching a light, and a paired phone link controlling it.
Real HTTP handlers and real UDP packets to a fake light on 127.0.0.1:4003 (where Govee lights listen); nothing else is mocked."""
from contextlib import ExitStack
import base64
import json
import socket
import unittest
from unittest.mock import patch
import server
import test_phone

DEV = "AA:BB:CC:DD:EE:FF:00:01"


class CriticalPaths(unittest.TestCase):
    origin, call, pair = test_phone.AnywhereChecks.origin, test_phone.AnywhereChecks.call, test_phone.AnywhereChecks.pair
    link = test_phone.AnywhereChecks.link

    def setUp(self):
        test_phone.AnywhereChecks.setUp(self)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.multiple(server, DRY=False, lan_asked=True, lights={}, st={}, schedule={}, paused=set(), alive={DEV: 0}, undecided={}, retry={}))
        stack.enter_context(patch.object(server.threading, "Timer"))  # step frames explicitly
        with server.lock:
            server.add_light(DEV, "Porch", "H6008", "127.0.0.1")  # a one-color bulb: plain commands, no stream thread
        self.light = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(self.light.close)
        self.light.bind(("127.0.0.1", 4003))
        self.light.settimeout(2)

    def heard(self):
        """Every command the fake light received, as (cmd, data)."""
        got = []
        try:
            while True:
                msg = json.loads(self.light.recv(4096))["msg"]
                got.append((msg["cmd"], msg["data"]))
                self.light.settimeout(0.3)
        except socket.timeout:
            return got

    def look(self, **settings):
        return {"light": DEV, "settings": settings}

    def test_the_app_turns_a_light_on_with_its_color_and_off(self):
        status = self.call("/api/set", public=False, body=self.look(on=True, effect="solid", colors=[[255, 0, 0]], brightness=60))[0]
        self.assertEqual(status, 200)
        got = self.heard()
        self.assertIn(("turn", {"value": 1}), got)
        self.assertIn(("brightness", {"value": 60}), got)
        self.assertTrue(any(c == "colorwc" and d["color"] == {"r": 255, "g": 0, "b": 0} for c, d in got), got)
        self.assertEqual(self.call("/api/set", public=False, body=self.look(on=False))[0], 200)
        self.assertIn(("turn", {"value": 0}), self.heard())

    def test_every_effect_and_preset_from_handler_to_live_and_wire(self):
        server.lights[DEV].update(sku="H805D")
        cases = [(e, {"effect": e}) for e in server.EFFECTS] + server.PRESETS
        tick = 1700000000 * server.FPS
        with patch.object(server.time, "time", return_value=tick / server.FPS), patch.object(server, "GAP", 0):
            for name, settings in cases:
                with self.subTest(name=name):
                    p = server.DEFAULT | settings
                    del p["on"]  # already on, no deferred power rearm
                    if name == "paint":
                        p["bulbs"] = [server.GOLD, server.SILVER]
                    if name == "custom":
                        p["animation"] = {"frames":[{"pattern":[server.GOLD, server.SILVER], "duration":1}], "shift":1}
                    code, _, raw = self.call("/api/set", public=False, body=self.look(**p))
                    self.assertEqual(code, 200, raw)
                    result = json.loads(raw)
                    view = result["lights"][DEV]
                    self.assertEqual(view["effect"], p["effect"])
                    self.assertFalse(view["error"])
                    server.stream_frame(DEV, server.st[DEV], server.capability(DEV), tick)
                    for _ in range(3):  # brightness, ARM, frame
                        packet = json.loads(self.light.recv(4096))["msg"]
                    frame = base64.b64decode(packet["data"]["pt"])
                    self.assertEqual(frame[5], 132)
                    rgb = bytes(v for c in view["frame"] for v in c)
                    if p["effect"] not in server.STATIC_EFFECTS:
                        preview = result["preview"]
                        i = (tick - preview["tick"]) * len(rgb)
                        self.assertEqual(base64.b64decode(preview["rgb"])[i:i+len(rgb)], rgb)
                    colors = server.chroma_gamma(view["frame"], server.GAMMA.get("H805D"))
                    self.assertEqual(frame[6:-1], bytes(int(v) for c in colors for v in c))

    def post(self, path, **body):
        code, _, raw = self.call("/api/" + path, public=False, body={"light": DEV, **body})
        self.assertEqual(code, 200, raw)
        return json.loads(raw)

    def receive(self, cmd):
        msg = json.loads(self.light.recv(65535))["msg"]
        self.assertEqual(msg["cmd"], cmd)
        return msg["data"]

    def test_native_backends_and_slot_limit(self):
        colors = [[255, 0, 0], [0, 255, 0]]
        for sku in ("H6840", "H6841"):
            server.lights[DEV].update(sku=sku)
            view = self.post("set", settings=dict(effect="chase", colors=colors, speed=.6))["lights"][DEV]
            self.assertTrue(view["capabilities"]["cone"])
            for _ in range(2):
                self.assertEqual(self.receive("ptReal")["command"], server.encode_cone(6, colors, .6))
        server.lights[DEV].update(sku="H705B", bulbs=72)
        view = self.post("set", settings=dict(effect="paint", bulbs=colors))["lights"][DEV]
        self.assertEqual(view["frame"], colors * 36)
        self.assertEqual(self.receive("ptReal")["command"], server.drawing_from_colors(view["frame"]))
        server.lights[DEV].update(sku="H70C5", bulbs=200)
        with patch.object(server, "try_untested", True), patch.object(server.time, "time", return_value=100):
            view = self.post("set", settings=dict(effect="pattern", colors=colors))["lights"][DEV]
            self.receive("razer")
            server.stream_frame(DEV, server.st[DEV], server.capability(DEV), 100 * server.FPS)
            raw = base64.b64decode(self.receive("razer")["pt"])
            self.assertEqual(len(view["frame"]), 44)
            self.assertEqual(raw[5], 44)
            self.assertEqual(raw[6:-1], bytes([255, 0, 0, 0, 255, 0] * 22))

    def test_restore_scene_without_catalog_retries_and_respects_off(self):
        import test_scenes
        s = server.st[DEV]
        s.update(effect="scene", scene="Forest", on=True)
        with patch.multiple(server, scene_cache={}, retry={}), patch.object(server, "discover", return_value=[DEV]), \
                patch.object(server, "disk_scenes", return_value=(None, {})), patch.object(server, "write_state"), \
                patch.object(server.request, "urlopen") as fetch:
            server.wake()
            fetch.assert_not_called()
            self.assertTrue(s["error"])
            fetch.return_value.__enter__.return_value.read.return_value = json.dumps(test_scenes.CATALOG).encode()
            server.reconnect_tick(0)
            server.reconnect_tick(60)
            self.assertFalse(s["error"])
            self.assertEqual(self.receive("turn"), {"value": 1})
            self.receive("brightness")
            self.receive("ptReal")
            server.scene_cache.clear()
            s["on"] = False
            server.wake()
            self.assertEqual(self.heard(), [("turn", {"value": 0})])

    def test_scene_white_and_ask_on_the_wire(self):
        import test_scenes
        server.lights[DEV].update(sku="H805D")
        catalog = {"categories":server.filter_scene_catalog(test_scenes.CATALOG)}
        with patch.object(server, "scene_cache", {"H805D":catalog}):
            view = self.post("play-scene", scene="Forest")["lights"][DEV]
            self.assertEqual(view["scene"], "Forest")
            self.assertEqual([base64.b64decode(c).hex() for c in self.receive("ptReal")["command"]], test_scenes.VECTOR)
            self.post("set", settings={"effect":"white","kelvin":3200})
            self.assertEqual(self.receive("colorwc")["colorTemInKelvin"], 3200)
            answer = dict(say="Off", actions=[dict(type="set", settings={"on":False})])
            with patch.object(server, "ask_claude", return_value=answer), patch.object(server, "settled", return_value=[]), patch.object(server, "chat", {"turns":[]}):
                self.post("ask", text="Off")
                self.assertEqual(self.receive("turn"), {"value":0})

    def test_saved_theme_sunset_day_once_and_fade(self):
        day = server.dt.date(2026, 12, 20)
        server.st[DEV]["on"] = False
        colors = [[12, 34, 56]]
        # sunset pinned to the test's date: CI clocks run in UTC, where Cupertino's sunset falls on the next day
        evening = lambda d, where=None: server.dt.datetime(d.year, d.month, d.day, 17)
        with patch.multiple(server, location=[37, -122], themes={}, fades={}, fired=set(), sunset=evening):
            self.post("theme", name="Dusk", settings=dict(effect="solid", colors=colors, brightness=80))
            timer = dict(time="sunset-15", action="on", days=[day.weekday()], once=True, fade=True, theme="Dusk")
            self.post("schedule", add=[timer])
            at = server.when(timer["time"], day)
            server.schedule_tick(at - server.dt.timedelta(minutes=1), at)
            self.assertEqual(self.receive("colorwc")["color"], dict(zip("rgb", colors[0])))
            self.assertEqual(self.receive("turn"), {"value":1})
            self.assertEqual(self.receive("brightness"), {"value":1})
            self.assertEqual(server.schedule[DEV]["timers"], [])
            server.fade_tick(server.fades[DEV]["t0"] + server.FADE)
            self.receive("colorwc")
            self.assertEqual(self.receive("brightness"), {"value":80})
            self.assertEqual(server.st[DEV]["brightness"], 80)

    def test_a_paired_phone_link_controls_the_light(self):
        self.assertEqual(self.call("/api/set", body=self.look(on=True))[0], 403)  # no link, no control
        self.assertEqual(self.heard(), [])
        cookie = self.pair()
        status, _, page = self.call("/", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn(b"<html", page)
        self.assertEqual(self.call("/api/state", cookie=cookie)[0], 200)
        status = self.call("/api/set", cookie=cookie, body=self.look(on=True), headers=["Origin: " + self.origin])[0]
        self.assertEqual(status, 200)
        self.assertIn(("turn", {"value": 1}), self.heard())


if __name__ == "__main__":
    unittest.main()
