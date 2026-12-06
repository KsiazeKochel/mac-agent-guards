#!/usr/bin/python3
"""start-later: run one command later - at a given time and/or once the resource gate lets it through - with a
deadline after which it gives up, a log and a PID file. No daemon, no queue: you start it in the background, it
waits, runs the command once and exits.

    start-later --name NAME [--at TIME] [--gate light|heavy] [--deadline TIME] [--poll SECONDS] [--log FILE]
                [--detach] -- COMMAND [ARG...]
    start-later status

TIME is HH:MM (the next time the clock shows it), "YYYY-MM-DD HH:MM" (local time), +N followed by s, m, h or d
(from now), @EPOCH (seconds) or now. Without --at the command may start right away. The default deadline is
12 hours after the start time; if the command has not started by then, start-later gives up.

--gate light|heavy waits until `resource-gate check` says OK, every --poll seconds (default 120). For heavy work
it then reserves the gate under NAME for its own PID and releases it when the command ends, so the command and
everything it starts (a `claude -p` session, a build) runs under that reservation.

--detach starts the waiting process in a new session (detached from the terminal and from the calling agent's
process group), prints its PID and returns. Without it, start it yourself, for example with nohup ... &.

Files (in $MAG_STATE_DIR/start-later/): NAME.pid holds the PID of the waiting start-later process while it waits
or runs (stop it with `kill <that PID>`: it forwards SIGTERM to the command and cleans up); NAME.log gets
start-later's own lines and the command's output (--log FILE puts the log elsewhere). The command runs without a
shell, in the current directory; use `-- bash -c '...'` for pipes and redirections.

Exit code: the command's own exit code once it ran (128+N if a signal N ended it); 2 = usage error or a job with
this NAME is already waiting or running; 75 = gave up at the deadline; 127 = the command could not be started;
143 = stopped by SIGTERM or SIGINT.
"""
import os
import re
import shlex
import signal
import subprocess
import sys
import time

sys.dont_write_bytecode = True   # never leave __pycache__ in the plugin directory
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import resource_gate as gate  # noqa: E402

NAME = gate.NAME
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
DEFAULT_DEADLINE_S = 12 * 3600
WAIT_LOG_EVERY_S = 1800
GAVE_UP, NOT_STARTED, STOPPED = 75, 127, 143


class Stopped(Exception):
    pass


class Usage(Exception):
    pass


def parse_time(text, now):
    """Epoch seconds for TIME (see the module help). ValueError if it cannot be parsed."""
    t = text.strip()
    if t == "now":
        return now
    if re.match(r"^@\d+$", t):
        return float(t[1:])
    m = re.match(r"^\+(\d+)([smhd])$", t)
    if m:
        return now + int(m.group(1)) * UNITS[m.group(2)]
    m = re.match(r"^(\d{1,2}):(\d{2})$", t)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if hh > 23 or mm > 59:
            raise ValueError(text)
        lt = time.localtime(now)
        for day in (0, 1):
            candidate = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + day, hh, mm, 0, 0, 0, -1))
            if candidate > now:
                return candidate
        raise ValueError(text)
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})$", t)
    if m:
        y, mo, d, hh, mm = (int(x) for x in m.groups())
        if not (1 <= mo <= 12 and 1 <= d <= 31 and hh <= 23 and mm <= 59):
            raise ValueError(text)
        return time.mktime((y, mo, d, hh, mm, 0, 0, 0, -1))
    raise ValueError(text)


def stamp(t):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


def parse_args(argv, now):
    """Options as a dict. Raises Usage with a message."""
    if "--" not in argv:
        raise Usage("missing `--` before the command")
    cut = argv.index("--")
    opts, command = argv[:cut], argv[cut + 1:]
    if not command:
        raise Usage("missing command after `--`")
    o = {"name": None, "at": None, "gate": None, "deadline": None, "poll": 120.0, "log": None, "detach": False,
         "command": command}
    i = 0
    while i < len(opts):
        key = opts[i]
        if key == "--detach":
            o["detach"] = True
            i += 1
            continue
        if key not in ("--name", "--at", "--gate", "--deadline", "--poll", "--log") or i + 1 >= len(opts):
            raise Usage(f"unknown option or missing value: {key}")
        o[key[2:]] = opts[i + 1]
        i += 2
    if not o["name"] or not NAME.match(o["name"]):
        raise Usage("--name NAME is required: letters, digits, '.', '_' and '-', at most 64 characters")
    if o["gate"] not in (None, "light", "heavy"):
        raise Usage("--gate takes light or heavy")
    try:
        o["at"] = parse_time(o["at"], now) if o["at"] else now
        o["deadline"] = parse_time(o["deadline"], now) if o["deadline"] else o["at"] + DEFAULT_DEADLINE_S
    except ValueError as e:
        raise Usage(f"cannot read the time {e}: use HH:MM, 'YYYY-MM-DD HH:MM', +N[smhd], @EPOCH or now")
    if o["deadline"] <= now or o["deadline"] <= o["at"]:
        raise Usage(f"the deadline {stamp(o['deadline'])} must be later than now and than the start time "
                    f"{stamp(o['at'])}")
    try:
        o["poll"] = float(o["poll"])
    except ValueError:
        raise Usage("--poll takes a number of seconds")
    if o["poll"] <= 0:
        raise Usage("--poll takes a positive number of seconds")
    return o


