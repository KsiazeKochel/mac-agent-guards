import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from support import SCRIPTS, base_env, ps_line, run_script, sysctl_text

import resource_gate
import start_later

LAUNCHER = ["/bin/bash", os.path.join(SCRIPTS, "start-later")]


class StartLaterTest(unittest.TestCase):
    """Real start-later processes with short waits. The commands are /bin/sh one-liners; nothing is signalled,
    and the resource gate reads fixtures, not the machine."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mag-later-")
        self.state = os.path.join(self.home, "state")
        self.jobs = os.path.join(self.state, "start-later")
        self.sysctl = os.path.join(self.home, "sysctl.txt")
        self.ps = os.path.join(self.home, "ps.txt")
        self.set_sysctl()
        self.set_ps("")

    def tearDown(self):
        shutil.rmtree(self.home)

    def set_sysctl(self, **kw):
        with open(self.sysctl, "w") as fh:
            fh.write(sysctl_text(**kw))

    def set_ps(self, text):
        with open(self.ps, "w") as fh:
            fh.write(text)

    def env(self, **extra):
        return base_env(self.home, MAG_STATE_DIR=self.state, MAG_TEST_SYSCTL_FILE=self.sysctl,
                        MAG_TEST_PS_FILE=self.ps, **extra)

    def later(self, *args, **extra):
        return run_script(LAUNCHER + list(args), "", self.env(**extra))

    def log(self, name):
        with open(os.path.join(self.jobs, name + ".log")) as fh:
            return fh.read()

    def test_usage_errors(self):
        for args in ((), ("--name", "x"), ("--name", "x", "--"), ("--", "true"), ("--name", "bad name", "--", "true"),
                     ("--name", "x", "--at", "25:00", "--", "true"), ("--name", "x", "--at", "+5", "--", "true"),
                     ("--name", "x", "--gate", "medium", "--", "true"),
                     ("--name", "x", "--at", "+2h", "--deadline", "+1h", "--", "true"),
                     ("--name", "x", "--poll", "0", "--", "true"), ("--name", "x", "--bogus", "--", "true")):
            with self.subTest(args=args):
                r = self.later(*args)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("usage: start-later", r.stderr)
        self.assertFalse(os.path.exists(self.jobs))

    def test_runs_the_command_and_keeps_its_exit_code(self):
        r = self.later("--name", "job1", "--", "/bin/sh", "-c", "echo hello from the job; exit 7")
        self.assertEqual(r.returncode, 7, r.stderr)
        log = self.log("job1")
        for text in ("job1: scheduled: start", "gate none", "job1: starting: /bin/sh -c 'echo hello from the job; exit 7'",
                     "hello from the job", "job1: finished: exit code 7"):
            self.assertIn(text, log)
        self.assertFalse(os.path.exists(os.path.join(self.jobs, "job1.pid")))

    def test_waits_for_the_start_time(self):
        started = time.monotonic()
        r = self.later("--name", "job2", "--at", "+2s", "--poll", "1", "--", "/usr/bin/true")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreaterEqual(time.monotonic() - started, 1.5)

    def test_gives_up_at_the_deadline_while_the_gate_says_wait(self):
        self.set_sysctl(load1=99.0)
        marker = os.path.join(self.home, "ran")
        r = self.later("--name", "job3", "--gate", "light", "--deadline", "+2s", "--poll", "1", "--",
                       "/usr/bin/touch", marker)
        self.assertEqual(r.returncode, 75, r.stderr)
        log = self.log("job3")
        self.assertIn("job3: waiting: load1 99 > 30", log)
        self.assertEqual(log.count("waiting:"), 1)         # the same reason is logged once
        self.assertIn("job3: gave up: deadline", log)
        self.assertIn("last reason to wait: load1 99 > 30", log)
        self.assertFalse(os.path.exists(marker))
        self.assertFalse(os.path.exists(os.path.join(self.jobs, "job3.pid")))

    def test_heavy_gate_reserves_for_the_command_and_releases(self):
        seen = os.path.join(self.home, "owner-seen.json")
        lock = os.path.join(self.state, "gate", "heavy.lock")
        r = self.later("--name", "job4", "--gate", "heavy", "--", "/bin/sh", "-c",
                       'cat "$1/owner" > "$2"; cat "$3"', "sh", lock, seen,
                       os.path.join(self.jobs, "job4.pid"))
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(seen) as fh:
            owner = fh.read()
        self.assertIn('"name": "job4"', owner)
        log = self.log("job4")
        self.assertIn("job4: gate heavy: OK (RESERVED: job4 for PID", log)
        pid = log.split("RESERVED: job4 for PID ")[1].split(")")[0]
        self.assertIn(f'"pid": {pid}', owner)
        self.assertIn(f"{pid}\n", log)                    # the PID file held the waiting process
        self.assertIn("job4: resource gate: released: job4", log)
        self.assertFalse(os.path.exists(lock))

    def test_heavy_gate_waits_for_another_reservation(self):
        os.makedirs(os.path.join(self.state, "gate", "heavy.lock"))
        r = self.later("--name", "job5", "--gate", "heavy", "--deadline", "+2s", "--poll", "1", "--", "/usr/bin/true")
        self.assertEqual(r.returncode, 75)
        self.assertIn("job5: waiting: another heavy job holds the reservation", self.log("job5"))

    def test_refuses_a_second_job_with_the_same_name(self):
        os.makedirs(self.jobs)
        with open(os.path.join(self.jobs, "job6.pid"), "w") as fh:
            fh.write("4242\n")
        self.set_ps(ps_line(4242, 1, 60, "/usr/bin/python3 -I /x/scripts/start_later.py --name job6 -- /bin/true"))
        r = self.later("--name", "job6", "--", "/usr/bin/true")
        self.assertEqual(r.returncode, 2)
        self.assertIn("a job named job6 is already waiting or running (PID 4242)", r.stderr)
        # a stale PID file (the PID now belongs to another program) does not stop a new job
        self.set_ps(ps_line(4242, 1, 60, "/usr/bin/some-other-program --name job6"))
        self.assertEqual(self.later("--name", "job6", "--", "/usr/bin/true").returncode, 0)
        # another job whose command merely mentions the name is not this job
        with open(os.path.join(self.jobs, "job6.pid"), "w") as fh:
            fh.write("4242\n")
        self.set_ps(ps_line(4242, 1, 60, "/usr/bin/python3 /x/start_later.py --name other -- tool --name job6"))
        self.assertEqual(self.later("--name", "job6", "--", "/usr/bin/true").returncode, 0)

    def test_a_pid_file_being_written_counts_as_taken(self):
        os.makedirs(self.jobs)
        open(os.path.join(self.jobs, "job10.pid"), "w").close()      # created, PID not written yet
        r = self.later("--name", "job10", "--", "/usr/bin/true")
        self.assertEqual(r.returncode, 2)
        self.assertIn("a job named job10 is already waiting or running\n", r.stderr)

    def test_log_that_cannot_be_opened(self):
        r = self.later("--name", "job9", "--log", os.path.join(self.home, "no-dir", "x.log"), "--", "/usr/bin/true")
        self.assertEqual(r.returncode, 2)
        self.assertIn("cannot open the log", r.stderr)

    def test_status(self):
        self.assertIn("no jobs in", self.later("status").stdout)
        self.later("--name", "done-job", "--", "/usr/bin/true")
        with open(os.path.join(self.jobs, "waiting-job.pid"), "w") as fh:
            fh.write("4242\n")
        with open(os.path.join(self.jobs, "stale-job.pid"), "w") as fh:
            fh.write("4343\n")
        self.set_ps(ps_line(4242, 1, 60, "/usr/bin/python3 -I /x/start_later.py --name waiting-job -- /bin/true")
                    + ps_line(4343, 1, 60, "/usr/bin/vim notes.txt"))
        r = self.later("status")
        self.assertEqual(r.returncode, 0)
        self.assertIn("done-job: not running\n  last: ", r.stdout)
        self.assertIn("done-job: finished: exit code 0", r.stdout)
        self.assertIn("waiting-job: waiting or running (PID 4242)", r.stdout)
        self.assertIn("stale-job: not running (stale PID file: PID 4343 is not this job)", r.stdout)

    def test_detach_returns_at_once_and_the_job_runs(self):
        marker = os.path.join(self.home, "ran")
        r = self.later("--name", "job7", "--at", "+1s", "--detach", "--", "/bin/sh", "-c", "echo ok > \"$1\"",
                       "sh", marker)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("start-later: job7 waits in the background (PID ", r.stdout)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and (not os.path.exists(marker)
                                               or os.path.exists(os.path.join(self.jobs, "job7.pid"))):
            time.sleep(0.2)
        self.assertTrue(os.path.exists(marker))
        self.assertFalse(os.path.exists(os.path.join(self.jobs, "job7.pid")))
        self.assertIn("job7: finished: exit code 0", self.log("job7"))

    def test_missing_program(self):
        r = self.later("--name", "job8", "--", os.path.join(self.home, "no-such-program"))
        self.assertEqual(r.returncode, 127)
        self.assertIn("could not start the command", self.log("job8"))


class StopTest(unittest.TestCase):
    """The cleanup after SIGTERM, driven in-process by raising the exception the signal handler raises."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mag-later-stop-")
        self.sysctl = os.path.join(self.home, "sysctl.txt")
        with open(self.sysctl, "w") as fh:
            fh.write(sysctl_text())
        self.ps = os.path.join(self.home, "ps.txt")
        open(self.ps, "w").close()
        self.env = mock.patch.dict(os.environ, {"MAG_STATE_DIR": os.path.join(self.home, "state"),
                                                "MAG_TEST_SYSCTL_FILE": self.sysctl, "MAG_TEST_PS_FILE": self.ps})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.home)

    def opts(self, *args):
        return start_later.parse_args(["--name", "stopme"] + list(args) + ["--", "/usr/bin/true"], time.time())

    def test_stop_while_waiting(self):
        with mock.patch.object(start_later.time, "sleep", side_effect=start_later.Stopped(15)):
            self.assertEqual(start_later.run_job(self.opts("--at", "+1h")), 143)
        self.assertFalse(os.path.exists(start_later.pid_path("stopme")))
        with open(start_later.log_path("stopme")) as fh:
            self.assertIn("stopme: stopped by signal 15", fh.read())

    def test_stop_while_running_releases_the_reservation(self):
        def stopped(self):
            raise start_later.Stopped(15)
        with mock.patch.object(start_later.Job, "run_command", stopped):
            self.assertEqual(start_later.run_job(self.opts("--gate", "heavy")), 143)
        self.assertFalse(os.path.exists(resource_gate.lock_dir()))
        with open(start_later.log_path("stopme")) as fh:
            self.assertIn("resource gate: released: stopme", fh.read())


