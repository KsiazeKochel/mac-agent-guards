import json
import os
import re
import shutil
import tempfile
import unittest
from unittest import mock

from support import SCRIPTS, base_env, run_script

import usage_forecast as uf

STATUSLINE = ["/bin/bash", os.path.join(SCRIPTS, "usage-statusline")]
REPORT = ["/bin/bash", os.path.join(SCRIPTS, "usage-forecast")]
T0 = 1_800_000_000
CFG = {"target": 80, "idle_s": 1800, "late_h": 2.5, "week_late_h": 24}


def status_json(five=None, week=None):
    """The status line JSON as Claude Code documents it; rate_limits only when a window is given."""
    data = {"session_id": "s1", "model": {"id": "m", "display_name": "M"}, "cwd": "/tmp", "version": "2.1.0"}
    limits = {}
    if five:
        limits["five_hour"] = {"used_percentage": five[0], "resets_at": five[1]}
    if week:
        limits["seven_day"] = {"used_percentage": week[0], "resets_at": week[1]}
    if limits:
        data["rate_limits"] = limits
    return json.dumps(data)


def sample(t, p, r, w="five_hour"):
    return {"t": t, "w": w, "p": p, "r": r}


class StatusLineTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mag-usage-")
        self.file = os.path.join(self.home, "state", "usage-samples.jsonl")

    def tearDown(self):
        shutil.rmtree(self.home)

    def run_line(self, payload, t, *args):
        env = base_env(self.home, MAG_STATE_DIR=os.path.join(self.home, "state"), MAG_TEST_NOW=t)
        return run_script(STATUSLINE + list(args), payload, env)

    def recorded(self):
        with open(self.file) as fh:
            return [json.loads(line) for line in fh]

    def test_no_rate_limits_no_file(self):
        r = self.run_line(status_json(), T0)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "usage: no data yet"))
        self.assertFalse(os.path.exists(self.file))
        r = self.run_line("{not json", T0)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "usage: no data yet"))

    def test_records_and_prints_one_line(self):
        reset5, reset7 = T0 + 3 * 3600, T0 + 3 * 86400
        r = self.run_line(status_json((30.0, reset5), (55.5, reset7)), T0)
        self.assertEqual(r.returncode, 0, r.stderr)
        line = r.stdout.strip()
        self.assertEqual(len(r.stdout.splitlines()), 1)
        self.assertRegex(line, r"^5h 30% -> \d+% @\d\d:\d\d( \S+)* \| 7d 56% -> \d+% @[A-Z][a-z]{2} \d\d:\d\d")
        self.assertEqual(self.recorded(), [sample(T0, 30.0, reset5), sample(T0, 55.5, reset7, "seven_day")])

    def test_what_gets_recorded(self):
        reset = T0 + 3 * 3600
        self.run_line(status_json((40, reset)), T0)
        self.run_line(status_json((40, reset)), T0 + 60)            # unchanged, 1 min later: skipped
        self.run_line(status_json((35, reset)), T0 + 120)           # lower: a stale session, skipped
        self.run_line(status_json((42, reset)), T0 + 180)           # rose: recorded
        self.run_line(status_json((42, reset)), T0 + 600)           # unchanged for 7 min: recorded again
        self.run_line(status_json((3, reset + 5 * 3600)), T0 + 660)  # a new window: recorded
        self.run_line(status_json((90, T0 - 10)), T0 + 700)          # a window that already reset: skipped
        self.assertEqual([(s["t"], s["p"]) for s in self.recorded()],
                         [(T0, 40), (T0 + 180, 42), (T0 + 600, 42), (T0 + 660, 3)])

    def test_record_only_prints_nothing(self):
        r = self.run_line(status_json((40, T0 + 3600)), T0, "--record-only")
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertEqual(len(self.recorded()), 1)

    def test_unwritable_file_does_not_break_the_status_line(self):
        env = base_env(self.home, MAG_USAGE_FILE=os.path.join(self.home, "no-dir-file"), MAG_TEST_NOW=T0)
        os.mkdir(os.path.join(self.home, "no-dir-file"))           # a directory where the file should be
        r = run_script(STATUSLINE, status_json((40, T0 + 3600)), env)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.stdout.startswith("5h 40%"))

    def test_reads_nothing_but_its_input_and_its_samples(self):
        with open(os.path.join(SCRIPTS, "usage_forecast.py")) as fh:
            source = fh.read()
        for forbidden in ("import urllib", "http.client", "import socket", "subprocess", ".credentials",
                          "find-generic-password", "api.anthropic", "oauth"):
            self.assertNotIn(forbidden, source)