# -- files ----------------------------------------------------------------------------------------------------
def jobs_dir():
    return os.path.join(gate.state_dir(), "start-later")


def pid_path(name):
    return os.path.join(jobs_dir(), name + ".pid")


def log_path(name):
    return os.path.join(jobs_dir(), name + ".log")


def read_pid(name):
    try:
        with open(pid_path(name), encoding="utf-8") as fh:
            return int(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def is_job(pid, name, procs):
    """True if `pid` is a start-later process for NAME (by its command line, so a reused PID does not count)."""
    if procs is None:
        return gate.alive(pid, None, None, 0)
    p = gate.find(procs, pid)
    if p is None:
        return False
    words = p.command.split()
    starts = [k for k, w in enumerate(words) if os.path.basename(w) == "start_later.py"]
    if not starts:
        return False
    opts = words[starts[0] + 1:]
    opts = opts[:opts.index("--")] if "--" in opts else opts   # only its own options, not the command's
    return any(opts[k] == "--name" and opts[k + 1] == name for k in range(len(opts) - 1))


def active_pid(name, procs=None):
    pid = read_pid(name)
    if pid is None:
        return None
    if procs is None:
        procs = gate.process_table()
    return pid if pid != os.getpid() and is_job(pid, name, procs) else None


def claim_pid(name):
    """Create NAME.pid with our PID (O_EXCL, so of two starts with one name only one wins). None on success,
    otherwise the PID of the job that has the name (0 while its PID file is still being written)."""
    path = pid_path(name)
    for _ in range(3):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            other = active_pid(name)
            if other:
                return other
            if read_pid(name) is None and gate.file_age(path) is not None and gate.file_age(path) < 5:
                return 0
            try:
                os.remove(path)   # stale: its process is gone or is another program now
            except OSError:
                pass
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()}\n")
        return None
    return 0


def remove_pid(name):
    if read_pid(name) == os.getpid():
        try:
            os.remove(pid_path(name))
        except OSError:
            pass


# -- running --------------------------------------------------------------------------------------------------
class Job:
    def __init__(self, o, log):
        self.o, self.log, self.child, self.reserved = o, log, None, False

    def say(self, text):
        self.log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} start-later[{os.getpid()}] {self.o['name']}: "
                       f"{text}\n")
        self.log.flush()

    def wait_for_start(self):
        """True when the command may start, False when the deadline passed first."""
        o, last_reason, last_logged = self.o, None, 0.0
        while True:
            t = time.time()
            if t >= o["deadline"]:
                self.say(f"gave up: deadline {stamp(o['deadline'])} passed" +
                         (f"; last reason to wait: {last_reason}" if last_reason else ""))
                return False
            if t < o["at"]:
                time.sleep(max(0.05, min(o["poll"], 60, o["at"] - t, o["deadline"] - t)))
                continue
            if not o["gate"]:
                return True
            ok, reason, _ = gate.check(o["gate"], o["name"])
            if ok and o["gate"] == "heavy":
                code, message = gate.reserve(o["name"], os.getpid())
                ok = code == 0
                self.reserved = ok and " runs under the reservation of " not in message
                reason = message if code == 0 else f"reservation: {message}"
            if ok:
                self.say(f"gate {o['gate']}: OK ({reason})")
                return True
            if reason != last_reason or t - last_logged >= WAIT_LOG_EVERY_S:
                self.say(f"waiting: {reason}")
                last_reason, last_logged = reason, t
            time.sleep(max(0.05, min(o["poll"], o["deadline"] - t)))

    def run_command(self):
        cmd = self.o["command"]
        self.say(f"starting: {shlex.join(cmd)}")
        try:
            self.child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT)
        except OSError as e:
            self.say(f"could not start the command: {e.strerror or e}")
            return NOT_STARTED
        self.say(f"command PID {self.child.pid}")
        rc = self.child.wait()
        rc = 128 - rc if rc < 0 else rc
        self.say(f"finished: exit code {rc}")
        return rc

    def stop_child(self):
        """Forward SIGTERM to our own child (by its exact PID) and give it 30 seconds to end."""
        if self.child is None or self.child.poll() is not None:
            return
        self.say(f"sending SIGTERM to the command (PID {self.child.pid})")
        self.child.terminate()
        try:
            self.child.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.say(f"the command (PID {self.child.pid}) is still running after 30 s; left alone")

    def release(self):
        if self.reserved:
            code, message = gate.release(self.o["name"])
            self.say(f"resource gate: {message}")
            self.reserved = False


