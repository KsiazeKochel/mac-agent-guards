#!/bin/bash
# Runs the whole test suite with the system Python. The tests feed the hooks JSON and use fixture data for
# ps, lsof, df and sysctl: they never signal a process, boot a simulator, start claude or read real Claude Code
# settings. The start-later tests run short /bin/sh and true commands.
cd "$(dirname "$0")/.." || exit 1
exec /usr/bin/python3 -B -m unittest discover -s tests -v "$@"
