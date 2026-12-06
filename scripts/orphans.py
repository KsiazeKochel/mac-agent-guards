#!/usr/bin/python3
"""orphans: report what agents left running on this Mac.

    orphans.py            report only; changes nothing
    orphans.py --clean    also stops CERTAIN orphans: Firebase emulator workers (Firestore, Storage rules,
                          Pub/Sub, Database, functions runtime) of the current user whose parent is gone
                          (parent PID 1), each by its exact PID with SIGTERM, after re-checking that the PID
                          still belongs to the same orphaned process. Nothing else is ever stopped, and never
                          by name or pattern.

Reported only (a person decides): running iOS simulators and whether any process outside the simulator still
uses them, Android emulators, dev servers listening on TCP, detached `firebase emulators:*` CLIs, orphaned
`sleep` / `tail -f` processes and shell loops, Gradle and Kotlin daemons.

Test inputs (no machine access when set): MAG_TEST_PS_FILE (lines of `ps -axww -o pid=,ppid=,uid=,etime=,rss=,
command=`), MAG_TEST_LSOF_FILE (`lsof -nP -iTCP -sTCP:LISTEN -Fpcn` output), MAG_TEST_UID (current user id).
With MAG_TEST_PS_FILE set, --clean never sends a signal: it appends "kill -TERM <PID>" lines to
MAG_TEST_ACTIONS_FILE instead. MAG_ORPHAN_MIN_AGE_MIN (default 60) is the minimum age of reported loops.
"""
import os
import plistlib
import re
import signal
import subprocess
import sys
from collections import namedtuple

Proc = namedtuple("Proc", "pid ppid uid age rss command")

FIREBASE_WORKER = re.compile(r"cloud-firestore-emulator|cloud-storage-rules-runtime|pubsub-emulator|"
                             r"firebase-database-emulator|firebase-tools/lib/emulator/|/\.cache/firebase/emulators/")
FIREBASE_CLI = re.compile(r"(^|[/\s])firebase(\.js)?\s+emulators:")
LAUNCHD_SIM = re.compile(r"/launchd_sim(\s|$)")
SIM_DEVICE = re.compile(r"/([0-9A-F]{8}-(?:[0-9A-F]{4}-){3}[0-9A-F]{12})/data/")
SIM_HELPERS = ("launchd_sim", "SimMetalHost", "SimRenderServer")
ANDROID = re.compile(r"qemu-system-[\w-]+|(^|/)emulator\s.*-avd\s")
AVD = re.compile(r"-avd\s+(\S+)|\s@(\S+)")
DEV_PROGRAM = re.compile(r"^(node|deno|bun|python[\d.]*|Python|ruby|php|java|uvicorn|gunicorn|next-server.*)$")
DAEMON = re.compile(r"GradleDaemon|KotlinCompileDaemon|kotlin-daemon")
SHELLS = {"bash", "zsh", "sh", "dash"}
TEMP_PREFIXES = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")
LOOP = re.compile(r"\b(while|until|for)\b|\bsleep\b")


