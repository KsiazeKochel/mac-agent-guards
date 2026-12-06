"""Shared helpers for the tests. Nothing here touches real processes, disks or settings."""
import json
import os
import subprocess
import sys

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
FIXTURES = os.path.join(ROOT, "tests", "fixtures")
PYTHON = "/usr/bin/python3"
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)


def base_env(home, **extra):
    """A minimal, predictable environment: nothing inherited from the session running the tests."""
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": home, "LANG": "en_US.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1"}
    env.update({k: str(v) for k, v in extra.items()})
    return env


def bash_payload(command, tool="Bash"):
    return json.dumps({"session_id": "test", "hook_event_name": "PreToolUse", "tool_name": tool,
                       "tool_input": {"command": command}})


def run_script(argv, stdin_text, env):
    return subprocess.run(argv, input=stdin_text, text=True, capture_output=True, env=env, timeout=60)


def df_output(free_gb):
    """Text shaped like `df -k -P` with the given free space in decimal GB."""
    avail_kb = int(free_gb * 1e9 / 1024)
    return ("Filesystem 1024-blocks Used Available Capacity Mounted on\n"
            f"/dev/disk3s5 488245288 300000000 {avail_kb} 70% /System/Volumes/Data\n")
