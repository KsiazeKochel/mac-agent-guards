import os
import shutil
import tempfile
import time
import unittest

from support import SCRIPTS, base_env, bash_payload, df_output, run_script

HOOK = ["/bin/bash", os.path.join(SCRIPTS, "disk-guard-hook.sh")]


class DiskGuardHookTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mag-disk-")
        self.state = os.path.join(self.home, "state")

    def tearDown(self):
        shutil.rmtree(self.home)

    def call(self, command, free_gb, payload=None, **env):
        df = df_output(free_gb) if free_gb is not None else ""
        e = base_env(self.home, MAG_STATE_DIR=self.state, MAG_TEST_DF_OUTPUT=df, **env)
        return run_script(HOOK, payload if payload is not None else bash_payload(command), e)

    def assertAllowed(self, command, free_gb=25, **env):
        r = self.call(command, free_gb, **env)
        self.assertEqual(r.returncode, 0, f"{command!r} should pass; stderr: {r.stderr}")

    def assertBlocked(self, command, free_gb=25, reason=None, **env):
        r = self.call(command, free_gb, **env)
        self.assertEqual(r.returncode, 2, f"{command!r} should be blocked")
        self.assertIn("disk-guard: blocked", r.stderr)
        if reason:
            self.assertIn(reason, r.stderr)
        return r

    # -- outside LOW nothing is checked ---------------------------------------------------------------
    def test_plenty_of_space_allows_everything(self):
        self.assertAllowed("npm ci && make", free_gb=80)
        self.assertFalse(os.path.exists(os.path.join(self.state, "disk-low")))

    # -- LOW: the allowlist ---------------------------------------------------------------------------
    def test_low_allows_read_only_checks_and_cleanup(self):
        for cmd in ("ls -la", "git status && git log -3 --oneline", "git -C repo diff", "du -sh build | sort -h",
                    "rm -rf build/tmp", "find . -name '*.o' -delete", "find . -name x -exec rm {} \\;",
                    "xcrun simctl list devices", "xcrun simctl shutdown 1234", "tmutil listlocalsnapshots /",
                    "git worktree remove ../old-tree", "ps -axo pid,command | grep sim", "/bin/ls -la",
                    "kill 4242", "df -h / && echo done", "set -e; cd /tmp && ls",
                    "find . -name '*.tmp' -print0 | xargs -0 -n 20 rm -f",
                    "cat > notes.md <<'EOF'\n- a list item\nAnother line of prose\nEOF"):
            with self.subTest(cmd=cmd):
                self.assertAllowed(cmd)

    def test_low_blocks_heavy_and_unknown_commands(self):
        cases = [
            ("npm ci", "heavy work"),
            ("make", "not on the allowlist (make)"),
            ("./ls", "not on the allowlist (./ls)"),
            ("git commit -m wip", "git commit"),
            ("xcrun simctl boot 1234", "heavy work"),
            ("xcrun simctl erase 1234", "xcrun simctl erase"),
            ("tmutil thinlocalsnapshots / 60000000000 4", "tmutil thinlocalsnapshots"),
            ("echo $(make)", "make"),
            ('echo "$(cargo build)"', "heavy work"),
            ("ls # just a comment\nmake", "make"),
            ("find . -exec make {} \\;", "find -exec"),
            ("awk 'BEGIN { system(\"make\") }'", "awk program"),
            ("rg --pre ./decode foo", "rg --pre"),
            ("cat <<EOF\nnote $(make all)\nEOF", "make"),
            ("bash -c 'ls'", "bash"),
            ("sudo rm -rf /", "sudo"),
            ("ls | xargs make", "xargs make"),
            ("cat > notes.md <<'EOF'\nRemember to run npm ci later\nEOF", "heavy work"),
        ]
        for cmd, reason in cases:
            with self.subTest(cmd=cmd):
                self.assertBlocked(cmd, reason=reason)

    def test_block_message_explains_what_to_do(self):
        r = self.assertBlocked("make")
        self.assertIn("25.0 GB free", r.stderr)
        self.assertIn("LOW below 30 GB and clears at 35 GB", r.stderr)
        self.assertIn("tmutil listlocalsnapshots", r.stderr)
        self.assertIn("Write and Edit tools still work", r.stderr)

    def test_agent_cannot_touch_the_guard_state(self):
        self.call("ls", 25)   # enters LOW and creates the state directory
        self.assertBlocked(f"echo > {self.state}/ALLOW", reason="guard's own state")

    def test_extra_allowed_commands(self):
        self.assertAllowed("make lint", MAG_DISK_EXTRA_ALLOWED="make")

    # -- hysteresis -----------------------------------------------------------------------------------
    def test_hysteresis_between_low_and_clear(self):
        flag = os.path.join(self.state, "disk-low")
        self.assertBlocked("make", free_gb=25)
        self.assertTrue(os.path.exists(flag))
        self.assertBlocked("make", free_gb=32)          # recovered, but not up to the clear threshold
        self.assertAllowed("make", free_gb=36)          # clears at 35 GB
        self.assertFalse(os.path.exists(flag))
        self.assertAllowed("make", free_gb=32)          # coming from above: 32 GB is not LOW yet

    def test_custom_thresholds(self):
        self.assertBlocked("make", free_gb=45, MAG_DISK_LOW_GB=50, MAG_DISK_CLEAR_GB=60)
        self.assertBlocked("make", free_gb=55, MAG_DISK_LOW_GB=50, MAG_DISK_CLEAR_GB=60)
        self.assertAllowed("make", free_gb=61, MAG_DISK_LOW_GB=50, MAG_DISK_CLEAR_GB=60)

    def test_unknown_free_space_keeps_the_previous_state(self):
        self.assertAllowed("make", free_gb=None)        # never LOW, cannot measure: pass
        self.assertBlocked("make", free_gb=20)
        self.assertBlocked("make", free_gb=None)        # LOW before, cannot measure: stay LOW

    # -- escape hatch ---------------------------------------------------------------------------------
    def test_fresh_allow_file_lifts_the_guard(self):
        os.makedirs(self.state)
        open(os.path.join(self.state, "ALLOW"), "w").close()
        self.assertAllowed("make", free_gb=20)

    def test_stale_allow_file_is_ignored(self):
        os.makedirs(self.state)
        allow = os.path.join(self.state, "ALLOW")
        open(allow, "w").close()
        two_hours_ago = time.time() - 7200
        os.utime(allow, (two_hours_ago, two_hours_ago))
        self.assertBlocked("make", free_gb=20)

    # -- failure handling: closed while LOW, open otherwise -------------------------------------------
    def test_parser_failure_blocks_only_while_low(self):
        self.assertBlocked("ls", free_gb=20, reason="parser failed", MAG_PYTHON="/usr/bin/false")
        shutil.rmtree(self.state)
        self.assertAllowed("ls", free_gb=80, MAG_PYTHON="/usr/bin/false")

    def test_unparseable_input_blocks_only_while_low(self):
        r = self.call(None, 20, payload="{not json")
        self.assertEqual(r.returncode, 2)
        shutil.rmtree(self.state)
        r = self.call(None, 80, payload="{not json")
        self.assertEqual(r.returncode, 0)

    def test_unbalanced_quotes_block_while_low(self):
        self.assertBlocked("echo 'unterminated", free_gb=20, reason="parser")

    def test_other_tools_pass_and_monitor_is_checked(self):
        r = self.call(None, 20, payload=bash_payload("make", tool="Write"))
        self.assertEqual(r.returncode, 0)
        r = self.call(None, 20, payload=bash_payload("make", tool="Monitor"))
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
