import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
from scipy.io import wavfile

from scripts.asmr_peak_windows import SR, summarize


class PeakWindowsTest(unittest.TestCase):
    def test_split_blocks_and_window_sensitivity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder in ("details", "layers", "guides"):
                (root / folder).mkdir()
            guide = np.full((1920, 2), 0.125, dtype=np.float32)
            blocks = []
            for key in ("steady", "burst"):
                voice = np.zeros_like(guide)
                # A 10 ms burst crossing a frame boundary passes only the shortest window.
                if key == "burst":
                    voice[237:717, 1] = 0.1875
                else:
                    voice[:, 0] = 0.1875
                wavfile.write(root / "layers" / f"{key}-voice.wav", SR, voice)
                wavfile.write(root / "guides" / f"{key}.wav", SR, guide)
                blocks.append(dict(id=key, cues=[dict(status="replaced", start=0, end=0.04)]))
            blocks.append(dict(id="control", cues=[dict(status="rejected")]))
            blocks[0]["cues"].append(dict(status="replaced", start=0, end=0.01))
            (root / "details" / "item.json").write_text(json.dumps(blocks), encoding="utf8")
            self.assertEqual(summarize(root), dict(
                evaluated=2, excluded=1, above_2db_by_ms={10: 2, 20: 1, 40: 1},
                any_window=2, all_windows=1,
            ))