def on_signal(signum, frame):
    raise Stopped(signum)


def run_job(o):
    os.makedirs(jobs_dir(), exist_ok=True)
    path = o["log"] or log_path(o["name"])
    try:
        log = open(path, "a", encoding="utf-8")
    except OSError as e:
        sys.stderr.write(f"start-later: cannot open the log {path} ({e.strerror})\n")
        return 2
    with log:
        other = claim_pid(o["name"])
        if other is not None:
            sys.stderr.write(f"start-later: a job named {o['name']} is already waiting or running"
                             + (f" (PID {other})" if other else "") + "\n")
            return 2
        job = Job(o, log)
        old = {s: signal.signal(s, on_signal) for s in (signal.SIGTERM, signal.SIGINT)}
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            job.say(f"scheduled: start {stamp(o['at'])}, gate {o['gate'] or 'none'}, deadline "
                    f"{stamp(o['deadline'])}, command: {shlex.join(o['command'])}")
            if not job.wait_for_start():
                return GAVE_UP
            return job.run_command()
        except Stopped as s:
            for sig in old:
                signal.signal(sig, signal.SIG_IGN)
            job.say(f"stopped by signal {s.args[0]}")
            job.stop_child()
            return STOPPED
        finally:
            job.release()
            remove_pid(o["name"])
            for sig, handler in old.items():
                signal.signal(sig, handler)


def detach(o):
    """Start this script again without --detach, in its own session, and return at once."""
    other = active_pid(o["name"])
    if other:
        sys.stderr.write(f"start-later: a job named {o['name']} is already waiting or running (PID {other})\n")
        return 2
    os.makedirs(jobs_dir(), exist_ok=True)
    path = os.path.abspath(o["log"] or log_path(o["name"]))
    args = ["--name", o["name"], "--at", f"@{int(o['at'])}", "--deadline", f"@{int(o['deadline'])}",
            "--poll", f"{o['poll']:g}", "--log", path] + (["--gate", o["gate"]] if o["gate"] else [])
    with open(path, "a", encoding="utf-8") as log:
        p = subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__)] + args + ["--"] + o["command"],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, close_fds=True)
    print(f"start-later: {o['name']} waits in the background (PID {p.pid}); log {path}; "
          f"PID file {pid_path(o['name'])}")
    return 0


def last_line(path):
    """The last start-later line of a log, or ''."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 65536))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        if " start-later[" in line:
            return line
    return ""


def status():
    d = jobs_dir()
    try:
        files = os.listdir(d)
    except OSError:
        files = []
    names = sorted({f[:-4] for f in files if f.endswith((".pid", ".log")) and NAME.match(f[:-4])})
    if not names:
        print(f"start-later: no jobs in {d}")
        return 0
    procs = gate.process_table()
    for name in names:
        pid = read_pid(name)
        if pid is None:
            state = "not running"
        elif is_job(pid, name, procs):
            state = f"waiting or running (PID {pid})"
        else:
            state = f"not running (stale PID file: PID {pid} is not this job)"
        last = last_line(log_path(name))
        print(f"{name}: {state}" + (f"\n  last: {last}" if last else ""))
    return 0


def main(argv):
    if argv == ["status"]:
        return status()
    if argv in (["-h"], ["--help"]):
        sys.stdout.write(__doc__)
        return 0
    try:
        o = parse_args(argv, time.time())
    except Usage as e:
        sys.stderr.write(f"start-later: {e}\nusage: start-later --name NAME [--at TIME] [--gate light|heavy] "
                         f"[--deadline TIME] [--poll SECONDS] [--log FILE] [--detach] -- COMMAND [ARG...]\n"
                         f"       start-later status\n")
        return 2
    if o["detach"]:
        return detach(o)
    return run_job(o)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
