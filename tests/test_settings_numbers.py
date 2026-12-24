"""Settings refuse numbers that are not numbers; file names keep their label."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import ap_gateway as ag  # noqa: E402

NUMERIC = ("facewatch_interval_sec", "motion_thresh", "clip_sec",
           "clip_cooldown_sec", "alert_start_hour", "alert_end_hour",
           "alert_cooldown_sec", "snap_retention_days", "ptz_step_ms")
BAD = (True, False, float("nan"), float("inf"), float("-inf"), 10 ** 400,
       "nan", None, [])


class SettingsNumbersTest(unittest.TestCase):
    def test_saving_refuses_them(self):
        for key in NUMERIC:
            for bad in BAD:
                with self.subTest(key=key, bad=str(bad)[:8]):
                    cleaned, error = ag._validate_settings({key: bad})
                    self.assertIsNone(cleaned)
                    self.assertIn(key, error)

    def test_a_damaged_file_falls_back_to_the_default(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "settings.json")
            with patch.object(ag, "SETTINGS_PATH", path):
                for key in NUMERIC:
                    for bad in BAD:
                        with open(path, "w") as fh:
                            json.dump({key: bad}, fh)
                        with self.subTest(key=key, bad=str(bad)[:8]):
                            self.assertEqual(ag._load_settings()[key],
                                             ag.DEFAULT_SETTINGS[key])

    def test_good_values_still_pass(self):
        cleaned, error = ag._validate_settings(
            {"clip_sec": 12, "alert_start_hour": 23, "motion_thresh": 7.5})
        self.assertIsNone(error)
        self.assertEqual((cleaned["clip_sec"], cleaned["alert_start_hour"],
                          cleaned["motion_thresh"]), (12, 23, 7.5))


class SameSecondNamesTest(unittest.TestCase):
    def test_label_survives_the_suffix(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(ag, "SNAP_DIR", folder), \
                patch.object(ag, "cordoba_now",
                             lambda: datetime(2026, 12, 23, 21, 0, 5)):
            for src in ("auto", "manual"):
                names = [ag._save_snapshot(b"x", src=src) for _ in range(3)]
                self.assertEqual(names, [
                    f"{ag.UID}-20261223-210005-{src}{n}.jpg"
                    for n in ("", "-2", "-3")])
            self.assertEqual({(s["name"].split("-")[4].split(".")[0], s["src"])
                              for s in ag._list_shots()},
                             {("auto", "auto"), ("manual", "manual")})

    def test_clip_label_survives_too(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(ag, "SNAP_DIR", folder):
            stem = f"{ag.UID}-20261223-210005"
            for want in ("-auto-face.mp4", "-auto-face-2.mp4"):
                name = ag._free_name(stem + "-auto-face", ".mp4")
                self.assertEqual(name, stem + want)
                open(os.path.join(folder, name), "w").close()
            self.assertEqual({(s["src"], s["face"]) for s in ag._list_shots()},
                             {("auto", True)})


if __name__ == "__main__":
    unittest.main()
