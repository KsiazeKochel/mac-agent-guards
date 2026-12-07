# mac-agent-guards

Guards for running many Claude Code sessions and agents on one Mac.

When several sessions, subagents and background jobs share one Mac (one user account, limited RAM, a small
internal disk), the same accidents keep happening: the internal disk fills up while builds keep starting, a
"cleanup" `pkill` takes down far more than its author meant, sessions quietly bill an API key instead of the
subscription, and emulators, simulators and polling loops outlive the agents that started them.

This plugin bundles small guards for exactly those cases. Every guard here exists because the accident behind it
actually happened on a shared Mac.

Version 0.2 adds three tools for sharing the machine's capacity and the subscription's limits. All three are off
by default: installing or updating the plugin changes nothing until you turn one on.

| Component | Kind | What it does by default |
|-----------|------|-------------------------|
| **disk-guard** | `PreToolUse` hook (Bash, Monitor) | Below 30 GB free, only an allowlist of read-only checks and cleanup commands may run. Clears at 35 GB. |
| **pkill-guard** | `PreToolUse` hook (Bash, Monitor) | Blocks `pkill`/`pgrep` with an option after the pattern, and pattern kills too generic for a shared machine. |
| **api-key-guard** | `SessionStart` hook + launcher script | Warns when `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or `apiKeyHelper` could bill an API key. |
| **orphans** | `/mac-agent-guards:orphans` command + script | Reports leftover emulators, simulators, dev servers and loops. `--clean` stops only certain orphans, by PID. |
| **resource-gate** | script + optional `PreToolUse` hook (Bash, Monitor) | Off. `scripts/resource-gate` tells launchers whether there is room for light or heavy work and reserves "one heavy job at a time". With `MAG_GATE_HOOK=on`, builds and test runs typed by agents are blocked while the Mac is busy. |
| **start-later** | script | Off until you run it. Runs one command at a given time and/or once the resource gate lets it through, with a deadline, a log and a PID file. |
| **usage forecast** | status line script + report script | Off until you make it your status line. Forecasts whether the 5-hour and weekly limits last until their reset, and flags an idle account. |

No dependencies beyond what macOS ships: the hooks run on the system `bash` 3.2 and `/usr/bin/python3` (provided
by the Xcode Command Line Tools, which `git` needs anyway). No Homebrew, no `jq`.

## Install

```text
/plugin marketplace add KsiazeKochel/mac-agent-guards
/plugin install mac-agent-guards@mac-agent-guards
```

To try it without installing, start a session with `claude --plugin-dir /path/to/mac-agent-guards`.
Hooks are loaded when a session starts, so restart running sessions after installing or updating; `/hooks` lists
what is active.

## Configuration

All settings are environment variables. Set them in the environment that starts Claude Code, or in the `env`
block of your Claude Code `settings.json`.

| Variable | Default | Meaning |
|----------|---------|---------|
| `MAG_STATE_DIR` | `$XDG_STATE_HOME/mac-agent-guards`, else `~/.local/state/mac-agent-guards` | Machine-wide state: the LOW flag, the `ALLOW` file, the resource gate's reservation, start-later's logs and PID files, the usage samples. |
| `MAG_DISK_VOLUME` | `/System/Volumes/Data` (or `/` if missing) | Volume whose free space is watched. |
| `MAG_DISK_LOW_GB` | `30` | Enter LOW below this many GB free (decimal GB). |
| `MAG_DISK_CLEAR_GB` | `35` | Leave LOW at this many GB free or more. |
| `MAG_DISK_ALLOW_TTL_MIN` | `60` | An `ALLOW` file older than this is ignored. |
| `MAG_DISK_EXTRA_ALLOWED` | empty | Extra command names allowed while LOW, separated by spaces. |
| `MAG_PKILL_GENERIC` | `block` | `allow` turns off the "too generic pattern" rule (the macOS option-order rule stays). |
| `MAG_API_KEY_GUARD` | `on` | `off` silences the session-start warning. |
| `MAG_ORPHAN_MIN_AGE_MIN` | `60` | Minimum age of reported orphaned `sleep` / `tail -f` / shell loops. |
| `MAG_PYTHON` | `/usr/bin/python3` | Interpreter used by the Bash-side hook scripts and the launcher scripts (`api-key-guard.sh`, `resource-gate`, `start-later`, `usage-statusline`, `usage-forecast`); the `SessionStart` hook always calls `/usr/bin/python3`. |
| `MAG_GATE_HOOK` | `off` | `on` turns on the resource gate's `PreToolUse` hook. |
| `MAG_GATE_LOAD1_MAX` | 3 x number of CPUs | All work waits while the 1-minute load average is above this. |
| `MAG_GATE_LOAD5_MAX` | 2 x number of CPUs | Heavy work waits while the 5-minute load average is at or above this. |
| `MAG_GATE_MEM_FREE_MIN` | `20` | All work waits while free memory is below this many percent. |
| `MAG_GATE_SWAP_MAX_MB` | half of the RAM | Swap use above this blocks, but only together with free memory below `MAG_GATE_MEM_FREE_WITH_SWAP`. |
| `MAG_GATE_MEM_FREE_WITH_SWAP` | `30` | See the line above. |
| `MAG_GATE_TTL_MIN` | `20` | A reservation is valid this long even if its process is gone. |
| `MAG_GATE_MAX_HOLD_H` | `12` | A reservation whose process still runs is held at most this long. |
| `MAG_GATE_HOOK_GRACE_S` | `120` | Length of the hook's start grant (see resource-gate). |
| `MAG_GATE_HEAVY_EXTRA` | empty | Extra program names that count as heavy work, separated by spaces (for example `make`). |
| `MAG_GATE_MEM_TIMEOUT_S` | `10` | Hard time limit for `memory_pressure`, used only when `sysctl` does not report free memory. |
| `MAG_USAGE_FILE` | `$MAG_STATE_DIR/usage-samples.jsonl` | Where the status line records usage samples. |
| `MAG_USAGE_TARGET_PCT` | `80` | A window forecast to end below this is "capacity going unused". |
| `MAG_USAGE_IDLE_MIN` | `30` | No new usage for this many minutes is "idle". |
| `MAG_USAGE_LATE_H` | `2.5` | The 5-hour window is reported LOW only with less than this many hours left. |
| `MAG_USAGE_WEEK_LATE_H` | `24` | The weekly window is reported LOW only with less than this many hours left. |

The state directory is per machine on purpose (not Claude Code's per-config-directory plugin data directory):
free disk space, CPU and memory belong to the machine, and people who run several Claude Code configuration
directories side by side still want one LOW state, one place for the `ALLOW` file and one heavy-job reservation.

## disk-guard

**Why.** On a Mac with a small internal disk, simulators, DerivedData, Gradle caches, worktrees and copies of a
project made for prototypes fill the disk fast. When it is full, everything fails at once, including the
sessions that could have cleaned up. Once, prototype copies of a project left in a session's working directory
filled the disk and stopped every session for about two hours.

**How it works.**

- On every shell command (the Bash and Monitor tools) the hook runs one `df` (about 10 ms) on the watched volume.
- Below `MAG_DISK_LOW_GB` it enters LOW and writes a flag file. It leaves LOW only at `MAG_DISK_CLEAR_GB` or more.
  The gap is hysteresis: while a cleanup frees space a few GB at a time, the state does not flap. If the free
  space cannot be measured, the previous state stays.
- While LOW, a call passes only when **every** simple command in it starts with an allowlisted program, including
  commands inside `$(...)`, backticks, `<(...)` and unquoted here-documents. The allowlist covers read-only checks
  (`ls`, `cat`, `grep`, `find`, `du`, `df`, `ps`, `lsof`, `git status/log/diff/show/...`, `xcrun simctl list`,
  `tmutil listlocalsnapshots`, ...) and cleaning up after yourself (`rm`, `rmdir`, `kill <PID>`,
  `git worktree remove/prune`, `xcrun simctl shutdown/delete`). In addition, heavy patterns (`npm `, `npx `,
  `gradlew`, `xcodebuild`, `swift build`, `simctl boot`, `cp `, `rsync`, `curl `, `python`, `*.sh`, ...) are
  refused anywhere in the text, `find -exec` and `xargs` must run an allowlisted program, and `awk` programs that
  run commands and `rg --pre` are refused.
- It is an allowlist, not a denylist, because heavy work mostly runs through wrappers (npm scripts, `*.sh`, make
  targets, task runners) that no list of forbidden commands can enumerate.
- The lines of a quoted here-document (`<<'EOF'`) are data, not commands, so a note written with it is not
  refused line by line. The heavy patterns above are still refused anywhere in the text, here-documents included:
  while LOW, write notes that mention `npm ` or `python` with the Write tool. The Write and Edit tools are not
  affected by this guard at all.
- Blocked calls exit with code 2 and a message that tells the agent what is still allowed, to clean up only what
  it created, and to tell the user and wait.
- It fails closed only while LOW: if the decision helper crashes or cannot parse the command, the call is
  blocked. Outside LOW the helper is never started, so a bug in it cannot block normal work.

**Escape hatch.** The user can lift the guard by creating the file `ALLOW` in the state directory:

```bash
touch ~/.local/state/mac-agent-guards/ALLOW   # valid for MAG_DISK_ALLOW_TTL_MIN minutes, then ignored
```

The time limit means a forgotten `ALLOW` file cannot disable the guard for good. Commands that name the state
directory are refused while LOW, so an agent cannot lift the guard with a shell redirection. This is a seatbelt,
not a sandbox: it stops well-meaning agents from filling the disk; an agent determined to get around it could.

**Lessons that shaped it.**

- *Deleting files did not free any space.* About 20 GB were deleted and the free space did not move: local Time
  Machine snapshots still held the blocks. Thinning the local snapshots freed almost 38 GB. Check with
  `tmutil listlocalsnapshots /`; thinning (`tmutil thinlocalsnapshots / <bytes> <urgency>`) is the user's call,
  so the guard allows only the listing. APFS also returns freed space with a delay of several seconds.
- *The guard kept blocking at 32 GB after a cleanup.* That is the hysteresis working: free a little more than
  the clear threshold, or set the thresholds to fit your disk.
- The usual suspects on a developer Mac: iOS simulators in `~/Library/Developer/CoreSimulator/Devices` (a shared
  simulator can grow to about 20 GB in a week; `xcrun simctl erase` helps), DerivedData, Gradle caches, swap,
  editor extensions. Moving them to an external volume (`-derivedDataPath`, `CLAUDE_CODE_TMPDIR` for Claude Code's
  scratch files) keeps the internal disk free.

**Optional watcher.** The hook measures by itself and needs no background job. If you also want a notification
while no agent is running, a LaunchAgent like this works (save it as
`~/Library/LaunchAgents/com.example.disk-watch.plist`, then
`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.disk-watch.plist`):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.disk-watch</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>-c</string>
    <string>free=$(/bin/df -g /System/Volumes/Data | /usr/bin/awk 'NR==2 {print $4}'); [ "$free" -lt 30 ] &amp;&amp; /usr/bin/osascript -e "display notification \"Only $free GB free on the internal disk\" with title \"Disk low\""; exit 0</string>
  </array>
  <key>StartInterval</key><integer>300</integer>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
</dict>
</plist>
```

