#!/bin/bash
# Runs the whole test suite with the system Python. The tests feed the hooks JSON and use fixture data for
# ps, lsof and df: they never signal a process, boot a simulator or read real Claude Code settings.
cd "$(dirname "$0")/.." || exit 1
exec /usr/bin/python3 -B -m unittest discover -s tests -v "$@"
