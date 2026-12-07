# Changelog

All notable changes to this plugin. Versions follow [semantic versioning](https://semver.org/).

## 0.2.1 - 2026-12-07

### Docs

- **pkill-guard**: why a `Bash(pkill *)` deny rule or a worktree per session is not enough on a shared Mac
  (pattern kills through `pgrep`, `killall` or `sh -c`, and processes shared by every session of the same user).
  No change in behavior.

## 0.2.0 - 2026-12-06

Three new tools for sharing a Mac's capacity and a subscription's limits. All of them are off by default:
updating from 0.1.0 changes no behavior until you turn one on.

### Added

- **resource-gate** (`scripts/resource-gate`): `check light|heavy`, `reserve`, `release` and `status`. Thresholds
  for the 1- and 5-minute load average, free memory and swap (`MAG_GATE_*`), read with one `sysctl` call;
  `memory_pressure` only as a fallback, under a hard time limit. "One heavy job at a time" through an atomic
  `mkdir` reservation with the owner's PID and start time, a TTL, and takeover only when the owner is dead and
  the TTL has passed. The reservation of an ancestor process counts as the caller's own.
- **resource-gate hook** (`scripts/resource-gate-hook.sh`, `PreToolUse` on Bash and Monitor), on only with
  `MAG_GATE_HOOK=on`: blocks builds and test runs (xcodebuild, gradlew, swift build/test, npm test and build
  scripts, cargo, go, docker build, ...) while the Mac is busy or another heavy job runs. It never waits, takes a
  short start grant to close the race between sessions, and fails open.
- **start-later** (`scripts/start-later`): runs one command at a given time and/or once the resource gate lets it
  through, with a deadline, a log, a PID file, `--detach` and `status`. With `--gate heavy` the command runs under
  the gate's reservation.
- **usage forecast** (`scripts/usage-statusline`, `scripts/usage-forecast`): a status line command that records
  the documented `rate_limits` of the status line JSON (5-hour and weekly window) and forecasts, for one
  account, whether each window lasts until its reset (LIMIT), will end partly unused (LOW), or the account is
  idle (IDLE). It reads only its stdin: no credentials, keychain or network.
- `CHANGELOG.md`.

### Changed

- README: sections for the three tools, new configuration variables, "Hook or wrapper?" for the resource gate;
  the "Roadmap: resource gate" section is gone.
- `MAG_PYTHON` is also used by the new launcher scripts.

## 0.1.0 - 2026-12-06

First public version.

- **disk-guard**: `PreToolUse` hook (Bash, Monitor). Below 30 GB free (hysteresis up to 35 GB) only an allowlist
  of read-only checks and cleanup commands may run; an `ALLOW` file with a time limit lifts it.
- **pkill-guard**: `PreToolUse` hook (Bash, Monitor). Blocks `pkill`/`pgrep` with an option after the pattern (BSD
  getopt on macOS) and pattern kills too generic for a shared machine.
- **api-key-guard**: `SessionStart` hook and launcher check for `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and
  `apiKeyHelper`, reporting where they are set without printing values.
- **orphans**: `/mac-agent-guards:orphans` command and script reporting leftover Firebase emulators, iOS
  simulators, Android emulators, dev servers, loops and Gradle daemons; `--clean` stops only certain orphans by
  PID.
