import os
import shutil
import tempfile
import unittest

from support import SCRIPTS, base_env, bash_payload, run_script

HOOK = ["/bin/bash", os.path.join(SCRIPTS, "pkill-guard-hook.sh")]


class PkillGuardHookTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mag-pkill-")

    def tearDown(self):
        shutil.rmtree(self.home)

    def call(self, command, payload=None, **env):
        return run_script(HOOK, payload if payload is not None else bash_payload(command),
                          base_env(self.home, **env))

    def test_option_after_pattern_is_blocked(self):
        for cmd in ("pkill -f 'watcher' -P 1", "pgrep -f watcher -P 1", "pkill -f my-watch.sh -u me",
                    "sudo -u root pkill -f my-watch.sh -9"):
            with self.subTest(cmd=cmd):
                r = self.call(cmd)
                self.assertEqual(r.returncode, 2)
                self.assertIn("would become another PATTERN", r.stderr)

    def test_well_formed_and_specific_commands_pass(self):
        for cmd in ("pkill -f -P 1 'my-watch.sh'", "pgrep -fl 'sleep 120'", "pkill -9 -f build-runner-7f3a",
                    "pkill -f -- -weird-leading-dash", "pkill -P 4242 sleep", "killall Simulator",
                    "killall -s node", "kill 4242", "echo pkill -f x -P 1", "git commit -m 'pkill -f x -P 1'",
                    "pgrep -f 'tail -F' | wc -l", "bash -c 'pkill -f -P 1 my-watch.sh'"):
            with self.subTest(cmd=cmd):
                r = self.call(cmd)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_generic_patterns_are_blocked(self):
        for cmd in ("pkill -f 'sleep 120'", "pkill claude", "pkill -f x", "killall node", "killall -9 -m 'python3'",
                    "kill $(pgrep -f 'sleep 120')", "pgrep -f 'tail -F' | xargs kill", "pkill -P 1 sleep",
                    "nohup pkill -f node &", "bash -c \"pkill -f 'sleep 120'\"", "sh -c 'killall node'",
                    "zsh -lc 'pkill -f node'", "bash -o pipefail -c 'pkill claude'", "eval 'pkill -f sleep'",
                    "find . -name x | xargs sh -c 'killall node'"):
            with self.subTest(cmd=cmd):
                r = self.call(cmd)
                self.assertEqual(r.returncode, 2)
                self.assertIn("too generic", r.stderr)

    def test_nested_option_after_pattern_is_blocked(self):
        r = self.call("bash -c \"pkill -f 'watcher' -P 1\"")
        self.assertEqual(r.returncode, 2)
        self.assertIn("would become another PATTERN", r.stderr)

    def test_monitor_tool_is_checked(self):
        r = self.call(None, payload=bash_payload("pkill -f 'tail -F'", tool="Monitor"))
        self.assertEqual(r.returncode, 2)

    def test_killall_without_a_name_is_blocked(self):
        r = self.call("killall -u me")
        self.assertEqual(r.returncode, 2)
        self.assertIn("without a process name", r.stderr)

    def test_generic_rule_can_be_turned_off_but_not_the_getopt_rule(self):
        self.assertEqual(self.call("pkill -f 'sleep 120'", MAG_PKILL_GENERIC="allow").returncode, 0)
        self.assertEqual(self.call("pkill -f x -P 1", MAG_PKILL_GENERIC="allow").returncode, 2)

    def test_other_tools_and_bad_input_pass(self):
        self.assertEqual(self.call(None, payload=bash_payload("pkill -f x -P 1", tool="Write")).returncode, 0)
        self.assertEqual(self.call(None, payload="{pkill not json").returncode, 0)
        self.assertEqual(self.call("pkill -f 'unterminated").returncode, 0)


if __name__ == "__main__":
    unittest.main()
