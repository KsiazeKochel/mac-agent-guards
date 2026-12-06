#!/usr/bin/python3
"""resource-gate: start heavy work on a shared Mac only when there is room for it, one heavy job at a time.

    resource-gate check light|heavy [NAME]   exit 0 = "OK ...", 1 = "WAIT: <reason>", 2 = usage error
    resource-gate reserve NAME PID           exit 0 = reserved, 1 = refused (someone else holds it), 2 = usage error
    resource-gate release NAME               exit 0 = released or nothing reserved, 1 = held by another name
    resource-gate status                     measurements, thresholds, reservation and heavy processes (read-only)
    resource_gate.py hook                    PreToolUse hook, called by resource-gate-hook.sh (exit 2 = block)

Classes of work:
  light  load1 <= MAG_GATE_LOAD1_MAX, free memory >= MAG_GATE_MEM_FREE_MIN %, and not (swap used >
         MAG_GATE_SWAP_MAX_MB while free memory < MAG_GATE_MEM_FREE_WITH_SWAP %). Swap alone does not block: macOS
         keeps swap long after the pressure that caused it is gone.
  heavy  light, plus load5 < MAG_GATE_LOAD5_MAX, no valid reservation held by someone else, and no heavy process
         (a build or test run, see heavy_call) running other than the caller and its ancestors.

Reservation ("one heavy job at a time"): the directory <state>/gate/heavy.lock, created with mkdir (atomic), with a
file `owner` (name, PID, the PID's start time, reservation time, TTL). It is valid while it is younger than its TTL
(MAG_GATE_TTL_MIN), and after that only while its PID is still the same live process, for at most
MAG_GATE_MAX_HOLD_H hours. Only then may someone else take it over, under a second mkdir lock with a re-read, so
two processes cannot both take over the same stale reservation. The reservation of the caller's ancestor counts as
the caller's own: a job started by a reserving launcher passes the check and does not replace the reservation.
Run `check` and `reserve` separately; between them is a window of seconds, but `reserve` is atomic, so of two
starters only one gets the reservation.

Measurements come from one `sysctl` call (vm.loadavg, vm.swapusage, hw.ncpu, hw.memsize, kern.memorystatus_level -
the same "free percentage" that memory_pressure prints). Only if that last value is missing does the gate run
memory_pressure, which can hang, so it gets a hard time limit (perl alarm, MAG_GATE_MEM_TIMEOUT_S). Unreadable
measurements mean WAIT for `check` (it cannot tell that there is room) and ALLOW for the hook (it fails open).

Test inputs (no machine access when set): MAG_TEST_SYSCTL_FILE (text shaped like `sysctl` output),
MAG_TEST_PS_FILE (lines of `ps -axww -o pid=,ppid=,uid=,etime=,rss=,command=`), MAG_TEST_SELF_PID (the PID that
stands for the caller in that table), MAG_TEST_NOW (epoch seconds), MAG_TEST_MEMORY_PRESSURE_CMD (command run
instead of memory_pressure).
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

sys.dont_write_bytecode = True   # never leave __pycache__ in the plugin directory
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from orphans import parse_ps  # noqa: E402
from pkill_guard import programs_in  # noqa: E402

SYSCTL_NAMES = ("vm.loadavg", "vm.swapusage", "hw.ncpu", "hw.memsize", "kern.memorystatus_level")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SHELL_TOOLS = ("Bash", "Monitor")
LOCK_WRITE_GRACE_S = 120      # a lock directory without an owner file is "being written" for this long
PID_START_SLACK_S = 10        # the same PID with a start time further off than this is another process

# -- what counts as heavy work --------------------------------------------------------------------------------
XCODEBUILD_INFO = {"-version", "-list", "-showsdks", "-showBuildSettings", "-showdestinations", "-showTestPlans",
                   "-help", "-usage", "-license", "-checkFirstLaunchStatus"}
INFO_FLAGS = {"--stop", "--status", "--version", "-v", "-version", "--help", "-h", "-?", "-help"}
SUBCOMMANDS = {
    "swift": {"build", "test", "run"},
    "cargo": {"build", "b", "test", "t", "bench", "run", "r"},
    "go": {"build", "test", "install"},
    "bazel": {"build", "test", "run"},
    "bazelisk": {"build", "test", "run"},
    "docker": {"build"},
    "firebase": {"emulators:exec"},
    "playwright": {"test"},
    "next": {"build"},
    "vite": {"build"},
}
ALWAYS_HEAVY = {"swift-build", "swift-test", "jest", "vitest", "mocha", "karma"}
NPM_LIKE = {"npm", "pnpm", "yarn", "bun"}
RUNNERS = {"npx", "bunx", "pnpx"}
SCRIPT = re.compile(r"^(build|test|e2e)([:._-].*)?$")
SCRIPT_HOSTS = {"node", "bun", "deno", "sh", "bash", "zsh", "dash"}
XCRUN_VALUE_OPTS = {"-sdk", "--sdk", "-toolchain", "--toolchain"}
# options whose value is the next argument (npm --prefix dir, npm -w pkg, pnpm -C dir, yarn --cwd dir, go -C dir)
VALUE_OPTS = {"--prefix", "-w", "--workspace", "-C", "--dir", "--cwd", "--filter", "-F", "--manifest-path",
              "--package", "-p"}


def first_operand(args, value_opts=VALUE_OPTS):
    """(index, value) of the first argument that is not an option (nor the value of one), or (None, None).
    A cargo/rustup toolchain such as +nightly is skipped too."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in value_opts:
            i += 2
        elif a.startswith("-") or a.startswith("+"):
            i += 1
        else:
            return i, a
    return None, None


