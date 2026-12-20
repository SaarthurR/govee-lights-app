"""Live forecasts carry the same RGB bytes and time grid as the lights."""
import base64
import unittest

import server


class LivePreview(unittest.TestCase):
    def test_forecast_matches_each_light_tick(self):
        now = 1_700_000_000.116
        for drawing, n, fps in ((True, 48, 6), (False, 132, 12)):
            cap = {"drawing": drawing, "razer": not drawing, "bulbs": n}
            for effect in ("smoothwave", "wave", "aurora", "rainbow", "chase", "march", "twinkle", "shimmer"):
                with self.subTest(effect=effect, drawing=drawing):
                    s = dict(server.DEFAULT, effect=effect, paused=False, capabilities=cap)
                    preview = server.live_preview(s, now)
                    self.assertEqual(preview["at"], now * 1000)
                    self.assertEqual(preview["fps"], fps)
                    self.assertEqual(preview["tick"], int(now * fps) - 1)
                    self.assertNotIn("blend", preview)
                    blob = base64.b64decode(preview["rgb"], validate=True)
                    stride = n * 3
                    self.assertEqual(len(blob), (3 * fps + 2) * stride)
                    for index in range(3 * fps + 2):
                        t = (preview["tick"] + index) / fps
                        expected = bytes(int(v) for bulb in server.render(s, t, n) for v in bulb)
                        self.assertEqual(blob[index * stride:(index + 1) * stride], expected)

    def test_static_and_inactive_looks_have_no_forecast(self):
        s = dict(server.DEFAULT, paused=False, capabilities={"razer": True, "bulbs": 24})
        for change in [*({"effect": e} for e in (*server.STATIC_EFFECTS, "custom")),
                       {"on": False}, {"paused": True}, {"capabilities": server.BASIC}]:
            self.assertIsNone(server.live_preview(s | change, 1_700_000_000))