class ForecastTest(unittest.TestCase):
    def test_measured_pace_and_limit(self):
        reset = T0 + 2 * 3600
        s = [sample(T0 - 3600 + 600 * i, 30 + 10 * i, reset) for i in range(7)]   # 30% -> 90%, 60%/h
        f = uf.forecast(s, "five_hour", T0, CFG)
        self.assertEqual(f["state"], "LIMIT")
        self.assertAlmostEqual(f["pace"], 60.0)
        self.assertEqual(f["source"], "last 1 h 00 min")
        self.assertAlmostEqual(f["limit_at"], T0 + 600)                 # 10% left at 60%/h
        self.assertIn("LIMIT around", uf.long(f, T0))
        self.assertIn("5h 90% LIMIT ~", uf.short(f, T0))

    def test_average_since_the_window_started_without_enough_samples(self):
        reset = T0 + 3 * 3600                                           # started 2 h ago
        f = uf.forecast([sample(T0 - 60, 20, reset)], "five_hour", T0, CFG)
        self.assertEqual(f["source"], "since the window started")
        self.assertAlmostEqual(f["pace"], 10.0)
        self.assertAlmostEqual(f["projected"], 50.0)
        self.assertEqual(f["state"], "OK")

    def test_low_near_the_reset(self):
        reset = T0 + 2 * 3600
        s = [sample(T0 - 1800, 20, reset), sample(T0 - 10, 25, reset)]   # 10%/h, 45% at the reset
        f = uf.forecast(s, "five_hour", T0, CFG)
        self.assertEqual(f["state"], "LOW")
        self.assertIn("about 55% of this window will go unused", uf.long(f, T0))
        f = uf.forecast(s, "five_hour", T0, dict(CFG, late_h=1.5))
        self.assertEqual(f["state"], "OK")                               # still time to catch up

    def test_idle_when_nothing_rises(self):
        reset = T0 + 4 * 3600
        s = [sample(T0 - 3000, 20, reset), sample(T0 - 2400, 30, reset), sample(T0 - 60, 30, reset)]
        f = uf.forecast(s, "five_hour", T0, CFG)
        self.assertEqual(f["state"], "IDLE")
        self.assertIn("no new usage seen for 40 min", uf.long(f, T0))
        self.assertIn(" idle 40 min", uf.short(f, T0))

    def test_stale_lower_values_do_not_count(self):
        reset = T0 + 4 * 3600
        s = [sample(T0 - 1800, 50, reset), sample(T0 - 900, 20, reset), sample(T0 - 60, 60, reset)]
        f = uf.forecast(s, "five_hour", T0, CFG)
        self.assertEqual(f["used"], 60)
        self.assertAlmostEqual(f["pace"], 20.0)       # 50% -> 60% in 30 min

    def test_window_that_has_reset(self):
        s = [sample(T0 - 7200, 70, T0 - 3600)]
        f = uf.forecast(s, "five_hour", T0, CFG)
        self.assertEqual(f["state"], "IDLE")
        self.assertIn("no work since the reset", uf.long(f, T0))
        self.assertEqual(uf.forecast(s, "five_hour", T0 - 3000, CFG)["state"], "RESET")
        self.assertIsNone(uf.forecast(s, "seven_day", T0, CFG))

    def test_weekly_window(self):
        reset = T0 + 12 * 3600
        s = [sample(T0 - 6 * 3600, 40, reset, "seven_day"), sample(T0, 43, reset, "seven_day")]
        f = uf.forecast(s, "seven_day", T0, CFG)
        self.assertEqual((f["state"], f["source"]), ("LOW", "last 6 h 00 min"))
        f = uf.forecast(s, "seven_day", T0, dict(CFG, week_late_h=6))
        self.assertEqual(f["state"], "OK")

    def test_exit_code_precedence(self):
        self.assertEqual(uf.exit_code([{"state": "OK"}, {"state": "RESET"}]), 0)
        self.assertEqual(uf.exit_code([{"state": "IDLE"}, {"state": "OK"}]), 3)
        self.assertEqual(uf.exit_code([{"state": "LOW"}, {"state": "LIMIT"}]), 4)

    def test_prune_keeps_eight_days(self):
        home = tempfile.mkdtemp(prefix="mag-usage-prune-")
        try:
            path = os.path.join(home, "samples.jsonl")
            old = [sample(T0 - 9 * 86400 + i, 10, T0 - 9 * 86400 + 3600) for i in range(50)]
            with mock.patch.object(uf, "PRUNE_BYTES", 1000):
                uf.append(path, old, T0)
                uf.append(path, [sample(T0, 20, T0 + 3600)], T0)
            self.assertEqual(uf.read_samples(path), [sample(T0, 20, T0 + 3600)])
            self.assertFalse(os.path.exists(path + ".lock"))
        finally:
            shutil.rmtree(home)


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mag-usage-report-")
        self.file = os.path.join(self.home, "samples.jsonl")

    def tearDown(self):
        shutil.rmtree(self.home)

    def report(self, t, samples=None, **extra):
        if samples is not None:
            with open(self.file, "w") as fh:
                fh.write("".join(json.dumps(s) + "\n" for s in samples))
        return run_script(REPORT, "", base_env(self.home, MAG_USAGE_FILE=self.file, MAG_TEST_NOW=t, **extra))

    def test_no_data(self):
        r = self.report(T0)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no samples yet", r.stdout)

    def test_ok_low_idle_limit(self):
        reset = T0 + 4 * 3600
        busy = [sample(T0 - 3600 + 600 * i, 10 + 4 * i, reset) for i in range(7)]   # 24%/h -> limit
        r = self.report(T0, busy)
        self.assertEqual(r.returncode, 4, r.stdout)
        self.assertIn("5-hour window: 34% used", r.stdout)
        self.assertIn("pace 24.0%/h (last 1 h 00 min)", r.stdout)
        self.assertIn("-> LIMIT around", r.stdout)
        steady = [sample(T0 - 3600 + 600 * i, 10 + 2 * i, reset) for i in range(7)]  # 12%/h -> 70%
        r = self.report(T0, steady)
        self.assertEqual(r.returncode, 0, r.stdout)
        r = self.report(T0 + 2 * 3600, steady)                       # no samples for 2 h
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn("IDLE: no new usage seen for 2 h 00 min", r.stdout)
        self.assertIn("note: no recent samples", r.stdout)
        r = self.report(T0, steady, MAG_USAGE_TARGET_PCT=75, MAG_USAGE_LATE_H=5)
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn("LOW: about 30% of this window will go unused", r.stdout)
        self.assertTrue(all(re.match(r"^[ -~]*$", line) for line in r.stdout.splitlines()))   # ASCII only


if __name__ == "__main__":
    unittest.main()
