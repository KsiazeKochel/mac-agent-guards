#!/usr/bin/python3
"""pkill-guard: refuse pattern kills that hit far more than intended on a Mac shared by several agents.

Called by pkill-guard-hook.sh with the PreToolUse JSON (Bash or Monitor tool) on stdin. Commands inside
`sh -c '...'` and `eval` are checked too. Exit 0 = allow, exit 2 = block with the
reason on stderr. A command that cannot be parsed is allowed (the shell would reject it anyway).

Rule 1 - option after the pattern (pkill, pgrep). macOS pkill and pgrep parse options with BSD getopt, which
does not permute: options end at the first argument that is not an option. `pkill -f 'watcher' -P 1` is
therefore THREE patterns, 'watcher', '-P' and '1', and with -f the pattern '1' matches almost every process
of the user. On Linux (GNU) the same command is fine, which is what makes the habit dangerous on a Mac.
An argument starting with "-" after the first pattern is refused, unless the patterns follow an explicit "--".

Rule 2 - patterns too generic for a shared machine (pkill, killall, and pgrep whose output feeds kill). A
pattern such as 'sleep 120', 'node' or 'claude' also matches the processes of every other agent and session.
It is refused when, ignoring regex punctuation, it has fewer than 3 letters or digits, or when every word in
it is a common program name, a number or a short flag (-f, -F). A pkill/pgrep scoped to one parent (-P <pid>
other than 1), process group (-g), terminal (-t) or pid file (-F) is not checked. killall without any process
name (which signals every process selected by -u or -t) is refused as well. MAG_PKILL_GENERIC=allow turns
rule 2 off.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shell_words import segments  # noqa: E402

PGREP_VALUE_OPTS = set("FGPUdgtu")   # man pgrep: -F pidfile -G gid -P ppid -U uid -d delim -g pgrp -t tty -u euid
KILLALL_VALUE_OPTS = set("utc")      # man killall: -u user -t tty -c procname
SIGNAL_NAMES = {
    "HUP", "INT", "QUIT", "ILL", "TRAP", "ABRT", "IOT", "EMT", "FPE", "KILL", "BUS", "SEGV", "SYS", "PIPE", "ALRM",
    "TERM", "URG", "STOP", "TSTP", "CONT", "CHLD", "TTIN", "TTOU", "IO", "XCPU", "XFSZ", "VTALRM", "PROF",
    "WINCH", "INFO", "USR1", "USR2",
}
COMMON_PROGRAMS = {
    "sh", "bash", "zsh", "dash", "fish", "sleep", "tail", "cat", "node", "npm", "npx", "bun", "deno", "python",
    "python3", "ruby", "perl", "java", "xargs", "make", "git", "ssh", "claude",
}
WRAPPERS = {"sudo", "exec", "command", "nohup", "time", "nice", "caffeinate", "env", "xargs"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
SHELL_TOOLS = ("Bash", "Monitor")   # Claude Code tools whose input is a shell command
MAX_NESTING = 5
WRAPPER_VALUE_OPTS = {"sudo": set("ugCDhprtU"), "nice": set("n"), "env": set("uPS"), "xargs": set("nIJLPRSsE")}
KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!", "{", "}", "time"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
REGEX_PUNCT = re.compile(r"[\s|()^$*+?.\[\]{}\\]+")
SHORT_FLAG = re.compile(r"^--?\w$")


def is_signal(arg):
    """-9, -TERM, -SIGTERM: a signal, not an option."""
    body = arg[1:]
    if body.isdigit():
        return True
    if body.startswith("SIG"):
        body = body[3:]
    return body in SIGNAL_NAMES


def program(seg):
    """(index, name) of the program a segment runs, looking through keywords, assignments and wrappers."""
    i = 0
    while i < len(seg):
        w = seg[i]
        name = os.path.basename(w)
        if w in KEYWORDS or ASSIGNMENT.match(w):
            i += 1
        elif name in WRAPPERS:
            values = WRAPPER_VALUE_OPTS.get(name, set())
            i += 1
            while i < len(seg) and (seg[i].startswith("-") or ASSIGNMENT.match(seg[i])):
                takes_value = seg[i].startswith("-") and len(seg[i]) == 2 and seg[i][1] in values
                i += 2 if takes_value else 1
        else:
            return i, name
    return None, None


def parse_options(args, value_opts, signals=True):
    """(options {letter: value}, operands, first option found after an operand or None)."""
    opts, operands, misplaced = {}, [], None
    i, ended = 0, False
    while i < len(args):
        a = args[i]
        if operands or ended:
            if not ended and misplaced is None and a.startswith("-") and len(a) > 1:
                misplaced = a
            operands.append(a)
        elif a == "--":
            ended = True
        elif a.startswith("-") and len(a) > 1:
            if signals and is_signal(a):
                pass
            else:
                body = a[1:]
                for j, ch in enumerate(body):
                    if ch in value_opts:
                        if j < len(body) - 1:
                            opts[ch] = body[j + 1:]            # -P1, -fP1
                        elif i + 1 < len(args):
                            opts[ch] = args[i + 1]            # -P 1
                            i += 1
                        else:
                            opts[ch] = ""
                        break
                    opts[ch] = True
        else:
            operands.append(a)
        i += 1
    return opts, operands, misplaced


def generic_reason(pattern):
    """Why a kill pattern is too generic for a shared machine, or None."""
    if len(re.sub(r"[^A-Za-z0-9]", "", pattern)) < 3:
        return "it has fewer than 3 letters or digits, so it matches almost any process"
    words = [w for w in REGEX_PUNCT.split(pattern) if w]
    if words and all(os.path.basename(w).lower() in COMMON_PROGRAMS or w.isdigit() or SHORT_FLAG.match(w)
                     for w in words):
        return "it names only common programs, numbers or flags, so it also matches other sessions' processes"
    return None


def scoped(opts):
    """True when pkill/pgrep options already limit the match to one parent, group, terminal or pid file."""
    parent = opts.get("P")
    if isinstance(parent, str) and parent and parent not in ("0", "1"):
        return True
    return any(k in opts for k in ("g", "t", "F"))


def inner_script(name, args):
    """The command string run by `sh -c '...'` or `eval ...`, or None."""
    if name == "eval":
        return " ".join(args)
    if name not in SHELLS:
        return None
    k = 0
    while k < len(args):
        a = args[k]
        if a in ("-o", "+o"):
            k += 2
        elif a[:1] in ("-", "+") and a not in ("-", "--"):
            if "c" in a[1:]:
                return args[k + 1] if k + 1 < len(args) else None
            k += 1
        else:
            return None
    return None


def programs_in(command, depth=0):
    """(program, arguments) of every simple command, also inside sh -c '...' and eval. ValueError if unparseable."""
    found = []
    for seg in segments(command):
        idx, name = program(seg)
        if idx is None:
            continue
        args = seg[idx + 1:]
        found.append((name, args))
        script = inner_script(name, args)
        if script and depth < MAX_NESTING:
            found += programs_in(script, depth + 1)
    return found


def check(command, generic_rule=True):
    """Message for the first problem in `command`, or None."""
    try:
        programs = programs_in(command)
    except ValueError:
        return None
    kills = any(name in ("kill", "pkill", "killall") for name, _ in programs)
    for name, args in programs:
        if name in ("pkill", "pgrep"):
            opts, patterns, misplaced = parse_options(args, PGREP_VALUE_OPTS)
            if misplaced:
                return option_after_pattern(name, patterns[0], misplaced)
            if generic_rule and (name == "pkill" or kills) and not scoped(opts):
                for p in patterns:
                    why = generic_reason(p)
                    if why:
                        return too_generic(name, p, why)
        elif name == "killall" and generic_rule:
            opts, names, _ = parse_options(args, KILLALL_VALUE_OPTS)
            if any(k in opts for k in ("l", "s", "d")) or "-help" in args:
                continue   # list signals, dry runs (-s, -d), help
            if isinstance(opts.get("c"), str):
                names = names + [opts["c"]]
            if not names:
                return ("pkill-guard: blocked. killall without a process name signals every process selected by "
                        "-u or -t, including other sessions' work. Stop the processes you started by their PID.")
            for n in names:
                why = generic_reason(n)
                if why:
                    return too_generic(name, n, why)
    return None


def option_after_pattern(name, pattern, option):
    return (f"pkill-guard: blocked. On macOS, {name} stops reading options at the first pattern (BSD getopt does "
            f"not permute), so '{option}' after the pattern '{pattern}' would become another PATTERN; with -f it "
            f"would match almost every process. Put all options before the pattern (for example "
            f"`{name} -f -P 1 'pattern'`) and put `--` before a pattern that starts with '-'. Better still, stop "
            f"the processes you started by their PID.")


def too_generic(name, pattern, why):
    return (f"pkill-guard: blocked. The {name} pattern '{pattern}' is too generic for a Mac shared by several "
            f"agents: {why}. Stop the processes you started by their PID (save $! when you start them), or look "
            f"first with `pgrep -fl '<pattern>'` and kill only the exact PIDs that are yours. A pattern with a "
            f"unique path or marker in it is accepted.")


def main():
    try:
        data = json.loads(sys.stdin.read())
    except ValueError:
        return 0
    if data.get("tool_name") not in SHELL_TOOLS:
        return 0
    command = (data.get("tool_input") or {}).get("command") or ""
    message = check(command, os.environ.get("MAG_PKILL_GENERIC", "block") != "allow")
    if not message:
        return 0
    sys.stderr.write(message + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
