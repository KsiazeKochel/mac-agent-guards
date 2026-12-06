#!/bin/bash
# api-key-guard for launchers: exit 0 = Claude Code will use your subscription login, 1 = an API key source was
# found (reasons on stderr, never the values), 2 = usage error. Options: --config-dir DIR, --project DIR.
#
#   unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN
#   /path/to/mac-agent-guards/scripts/api-key-guard.sh || exit 1
#   exec claude "$@"
exec "${MAG_PYTHON:-/usr/bin/python3}" -I "$(dirname "$0")/api_key_guard.py" --check "$@"
