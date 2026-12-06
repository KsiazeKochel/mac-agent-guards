#!/usr/bin/python3
"""api-key-guard: find places that can make Claude Code bill an API key instead of your subscription.

Checks, without ever printing a value:
  1. environment: ANTHROPIC_API_KEY and ANTHROPIC_AUTH_TOKEN,
  2. Claude Code settings: apiKeyHelper and env.ANTHROPIC_API_KEY / env.ANTHROPIC_AUTH_TOKEN in settings.json and
     settings.local.json of the config directory ($CLAUDE_CONFIG_DIR or ~/.claude), ~/.claude, the project's
     .claude/ directory and the managed settings file,
  3. shell startup files (~/.zshenv, ~/.zprofile, ~/.zshrc, ~/.zlogin, ~/.bash_profile, ~/.bashrc, ~/.profile,
     also under $ZDOTDIR): a line that assigns one of those variables.

Modes:
  api_key_guard.py --hook                       SessionStart hook: reads the hook JSON on stdin; when something
                                                is found, prints a warning for the user (systemMessage) and for
                                                the model (additionalContext). Always exits 0.
                                                MAG_API_KEY_GUARD=off silences it.
  api_key_guard.py --check [--config-dir DIR] [--project DIR]
                                                for launchers: exit 0 = clean, 1 = something found (reasons on
                                                stderr), 2 = usage error.
"""
import json
import os
import re
import sys

VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
SETTINGS_NAMES = ("settings.json", "settings.local.json")
MANAGED_SETTINGS = ("/Library/Application Support/ClaudeCode/managed-settings.json",
                    "/etc/claude-code/managed-settings.json")
SHELL_FILES = (".zshenv", ".zprofile", ".zshrc", ".zlogin", ".bash_profile", ".bashrc", ".profile")
ASSIGN = re.compile(r"^[ \t]*(?:export[ \t]+)?(ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN)=", re.M)


def shown(path, home):
    if home and path.startswith(home.rstrip("/") + "/"):
        return "~" + path[len(home.rstrip("/")):]
    return path


def settings_problems(path, label):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as e:
        return [f"settings: {label} cannot be read ({e.__class__.__name__})"]
    try:
        data = json.loads(text)
    except ValueError:
        # Claude Code will not load a broken file, but a key must not hide in one either.
        return [f"settings: {label} is not valid JSON and mentions {k}"
                for k in ("apiKeyHelper",) + VARS if k in text]
    if not isinstance(data, dict):
        return []
    found = []
    if data.get("apiKeyHelper"):
        found.append(f"settings: {label} sets apiKeyHelper")
    env = data.get("env")
    if isinstance(env, dict):
        found += [f"settings: {label} sets env.{k}" for k in VARS if k in env]
    return found


def find_problems(environ, home, config_dir, project_dir, managed_paths):
    problems = []
    for v in VARS:
        if v in environ:
            problems.append(f"environment: {v} is set" + ("" if environ[v] else " (to an empty value)"))

    candidates = []
    for d in (config_dir, os.path.join(home, ".claude")):
        candidates += [os.path.join(d, n) for n in SETTINGS_NAMES]
    if project_dir:
        candidates += [os.path.join(project_dir, ".claude", n) for n in SETTINGS_NAMES]
    candidates += list(managed_paths)
    seen = set()
    for path in candidates:
        if not os.path.isfile(path):
            continue
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        problems += settings_problems(path, shown(path, home))

    dirs = [home] + ([environ["ZDOTDIR"]] if environ.get("ZDOTDIR") else [])
    seen = set()
    for d in dirs:
        for name in SHELL_FILES:
            path = os.path.join(d, name)
            real = os.path.realpath(path)
            if real in seen or not os.path.isfile(path):
                continue
            seen.add(real)
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    names = sorted(set(ASSIGN.findall(fh.read())))
            except OSError:
                continue
            for v in names:
                problems.append(f"shell: {shown(path, home)} assigns {v}")
    return problems


def gather(config_dir=None, project_dir=None):
    environ = os.environ
    home = environ.get("HOME") or os.path.expanduser("~")
    config_dir = config_dir or environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")
    override = environ.get("MAG_MANAGED_SETTINGS")
    managed = override.split(os.pathsep) if override else MANAGED_SETTINGS
    return find_problems(environ, home, config_dir, project_dir, managed)


def hook_mode():
    raw = sys.stdin.read()   # always drain stdin
    if os.environ.get("MAG_API_KEY_GUARD", "on") == "off":
        return 0
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = {}
    project = os.environ.get("CLAUDE_PROJECT_DIR") or (data.get("cwd") if isinstance(data, dict) else None)
    problems = gather(project_dir=project)
    if not problems:
        return 0
    listing = "\n".join("  - " + p for p in problems)
    out = {
        "systemMessage": ("api-key-guard: this session may be billed to an API key instead of your "
                          "subscription:\n" + listing + "\nRemove the entry or variable if that is not intended "
                          "(set MAG_API_KEY_GUARD=off if it is)."),
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": ("api-key-guard found API key sources for this session (" + "; ".join(problems)
                                  + "). Tell the user once that usage may be billed to an API account rather than "
                                  "their subscription. Never print, read or look up the key values."),
        },
    }
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


def check_mode(argv):
    config_dir = project = None
    i = 0
    while i < len(argv):
        if argv[i] in ("--config-dir", "--project") and i + 1 < len(argv):
            if argv[i] == "--config-dir":
                config_dir = argv[i + 1]
            else:
                project = argv[i + 1]
            i += 2
        else:
            sys.stderr.write("usage: api_key_guard.py --check [--config-dir DIR] [--project DIR]\n")
            return 2
    problems = gather(config_dir, project or os.getcwd())
    if not problems:
        return 0
    sys.stderr.write("api-key-guard: Claude Code may use an API key instead of your subscription:\n")
    for p in problems:
        sys.stderr.write("  - " + p + "\n")
    sys.stderr.write("Remove the entry or variable, or unset it in the launcher before starting Claude Code.\n")
    return 1


def main(argv):
    if argv[:1] == ["--hook"]:
        return hook_mode()
    if argv[:1] == ["--check"]:
        return check_mode(argv[1:])
    sys.stderr.write("usage: api_key_guard.py --hook | --check [--config-dir DIR] [--project DIR]\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