## pkill-guard

**Why, part 1: options after the pattern.** An agent cleaned up a log watcher with
`pkill -f '<pattern>' -P 1`. On Linux that is fine. On macOS, `pkill` and `pgrep` parse options with BSD
`getopt`, which stops at the first argument that is not an option, so `-P` and `1` became two more
**patterns**, and with `-f` the pattern `1` matched almost every process of the user. The editor window and its
helpers, browser helpers, the Gradle daemons of a release build in progress and several background loops all
received SIGTERM. Running `pgrep -f 'zzzz' -P 1` showed 38 matches; `pgrep -f -P 1 'zzzz'` showed none.

**Why, part 2: patterns too generic for a shared machine.** A review agent removed its own test doubles with a
pattern kill along the lines of `sleep 120`. About 46 `sleep 120` processes received the signal: they belonged
to other agents' polling loops. Those loops happened to survive; a script with `set -e` would not have. On a
machine shared by several agents, a pattern built from common program names never points only at your own
processes.

**Rules.**

| Command | Result | Why |
|---------|--------|-----|
| `pkill -f 'watcher' -P 1` | blocked | `-P` after the pattern becomes a pattern on macOS |
| `pgrep -f watcher -u me` | blocked | same rule for `pgrep` |
| `pkill -f -P 1 'watcher.sh'` | allowed | options first, specific pattern |
| `pkill -f -- -leading-dash` | allowed | explicit `--` |
| `pkill -f 'sleep 120'`, `pkill claude`, `killall node` | blocked | only common program names, numbers or short flags |
| `pkill -f x` | blocked | fewer than 3 letters or digits |
| `kill $(pgrep -f 'sleep 120')`, `pgrep -f 'tail -F' \| xargs kill` | blocked | `pgrep` feeding `kill` is a pattern kill |
| `pgrep -fl 'sleep 120'` | allowed | looking is fine |
| `pkill -P 4242 sleep` | allowed | scoped to one parent process |
| `killall -u me` | blocked | no process name: every process of the user |
| `killall Simulator`, `killall -s node` | allowed | specific name; `-s` is a dry run |

