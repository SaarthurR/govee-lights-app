import os, sys, unittest
from pathlib import Path
os.environ["GOVEE_DRY"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


class Cone(unittest.TestCase):
    def test_matches_reporter_packets(self):
        # rotating red/white stripes with a gold star, from govee-local-api#436 (verified on H6840 + H6841)
        self.assertEqual(server.encode_cone(6, [[255, 0, 0], [255, 255, 255]], 1, star=[255, 160, 0]), [
            "owABA1gBGwAyCP+gAP+gAP+gAIY=", "owH/oAD/oAD/oAD/oAD/oAACBvk=",
            "o/8BMgUC/wAA////AAAAAAAAAGg=", "MwUK/wAAAAAAAAAAAAAAAAAAAMM="])

    def test_eight_colors_fit(self):
        packets = server.encode_cone(7, [[i, i, i] for i in range(10)], 5)
        self.assertEqual(len(packets), 5)  # 4 a3 packets (8 colors max) + apply

    def test_cone_models_keep_effects(self):
        cap = server.MODELS["H6840"]
        self.assertTrue(cap["cone"]); self.assertFalse(cap["razer"])
        self.assertEqual(server.CONE_FX["wave"], 6)


if __name__ == "__main__":
    unittest.main()
