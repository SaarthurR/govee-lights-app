"""Chase, march and fire jump on an even beat, even when a frame goes out a little late."""
import os
import random
import unittest

os.environ.update(GOVEE_DRY="1", PORT="8772", GOVEE_FAKE_LIGHTS="2")
import server as app


class EvenSteps(unittest.TestCase):
    def test_every_jump_waits_the_same_number_of_frames(self):
        rnd = random.Random(1)
        for effect in ("chase", "march", "fire"):
            for speed in (0.3, 0.45, 0.7, 1, 1.7):
                p = dict(app.DEFAULT, effect=effect, colors=[[255, 0, 0], [0, 160, 40], [255, 255, 255]], speed=speed, amount=.1)
                # frame k is due at k/FPS but leaves up to 35 ms late, as on a busy computer
                frames = [app.render(p, k / app.FPS + rnd.uniform(0, .035), 30) for k in range(400)]
                if effect == "fire":  # random flicker: check the beat it changes on, not the colors
                    frames = [app.ticked(k / app.FPS + rnd.uniform(0, .035), speed * 10) for k in range(400)]
                jumps = [k for k in range(1, len(frames)) if frames[k] != frames[k - 1]]
                gaps = {b - a for a, b in zip(jumps, jumps[1:])}
                self.assertEqual(len(gaps), 1, f"{effect} at speed {speed}: uneven gaps {gaps}")


if __name__ == "__main__":
    unittest.main()
