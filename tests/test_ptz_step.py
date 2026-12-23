"""Tests for the ptz_step_ms runtime setting.

No camera or network needed.
"""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import ap_gateway as ag


class PtzStepSettingsTest(unittest.TestCase):
    def _load(self, payload):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "settings.json")
            with open(path, "w") as fh:
                json.dump(payload, fh)
            with patch.object(ag, "SETTINGS_PATH", path):
                return ag._load_settings()["ptz_step_ms"]

    def test_valid_values_accepted(self):
        cases = (
            (80, 80),
            (200, 200),
            (1000, 1000),
            (350.5, 350),
            (350.7, 351),
            (350.4, 350),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                cleaned, err = ag._validate_settings({"ptz_step_ms": value})
                self.assertIsNone(err)
                self.assertEqual(cleaned["ptz_step_ms"], expected)
                self.assertIsInstance(cleaned["ptz_step_ms"], int)

    def test_out_of_range_rejected(self):
        for value in (79, 79.9, 0, -100, 1000.1, 1001, 5000):
            with self.subTest(value=value):
                cleaned, err = ag._validate_settings({"ptz_step_ms": value})
                self.assertIsNone(cleaned)
                self.assertIsNotNone(err)
                self.assertIn("80..1000", err)

    def test_non_numeric_rejected(self):
        for value in (
            "fast", None, True, False, [], {},
            float("nan"), float("inf"), float("-inf"),
        ):
            with self.subTest(value=value):
                cleaned, err = ag._validate_settings({"ptz_step_ms": value})
                self.assertIsNone(cleaned)
                self.assertIsNotNone(err)
                self.assertIn("number", err)

    def test_load_defaults_when_missing(self):
        val = self._load({})
        self.assertEqual(val, 200)
        self.assertIsInstance(val, int)

    def test_load_defaults_when_corrupt(self):
        for bad in ("fast", None, True, False, float("nan"), float("inf")):
            with self.subTest(bad=bad):
                val = self._load({"ptz_step_ms": bad})
                self.assertEqual(val, 200)
                self.assertIsInstance(val, int)

    def test_load_clamps_below_min(self):
        val = self._load({"ptz_step_ms": 10})
        self.assertEqual(val, 80)
        self.assertIsInstance(val, int)

    def test_load_clamps_above_max(self):
        val = self._load({"ptz_step_ms": 2500})
        self.assertEqual(val, 1000)
        self.assertIsInstance(val, int)

    def test_load_keeps_valid_value(self):
        val = self._load({"ptz_step_ms": 450})
        self.assertEqual(val, 450)
        self.assertIsInstance(val, int)

    def test_load_rounds_to_whole_ms(self):
        for raw, expected in ((350.5, 350), (350.7, 351), (350.4, 350)):
            with self.subTest(raw=raw):
                val = self._load({"ptz_step_ms": raw})
                self.assertEqual(val, expected)
                self.assertIsInstance(val, int)


class PtzHandlerDurationTest(unittest.TestCase):
    def _run_ptz(self, ms_query):
        import io

        class _FakeHandler(ag.Handler):
            def log_message(self, format, *args):  # noqa: A002
                pass

        handler = object.__new__(_FakeHandler)
        handler.wfile = io.BytesIO()
        sent = []
        sock = object()
        with patch.object(ag, "_live_sock", sock), \
             patch.object(ag, "_cam_acquire", return_value=False), \
             patch.object(_FakeHandler, "_send",
                          lambda self, code, *a: sent.append(code)), \
             patch.object(ag, "_ptz_repeat") as repeat:
            handler._ptz({"dir": ["1"], "ms": [ms_query]})
        return sent, repeat.call_args, json.loads(handler.wfile.getvalue())

    def test_decimal_and_integer_ms_reach_ptz_repeat(self):
        cases = (
            ("350.5", 350),
            ("350.7", 351),
            ("200", 200),
            ("10", 80),
            ("5000", 2000),
            ("fast", 400),
            ("nan", 400),
            ("inf", 400),
        )
        for ms_query, expected in cases:
            with self.subTest(ms_query=ms_query):
                sent, call, body = self._run_ptz(ms_query)
                self.assertEqual(sent, [200])
                self.assertIsNotNone(call)
                _, direction, actual_ms = call.args
                self.assertEqual(direction, 1)
                self.assertEqual(actual_ms, expected)
                self.assertIsInstance(actual_ms, int)
                self.assertEqual(body["ms"], expected)

    def test_validated_setting_round_trips_to_ptz_repeat(self):
        cleaned, err = ag._validate_settings({"ptz_step_ms": 350.5})
        self.assertIsNone(err)
        self.assertIsInstance(cleaned["ptz_step_ms"], int)
        self.assertEqual(cleaned["ptz_step_ms"], 350)
        sent, call, body = self._run_ptz(str(cleaned["ptz_step_ms"]))
        self.assertEqual(sent, [200])
        self.assertEqual(call.args[2], 350)
        self.assertEqual(body["ms"], 350)


class PtzRepeatTest(unittest.TestCase):
    def _sends(self, direction, ms):
        with patch.object(ag, "_send_pkt") as send:
            ag._ptz_repeat(object(), direction, ms)
        return send.call_count

    def test_calibration_is_sent_once(self):
        for ms in (80, 200, 2000):
            with self.subTest(ms=ms):
                self.assertEqual(self._sends(0, ms), 1)

    def test_movement_repeats_for_the_step(self):
        for direction in (1, 2, 3, 4):
            with self.subTest(direction=direction):
                self.assertGreater(self._sends(direction, 200), 1)


if __name__ == "__main__":
    unittest.main()
