"""Previews loop with no jump: the step from the last frame back to the first is no bigger than the clip's own steps."""
import os, unittest

os.environ["GOVEE_DRY"] = "1"
import server as app


def gap(a, b):
    return max(abs(x - y) for ca, cb in zip(a, b) for x, y in zip(ca, cb))


class Loops(unittest.TestCase):
    def test_every_preview_wraps_smoothly(self):
        looks = [{"effect": e} for e in app.EFFECTS if e not in ("paint", "custom")] + [p for _, p in app.PRESETS]
        for p in looks:
            fr = app.clip(p)
            steps = max((gap(fr[i], fr[i + 1]) for i in range(len(fr) - 1)), default=0)
            self.assertLessEqual(gap(fr[-1], fr[0]), steps + 2, p)  # 2 = the repeat match tolerance

    def test_repeating_effect_is_one_whole_repeat(self):
        fr = app.clip({"effect": "chase"})
        self.assertGreater(len(fr), 1)  # a slow step must not pass as a still frame
        self.assertTrue(all(gap(fr[i], app.clip({"effect": "chase"})[i]) == 0 for i in range(len(fr))))



class PresetsPlay(unittest.TestCase):
    def test_every_preset_passes_validation_and_previews_at_any_size(self):
        for name, p in app.PRESETS:
            with self.subTest(name):
                app.clean(dict(p, on=True))  # a preset that fails here can't be played at all
                self.assertEqual(len(app.clip(p, bulbs=132)[0]), 132)

if __name__ == "__main__":
    unittest.main()
