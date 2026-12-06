#!/bin/bash
# resource-gate: optional Claude Code PreToolUse hook for the Bash and Monitor tools. Off unless MAG_GATE_HOOK=on.
#
# When a command starts heavy work (xcodebuild, gradlew, swift build/test, npm run build/test, cargo build, ...),
# it asks the resource gate for the class "heavy" and blocks the call with the reason while the Mac is busy or
# another heavy job runs. The hook never waits (a waiting hook stalls the session); the agent retries later.
# It fails open: unreadable measurements, a parser problem or a crash of the helper let the call through.
# Exit 0 = allow, exit 2 = block (Claude Code shows stderr to the agent).
input=$(cat)   # always drain stdin, so Claude Code never gets EPIPE
[ "${MAG_GATE_HOOK:-off}" = on ] || exit 0
case "$input" in
  *xcodebuild*|*gradle*|*swift*|*npm*|*pnpm*|*yarn*|*bun*|*npx*|*jest*|*vitest*|*mocha*|*karma*|*playwright*) ;;
  *next*|*vite*|*cargo*|*go\ *|*bazel*|*docker*|*firebase*|*mvn*|*xcrun*) ;;
  *) [ -n "${MAG_GATE_HEAVY_EXTRA:-}" ] || exit 0 ;;
esac
printf '%s' "$input" | "${MAG_PYTHON:-/usr/bin/python3}" -I "$(dirname "$0")/resource_gate.py" hook
[ $? -eq 2 ] && exit 2
exit 0