WATCH = re.compile(r"^(--watch\w*(=.*)?|watch|.*[:._-]watch([:._-].*)?)$")


def watching(args):
    """True for a test runner or script in watch mode (--watch, --watchAll, watch, test:watch): it is idle most
    of the time and runs for hours."""
    return any(WATCH.match(a) for a in args)


def heavy_call(name, args, extra=()):
    """A short description if running `name args` is heavy work (a build or a test run), otherwise None."""
    if name in extra:
        return name
    if name in ALWAYS_HEAVY:
        return None if watching(args) else name
    if name == "xcodebuild":
        return None if any(a in XCODEBUILD_INFO for a in args) else "xcodebuild"
    if name in ("gradlew", "gradle", "mvn", "mvnw"):
        if not args or any(a in INFO_FLAGS for a in args):
            return None
        return name
    if name == "xcrun":
        k = 0
        while k < len(args) and args[k].startswith("-"):
            k += 2 if args[k] in XCRUN_VALUE_OPTS else 1
        if k >= len(args):
            return None
        tool, rest = os.path.basename(args[k]), args[k + 1:]
        if tool == "simctl":
            return "xcrun simctl boot" if first_operand(rest)[1] == "boot" else None
        inner = heavy_call(tool, rest, extra)
        return "xcrun " + inner if inner else None
    if name in RUNNERS:
        i, tool = first_operand(args)
        return heavy_call(os.path.basename(tool), args[i + 1:], extra) if tool else None
    if name in NPM_LIKE:
        i, op = first_operand(args)
        if op is None:
            return None
        rest = args[i + 1:]
        if op in ("run", "run-script"):
            script = first_operand(rest)[1]
            if not script or not SCRIPT.match(script) or watching(rest):
                return None
            return f"{name} run {script}"
        if op in ("exec", "x", "dlx"):
            j, tool = first_operand(rest)
            return heavy_call(os.path.basename(tool), rest[j + 1:], extra) if tool else None
        if (op in ("test", "t", "tst") or (name != "npm" and SCRIPT.match(op))) and not watching(args):
            return f"{name} {op}"
        return None
    if name in SUBCOMMANDS:
        op = first_operand(args)[1]
        if name == "docker" and op == "buildx":
            op = first_operand(args[args.index("buildx") + 1:])[1]
        return f"{name} {op}" if op in SUBCOMMANDS[name] and not watching(args) else None
    return None


