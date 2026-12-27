"""Offline tests for the weekly GDELT reading. Run python3 -m unittest test_gdelt."""

import datetime as dt
import os
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import generate_snapshot as gen


HERE = Path(__file__).resolve().parent
END = dt.date(2026, 12, 21)
START = END - dt.timedelta(days=90)


def point(day, value):
    return {"date": day.strftime("%Y%m%dT000000Z"), "value": value}


def daily():
    # Equal counts of 2 and 4 average to 3, or 40 on the configured 1–6 scale.
    return [point(START + dt.timedelta(days=i), 2.0 if i < 45 else 4.0)
            for i in range(90)]


def timeline(points):
    return {"timeline": [{"series": "Volume Intensity", "data": points}]}


class GdeltTests(unittest.TestCase):
    def setUp(self):
        quiet = patch("sys.stdout", new_callable=StringIO)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.config = gen.load_json(HERE / "config.json")
        self.gdelt = self.config["gdelt"]
        get = patch.object(gen, "http_get_json")
        sleep = patch.object(gen.time, "sleep")
        self.addCleanup(get.stop)
        self.addCleanup(sleep.stop)
        self.get = get.start()
        self.sleep = sleep.start()

    def read(self, fallback=35.4):
        return gen.violence_value(self.gdelt, mock=False, end_date=END, fallback=fallback)

    def test_equal_to_previous_value_is_still_observed(self):
        self.get.return_value = timeline(daily())
        self.assertEqual(self.read(fallback=40.0), (40.0, True))
        self.get.assert_called()

    def test_excludes_incomplete_end_day(self):
        self.get.return_value = timeline(daily() + [point(END, 20.0)])
        self.assertEqual(self.read(), (40.0, True))

    def test_accepts_current_timeline_with_80_percent_coverage(self):
        # A live DOC 2.0 probe returned 73 points including the trailing
        # incomplete day: 72 of 90 complete days, with both boundaries present.
        rows = [p for i, p in enumerate(daily()) if i % 5 != 3]
        self.assertEqual(len(rows), 72)
        self.get.return_value = timeline(rows + [point(END, 20.0)])
        with redirect_stdout(StringIO()) as log:
            self.assertEqual(self.read(), (40.0, True))
        self.assertIn("72/90d", log.getvalue())

    def test_recovers_from_transient_failure(self):
        for exc in (HTTPError(self.gdelt["endpoint"], 429, "Too Many Requests", {}, None),
                    RuntimeError("HTTP 429 :: Too Many Requests"),
                    TimeoutError("timed out")):
            with self.subTest(error=type(exc).__name__):
                self.sleep.reset_mock()
                self.get.side_effect = [exc, timeline(daily())]
                self.assertEqual(self.read(), (40.0, True))
                self.sleep.assert_called()

    def test_respects_server_delay_after_previous_retry_budget(self):
        exc = HTTPError(self.gdelt["endpoint"], 429, "Too Many Requests",
                        {"Retry-After": "150"}, None)
        self.get.side_effect = [exc] * 6 + [timeline(daily())]
        self.assertEqual(self.read(), (40.0, True))
        self.assertEqual(self.sleep.call_count, 6)
        self.assertTrue(all(call.args[0] >= 150 for call in self.sleep.call_args_list))

    def test_http_date_or_excessive_retry_after(self):
        exc = HTTPError(self.gdelt["endpoint"], 429, "Too Many Requests",
                        {"Retry-After": "Thu, 01 Jan 1970 00:03:00 GMT"}, None)
        with patch.object(gen.time, "time", return_value=0):
            self.assertGreaterEqual(gen.gdelt_retry_after(exc), 180)
        exc.headers["Retry-After"] = "3600"
        self.get.side_effect = exc
        self.assertEqual(self.read(), (35.4, False))
        self.sleep.assert_not_called()
        self.get.assert_called_once()

    def test_public_log_omits_raw_errors_and_urls(self):
        exc = HTTPError("https://example.invalid/?api_key=PRIVATE_MARKER", 429,
                        "PRIVATE_MARKER", {"Retry-After": "30"}, None)
        self.get.side_effect = [exc, RuntimeError("PRIVATE_MARKER"), timeline(daily())]
        with redirect_stdout(StringIO()) as log:
            self.assertEqual(self.read(), (40.0, True))
        self.assertIn("HTTP 429", log.getvalue())
        self.assertNotIn("PRIVATE_MARKER", log.getvalue())

    def test_bounded_source_read(self):
        from io import BytesIO
        self.assertEqual(gen.read_limited(BytesIO(b"abc"), 3), "abc")
        with self.assertRaises(ValueError):
            gen.read_limited(BytesIO(b"abcd"), 3)

    def test_insufficient_or_duplicate_series_carries_prior(self):
        points = daily()
        too_sparse = [p for i, p in enumerate(points) if i % 5 != 3 and i != 1]
        self.assertEqual(len(too_sparse), 71)
        for label, rows in {
            "empty": [],
            "missing start": points[1:],
            "missing end": points[:-1],
            "below 80 percent": too_sparse,
            "duplicate": points[:30] + points[29:],
            "duplicate hides gap": points[:30] + points[29:30] + points[31:],
            "partial day hides gap": points[1:] + [point(END, 4.0)],
        }.items():
            with self.subTest(case=label):
                self.get.return_value = timeline(rows)
                self.assertEqual(self.read(), (35.4, False))

    def test_invalid_point_carries_prior(self):
        day = START + dt.timedelta(days=30)
        bad_points = [{"date": "invalid", "value": 2.0}, {"date": point(day, 2)["date"]}]
        bad_points.extend(point(day, v) for v in (None, True, float("nan"), float("inf"), -1.0))
        for bad in bad_points:
            with self.subTest(point=bad):
                rows = daily()
                rows[30] = bad
                self.get.return_value = timeline(rows)
                self.assertEqual(self.read(), (35.4, False))

    def test_no_prior_and_no_data_stops_publication(self):
        self.get.return_value = timeline([])
        with self.assertRaises(SystemExit):
            self.read(fallback=None)

    @patch.dict(os.environ, {"FRED_API_KEY": "offline-test"})
    @patch.object(gen, "economy_value", return_value=56.7)
    @patch.object(gen, "polarization_value", return_value=(85.0, True))
    def test_stale_weeks_keep_last_observation_date(self, _voteview, _fred):
        curated = gen.load_json(HERE / "curated.json")
        args = SimpleNamespace(date=END, mock=False, weeks=None, backfill=False)
        self.get.return_value = timeline(daily())
        prior = gen.build_snapshot(self.config, curated, None, args)
        self.assertEqual(prior["factors"]["violence"]["method"], "live")
        self.get.side_effect = TimeoutError("source unavailable")
        for week in (1, 2):
            args.date = END + dt.timedelta(weeks=week)
            snapshot = gen.build_snapshot(self.config, curated, prior, args)
            reading = snapshot["factors"]["violence"]
            self.assertEqual(snapshot["asOf"], args.date.isoformat())
            self.assertEqual(reading["method"], "stale")
            self.assertEqual(reading["currentValue"], 40.0)
            self.assertEqual(reading["asOf"], (END - dt.timedelta(days=1)).isoformat())
            self.assertEqual(reading["history"][-1], {"date": args.date.isoformat(), "value": 40.0})
            prior = snapshot


if __name__ == "__main__":
    unittest.main()
