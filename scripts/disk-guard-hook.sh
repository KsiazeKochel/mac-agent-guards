#!/bin/bash
# disk-guard: Claude Code PreToolUse hook for the Bash tool.
#
# Measures free space on one volume (df) on every call. Below MAG_DISK_LOW_GB the guard enters LOW and, from
# then on, lets through only an allowlist of read-only checks and cleanup commands (decided by disk_guard.py).
# LOW is left only at MAG_DISK_CLEAR_GB or more: the gap is hysteresis, so the state does not flap while a
# cleanup frees space a few GB at a time. The state lives in a small file, shared by every session on the Mac.
#
# Escape hatch for the user: the file $STATE_DIR/ALLOW turns the guard off while it is younger than
# MAG_DISK_ALLOW_TTL_MIN minutes. An older ALLOW file is ignored, so a forgotten one cannot disable the guard.
#
# Exit 0 = allow, exit 2 = block (Claude Code shows stderr to the agent). Fails closed only while LOW: if the
# decision helper cannot run or cannot parse the call, the call is blocked; outside LOW it is never consulted.
input=$(cat)   # always drain stdin, so Claude Code never gets EPIPE

STATE_DIR="${MAG_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/mac-agent-guards}"
VOLUME="${MAG_DISK_VOLUME:-/System/Volumes/Data}"
[ -d "$VOLUME" ] || VOLUME=/
LOW_GB="${MAG_DISK_LOW_GB:-30}"
CLEAR_GB="${MAG_DISK_CLEAR_GB:-35}"
ALLOW_TTL_MIN="${MAG_DISK_ALLOW_TTL_MIN:-60}"
PY="${MAG_PYTHON:-/usr/bin/python3}"
case "$LOW_GB" in ''|*[!0-9.]*) LOW_GB=30 ;; esac
case "$CLEAR_GB" in ''|*[!0-9.]*) CLEAR_GB=35 ;; esac
case "$ALLOW_TTL_MIN" in ''|*[!0-9]*) ALLOW_TTL_MIN=60 ;; esac
FLAG="$STATE_DIR/disk-low"
ALLOW="$STATE_DIR/ALLOW"

below() { /usr/bin/awk -v a="$1" -v b="$2" 'BEGIN { exit !(a < b) }'; }

# 1. Free space. MAG_TEST_DF_OUTPUT replaces the df call in tests. "Available" is the column just before the
#    first "NN%" (Capacity) column, which also works when the device name or mount point contains spaces.
if [ -n "${MAG_TEST_DF_OUTPUT+x}" ]; then
  df_out=$MAG_TEST_DF_OUTPUT
else
  df_out=$(/bin/df -k -P "$VOLUME" 2>/dev/null)
fi
avail_kb=$(printf '%s\n' "$df_out" | /usr/bin/awk 'NR == 2 { for (i = 2; i <= NF; i++) if ($i ~ /^[0-9]+%$/) { print $(i - 1); exit } }')
free_gb=""
case "$avail_kb" in
  ''|*[!0-9]*) ;;   # unknown: keep the previous state
  *) free_gb=$(/usr/bin/awk -v k="$avail_kb" 'BEGIN { printf "%.1f", k * 1024 / 1e9 }') ;;
esac

# 2. LOW state with hysteresis. Writing the flag is best effort; this call still uses the measured value.
low=0
[ -e "$FLAG" ] && low=1
if [ -n "$free_gb" ]; then
  if below "$free_gb" "$LOW_GB"; then
    low=1
    if [ ! -e "$FLAG" ]; then
      /bin/mkdir -p "$STATE_DIR" 2>/dev/null && printf 'free_gb=%s volume=%s\n' "$free_gb" "$VOLUME" > "$FLAG" 2>/dev/null
    fi
  elif ! below "$free_gb" "$CLEAR_GB"; then
    low=0
    /bin/rm -f "$FLAG" 2>/dev/null
  fi
fi
[ "$low" = 1 ] || exit 0

# 3. Escape hatch: a fresh ALLOW file.
if [ -e "$ALLOW" ] && [ -z "$(/usr/bin/find "$ALLOW" -prune -mmin +"$ALLOW_TTL_MIN" 2>/dev/null)" ]; then
  exit 0
fi

# 4. LOW: only the allowlist passes.
verdict=$(printf '%s' "$input" | MAG_STATE_DIR="$STATE_DIR" "$PY" -I "$(dirname "$0")/disk_guard.py" 2>/dev/null) \
  || verdict="BLOCK the guard's parser failed"
case "$verdict" in
  OK) exit 0 ;;
  "BLOCK "*) ;;
  *) verdict="BLOCK the guard's parser gave no answer" ;;
esac

shown_gb=${free_gb:-unknown}
{
  printf 'disk-guard: blocked - %s GB free on %s (the guard is LOW below %s GB and clears at %s GB).\n' \
    "$shown_gb" "$VOLUME" "$LOW_GB" "$CLEAR_GB"
  printf 'Reason: %s.\n' "${verdict#BLOCK }"
  cat <<'EOF'
While the disk is low, only read-only checks and cleaning up after yourself are allowed: ls, cat, grep, find,
du, df, ps, lsof, git status/log/diff/show, git worktree list/remove/prune, rm, rmdir, kill <PID>,
xcrun simctl list/shutdown/delete, tmutil listlocalsnapshots. The Write and Edit tools still work.
Delete only what you created; never other sessions' data. If deleting files does not raise the free space,
local Time Machine snapshots may still hold the blocks (tmutil listlocalsnapshots /); thinning them is the
user's decision. Tell the user and wait: only the user frees more space or lifts the guard. Do not work around it.
EOF
} >&2
exit 2
