import json
import os
import shutil
import tempfile
import unittest

from support import PYTHON, SCRIPTS, base_env, run_script

GUARD = os.path.join(SCRIPTS, "api_key_guard.py")
LAUNCHER = ["/bin/bash", os.path.join(SCRIPTS, "api-key-guard.sh")]
DUMMY = "dummy-not-a-real-key-0000"   # must never appear in any output


class ApiKeyGuardTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mag-key-")
        self.project = os.path.join(self.home, "project")
        os.makedirs(os.path.join(self.project, ".claude"))
        os.makedirs(os.path.join(self.home, ".claude"))
        self.managed = os.path.join(self.home, "managed-settings.json")

    def tearDown(self):
        shutil.rmtree(self.home)

    def env(self, **extra):
        return base_env(self.home, MAG_MANAGED_SETTINGS=self.managed, **extra)

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)

    def hook(self, **extra):
        payload = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": self.project})
        return run_script([PYTHON, "-I", GUARD, "--hook"], payload, self.env(**extra))

    def check(self, *args, **extra):
        return run_script(LAUNCHER + ["--project", self.project] + list(args), "", self.env(**extra))

    def assertNoSecret(self, result):
        self.assertNotIn(DUMMY, result.stdout + result.stderr)

    def test_clean_setup_is_silent(self):
        r = self.hook()
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        r = self.check()
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_environment_variable(self):
        r = self.hook(ANTHROPIC_API_KEY=DUMMY)
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertIn("environment: ANTHROPIC_API_KEY is set", out["systemMessage"])
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("Never print", out["hookSpecificOutput"]["additionalContext"])
        self.assertNoSecret(r)
        r = self.check(ANTHROPIC_AUTH_TOKEN=DUMMY)
        self.assertEqual(r.returncode, 1)
        self.assertIn("ANTHROPIC_AUTH_TOKEN is set", r.stderr)
        self.assertNoSecret(r)

    def test_settings_files(self):
        self.write(os.path.join(self.home, ".claude", "settings.json"),
                   json.dumps({"apiKeyHelper": "/usr/local/bin/print-key"}))
        self.write(os.path.join(self.project, ".claude", "settings.local.json"),
                   json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": DUMMY}}))
        self.write(self.managed, json.dumps({"env": {"ANTHROPIC_API_KEY": DUMMY}}))
        r = self.check()
        self.assertEqual(r.returncode, 1)
        self.assertIn("~/.claude/settings.json sets apiKeyHelper", r.stderr)
        self.assertIn("~/project/.claude/settings.local.json sets env.ANTHROPIC_AUTH_TOKEN", r.stderr)
        self.assertIn("managed-settings.json sets env.ANTHROPIC_API_KEY", r.stderr)
        self.assertNoSecret(r)

    def test_separate_config_dir_and_broken_json(self):
        config = os.path.join(self.home, "other-config")
        self.write(os.path.join(config, "settings.json"), '{"apiKeyHelper": "x", ')
        r = self.check(CLAUDE_CONFIG_DIR=config)
        self.assertEqual(r.returncode, 1)
        self.assertIn("~/other-config/settings.json is not valid JSON and mentions apiKeyHelper", r.stderr)
        r = self.check("--config-dir", config)
        self.assertEqual(r.returncode, 1)

    def test_shell_startup_files(self):
        self.write(os.path.join(self.home, ".zshrc"), f"alias ll='ls -l'\n  export ANTHROPIC_API_KEY={DUMMY}\n")
        self.write(os.path.join(self.home, ".bashrc"), "# ANTHROPIC_API_KEY=only-a-comment\n")
        r = self.check()
        self.assertEqual(r.returncode, 1)
        self.assertIn("~/.zshrc assigns ANTHROPIC_API_KEY", r.stderr)
        self.assertNotIn(".bashrc", r.stderr)
        self.assertNoSecret(r)

    def test_hook_can_be_silenced(self):
        r = self.hook(ANTHROPIC_API_KEY=DUMMY, MAG_API_KEY_GUARD="off")
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_usage_error(self):
        r = run_script(LAUNCHER + ["--bogus"], "", self.env())
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
