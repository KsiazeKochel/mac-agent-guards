#!/bin/bash
# pkill-guard: Claude Code PreToolUse hook for the Bash tool.
#
# Refuses pkill/pgrep with an option after the pattern (on macOS it silently becomes another pattern) and pattern
# kills that are too generic for a Mac shared by several agents. The rules are in pkill_guard.py.
# A command without pkill, pgrep or killall passes without starting Python.
# Exit 0 = allow, exit 2 = block (Claude Code shows stderr to the agent).
input=$(cat)   # always drain stdin, so Claude Code never gets EPIPE
case "$input" in
  *pkill*|*pgrep*|*killall*) ;;
  *) exit 0 ;;
esac
printf '%s' "$input" | "${MAG_PYTHON:-/usr/bin/python3}" -I "$(dirname "$0")/pkill_guard.py"
