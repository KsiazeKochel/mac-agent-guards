import os
import plistlib
import shutil
import tempfile
import unittest
from unittest import mock

from support import FIXTURES, PYTHON, SCRIPTS, base_env, run_script

import orphans

SCRIPT = os.path.join(SCRIPTS, "orphans.py")
SIM = "11111111-2222-3333-4444-555555555555"
TEST_SIM = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"


class OrphanReportTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mag-orph-")
        with open(os.path.join(FIXTURES, "ps.txt")) as fh:
            ps_text = fh.read().replace("@HOME@", self.home)
        self.ps = os.path.join(self.home, "ps.txt")
        with open(self.ps, "w") as fh:
            fh.write(ps_text)
        device = os.path.join(self.home, "Library", "Developer", "CoreSimulator", "Devices", SIM)
        os.makedirs(device)
        with open(os.path.join(device, "device.plist"), "wb") as fh:
            plistlib.dump({"name": "iPhone 17", "UDID": SIM}, fh)
        self.actions = os.path.join(self.home, "actions.txt")

    def tearDown(self):
        shutil.rmtree(self.home)

    def env(self):
        return base_env(self.home, MAG_TEST_PS_FILE=self.ps, MAG_TEST_LSOF_FILE=os.path.join(FIXTURES, "lsof.txt"),
                        MAG_TEST_UID=501, MAG_TEST_ACTIONS_FILE=self.actions)

    def run_orphans(self, *args):
        return run_script([PYTHON, "-I", SCRIPT] + list(args), "", self.env())

    def test_report_lists_every_category_and_changes_nothing(self):
        r = self.run_orphans()
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        self.assertIn("(report only, nothing is changed)", out)
        self.assertIn("Firebase emulators: 3 orphaned worker(s), 1 with a live parent, 2 emulator CLI(s)", out)
        self.assertIn("PID 101  up 5h12m  793 MB  ORPHAN, --clean stops it", out)
        self.assertIn("PID 104  up 1h00m  585 MB  ORPHAN of user 502, report only", out)
        self.assertIn("PID 2100  up 1d2h  detached emulator CLI", out)
        self.assertIn("iOS simulators running: 2", out)
        self.assertIn(f'{SIM} "iPhone 17"  up 3h00m  no process outside the simulator uses it', out)
        self.assertIn(f"to stop: xcrun simctl shutdown {SIM})", out)
        self.assertIn(f"{TEST_SIM} \"?\"  up 20m  used by 1 process(es) outside the simulator", out)
        self.assertIn(f"xcrun simctl --set '{self.home}/Library/Developer/XCTestDevices' shutdown {TEST_SIM}", out)
        self.assertIn("Android emulators running: 1", out)
        self.assertIn("PID 5000  AVD Pixel_8_API_35  up 2h00m  2.4 GB  parent gone", out)
        self.assertIn("Dev servers listening on TCP: 2", out)
        self.assertIn("PID 6000  port 5173  up 4h00m  117 MB  parent gone", out)
        self.assertIn("PID 6001  port 8000  up 30m  97 MB  parent 555", out)
        self.assertIn("Orphaned sleep / tail -f / shell loops older than 1h00m: 4", out)
        for pid, what in ((7000, "orphaned sleep"), (7002, "orphaned tail -f"), (7003, "orphaned shell loop"),
                          (7004, "orphaned shell script from a temporary directory")):
            self.assertIn(f"PID {pid}  ", out)
            self.assertIn(what, out)
        for pid in (7001, 7005, 7006, 6002, 8000):
            self.assertNotIn(f"PID {pid} ", out)
        self.assertIn("Gradle/Kotlin daemons: 2 using 1.4 GB", out)
        self.assertNotIn("--clean:", out)
        self.assertFalse(os.path.exists(self.actions))

    def test_clean_stops_only_certain_orphans_of_this_user_by_pid(self):
        r = self.run_orphans("--clean")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-- --clean: 2 certain orphan(s) to stop", r.stdout)
        self.assertIn("PID 101: sent SIGTERM", r.stdout)
        self.assertIn("PID 102: sent SIGTERM", r.stdout)
        with open(self.actions) as fh:
            self.assertEqual(fh.read(), "kill -TERM 101\nkill -TERM 102\n")

    def test_clean_skips_a_pid_that_changed(self):
        stale = orphans.Proc(101, 1, 501, 100, 1000, "java -jar something-else.jar")
        with mock.patch.dict(os.environ, self.env(), clear=True):
            lines = orphans.stop([stale], 501)
        self.assertEqual(lines, ["  PID 101: skipped, it is no longer the same orphaned process"])
        self.assertFalse(os.path.exists(self.actions))

    def test_usage_error(self):
        self.assertEqual(self.run_orphans("--kill-all").returncode, 2)

    def test_etime_parsing(self):
        self.assertEqual(orphans.parse_etime("05"), 5)
        self.assertEqual(orphans.parse_etime("02:03"), 123)
        self.assertEqual(orphans.parse_etime("01:02:03"), 3723)
        self.assertEqual(orphans.parse_etime("2-01:02:03"), 2 * 86400 + 3723)


if __name__ == "__main__":
    unittest.main()