def heavy_in_command(command, extra=()):
    """The first heavy call in a shell command (also inside sh -c, eval and wrappers such as nohup), or None.
    A command that cannot be parsed is not called heavy: the hook fails open."""
    try:
        programs = programs_in(command)
    except ValueError:
        return None
    for name, args in programs:
        what = heavy_call(name, args, extra)
        if what:
            return what
    return None


def heavy_process_call(command, extra=()):
    """Like heavy_call, for a command line from ps. The text of `sh -c '...'` is not a running build."""
    argv = command.split()
    if not argv:
        return None
    name, args = os.path.basename(argv[0]), argv[1:]
    if name.startswith("java"):
        return "gradle build" if "org.gradle.wrapper.GradleWrapperMain" in command else None
    if name in SCRIPT_HOSTS:
        if not args or args[0].startswith("-"):
            return None
        name = re.sub(r"-cli$", "", re.sub(r"\.[cm]?js$", "", os.path.basename(args[0])))
        args = args[1:]
    return heavy_call(name, args, extra)


# -- environment ----------------------------------------------------------------------------------------------
def env_num(name, default):
    text = os.environ.get(name, "").strip()
    try:
        return float(text) if text else default
    except ValueError:
        return default


def extra_heavy():
    return set(os.environ.get("MAG_GATE_HEAVY_EXTRA", "").split())


def now():
    text = os.environ.get("MAG_TEST_NOW", "").strip()
    return float(text) if text else time.time()


def state_dir():
    if os.environ.get("MAG_STATE_DIR"):
        return os.environ["MAG_STATE_DIR"]
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "mac-agent-guards")


def gate_dir():
    return os.path.join(state_dir(), "gate")


def lock_dir():
    return os.path.join(gate_dir(), "heavy.lock")