The "generic" list is deliberately short (`sh bash zsh dash fish sleep tail cat node npm npx bun deno python
python3 ruby perl java xargs make git ssh claude`). The rule exists because of the second incident: the dangerous
kills are not only the malformed ones. Commands inside `sh -c '...'`, `bash -c`, `zsh -c` and `eval` are checked
too. Any `kill` in the same command line turns a generic `pgrep` into a pattern kill, even when the `kill` uses an
unrelated PID; split such commands. The guard cannot catch everything (for example `ps | grep x | awk ... | xargs
kill`, or a specific-looking pattern that still matches another session's identical job), and it does not police
`kill <PID>`. The real fix is a habit: save `$!` when you start a background process and stop it by PID.
`MAG_PKILL_GENERIC=allow` turns the generic rule off; the option-order rule always stays.

**Why not just a deny rule, or worktrees.** A permission rule such as `Bash(pkill *)` in `permissions.deny` stops
the plain call, but not `kill $(pgrep -f ...)`, `killall`, `xargs kill` or the same `pkill` inside `sh -c '...'`,
and it also blocks the safe forms above (`pkill -P <pid> ...`, a specific name). Running each session in its own
git worktree keeps files and branches apart, but every session still runs as the same macOS user: a pattern kill
started in one worktree reaches the editor, the browser and the processes of every other session. The guard
checks the command itself, wherever it is started from.

## api-key-guard

**Why.** If `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or an `apiKeyHelper` reaches a session (an exported
variable in a shell startup file, a settings file copied from another machine, a managed setting), Claude Code
can authenticate with it instead of your subscription login, and usage is billed to the API account.
Non-interactive and background sessions do not necessarily ask first, so it can go unnoticed for a while.

**What it checks.** The environment; `apiKeyHelper` and `env.ANTHROPIC_API_KEY` / `env.ANTHROPIC_AUTH_TOKEN` in
`settings.json` and `settings.local.json` of `$CLAUDE_CONFIG_DIR` (or `~/.claude`), `~/.claude`, the project's
`.claude/` and the managed settings file; and lines in `~/.zshenv`, `~/.zprofile`, `~/.zshrc`, `~/.zlogin`,
`~/.bash_profile`, `~/.bashrc`, `~/.profile` (also under `$ZDOTDIR`) that assign one of the variables. A settings
file that is not valid JSON but mentions one of the names is reported too. It reports *where*, never a value.

**At session start** it shows a warning to you and tells the model to mention it once. It cannot stop the
session (`SessionStart` hooks cannot). `MAG_API_KEY_GUARD=off` silences it if you use an API key on purpose.

**In a launcher** the same check exits with code 1, so a script can refuse to start a session:

```bash
unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN
/path/to/mac-agent-guards/scripts/api-key-guard.sh || exit 1   # options: --config-dir DIR, --project DIR
exec claude "$@"
```

It does not look into the keychain or credential files (by design it never reads secrets), so an API key stored
by logging in with a Console account is not detected.

## Orphan report

`/mac-agent-guards:orphans` runs `scripts/orphans.py` and summarizes the result. You can also run the script
directly: `/usr/bin/python3 scripts/orphans.py`.

It reports, and by default changes nothing:

- **Firebase emulators**: emulator workers (Firestore, Storage rules, Pub/Sub, Database, functions runtime) whose
  parent is gone (parent PID 1), workers with a live parent, and detached `firebase emulators:*` CLIs;
- **iOS simulators** that are booted, in any device set, and whether a process outside the simulator
  (`xcodebuild`, a test runner) still uses them, with the exact `xcrun simctl shutdown` command;
- **Android emulators**, with the AVD name and memory;
- **dev servers** of the current user listening on TCP (`node`, `python`, `ruby`, `java`, `deno`, `bun`, ...);
- **orphaned `sleep`, `tail -f` and shell loops** (parent PID 1) older than an hour, including shell scripts
  started from temporary directories (`/tmp`, `$TMPDIR`, `$CLAUDE_CODE_TMPDIR`);
- **Gradle and Kotlin daemons** and their memory.

`--clean` (`/mac-agent-guards:orphans --clean`) stops only *certain* orphans: Firebase emulator workers of the
current user whose parent is gone. Nobody can talk to such a worker any more, and it keeps its port and its
memory. Each one is stopped by its exact PID with SIGTERM, after re-reading that PID to make sure it is still the
same orphaned process of the same user. Nothing is ever stopped by name or pattern.

Everything else stays report-only on purpose: a booted simulator may be open in Simulator.app (which does not
show up in any process arguments), a detached emulator CLI or dev server may be running on purpose, and a
long-running loop with parent PID 1 may be a deliberate background job. Gradle daemons stop by themselves after
being idle; note that `gradle --stop` stops every daemon of that Gradle version, including other sessions' builds.

## resource-gate

**Why.** Two or three builds or test suites at once push a Mac with limited RAM into swap, and then every one of
them, and every interactive session, crawls; under memory pressure macOS also starts killing simulators and
build daemons mid-run. Looking at the load before starting is not enough on its own: two jobs launched within
two minutes of each other both saw a quiet machine, because neither build had started yet. So the gate has, in
addition to thresholds, a reservation: one heavy job at a time.

**Classes of work.**

| Class | Meant for | Passes when |
|-------|-----------|-------------|
| `light` | a session, a review, anything without a build | load1 <= `MAG_GATE_LOAD1_MAX`, free memory >= `MAG_GATE_MEM_FREE_MIN` %, and not (swap > `MAG_GATE_SWAP_MAX_MB` while free memory < `MAG_GATE_MEM_FREE_WITH_SWAP` %) |
| `heavy` | builds, test suites, simulators | `light`, plus load5 < `MAG_GATE_LOAD5_MAX`, no valid reservation held by someone else, and no other heavy process running |

Swap alone never blocks: macOS keeps swap long after the pressure that caused it is gone. Free memory is the same
"free percentage" that `memory_pressure` prints; the gate reads it with one `sysctl` call
(`kern.memorystatus_level`, together with `vm.loadavg`, `vm.swapusage`, `hw.ncpu`, `hw.memsize`). Only if that value
is missing does it run `memory_pressure`, under a hard time limit (`perl -e 'alarm N; exec @ARGV'`), because
`memory_pressure` can hang. If a value cannot be read, `check` says WAIT: it cannot tell that there is room.

**Commands.**

```bash
scripts/resource-gate check light|heavy [NAME]   # 0 = "OK ...", 1 = "WAIT: <reason>", 2 = usage error
scripts/resource-gate reserve NAME PID           # 0 = reserved, 1 = someone else holds it, 2 = PID not running
scripts/resource-gate release NAME               # 0 = released or nothing reserved, 1 = held by another name
scripts/resource-gate status                     # measurements, thresholds, reservation, heavy processes
```

In a launcher script (or use start-later, which does exactly this), with `scripts/` on your `PATH` or a symbolic
link to `resource-gate` in a directory that is:

```bash
until msg=$(resource-gate check heavy nightly) && resource-gate reserve nightly $$ >/dev/null; do
  echo "$msg"; sleep 120
done
trap 'resource-gate release nightly >/dev/null' EXIT
# ... the heavy work ...
```

`check` and `reserve` are separate steps with a window of seconds between them, but `reserve` is atomic: of two
launchers only one gets the reservation, and the other one goes round its loop again.

**The reservation.** It is a directory created with `mkdir` (atomic) under `$MAG_STATE_DIR/gate/`, with an
`owner` file: name, PID, the start time of that PID, when it was reserved and its TTL. It is valid while it is
younger than `MAG_GATE_TTL_MIN` minutes (20), even if its process is already gone: that covers a launcher that
hands the work to a detached session and exits. After that it stays valid only while its PID is still the same
process (the start time must match, so a PID reused after a reboot does not count), and at most
`MAG_GATE_MAX_HOLD_H` hours. Only a reservation whose owner is dead and whose TTL has passed is taken over, under
a second `mkdir` lock with a re-read, so two processes cannot both take over the same stale reservation. The
reservation of the caller's ancestor counts as the caller's own: a job started under a launcher's reservation
passes `check heavy` and does not replace it. `release` removes only a reservation with its own name.

**Hook or wrapper?** Both, because the two kinds of callers differ.

- Launchers that you write, and start-later, use the commands above. They can wait, and they know when their job
  ends, so they hold the reservation for the whole job and release it afterwards.
- Agents do not reliably go through a wrapper; they type `xcodebuild` or `./gradlew`. For them there is an
  opt-in `PreToolUse` hook (`MAG_GATE_HOOK=on`) on the Bash and Monitor tools. When a command starts heavy work,
  the hook asks for `heavy` and, while the answer is WAIT, blocks the call with the reason and tells the agent to
  do light work and try again later. It never waits itself: a waiting hook stalls the session and runs into the
  hook timeout.
- A hook cannot hold a reservation for the length of the command (a command run in the background has no end
  that the hook sees). Instead, when it lets heavy work through, it takes a short start grant without a process
  (`MAG_GATE_HOOK_GRACE_S`, 120 s). The grant closes the race between two sessions that start builds within
  seconds of each other; after it, the running build itself shows up in `ps`. The same session is not blocked by
  its own grant, and a session started under a launcher's reservation (`start-later --gate heavy -- claude -p
  ...`) is not blocked by that reservation.
- The hook fails open: unreadable measurements, a command it cannot parse or a crash of the helper let the call
  through. An overloaded Mac is slow; a gate that blocks normal work because of its own bug gets uninstalled.
- It is off by default because good thresholds depend on the machine and on what else runs on it. Turn it on with
  `MAG_GATE_HOOK=on` in the `env` block of your `settings.json` and start a new session. To get a build through
  now, run it in your own terminal (the hook only sees agents' tool calls) or turn the hook off.

**What counts as heavy.** In commands: `xcodebuild` (except `-version`, `-list`, `-show...`), `gradlew` / `gradle`
and `mvn` (except `--stop`, `--status`, `--version`, `--help`), `swift build/test/run`, `npm test` and
`npm run` / `pnpm` / `yarn` / `bun` scripts named `build*`, `test*` or `e2e*`, `jest`, `vitest`, `mocha`, `karma`,
`playwright test`, `next build`, `vite build`, `cargo build/test/bench/run`, `go build/test/install`,
`bazel build/test/run`, `docker build`, `xcrun simctl boot`, `firebase emulators:exec`, also behind `npx`,
`pnpm exec`, `xcrun`, `nohup`, `env`, `time`, `sh -c` and `eval`. In `ps`: the same programs, plus the Java
process of the Gradle wrapper; idle Gradle daemons and the text of a `sh -c '...'` do not count.
`MAG_GATE_HEAVY_EXTRA` adds program names (for example `make`). Not heavy: `npm ci` / `npm install` (disk-guard
watches the disk), dev servers, linters.

Test runners and scripts with `watch` in their arguments (`npm run test:watch`, `jest --watchAll`) are not heavy:
they idle most of the time and run for hours. A runner that watches without saying so (for example `vitest`
without `run` in a terminal) counts as heavy for as long as it runs.

**Limits.** One reservation for the whole machine and no queue: whoever asks first after it is free gets it.
Builds started from Xcode or Android Studio do not show up in the `ps` check (the thresholds still see their load).
The hook takes its start grant before Claude Code asks for permission and in parallel with the other hooks, so a
heavy command that is then denied or blocked by disk-guard still holds the grant for `MAG_GATE_HOOK_GRACE_S`.
The defaults are a starting point; `resource-gate status` shows the numbers your Mac reports while it is busy.

## start-later

**Why.** "Run this after the current build" or "run the nightly suite at 02:00, but only when the Mac is quiet"
is easy to say and easy to lose: a waiting job kept as a background task of an agent session dies with that
session. Once an editor restart closed a session in the early morning, and two jobs that existed only in that
session's plans never started. start-later is a plain process that you start detached; it waits, runs one
command once, and exits. No daemon, no queue, no list of jobs to maintain.

```bash
# at 02:00, once the gate lets heavy work through; give up if that has not happened by 06:00
scripts/start-later --name nightly-tests --at 02:00 --gate heavy --deadline 06:00 --detach -- npm test

# a non-interactive Claude Code session once the Mac has room, within the next 3 hours
scripts/start-later --name docs-pass --gate light --deadline +3h --detach -- claude -p "Update the changelog"

scripts/start-later status
```

- `--name NAME` (required) names the log, the PID file and the gate reservation. A second job with a name that is
  already waiting or running is refused.
- `--at TIME`: `HH:MM` (the next time the clock shows it), `"YYYY-MM-DD HH:MM"` (local time), `+N` with `s`, `m`,
  `h` or `d` (from now), `@EPOCH` (Unix seconds) or `now`. Without `--at` the command may start right away.
- `--gate light|heavy`: wait until `resource-gate check` says OK, re-checking every `--poll` seconds (120). For
  `heavy` it then reserves the gate under NAME for its own PID and releases it when the command ends, so the
  command and everything it starts runs under that reservation.
- `--deadline TIME`: if the command has not started by then, give up (exit 75). Default: 12 hours after `--at`.
- `--detach`: start the waiting process in a new session, detached from the terminal and from the calling
  agent's process group, print its PID and return. Without it, start it yourself (for example `nohup ... &`).
- The command runs without a shell, in the current directory, with its output in the log. Use `-- bash -c '...'`
  for pipes and redirections.

Files live in `$MAG_STATE_DIR/start-later/`: `NAME.log` (start-later's own lines, then the command's output;
`--log FILE` puts it elsewhere) and `NAME.pid` (the PID of the waiting process while it waits or runs).
`kill <that PID>` stops it: it forwards SIGTERM to the command, releases the reservation and removes the PID
file. `start-later status` lists the jobs with their state and the last line of their log in that directory; it
checks the PID's command line, so a PID file left behind by a reboot shows up as stale instead of as running.

Exit code: the command's own exit code once it ran (128+N if signal N ended it), 2 for a usage error or a
duplicate name, 75 when it gave up at the deadline, 127 when the command could not be started, 143 when it was
stopped by SIGTERM or SIGINT. A reboot ends a waiting start-later; it does not come back by itself.

## Usage forecast

**Why.** On a subscription, the 5-hour window and the weekly limit are the budget, and there are two ways to
waste it: run into the limit hours before the reset, so that everything stops, or let a window reset half unused
because no session was working. Both can be seen coming from the pace.

**Data source.** Only what Claude Code documents for this: the JSON it passes on stdin to a
[status line](https://code.claude.com/docs/en/statusline) command. For claude.ai Pro, Max and Ultra subscribers it
contains `rate_limits.five_hour` and `rate_limits.seven_day`, each with `used_percentage` (0-100) and `resets_at`
(Unix epoch seconds), after the first API response of the session. The scripts read nothing else: no
credentials, no keychain, no token files, no network. `/usage` shows the same limits on screen but has no
machine-readable output, so it is not used.

**Setup.** Plugins cannot install a status line, so this is a manual step (and the reason the module is off by
default). In `~/.claude/settings.json` (or the `settings.json` of your `CLAUDE_CONFIG_DIR`):

```json
{
  "statusLine": {
    "type": "command",
    "command": "/path/to/mac-agent-guards/scripts/usage-statusline",
    "refreshInterval": 300
  }
}
```

Point it to a copy that stays put, such as a clone of this repository: the plugin's install directory changes
with every update. If you already have a status line, keep it and record from it:

```bash
input=$(cat)
printf '%s' "$input" | /path/to/mac-agent-guards/scripts/usage-statusline --record-only
# ... your own status line, reading "$input" ...
```

The status line then shows something like `5h 42% -> 78% @14:00 | 7d 61% -> 85% @Thu 09:00`, with `LIMIT ~13:10`,
`LOW` or `idle 45 min` when one of the signals below applies. `scripts/usage-forecast` prints the full forecast:

```text
== usage forecast (one account; last status line sample 3 min ago)
5-hour window: 38% used, resets 14:00 (in 1 h 55 min); pace 18.0%/h (last 1 h 00 min); forecast 72% at the reset -> LOW: about 28% of this window will go unused
weekly window: 46% used, resets Thu 09:00 (in 2 d 22 h); pace 0.5%/h (since the window started); forecast 80% at the reset
```

Its exit code makes it usable from a script or a LaunchAgent: 0 = nothing to act on, 1 = no data yet,
3 = capacity going unused (IDLE or LOW), 4 = at this pace a limit comes before its reset.

**How it forecasts.** forecast = used % + pace x hours until the reset. The pace is measured over the last hour
(5-hour window) or the last day (weekly window) when the samples cover at least 20 minutes or 3 hours of it;
otherwise it is the average since the window started. Signals:

- **LIMIT**: at this pace the limit is reached before the reset; the report says when.
- **IDLE** (5-hour window): no new usage seen for `MAG_USAGE_IDLE_MIN` minutes while the window is forecast to end
  below `MAG_USAGE_TARGET_PCT`, or the window has reset and nothing has been used since. This is the "the account
  stands without work" signal.
- **LOW**: the forecast at the reset is below `MAG_USAGE_TARGET_PCT` and less than `MAG_USAGE_LATE_H` hours
  (weekly: `MAG_USAGE_WEEK_LATE_H`) are left, so part of the window will go unused.

**Limits.** The numbers in a status line are as fresh as that session's last API response, and only interactive
sessions run a status line (`claude -p` does not). Usage from `claude -p`, other machines or claude.ai therefore
appears with the next response of an interactive session that uses this status line, and IDLE really means "no
such session has seen new usage for a while". Several sessions report at different times; within one window the
percentage never goes down, so the forecast uses the highest value seen and a session with older numbers cannot
pull it back. Samples are written when a value rises or a window changes, and at most every 5 minutes otherwise;
they are kept for 8 days. The samples file holds one account: if another configuration directory on this Mac is
logged in to a different account, give it its own `MAG_USAGE_FILE` (in the `env` block of its `settings.json`),
or the forecast mixes both.

## Shell pitfalls on macOS that bit agents

Not enforced by the plugin, but each one cost real time on a shared Mac:

- **An unquoted here-document is code.** `cat >> notes.md <<EOF` runs every `` `...` `` and `$(...)` in the
  text. Prose with backticks silently turned into executed commands and holes in the file. Write prose with
  `<<'EOF'` and pass values as arguments or environment variables.
- **Background jobs inside `bash <<EOF` can loop.** A `nohup ... &` inside a script fed to `bash` on stdin shares
  that stdin; the shell re-read the script from the middle and started over three thousand processes in about
  three seconds. Start background jobs from a script file, one per call.
- **There is no `timeout` on macOS.** `timeout 60 lsof ... 2>/dev/null` prints "command not found" into
  `/dev/null` and runs nothing, so an empty result looked like "no process uses this directory". Use
  `perl -e 'alarm 60; exec @ARGV' lsof ...`.
- **Relative `find -newermt '-20 minutes'` is not portable.** A `find` replacement on the `PATH` rejected it, the
  error went to `/dev/null`, and a monitor reported "nothing new" for 40 minutes while five results were waiting.
  Use `find <dir> -mmin -20`, and never hide the errors of a check whose empty output means "nothing happened".
- **Look for indirect readers before deleting a scratch directory.** A cleanup deleted a directory that a task
  scheduled two days later still needed; the task pointed to a report, and only the report named the directory.
  On a volume without snapshots it could not be recovered.
- **Stop what you started by PID.** Save `$!` when you start a background process; never `pkill`/`killall` by
  pattern on a shared machine (see pkill-guard).

## Design notes

- Hooks always read their whole stdin, exit 0 to allow and 2 to block, and write the reason to stderr.
- Fail open by default, fail closed only where it matters (disk-guard while LOW). A guard that breaks normal
  work gets uninstalled. The resource gate's hook fails open; `resource-gate check` answers WAIT when it cannot
  measure, because a launcher that waits a little longer costs nothing.
- Fast paths: disk-guard costs one `df` per Bash call and starts Python only while LOW; pkill-guard starts Python
  only when the command mentions `pkill`, `pgrep` or `killall`; the resource gate hook costs one shell test while
  it is off, and when on starts Python only when its input mentions the name of a build or test tool.
- New features are off by default. A hook that changes what agents may run, or a script that writes files on
  every status line refresh, is something a user turns on, not something an update turns on for them.
- Commands are split with a small shell tokenizer (`scripts/shell_words.py`) that understands quotes, comments,
  command and process substitution and here-documents, instead of regular expressions over the raw text.
- Scripts that read `ps`, `lsof` or `df` accept fixture data through environment variables, so the tests never
  depend on, or touch, the machine they run on.

## Testing

```bash
bash tests/run.sh
```

The tests feed the hooks JSON and use fixtures for `ps`, `lsof`, `df` and `sysctl` (`MAG_TEST_PS_FILE`,
`MAG_TEST_LSOF_FILE`, `MAG_TEST_DF_OUTPUT`, `MAG_TEST_UID`, `MAG_TEST_SYSCTL_FILE`), and replace the caller's PID,
the clock and `memory_pressure` (`MAG_TEST_SELF_PID`, `MAG_TEST_NOW`, `MAG_TEST_MEMORY_PRESSURE_CMD`). With
fixtures, `orphans.py --clean` writes the `kill` it would have sent to `MAG_TEST_ACTIONS_FILE` instead of
signalling anything. The start-later tests run real, short `/bin/sh` and `true` commands (one of them through
`--detach`, which ends by itself within seconds) and test the cleanup after SIGTERM without sending a signal; a
stand-in for a hanging `memory_pressure` (`/bin/sleep 30`) ends on its own time limit. No test kills a process, boots a simulator, starts `claude` or reads your real Claude Code settings.

## License

MIT, see [LICENSE](LICENSE).
