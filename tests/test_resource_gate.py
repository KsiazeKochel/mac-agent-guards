import json
import os
import shutil
import tempfile
import time
import unittest

from support import PYTHON, SCRIPTS, base_env, bash_payload, ps_line, run_script, sysctl_text

import resource_gate

GATE = ["/bin/bash", os.path.join(SCRIPTS, "resource-gate")]
HOOK = ["/bin/bash", os.path.join(SCRIPTS, "resource-gate-hook.sh")]
T0 = 1_800_000_000          # "now" in these tests
SELF = 900                  # the PID that stands for the caller


class GateFixture(unittest.TestCase):
    """A state directory, a sysctl fixture and a process table; nothing reads or changes the machine."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mag-gate-")
        self.state = os.path.join(self.home, "state")
        self.sysctl = os.path.join(self.home, "sysctl.txt")
        self.ps = os.path.join(self.home, "ps.txt")
        self.lock = os.path.join(self.state, "gate", "heavy.lock")
        self.now = T0
        # pid: (ppid, started at, command). 900 -> 800 -> 700 is the caller's chain.
        self.procs = {
            700: (1, T0 - 7200, "/usr/bin/python3 -I start_later.py --name nightly -- claude -p test"),
            800: (700, T0 - 3600, "claude -p test"),
            900: (800, T0 - 1, "/usr/bin/python3 -I resource_gate.py check heavy"),
            4242: (1, T0 - 600, "/bin/bash ./other-job.sh"),
            5000: (1, T0 - 86400, "/usr/bin/java -Xmx2g org.gradle.launcher.daemon.bootstrap.GradleDaemon 8.9"),
            5001: (1, T0 - 60, "/bin/zsh -c xcodebuild test -scheme Demo"),
        }
        self.set_sysctl()

    def tearDown(self):
        shutil.rmtree(self.home)

    def set_sysctl(self, **kw):
        with open(self.sysctl, "w") as fh:
            fh.write(sysctl_text(**kw))

    def write_ps(self):
        with open(self.ps, "w") as fh:
            for pid, (ppid, start, command) in sorted(self.procs.items()):
                fh.write(ps_line(pid, ppid, self.now - start, command))

    def env(self, **extra):
        self.write_ps()
        return base_env(self.home, MAG_STATE_DIR=self.state, MAG_TEST_SYSCTL_FILE=self.sysctl,
                        MAG_TEST_PS_FILE=self.ps, MAG_TEST_SELF_PID=SELF, MAG_TEST_NOW=self.now, **extra)

    def gate(self, *args, **extra):
        return run_script(GATE + list(args), "", self.env(**extra))

    def owner(self):
        with open(os.path.join(self.lock, "owner")) as fh:
            return json.load(fh)


class MeasurementTest(GateFixture):
    def test_light_and_heavy_pass_with_room(self):
        r = self.gate("check", "light")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip(), "OK light: load1 2, load5 2, free memory 60%, swap 1000 MB")
        self.assertEqual(self.gate("check", "heavy", "nightly").returncode, 0)

    def test_thresholds(self):
        cases = [
            (dict(load1=31.0), "light", "load1 31 > 30"),                       # 3 x 10 CPUs
            (dict(free=15), "light", "free memory 15% < 20%"),
            (dict(swap_mb=20000.0, free=25), "light", "swap 20000 MB > 16384 MB while free memory 25% < 30%"),
            (dict(load5=20.0), "heavy", "load5 20 >= 20 (heavy work needs less)"),   # 2 x 10 CPUs
        ]
        for kw, cls, reason in cases:
            with self.subTest(kw=kw):
                self.set_sysctl(**kw)
                r = self.gate("check", cls)
                self.assertEqual((r.returncode, r.stdout.strip()), (1, "WAIT: " + reason))

    def test_swap_alone_and_load5_do_not_stop_light_work(self):
        self.set_sysctl(swap_mb=20000.0, free=35, load5=25.0)
        self.assertEqual(self.gate("check", "light").returncode, 0)

    def test_thresholds_from_the_environment(self):
        self.set_sysctl(load1=8.0, free=50)
        self.assertEqual(self.gate("check", "light", MAG_GATE_LOAD1_MAX=6).returncode, 1)
        self.assertEqual(self.gate("check", "light", MAG_GATE_MEM_FREE_MIN=55).returncode, 1)
        self.assertEqual(self.gate("check", "light", MAG_GATE_LOAD1_MAX=9).returncode, 0)

    def test_unreadable_measurements_mean_wait(self):
        for skip, reason in ((("vm.loadavg",), "cannot read the load average"),
                             (("hw.ncpu",), "cannot read the number of CPUs"),
                             (("vm.swapusage",), "cannot read swap usage"),
                             (("kern.memorystatus_level",), "cannot read free memory")):
            with self.subTest(skip=skip):
                self.set_sysctl(skip=skip)
                r = self.gate("check", "light")
                self.assertEqual(r.returncode, 1)
                self.assertIn(reason, r.stdout)

    def test_memory_pressure_fallback(self):
        fake = os.path.join(self.home, "memory_pressure")
        with open(fake, "w") as fh:
            fh.write("#!/bin/sh\necho 'Pageouts: 1'\necho 'System-wide memory free percentage: 41%'\n")
        os.chmod(fake, 0o755)
        self.set_sysctl(skip=("kern.memorystatus_level",))
        r = self.gate("check", "light", MAG_TEST_MEMORY_PRESSURE_CMD=fake)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("free memory 41%", r.stdout)
        r = self.gate("status", MAG_TEST_MEMORY_PRESSURE_CMD=fake)
        self.assertIn("(free memory from memory_pressure)", r.stdout)

    def test_hanging_memory_pressure_is_cut_off(self):
        self.set_sysctl(skip=("kern.memorystatus_level",))
        started = time.monotonic()
        r = self.gate("check", "light", MAG_TEST_MEMORY_PRESSURE_CMD="/bin/sleep 30", MAG_GATE_MEM_TIMEOUT_S=1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot read free memory", r.stdout)

    def test_usage_errors(self):
        for args in (("check",), ("check", "medium"), ("check", "heavy", "bad name"), ("reserve", "x"),
                     ("reserve", "x", "abc"), ("reserve", "x", "0"), ("release",), ("bogus",)):
            with self.subTest(args=args):
                self.assertEqual(self.gate(*args).returncode, 2)
        r = self.gate("reserve", "job", "31337")
        self.assertEqual(r.returncode, 2)
        self.assertIn("PID 31337 is not running", r.stderr)


class ReservationTest(GateFixture):
    def test_one_heavy_job_at_a_time(self):
        r = self.gate("reserve", "build-a", "4242")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "RESERVED: build-a for PID 4242"))
        o = self.owner()
        self.assertEqual((o["name"], o["pid"], o["at"], o["ttl"]), ("build-a", 4242, T0, 1200))
        self.assertEqual(o["start"], T0 - 600)
        r = self.gate("reserve", "build-b", "4242")
        self.assertEqual(r.returncode, 1)
        self.assertIn("REFUSED: build-a (PID 4242, reserved 0 min ago, TTL 20 min)", r.stdout)
        r = self.gate("check", "heavy", "build-b")
        self.assertEqual(r.returncode, 1)
        self.assertIn("another heavy job holds the reservation: build-a", r.stdout)
        self.assertEqual(self.gate("check", "heavy", "build-a").returncode, 0)   # its own reservation
        self.assertEqual(self.gate("check", "light").returncode, 0)              # light work is not reserved

    def test_takeover_only_when_owner_dead_and_ttl_passed(self):
        self.assertEqual(self.gate("reserve", "build-a", "4242").returncode, 0)
        self.now = T0 + 25 * 60                       # TTL passed, owner alive: still held
        self.assertEqual(self.gate("reserve", "build-b", "4242").returncode, 1)
        del self.procs[4242]                          # owner gone, TTL passed: taken over
        self.procs[4343] = (1, T0, "/bin/bash ./b.sh")
        r = self.gate("reserve", "build-b", "4343")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.owner()["name"], "build-b")

    def test_dead_owner_within_ttl_keeps_the_reservation(self):
        self.assertEqual(self.gate("reserve", "build-a", "4242").returncode, 0)
        del self.procs[4242]
        self.now = T0 + 5 * 60
        self.assertEqual(self.gate("reserve", "build-b", "700").returncode, 1)

    def test_reused_pid_does_not_keep_a_reservation(self):
        self.assertEqual(self.gate("reserve", "build-a", "4242").returncode, 0)
        self.now = T0 + 25 * 60
        self.procs[4242] = (1, T0 + 20 * 60, "/usr/bin/some-other-program")   # same PID, started later
        self.assertEqual(self.gate("reserve", "build-b", "700").returncode, 0)

    def test_max_hold(self):
        self.assertEqual(self.gate("reserve", "build-a", "4242").returncode, 0)
        self.now = T0 + 2 * 3600
        self.assertEqual(self.gate("reserve", "build-b", "700", MAG_GATE_MAX_HOLD_H=1).returncode, 0)

    def test_custom_ttl(self):
        self.assertEqual(self.gate("reserve", "build-a", "4242", MAG_GATE_TTL_MIN=5).returncode, 0)
        del self.procs[4242]
        self.now = T0 + 6 * 60
        self.assertEqual(self.gate("reserve", "build-b", "700").returncode, 0)

    def test_release(self):
        self.assertEqual(self.gate("release", "build-a").stdout.strip(), "nothing reserved")
        self.gate("reserve", "build-a", "4242")
        r = self.gate("release", "build-b")
        self.assertEqual(r.returncode, 1)
        self.assertIn("belongs to build-a; left alone", r.stdout)
        self.assertTrue(os.path.isdir(self.lock))
        r = self.gate("release", "build-a")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "released: build-a"))
        self.assertFalse(os.path.exists(self.lock))

    def test_reservation_of_an_ancestor_is_the_callers_own(self):
        self.assertEqual(self.gate("reserve", "nightly", "700").returncode, 0)
        self.assertEqual(self.gate("check", "heavy").returncode, 0)          # caller 900 runs under PID 700
        r = self.gate("reserve", "inner-step", "900")
        self.assertEqual(r.returncode, 0)
        self.assertIn("runs under the reservation of its ancestor nightly", r.stdout)
        self.assertEqual(self.owner()["name"], "nightly")                   # not replaced

    def test_lock_without_owner_file(self):
        os.makedirs(self.lock)
        r = self.gate("reserve", "build-b", "700")
        self.assertEqual(r.returncode, 1)
        self.assertIn("being written", r.stdout)
        ten_minutes_ago = time.time() - 600
        os.utime(self.lock, (ten_minutes_ago, ten_minutes_ago))
        self.assertEqual(self.gate("reserve", "build-b", "700").returncode, 0)

    def test_concurrent_takeover_is_refused(self):
        self.gate("reserve", "build-a", "4242")
        del self.procs[4242]
        self.now = T0 + 25 * 60
        os.mkdir(os.path.join(self.state, "gate", "takeover.lock"))         # someone else is taking over
        r = self.gate("reserve", "build-b", "700")
        self.assertEqual(r.returncode, 1)
        self.assertIn("taking the reservation over", r.stdout)


class HeavyProcessTest(GateFixture):
    def test_a_running_build_blocks_heavy_work_only(self):
        self.procs[6000] = (1, T0 - 120, "/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test "
                                         "-scheme Demo")
        r = self.gate("check", "heavy")
        self.assertEqual(r.returncode, 1)
        self.assertIn("another heavy job is running: PID 6000", r.stdout)
        self.assertEqual(self.gate("check", "light").returncode, 0)

    def test_gradle_client_counts_but_an_idle_daemon_does_not(self):
        self.assertEqual(self.gate("check", "heavy").returncode, 0)          # GradleDaemon, zsh -c text: no
        self.procs[6001] = (1, T0 - 30, "/usr/bin/java -classpath gradle-wrapper.jar "
                                        "org.gradle.wrapper.GradleWrapperMain assembleDebug")
        self.assertIn("PID 6001", self.gate("check", "heavy").stdout)

    def test_the_callers_own_chain_is_not_another_job(self):
        self.procs[800] = (700, T0 - 3600, "npm run build")
        self.assertEqual(self.gate("check", "heavy").returncode, 0)

    def test_status_is_read_only_and_complete(self):
        self.procs[6000] = (1, T0 - 120, "npm run test:e2e")
        self.gate("reserve", "build-a", "4242")
        before = sorted(os.listdir(os.path.join(self.state, "gate")))
        r = self.gate("status")
        self.assertEqual(r.returncode, 0, r.stderr)
        for text in ("measurements: load1 2, load5 2, free memory 60%, swap 1000 MB",
                     "light needs load1 <= 30, free memory >= 20%", "heavy also needs load5 < 20",
                     "light: OK", "heavy: WAIT: another heavy job holds the reservation: build-a",
                     "reservation: build-a (PID 4242", "valid", "heavy process: PID 6000  npm run test:e2e"):
            self.assertIn(text, r.stdout)
        self.assertEqual(sorted(os.listdir(os.path.join(self.state, "gate"))), before)


class HeavyCommandTest(unittest.TestCase):
    def test_heavy_commands(self):
        for cmd in ("xcodebuild test -scheme App", "cd ios && xcodebuild -scheme App build", "./gradlew assembleDebug",
                    "cd android && ./gradlew :app:testDebugUnitTest", "swift build", "swift test --parallel",
                    "npm test", "npm run build", "npm run test:e2e -- --headed", "npm run e2e", "pnpm build",
                    "yarn test", "bun test", "npx playwright test", "npx vitest run", "pnpm exec jest",
                    "cargo build --release", "go test ./...", "docker build .", "docker buildx build .",
                    "xcrun simctl boot 1234", "xcrun xcodebuild -scheme App", "firebase emulators:exec 'npm test'",
                    "nohup npm test > log 2>&1 &", "bash -c 'npm run build'", "time ./gradlew build",
                    "env CI=1 npm test", "mvn package", "next build", "bazel test //...",
                    "npm --prefix functions test", "npm -w web run build", "pnpm -C app build",
                    "yarn --cwd web test", "cargo +nightly build", "npm --workspaces run test", "swift build --package-path watchdog",
                    "npx vitest run --reporter=verbose"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(resource_gate.heavy_in_command(cmd), cmd)

    def test_light_commands(self):
        for cmd in ("ls -la", "git commit -m 'run xcodebuild later'", "echo npm test", "xcodebuild -version",
                    "xcodebuild -list", "./gradlew --stop", "./gradlew --version", "npm ci", "npm install",
                    "npm run dev", "npm run lint", "swift --version", "go version", "cargo fmt",
                    "xcrun simctl list devices", "xcrun simctl shutdown all", "firebase deploy --only hosting",
                    "grep -r xcodebuild .", "make", "echo 'unterminated", "npm run test:watch",
                    "npx vitest --watch", "jest --watchAll", "npm test -- --watch", "npm --prefix functions run dev", "npx vitest watch",
                    "npm run build-watch"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(resource_gate.heavy_in_command(cmd), cmd)

    def test_extra_heavy_programs(self):
        self.assertIsNone(resource_gate.heavy_in_command("make all"))
        self.assertEqual(resource_gate.heavy_in_command("make all", {"make"}), "make")

    def test_process_command_lines(self):
        cases = {
            "/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild test -scheme A": True,
            "node /usr/local/lib/node_modules/npm/bin/npm-cli.js run build": True,
            "node /repo/node_modules/vitest/vitest.mjs run": True,
            "npm test": True,
            "/bin/bash ./gradlew assembleDebug": True,
            "/usr/bin/java org.gradle.wrapper.GradleWrapperMain build": True,
            "/usr/bin/java org.gradle.launcher.daemon.bootstrap.GradleDaemon 8.9": False,
            "/bin/zsh -c xcodebuild test": False,
            "node /opt/homebrew/bin/firebase emulators:start": False,
            "pgrep -fl xcodebuild": False,
        }
        for command, heavy in cases.items():
            with self.subTest(command=command):
                self.assertEqual(bool(resource_gate.heavy_process_call(command)), heavy)


class HookTest(GateFixture):
    def hook(self, command, payload=None, session="aaaa-1111", **extra):
        if payload is None:
            data = json.loads(bash_payload(command))
            data["session_id"] = session
            payload = json.dumps(data)
        return run_script(HOOK, payload, self.env(**extra))

    def test_off_by_default(self):
        self.set_sysctl(load1=99.0)
        self.assertEqual(self.hook("xcodebuild test").returncode, 0)

    def test_blocks_heavy_work_while_busy(self):
        self.set_sysctl(load1=99.0)
        r = self.hook("cd ios && xcodebuild test -scheme App", MAG_GATE_HOOK="on")
        self.assertEqual(r.returncode, 2)
        self.assertIn("resource-gate: blocked - heavy work (xcodebuild) has to wait", r.stderr)
        self.assertIn("Reason: load1 99 > 30.", r.stderr)
        self.assertIn("Do not start it another way", r.stderr)
        self.assertEqual(self.hook("ls -la", MAG_GATE_HOOK="on").returncode, 0)
        self.assertEqual(self.hook("npm run lint", MAG_GATE_HOOK="on").returncode, 0)

    def test_blocks_while_another_build_runs(self):
        self.procs[6000] = (1, T0 - 120, "xcodebuild test -scheme Demo")
        r = self.hook("./gradlew assembleDebug", MAG_GATE_HOOK="on")
        self.assertEqual(r.returncode, 2)
        self.assertIn("another heavy job is running: PID 6000", r.stderr)

    def test_start_grant_closes_the_race_between_sessions(self):
        self.assertEqual(self.hook("npm test", MAG_GATE_HOOK="on").returncode, 0)
        o = self.owner()
        self.assertEqual((o["name"], o["pid"], o["ttl"]), ("session-aaaa1111", 0, 120))
        self.now = T0 + 30
        r = self.hook("swift build", session="bbbb-2222", MAG_GATE_HOOK="on")
        self.assertEqual(r.returncode, 2)
        self.assertIn("holds the reservation: session-aaaa1111 (no process", r.stderr)
        self.assertEqual(self.hook("swift build", MAG_GATE_HOOK="on").returncode, 0)    # same session
        self.now = T0 + 200                                                             # grant expired
        self.assertEqual(self.hook("swift build", session="bbbb-2222", MAG_GATE_HOOK="on").returncode, 0)

    def test_runs_under_a_launchers_reservation(self):
        self.gate("reserve", "nightly", "700")
        self.assertEqual(self.hook("npm test", MAG_GATE_HOOK="on").returncode, 0)
        self.assertEqual(self.owner()["name"], "nightly")

    def test_fails_open(self):
        self.set_sysctl(skip=("vm.loadavg",))
        self.assertEqual(self.hook("npm test", MAG_GATE_HOOK="on").returncode, 0)
        self.set_sysctl(load1=99.0)
        self.assertEqual(self.hook("npm test", MAG_GATE_HOOK="on", MAG_PYTHON="/usr/bin/false").returncode, 0)
        self.assertEqual(self.hook(None, payload="{npm not json", MAG_GATE_HOOK="on").returncode, 0)
        self.assertEqual(self.hook("npm test 'unterminated", MAG_GATE_HOOK="on").returncode, 0)

    def test_other_tools_pass_and_monitor_is_checked(self):
        self.set_sysctl(load1=99.0)
        write = bash_payload("npm test", tool="Write")
        self.assertEqual(self.hook(None, payload=write, MAG_GATE_HOOK="on").returncode, 0)
        monitor = bash_payload("npm test", tool="Monitor")
        self.assertEqual(self.hook(None, payload=monitor, MAG_GATE_HOOK="on").returncode, 2)

    def test_extra_heavy_programs_in_the_hook(self):
        self.set_sysctl(load1=99.0)
        self.assertEqual(self.hook("make all", MAG_GATE_HOOK="on").returncode, 0)
        self.assertEqual(self.hook("make all", MAG_GATE_HOOK="on", MAG_GATE_HEAVY_EXTRA="make").returncode, 2)


if __name__ == "__main__":
    unittest.main()