class ParseTimeTest(unittest.TestCase):
    NOW = time.mktime((2026, 3, 10, 14, 30, 0, 0, 0, -1))

    def test_forms(self):
        self.assertEqual(start_later.parse_time("now", self.NOW), self.NOW)
        self.assertEqual(start_later.parse_time("+90s", self.NOW), self.NOW + 90)
        self.assertEqual(start_later.parse_time("+2h", self.NOW), self.NOW + 7200)
        self.assertEqual(start_later.parse_time("+1d", self.NOW), self.NOW + 86400)
        self.assertEqual(start_later.parse_time("@1700000000", self.NOW), 1700000000)
        self.assertEqual(start_later.parse_time("16:05", self.NOW), time.mktime((2026, 3, 10, 16, 5, 0, 0, 0, -1)))
        self.assertEqual(start_later.parse_time("09:00", self.NOW), time.mktime((2026, 3, 11, 9, 0, 0, 0, 0, -1)))
        self.assertEqual(start_later.parse_time("2026-04-01 06:15", self.NOW),
                         time.mktime((2026, 4, 1, 6, 15, 0, 0, 0, -1)))

    def test_rejects(self):
        for text in ("24:00", "12:60", "+5", "tomorrow", "2026-13-01 10:00", "1:2", ""):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    start_later.parse_time(text, self.NOW)

    def test_default_deadline_is_twelve_hours_after_the_start(self):
        o = start_later.parse_args(["--name", "x", "--at", "+1h", "--", "true"], self.NOW)
        self.assertEqual(o["deadline"] - o["at"], 12 * 3600)


if __name__ == "__main__":
    unittest.main()
