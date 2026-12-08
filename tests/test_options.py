"""Ask option cards: Claude's suggested looks are cleaned, previewed and never applied by the server."""
import json
import os
import unittest

os.environ.update(GOVEE_DRY="1", PORT="8772", GOVEE_FAKE_LIGHTS="2")
import server as app


class OptionChecks(unittest.TestCase):
    def test_cleans_drops_and_caps(self):
        raw = [{"name": "  Ember   glow ", "settings": {"effect": "fire", "colors": [[255, 80, 0]], "speed": 9, "on": False, "brightness": 5}},
               {"name": "Bad", "settings": {"effect": "nope"}},
               {"name": "No effect", "settings": {"colors": [[1, 2, 3]]}},
               {"settings": {"effect": "wave"}}] + [{"name": f"W{i}", "settings": {"effect": "wave"}} for i in range(5)]
        out = app.ask_options(raw)
        self.assertEqual(len(out), 4)
        name, look, frames = out[0]
        self.assertEqual(name, "Ember glow")
        self.assertEqual(look["speed"], 5.0)  # clamped
        self.assertNotIn("on", look); self.assertNotIn("brightness", look)  # trying an option never turns lights off or dims them
        self.assertTrue(frames and len(frames[0]) == 24)
        self.assertEqual([o[0] for o in out[1:]], ["W0", "W1", "W2"])
        self.assertEqual(app.ask_options(None), [])

    def test_schema_allows_options(self):
        schema = json.loads(app.ASK_SCHEMA)
        self.assertEqual(schema["properties"]["options"]["maxItems"], 4)
        self.assertNotIn("options", schema["required"])


if __name__ == "__main__":
    unittest.main()
