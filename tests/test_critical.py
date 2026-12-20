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
        stack.enter_context(patch.multiple(server, DRY=False, lan_asked=True, lights={}, st={}, schedule={}, paused=set()))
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
