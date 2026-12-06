---
description: Report emulators, simulators, dev servers and loops left running on this Mac
argument-hint: "[--clean]"
disable-model-invocation: true
---

Report what agents left running on this Mac. Arguments: "$ARGUMENTS"

1. Run the report with the Bash tool. It is read-only:

   `/usr/bin/python3 -I "${CLAUDE_PLUGIN_ROOT}/scripts/orphans.py"`

2. Summarize it for the user in a few lines: what is a certain orphan, what only might be one, and roughly how
   much memory it holds. Quote PIDs, UDIDs and ports exactly as the report prints them.

3. Only if the arguments above are exactly `--clean`, run:

   `/usr/bin/python3 -I "${CLAUDE_PLUGIN_ROOT}/scripts/orphans.py" --clean`

   It stops nothing but certain orphans (Firebase emulator workers of the current user whose parent is gone), each
   by its exact PID after re-checking it. Report what it stopped and what it skipped.

Rules:
- Everything marked "report only" stays running unless the user tells you otherwise for that exact PID or UDID.
- Never use `pkill`, `killall` or `kill $(pgrep ...)`: on a Mac shared by several agents a pattern also matches
  other sessions' processes. When the user asks you to stop one item, stop it by its PID (or `xcrun simctl
  shutdown <UDID>` for a simulator).
- Do not boot, erase or delete simulators and do not start emulators as part of this command.
