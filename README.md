# mac-agent-guards

Guards for running many Claude Code sessions and agents on one Mac.

When several sessions, subagents and background jobs share one Mac (one user account, limited RAM, a small
internal disk), the same accidents keep happening: the internal disk fills up while builds keep starting, a
"cleanup" `pkill` takes down far more than its author meant, sessions quietly bill an API key instead of the
subscription, and emulators, simulators and polling loops outlive the agents that started them.

This plugin bundles small guards for exactly those cases. Every guard here exists because the accident behind it
actually happened on a shared Mac.

| Component | Kind | What it does by default |
|-----------|------|-------------------------|
| **disk-guard** | `PreToolUse` hook (Bash, Monitor) | Below 30 GB free, only an allowlist of read-only checks and cleanup commands may run. Clears at 35 GB. |
| **pkill-guard** | `PreToolUse` hook (Bash, Monitor) | Blocks `pkill`/`pgrep` with an option after the pattern, and pattern kills too generic for a shared machine. |
| **api-key-guard** | `SessionStart` hook + launcher script | Warns when `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or `apiKeyHelper` could bill an API key. |
| **orphans** | `/mac-agent-guards:orphans` command + script | Reports leftover emulators, simulators, dev servers and loops. `--clean` stops only certain orphans, by PID. |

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
| `MAG_STATE_DIR` | `$XDG_STATE_HOME/mac-agent-guards`, else `~/.local/state/mac-agent-guards` | Machine-wide state: the LOW flag and the `ALLOW` file. |
| `MAG_DISK_VOLUME` | `/System/Volumes/Data` (or `/` if missing) | Volume whose free space is watched. |
| `MAG_DISK_LOW_GB` | `30` | Enter LOW below this many GB free (decimal GB). |
| `MAG_DISK_CLEAR_GB` | `35` | Leave LOW at this many GB free or more. |
| `MAG_DISK_ALLOW_TTL_MIN` | `60` | An `ALLOW` file older than this is ignored. |
| `MAG_DISK_EXTRA_ALLOWED` | empty | Extra command names allowed while LOW, separated by spaces. |
| `MAG_PKILL_GENERIC` | `block` | `allow` turns off the "too generic pattern" rule (the macOS option-order rule stays). |
| `MAG_API_KEY_GUARD` | `on` | `off` silences the session-start warning. |
| `MAG_ORPHAN_MIN_AGE_MIN` | `60` | Minimum age of reported orphaned `sleep` / `tail -f` / shell loops. |
| `MAG_PYTHON` | `/usr/bin/python3` | Interpreter used by the Bash-side hook scripts and `api-key-guard.sh` (the `SessionStart` hook always calls `/usr/bin/python3`). |

The state directory is per machine on purpose (not Claude Code's per-config-directory plugin data directory):
free disk space belongs to the machine, and people who run several Claude Code configuration directories side by
side still want one LOW state and one place for the `ALLOW` file.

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
  work gets uninstalled.
- Fast paths: disk-guard costs one `df` per Bash call and starts Python only while LOW; pkill-guard starts Python
  only when the command mentions `pkill`, `pgrep` or `killall`.
- Commands are split with a small shell tokenizer (`scripts/shell_words.py`) that understands quotes, comments,
  command and process substitution and here-documents, instead of regular expressions over the raw text.
- Scripts that read `ps`, `lsof` or `df` accept fixture data through environment variables, so the tests never
  depend on, or touch, the machine they run on.

## Roadmap: resource gate

A check before heavy work (builds, test suites, simulators) is the next candidate: wait while the load average,
memory pressure or swap are above a threshold, and allow **one heavy job at a time** through an atomic
reservation (`mkdir` lock with the owner's PID and a time limit, taken over only when the owner is dead and the
limit has passed). A private version of it works well, but it is tied to how its jobs are launched: who
reserves, how long a detached session keeps the reservation, whether a child of the reserving process may
proceed. A general version needs one more design decision (hook on known heavy commands vs. a wrapper command),
so it is not part of v0.1. If you build it: `memory_pressure` can hang, so give it a hard time limit.

## Testing

```bash
bash tests/run.sh
```

The tests feed the hooks JSON and use fixtures for `ps`, `lsof` and `df` (`MAG_TEST_PS_FILE`,
`MAG_TEST_LSOF_FILE`, `MAG_TEST_DF_OUTPUT`, `MAG_TEST_UID`). With fixtures, `orphans.py --clean` writes the
`kill` it would have sent to `MAG_TEST_ACTIONS_FILE` instead of signalling anything. No test kills a process,
boots a simulator or reads your real Claude Code settings.

## License

MIT, see [LICENSE](LICENSE).
