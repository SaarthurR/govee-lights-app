"""Live forecasts carry the same RGB bytes and time grid as the lights."""
import base64
import unittest

import server


class LivePreview(unittest.TestCase):
    def test_forecast_matches_each_light_tick(self):
        now = 1_700_000_000.116
        n = 48
        for effect in ("smoothwave", "wave", "aurora", "rainbow", "chase", "march", "twinkle"):
            with self.subTest(effect=effect):
                s = dict(server.DEFAULT, effect=effect, paused=False, capabilities={"drawing": True, "razer": False, "bulbs": n})
                preview = server.live_preview(s, now)
                self.assertEqual(preview["at"], now * 1000)
                self.assertEqual(preview["fps"], server.FPS)
                self.assertEqual(preview["tick"], int(now * server.FPS) - 1)
                self.assertEqual(preview["blend"], effect in ("smoothwave", "wave", "aurora", "rainbow"))
                blob = base64.b64decode(preview["rgb"], validate=True)
                stride = n * 3
                self.assertEqual(len(blob), 26 * stride)
                for index in range(26):
                    t = (preview["tick"] + index) / server.FPS
                    expected = bytes(int(v) for bulb in server.render(s, t, n) for v in bulb)
                    self.assertEqual(blob[index * stride:(index + 1) * stride], expected)

    def test_static_and_inactive_looks_have_no_forecast(self):
        s = dict(server.DEFAULT, paused=False, capabilities={"razer": True, "bulbs": 24})
        for change in [*({"effect": e} for e in (*server.STATIC_EFFECTS, "custom")),
                       {"on": False}, {"paused": True}, {"capabilities": server.BASIC}]:
            self.assertIsNone(server.live_preview(s | change, 1_700_000_000))