# -- input --------------------------------------------------------------------------------------------------
def parse_etime(text):
    """ps etime ([[dd-]hh:]mm:ss) in seconds."""
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        days = int(d)
    parts = [int(x) for x in text.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, s = parts[-3:]
    return days * 86400 + h * 3600 + m * 60 + s


def parse_ps(text):
    procs = []
    for line in text.splitlines():
        f = line.split(None, 5)
        if len(f) < 6:
            continue
        try:
            procs.append(Proc(int(f[0]), int(f[1]), int(f[2]), parse_etime(f[3]), int(f[4]), f[5]))
        except ValueError:
            continue
    return procs


def parse_lsof(text):
    """{pid: [port, ...]} from `lsof -Fpcn` output."""
    ports, pid = {}, None
    for line in text.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            port = line.rsplit(":", 1)[-1]
            if port.isdigit() and port not in ports.setdefault(pid, []):
                ports[pid].append(port)
    return ports


def run(argv):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def read_file(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def load():
    if os.environ.get("MAG_TEST_PS_FILE"):
        ps_text = read_file(os.environ["MAG_TEST_PS_FILE"])
        lsof_file = os.environ.get("MAG_TEST_LSOF_FILE")
        lsof_text = read_file(lsof_file) if lsof_file else ""
    else:
        ps_text = run(["/bin/ps", "-axww", "-o", "pid=,ppid=,uid=,etime=,rss=,command="])
        lsof_text = run(["/usr/sbin/lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpcn"])
    return parse_ps(ps_text), parse_lsof(lsof_text)


# -- formatting ---------------------------------------------------------------------------------------------
def age(seconds):
    d, rest = divmod(seconds, 86400)
    h, rest = divmod(rest, 3600)
    m = rest // 60
    if d:
        return f"{d}d{h}h"
    if h:
        return f"{h}h{m:02d}m"
    return f"{m}m"


def mem(kb):
    return f"{kb / 1048576:.1f} GB" if kb >= 1048576 else f"{kb // 1024} MB"


def program(command):
    return os.path.basename(command.split(None, 1)[0]) if command.strip() else ""


def short(command, width=90):
    return command if len(command) <= width else command[:width - 3] + "..."


# -- report -------------------------------------------------------------------------------------------------
def report(procs, listeners, me, home, min_age, own=()):
    """(report lines, processes that --clean may stop). `own`: PIDs of this report and its caller."""
    procs = [p for p in procs if p.pid not in own]
    lines, clean, listed = [], [], set()

    # 1. Firebase emulators
    workers = [p for p in procs if FIREBASE_WORKER.search(p.command) and not FIREBASE_CLI.search(p.command)]
    clis = [p for p in procs if FIREBASE_CLI.search(p.command)]
    orphaned = [p for p in workers if p.ppid == 1]
    lines.append(f"Firebase emulators: {len(orphaned)} orphaned worker(s), {len(workers) - len(orphaned)} with a "
                 f"live parent, {len(clis)} emulator CLI(s)")
    for p in orphaned:
        mine = p.uid == me
        if mine:
            clean.append(p)
        verdict = "ORPHAN, --clean stops it" if mine else f"ORPHAN of user {p.uid}, report only"
        lines.append(f"  PID {p.pid}  up {age(p.age)}  {mem(p.rss)}  {verdict}: {short(p.command)}")
    for p in clis:
        if p.ppid == 1:
            lines.append(f"  PID {p.pid}  up {age(p.age)}  detached emulator CLI (report only, it may run on "
                         f"purpose): {short(p.command)}")
    listed.update(p.pid for p in workers + clis)

    # 2. iOS simulators
    sims = [p for p in procs if LAUNCHD_SIM.search(p.command) and SIM_DEVICE.search(p.command)]
    lines.append(f"iOS simulators running: {len(sims)}")
    default_set = os.path.join(home, "Library", "Developer", "CoreSimulator", "Devices")
    for sim in sims:
        m = SIM_DEVICE.search(sim.command)
        udid = m.group(1)
        prefix = sim.command[:m.start()]
        start = prefix.rfind(" /")
        set_dir = prefix[start + 1:] if start >= 0 else prefix
        users = [p for p in procs if udid in p.command and p.pid != sim.pid and p.ppid != sim.pid
                 and not any(h in p.command for h in SIM_HELPERS)]
        name = device_name(os.path.join(set_dir, udid, "device.plist"))
        state = f"used by {len(users)} process(es) outside the simulator" if users else \
            "no process outside the simulator uses it"
        if set_dir == default_set:
            hint = f"xcrun simctl shutdown {udid}"
        else:
            hint = f"xcrun simctl --set '{set_dir}' shutdown {udid}"
        lines.append(f"  {udid} \"{name}\"  up {age(sim.age)}  {state}  (report only; to stop: {hint})")

    # 3. Android emulators
    androids = [p for p in procs if ANDROID.search(p.command) and p.pid not in listed]
    lines.append(f"Android emulators running: {len(androids)}")
    for p in androids:
        m = AVD.search(p.command)
        avd = (m.group(1) or m.group(2)) if m else "?"
        parent = "parent gone" if p.ppid == 1 else f"parent {p.ppid}"
        lines.append(f"  PID {p.pid}  AVD {avd}  up {age(p.age)}  {mem(p.rss)}  {parent}  (report only; stop it "
                     f"from the tool that started it, or `adb -s <serial> emu kill`)")
    listed.update(p.pid for p in androids)

    # 4. Dev servers listening on TCP
    by_pid = {p.pid: p for p in procs}
    servers = [by_pid[pid] for pid in sorted(listeners) if pid in by_pid and pid not in listed
               and by_pid[pid].uid == me and DEV_PROGRAM.match(program(by_pid[pid].command))
               and not DAEMON.search(by_pid[pid].command)]
    lines.append(f"Dev servers listening on TCP: {len(servers)}")
    for p in servers:
        parent = "parent gone" if p.ppid == 1 else f"parent {p.ppid}"
        ports = ",".join(listeners[p.pid])
        lines.append(f"  PID {p.pid}  port {ports}  up {age(p.age)}  {mem(p.rss)}  {parent}  (report only): "
                     f"{short(p.command)}")
    listed.update(p.pid for p in servers)

    # 5. Orphaned helpers and loops (parent gone)
    loops = []
    for p in procs:
        if p.ppid != 1 or p.uid != me or p.pid in listed or p.age < min_age:
            continue
        prog, args = program(p.command), p.command.split()[1:]
        if prog == "sleep":
            loops.append((p, "orphaned sleep (its loop is gone)"))
        elif prog == "tail" and any(a.startswith("-") and ("f" in a or "F" in a) for a in args):
            loops.append((p, "orphaned tail -f"))
        elif prog in SHELLS:
            script = args[0] if args else ""
            if "-c" in args and LOOP.search(p.command):
                loops.append((p, "orphaned shell loop"))
            elif script.startswith(temp_prefixes()):
                loops.append((p, "orphaned shell script from a temporary directory"))
    lines.append(f"Orphaned sleep / tail -f / shell loops older than {age(min_age)}: {len(loops)}")
    for p, what in loops:
        lines.append(f"  PID {p.pid}  up {age(p.age)}  {what} (report only; if it is certainly yours: "
                     f"kill {p.pid}): {short(p.command)}")

    # 6. Gradle and Kotlin daemons
    daemons = [p for p in procs if DAEMON.search(p.command) and p.uid == me]
    total = sum(p.rss for p in daemons)
    lines.append(f"Gradle/Kotlin daemons: {len(daemons)} using {mem(total)} (report only; they stop after being "
                 f"idle, and `gradle --stop` stops every daemon of that Gradle version, other sessions' too)")
    return lines, clean


def temp_prefixes():
    """Temporary directories, including $TMPDIR and Claude Code's CLAUDE_CODE_TMPDIR when they are set."""
    extra = [os.environ.get(k, "") for k in ("TMPDIR", "CLAUDE_CODE_TMPDIR")]
    return TEMP_PREFIXES + tuple(e.rstrip("/") + "/" for e in extra if e.startswith("/"))


def device_name(path):
    try:
        with open(path, "rb") as fh:
            return str(plistlib.load(fh).get("name", "?"))
    except Exception:
        return "?"


# -- clean --------------------------------------------------------------------------------------------------
def still_same(p, me):
    """Re-read the PID right before signalling it: same orphaned process of the same user."""
    if os.environ.get("MAG_TEST_PS_FILE"):
        current = [q for q in parse_ps(read_file(os.environ["MAG_TEST_PS_FILE"])) if q.pid == p.pid]
    else:
        current = parse_ps(f"{p.pid} " + run(["/bin/ps", "-ww", "-o", "ppid=,uid=,etime=,rss=,command=",
                                                "-p", str(p.pid)]).strip())
    return len(current) == 1 and current[0].ppid == 1 and current[0].uid == me and \
        current[0].command == p.command and current[0].age >= p.age


def stop(processes, me):
    lines = []
    for p in processes:
        if not still_same(p, me):
            lines.append(f"  PID {p.pid}: skipped, it is no longer the same orphaned process")
            continue
        if os.environ.get("MAG_TEST_PS_FILE"):
            with open(os.environ["MAG_TEST_ACTIONS_FILE"], "a", encoding="utf-8") as fh:
                fh.write(f"kill -TERM {p.pid}\n")
        else:
            try:
                os.kill(p.pid, signal.SIGTERM)
            except OSError as e:
                lines.append(f"  PID {p.pid}: not stopped ({e.strerror})")
                continue
        lines.append(f"  PID {p.pid}: sent SIGTERM")
    return lines


def main(argv):
    if argv not in ([], ["--clean"]):
        sys.stderr.write("usage: orphans.py [--clean]\n")
        return 2
    me = int(os.environ.get("MAG_TEST_UID", os.getuid()))
    home = os.environ.get("HOME") or os.path.expanduser("~")
    try:
        min_age = int(os.environ.get("MAG_ORPHAN_MIN_AGE_MIN", "60")) * 60
    except ValueError:
        min_age = 3600
    procs, listeners = load()
    own = () if os.environ.get("MAG_TEST_PS_FILE") else (os.getpid(), os.getppid())
    lines, clean = report(procs, listeners, me, home, min_age, own)
    mode = "clean: stops certain orphans by PID" if argv else "report only, nothing is changed"
    print(f"== Orphan report ({mode})")
    print("\n".join(lines))
    if argv:
        print(f"-- --clean: {len(clean)} certain orphan(s) to stop")
        out = stop(clean, me)
        if out:
            print("\n".join(out))
    print("== end")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