def run(argv, timeout=15):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def read_file(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def file_age(path):
    """Seconds since the last change of `path` (real time, also in tests), or None if it is gone."""
    try:
        return time.time() - os.stat(path).st_mtime
    except OSError:
        return None


# -- measurements ---------------------------------------------------------------------------------------------
def number(text):
    try:
        return float(str(text).strip().replace(",", "."))
    except ValueError:
        return None


def sysctl_values():
    path = os.environ.get("MAG_TEST_SYSCTL_FILE")
    text = read_file(path) if path else run(["/usr/sbin/sysctl"] + list(SYSCTL_NAMES))
    values = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            values[key.strip()] = value.strip()
    return values


def memory_pressure_free():
    """Free memory % from memory_pressure, which can hang: hard time limit with perl alarm. None if unknown."""
    cmd = os.environ.get("MAG_TEST_MEMORY_PRESSURE_CMD")
    if not cmd and os.environ.get("MAG_TEST_SYSCTL_FILE"):
        return None   # tests never run the real tool
    limit = max(1, int(env_num("MAG_GATE_MEM_TIMEOUT_S", 10)))
    argv = ["/usr/bin/perl", "-e", "alarm shift; exec @ARGV", str(limit)] + (cmd or "/usr/bin/memory_pressure").split()
    m = re.search(r"free percentage:\s*(\d+)\s*%", run(argv, timeout=limit + 5))
    return int(m.group(1)) if m else None


def measure():
    v = sysctl_values()
    m = {"load1": None, "load5": None, "swap_mb": None, "mem_free": None, "ncpu": None, "mem_mb": None,
         "mem_source": None}
    loads = v.get("vm.loadavg", "").strip("{} ").split()
    if len(loads) >= 2:
        m["load1"], m["load5"] = number(loads[0]), number(loads[1])
    swap = re.search(r"used = ([0-9.,]+)([MG])", v.get("vm.swapusage", ""))
    if swap and number(swap.group(1)) is not None:
        m["swap_mb"] = number(swap.group(1)) * (1024 if swap.group(2) == "G" else 1)
    if v.get("hw.ncpu", "").isdigit():
        m["ncpu"] = int(v["hw.ncpu"])
    if v.get("hw.memsize", "").isdigit():
        m["mem_mb"] = int(v["hw.memsize"]) / 1048576
    if v.get("kern.memorystatus_level", "").isdigit():
        m["mem_free"], m["mem_source"] = int(v["kern.memorystatus_level"]), "kern.memorystatus_level"
    else:
        m["mem_free"] = memory_pressure_free()
        m["mem_source"] = "memory_pressure" if m["mem_free"] is not None else None
    return m


def thresholds(m):
    return {
        "load1_max": env_num("MAG_GATE_LOAD1_MAX", 3 * m["ncpu"] if m["ncpu"] else None),
        "load5_max": env_num("MAG_GATE_LOAD5_MAX", 2 * m["ncpu"] if m["ncpu"] else None),
        "mem_free_min": env_num("MAG_GATE_MEM_FREE_MIN", 20),
        "swap_max_mb": env_num("MAG_GATE_SWAP_MAX_MB", m["mem_mb"] / 2 if m["mem_mb"] else None),
        "mem_free_with_swap": env_num("MAG_GATE_MEM_FREE_WITH_SWAP", 30),
    }


def fmt(x):
    return f"{x:g}" if abs(x - round(x)) < 1e-9 else f"{x:.1f}"


def describe(m):
    parts = [f"load1 {fmt(m['load1'])}" if m["load1"] is not None else "load1 ?",
             f"load5 {fmt(m['load5'])}" if m["load5"] is not None else "load5 ?",
             f"free memory {m['mem_free']}%" if m["mem_free"] is not None else "free memory ?",
             f"swap {m['swap_mb']:.0f} MB" if m["swap_mb"] is not None else "swap ?"]
    return ", ".join(parts)


def load_problem(m, t, heavy):
    """(reason, unknown) for the measurements: (None, False) when there is room."""
    if m["load1"] is None or m["load5"] is None:
        return "cannot read the load average (sysctl vm.loadavg)", True
    if t["load1_max"] is None or t["load5_max"] is None:
        return "cannot read the number of CPUs (sysctl hw.ncpu); set MAG_GATE_LOAD1_MAX and MAG_GATE_LOAD5_MAX", True
    if m["mem_free"] is None:
        return "cannot read free memory (kern.memorystatus_level, memory_pressure)", True
    if m["swap_mb"] is None:
        return "cannot read swap usage (sysctl vm.swapusage)", True
    if t["swap_max_mb"] is None:
        return "cannot read the memory size (sysctl hw.memsize); set MAG_GATE_SWAP_MAX_MB", True
    if m["load1"] > t["load1_max"]:
        return f"load1 {fmt(m['load1'])} > {fmt(t['load1_max'])}", False
    if m["mem_free"] < t["mem_free_min"]:
        return f"free memory {m['mem_free']}% < {fmt(t['mem_free_min'])}%", False
    if m["swap_mb"] > t["swap_max_mb"] and m["mem_free"] < t["mem_free_with_swap"]:
        return (f"swap {m['swap_mb']:.0f} MB > {t['swap_max_mb']:.0f} MB while free memory {m['mem_free']}% < "
                f"{fmt(t['mem_free_with_swap'])}%"), False
    if heavy and m["load5"] >= t["load5_max"]:
        return f"load5 {fmt(m['load5'])} >= {fmt(t['load5_max'])} (heavy work needs less)", False
    return None, False


# -- processes ------------------------------------------------------------------------------------------------
def process_table():
    """Processes from ps (or the test fixture), or None if ps could not be read."""
    path = os.environ.get("MAG_TEST_PS_FILE")
    text = read_file(path) if path else run(["/bin/ps", "-axww", "-o", "pid=,ppid=,uid=,etime=,rss=,command="])
    procs = parse_ps(text)
    return procs if procs or path else None


def ancestors(procs):
    """The caller's PID and its ancestors (up to PID 1): their work and their reservation are the caller's own."""
    me = int(os.environ.get("MAG_TEST_SELF_PID") or os.getpid())
    chain = {me}
    if not os.environ.get("MAG_TEST_SELF_PID"):
        chain.add(os.getppid())
    parent = {p.pid: p.ppid for p in procs or ()}
    pid = parent.get(me, 0)
    while pid > 1 and pid not in chain and len(chain) < 200:
        chain.add(pid)
        pid = parent.get(pid, 0)
    return chain


def find(procs, pid):
    for p in procs or ():
        if p.pid == pid:
            return p
    return None


def alive(pid, start, procs, t):
    """True if `pid` still runs and is the same process (same start time). Unknown (no ps) counts as alive."""
    if pid <= 0:
        return False
    if procs is None:
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False
    p = find(procs, pid)
    if p is None:
        return False
    return start is None or abs((t - p.age) - float(start)) <= PID_START_SLACK_S


def heavy_process(procs, own):
    """The first heavy process that is not the caller or one of its ancestors, or None."""
    extra = extra_heavy()
    for p in procs or ():
        if p.pid not in own and heavy_process_call(p.command, extra):
            return p
    return None


def short(text, width=100):
    text = " ".join(text.split())   # npm pads its process title with spaces
    return text if len(text) <= width else text[:width - 3] + "..."


# -- reservation ----------------------------------------------------------------------------------------------
def read_owner(lock):
    try:
        with open(os.path.join(lock, "owner"), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def holder(procs, t):
    """The valid reservation (owner dict), or None if there is none or it is stale."""
    lock = lock_dir()
    if not os.path.isdir(lock):
        return None
    o = read_owner(lock)
    if o is None:
        age = file_age(lock)
        if age is not None and age < LOCK_WRITE_GRACE_S:
            return {"name": "?", "pid": 0, "at": t, "ttl": LOCK_WRITE_GRACE_S, "note": "being written"}
        return None
    try:
        age = t - float(o["at"])
        ttl = float(o["ttl"])
        pid = int(o["pid"])
    except (KeyError, TypeError, ValueError):
        return None
    if age < ttl:
        return o
    if pid > 0 and age < env_num("MAG_GATE_MAX_HOLD_H", 12) * 3600 and alive(pid, o.get("start"), procs, t):
        return o
    return None


def own(o, name, chain):
    try:
        pid = int(o.get("pid", 0))
    except (TypeError, ValueError):
        pid = 0
    return bool(name) and o.get("name") == name or pid > 0 and pid in chain


def describe_owner(o, t):
    if o.get("note"):
        return f"a reservation that is {o['note']}"
    try:
        mins = int((t - float(o["at"])) // 60)
        ttl = int(float(o["ttl"]) // 60)
        pid = int(o["pid"])
    except (KeyError, TypeError, ValueError):
        return "a reservation with an unreadable owner file"
    who = f"PID {pid}" if pid > 0 else "no process"
    return f"{o.get('name', '?')} ({who}, reserved {mins} min ago, TTL {ttl} min)"


def write_owner(lock, record):
    tmp = os.path.join(lock, f"owner.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(record, fh)
        fh.write("\n")
    os.replace(tmp, os.path.join(lock, "owner"))


def remove_lock(lock):
    old = f"{lock}.old.{os.getpid()}"
    try:
        os.rename(lock, old)
    except OSError:
        return False
    shutil.rmtree(old, ignore_errors=True)
    return True


def reserve(name, pid, ttl_s=None):
    """(exit code, message). pid 0 = no process: the reservation is valid only for its TTL."""
    t = now()
    procs = process_table()
    chain = ancestors(procs)
    start = None
    if pid > 0:
        p = find(procs, pid)
        if p is not None:
            start = t - p.age
        elif procs is not None and pid != os.getpid():
            return 2, f"resource-gate: PID {pid} is not running"
    ttl = ttl_s if ttl_s is not None else env_num("MAG_GATE_TTL_MIN", 20) * 60
    record = {"name": name, "pid": pid, "start": start, "at": t, "ttl": ttl}
    lock = lock_dir()
    try:
        os.makedirs(gate_dir(), exist_ok=True)
        os.mkdir(lock)
    except FileExistsError:
        o = holder(procs, t)
        if o is not None and o.get("name") != name:
            if own(o, "", chain):
                return 0, f"RESERVED: {name} runs under the reservation of its ancestor {describe_owner(o, t)}"
            return 1, "REFUSED: " + describe_owner(o, t)
        # Stale, or our own name: take it over under a second lock, with a re-read. Without that lock, a second
        # process that judged the old reservation stale before us could remove the one we are about to write.
        takeover = os.path.join(gate_dir(), "takeover.lock")
        try:
            os.mkdir(takeover)
        except FileExistsError:
            age = file_age(takeover)
            if age is not None and age > LOCK_WRITE_GRACE_S:
                try:
                    os.rmdir(takeover)
                except OSError:
                    pass
            return 1, "REFUSED: another process is taking the reservation over right now; try again"
        try:
            o = holder(procs, t)
            if o is not None and o.get("name") != name:
                return 1, "REFUSED: " + describe_owner(o, t)
            remove_lock(lock)
            try:
                os.mkdir(lock)
            except FileExistsError:
                return 1, "REFUSED: another process reserved it this moment"
        finally:
            try:
                os.rmdir(takeover)
            except OSError:
                pass
    except OSError as e:
        return 2, f"resource-gate: cannot create {lock} ({e.strerror})"
    write_owner(lock, record)
    return 0, f"RESERVED: {name} for " + (f"PID {pid}" if pid > 0 else f"{int(ttl)} s")


def release(name):
    lock = lock_dir()
    if not os.path.isdir(lock):
        return 0, "nothing reserved"
    o = read_owner(lock)
    if o is None or o.get("name") != name:
        owner = o.get("name", "?") if o else "an unknown owner"
        return 1, f"the reservation belongs to {owner}; left alone"
    remove_lock(lock)
    return 0, f"released: {name}"


# -- decisions ------------------------------------------------------------------------------------------------
def check(cls, name=""):
    """(ok, text, unknown). unknown: the gate could not measure something it needs."""
    m = measure()
    reason, unknown = load_problem(m, thresholds(m), cls == "heavy")
    if reason:
        return False, reason, unknown
    if cls == "heavy":
        t = now()
        procs = process_table()
        chain = ancestors(procs)
        o = holder(procs, t)
        if o is not None and not own(o, name, chain):
            return False, "another heavy job holds the reservation: " + describe_owner(o, t), False
        p = heavy_process(procs, chain)
        if p is not None:
            return False, f"another heavy job is running: PID {p.pid} {short(p.command)}", False
    return True, describe(m), False


def session_name(data):
    sid = re.sub(r"[^A-Za-z0-9]", "", str(data.get("session_id") or ""))[:12]
    return "session-" + (sid or "unknown")


def hook_main():
    raw = sys.stdin.read()   # always drain stdin
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("tool_name") not in SHELL_TOOLS:
            return 0
        command = (data.get("tool_input") or {}).get("command") or ""
        what = heavy_in_command(command, extra_heavy())
        if not what:
            return 0
        name = session_name(data)
        ok, reason, unknown = check("heavy", name)
        if unknown:
            return 0   # fail open: a gate that cannot measure must not stop work
        if ok:
            # A short reservation without a process closes the race between two sessions that start heavy work
            # within seconds of each other; after it, the running build itself shows up in ps.
            code, message = reserve(name, 0, env_num("MAG_GATE_HOOK_GRACE_S", 120))
            if code != 1:
                return 0
            reason = message[len("REFUSED: "):] if message.startswith("REFUSED: ") else message
            reason = "another heavy job holds the reservation: " + reason
        sys.stderr.write(
            f"resource-gate: blocked - heavy work ({what}) has to wait, this Mac is busy.\n"
            f"Reason: {reason}.\n"
            "Do not start it another way and do not work around this check. Do light work in the meantime and try "
            "again in a few minutes, or tell the user and wait. `resource-gate status` (in the plugin's scripts "
            "directory) shows the measurements. The user can lift the check with MAG_GATE_HOOK=off, or schedule "
            "the job with start-later --gate heavy.\n")
        return 2
    except Exception:   # noqa: BLE001 - the hook fails open on any error of its own
        return 0


def status():
    m = measure()
    t = thresholds(m)
    print("== resource-gate status (read-only)")
    print(f"measurements: {describe(m)}" + (f" (free memory from {m['mem_source']})" if m["mem_source"] else ""))
    show = {k: (fmt(v) if v is not None else "?") for k, v in t.items()}
    print(f"thresholds: light needs load1 <= {show['load1_max']}, free memory >= {show['mem_free_min']}%, and not "
          f"swap > {show['swap_max_mb']} MB with free memory < {show['mem_free_with_swap']}%; heavy also needs "
          f"load5 < {show['load5_max']}, no reservation of someone else and no other heavy process")
    for cls in ("light", "heavy"):
        ok, text, _ = check(cls)
        print(f"{cls}: " + (f"OK ({text})" if ok else f"WAIT: {text}"))
    tnow = now()
    procs = process_table()
    lock = lock_dir()
    if os.path.isdir(lock):
        o = read_owner(lock) or {"note": "without an owner file"}
        valid = holder(procs, tnow) is not None
        print(f"reservation: {describe_owner(o, tnow)} - " + ("valid" if valid else "stale, can be taken over"))
    else:
        print("reservation: none")
    extra = extra_heavy()
    busy = [p for p in procs or () if heavy_process_call(p.command, extra)]
    if procs is None:
        print("heavy processes: unknown (ps failed)")
    for p in busy:
        print(f"heavy process: PID {p.pid}  {short(p.command)}")
    if procs is not None and not busy:
        print("heavy processes: none")
    print(f"state directory: {gate_dir()}")
    return 0


USAGE = ("usage: resource-gate check light|heavy [NAME] | reserve NAME PID | release NAME | status\n"
         "NAME: letters, digits, '.', '_' and '-', at most 64 characters\n")


def main(argv):
    cmd = argv[0] if argv else ""
    if cmd == "check" and len(argv) in (2, 3) and argv[1] in ("light", "heavy") \
            and (len(argv) == 2 or NAME.match(argv[2])):
        ok, text, _ = check(argv[1], argv[2] if len(argv) == 3 else "")
        print(f"OK {argv[1]}: {text}" if ok else f"WAIT: {text}")
        return 0 if ok else 1
    if cmd == "reserve" and len(argv) == 3 and NAME.match(argv[1]) and argv[2].isdigit() and int(argv[2]) > 0:
        code, message = reserve(argv[1], int(argv[2]))
        (sys.stdout if code != 2 else sys.stderr).write(message + "\n")
        return code
    if cmd == "release" and len(argv) == 2 and NAME.match(argv[1]):
        code, message = release(argv[1])
        print(message)
        return code
    if cmd == "status" and len(argv) == 1:
        return status()
    if cmd == "hook" and len(argv) == 1:
        return hook_main()
    sys.stderr.write(USAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
