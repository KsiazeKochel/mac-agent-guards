#!/usr/bin/python3
"""disk-guard: decide whether one Bash call may run while the disk is LOW.

Called by disk-guard-hook.sh only when free space is below the threshold. Reads the PreToolUse JSON on stdin
and prints exactly one line: "OK" or "BLOCK <reason>". Anything else (a crash, a missing interpreter) is
treated by the hook as a block, because the guard fails closed while the disk is low.

The rule is an allowlist, not a denylist: heavy work mostly runs through wrappers (npm scripts, *.sh, make
targets, task runners) that no list of forbidden commands can enumerate. Two checks:

1. heavy patterns anywhere in the raw text, so that they are also caught inside quotes, find -exec,
   awk programs and here-documents;
2. the first word of every simple command (including commands inside $(...), `...` and <(...)) must be on
   the allowlist of read-only checks and cleanup commands; find -exec and xargs must run an allowlisted
   program, awk must not run commands, rg must not use --pre.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shell_words import segments  # noqa: E402

HEAVY = re.compile(
    r"xcodebuild|simctl\s+(create|clone|boot|install)|gradlew?\b|\bditto\s|\bnpm\s|\bnpx\s|\bpnpm\s|\byarn\s"
    r"|\bbun\s|\bnode\s|\.sh\b|swift\s+(build|test|package)|git\s+(worktree\s+add|clone|archive|fetch|pull)"
    r"|\bfirebase\s|\btar\s|\brsync\b|\bcp\s|\bmv\s|\bcurl\s|\bwget\s|\bpython|\bpip3?\s|\bdocker\s"
    r"|\bbrew\s|\bcargo\s")

ALLOWED = {
    # read-only checks
    "ls", "cat", "head", "tail", "grep", "egrep", "fgrep", "rg", "wc", "df", "du", "stat", "readlink", "realpath",
    "file", "pwd", "echo", "printf", "date", "which", "test", "[", "[[", "true", "false", ":", "sort", "uniq",
    "cut", "tr", "awk", "sed", "basename", "dirname", "find", "jq", "diff", "ps", "pgrep", "lsof", "uptime",
    "vm_stat", "sysctl", "id", "whoami", "uname", "sw_vers", "mount", "read",
    # shell state
    "cd", "export", "unset", "set", "exit",
    # cleaning up after yourself
    "rm", "rmdir", "kill",
}
SYSTEM_DIRS = {"/bin", "/usr/bin", "/sbin", "/usr/sbin"}
GIT_READ_ONLY = {"status", "log", "diff", "show", "rev-parse", "branch", "ls-files", "grep", "blame"}
GIT_WORKTREE = {"list", "remove", "prune"}
SIMCTL = {"list", "shutdown", "delete"}
TMUTIL = {"listlocalsnapshots", "listlocalsnapshotdates"}
KEYWORDS = {"if", "then", "else", "elif", "fi", "while", "until", "do", "done", "esac", "!", "{", "}", "time"}
NON_COMMANDS = {"for", "case", "select", "in"}
REDIRECTS = {"<<<", "<<-", "&>>", ">>", "<<", ">&", "<&", "<>", ">|", "&>", ">", "<"}
FIND_EXEC = {"-exec", "-execdir", "-ok", "-okdir"}
XARGS_VALUE_OPTS = set("EIJLPRSns")   # man xargs (BSD): options that take a value
SHELL_TOOLS = ("Bash", "Monitor")    # Claude Code tools whose input is a shell command
AWK_EXEC = re.compile(r"system\s*\(|getline|\|\s*\"|\|&")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?=")


def command_words(seg):
    """Words of a segment from its program on: without keywords, assignments and leading redirections."""
    i = 0
    while i < len(seg):
        w = seg[i]
        if w in KEYWORDS or ASSIGNMENT.match(w):
            i += 1
        elif w in REDIRECTS:
            i += 2
        elif w.isdigit() and i + 1 < len(seg) and seg[i + 1] in REDIRECTS:
            i += 3
        else:
            break
    return seg[i:]


def program_allowed(word, extra):
    if "/" in word:
        return os.path.dirname(word) in SYSTEM_DIRS and os.path.basename(word) in ALLOWED
    return word in ALLOWED or word in extra


def segment_problem(words, extra):
    """None if this simple command may run while the disk is low, otherwise a short reason."""
    if not words or words[0] in NON_COMMANDS:
        return None
    w = os.path.basename(words[0]) if os.path.dirname(words[0]) in SYSTEM_DIRS else words[0]
    if w == "git":
        rest = words[1:]
        while rest and rest[0] in ("-C", "--no-pager"):
            rest = rest[2:] if rest[0] == "-C" else rest[1:]
        if rest and rest[0] in GIT_READ_ONLY:
            return None
        if len(rest) > 1 and rest[0] == "worktree" and rest[1] in GIT_WORKTREE:
            return None
        return "git " + (rest[0] if rest else "")
    if w == "xcrun":
        if len(words) > 2 and words[1] == "simctl" and words[2] in SIMCTL:
            return None
        return "xcrun " + " ".join(words[1:3])
    if w == "xargs":
        k = 1
        while k < len(words) and words[k].startswith("-") and words[k] != "--":
            takes_value = len(words[k]) == 2 and words[k][1] in XARGS_VALUE_OPTS
            k += 2 if takes_value else 1
        if k < len(words) and words[k] == "--":
            k += 1
        inner = segment_problem(words[k:], extra)
        return "xargs " + inner if inner else None
    if w == "tmutil":
        if len(words) > 1 and words[1] in TMUTIL:
            return None
        return "tmutil " + (words[1] if len(words) > 1 else "")
    if not program_allowed(words[0], extra):
        return words[0]
    if w == "awk" and any(AWK_EXEC.search(a) for a in words[1:]):
        return "awk program that runs commands"
    if w == "rg" and any(a == "--pre" or a.startswith("--pre=") for a in words[1:]):
        return "rg --pre"
    if w == "find":
        for k, a in enumerate(words):
            if a in FIND_EXEC:
                inner = segment_problem(words[k + 1:k + 2], extra)
                if inner or k + 1 >= len(words):
                    return "find " + a + " " + (inner or "")
    return None


def verdict(command, extra=(), protected=()):
    """None if `command` may run while the disk is low, otherwise the reason. ValueError if unparseable."""
    for path in protected:
        if path and path in command:
            return "the command touches the guard's own state; only the user lifts the guard"
    m = HEAVY.search(command)
    if m:
        return "heavy work (" + m.group(0).strip() + ")"
    for seg in segments(command):
        problem = segment_problem(command_words(seg), extra)
        if problem:
            return "not on the allowlist (" + problem.strip() + ")"
    return None


def state_dir_spellings(state_dir, home):
    """Ways a command can name the state directory (absolute, ~, $HOME, ${HOME})."""
    if not state_dir:
        return []
    found = [state_dir]
    if home and state_dir.startswith(home.rstrip("/") + "/"):
        rest = state_dir[len(home.rstrip("/")):]
        found += ["~" + rest, "$HOME" + rest, "${HOME}" + rest]
    return found


def main():
    data = json.loads(sys.stdin.read())
    if data.get("tool_name") not in SHELL_TOOLS:
        print("OK")
        return
    command = (data.get("tool_input") or {}).get("command") or ""
    extra = set(os.environ.get("MAG_DISK_EXTRA_ALLOWED", "").split())
    protected = state_dir_spellings(os.environ.get("MAG_STATE_DIR", ""), os.environ.get("HOME", ""))
    reason = verdict(command, extra, protected)
    print("OK" if reason is None else "BLOCK " + reason)


if __name__ == "__main__":
    main()
