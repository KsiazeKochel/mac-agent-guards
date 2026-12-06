#!/usr/bin/python3
"""usage-forecast: will this account's 5-hour and weekly usage windows last until they reset, and is it idle?

Data source: only the JSON that Claude Code passes on stdin to a status line command. For claude.ai Pro, Max and
Ultra subscribers it contains rate_limits.five_hour and rate_limits.seven_day, each with used_percentage (0-100)
and resets_at (Unix epoch seconds), after the first API response of the session (documented at
https://code.claude.com/docs/en/statusline). Nothing else is read: no credentials, no keychain, no network.

    usage_forecast.py statusline [--record-only]   status line command: records a sample, prints one line
    usage_forecast.py report                       the forecast from the recorded samples, for people and scripts

The numbers in one session's status line are as fresh as that session's last API response, and several sessions
report at different times. Within one window the used percentage never goes down, so the forecast uses the
highest value seen so far (the time it was first seen is when it happened).

Forecast per window: forecast = used % + pace x hours until the reset. The pace is measured over the last hour
(the 5-hour window) or the last day (the weekly window) when the samples cover at least 20 minutes or 3 hours of
it, otherwise it is the average since the window started. Signals:
  LIMIT  at this pace the limit is reached before the reset (report exit code 4);
  IDLE   no new usage seen for MAG_USAGE_IDLE_MIN minutes while the 5-hour window is below MAG_USAGE_TARGET_PCT at
         its reset, or the 5-hour window has reset and nothing was used since (exit code 3);
  LOW    the forecast at the reset is below MAG_USAGE_TARGET_PCT and less than MAG_USAGE_LATE_H hours (weekly:
         MAG_USAGE_WEEK_LATE_H) are left - capacity will go unused (exit code 3).
report exit codes: 0 = nothing to act on, 1 = no data yet, 3 = capacity going unused, 4 = a limit comes first.

Samples go to MAG_USAGE_FILE (default $MAG_STATE_DIR/usage-samples.jsonl): a line when a value rises, a window
changes, or every 5 minutes. Samples older than 8 days are dropped. MAG_TEST_NOW (epoch seconds) replaces the
clock in tests.
"""
import json
import os
import sys
import time

WINDOWS = (
    # key, label, length, pace span, minimum span for a measured pace
    ("five_hour", "5h", 5 * 3600, 3600, 20 * 60),
    ("seven_day", "7d", 7 * 86400, 86400, 3 * 3600),
)
NAMES = {"five_hour": "5-hour window", "seven_day": "weekly window"}
RESET_SLACK_S = 300        # resets_at values this close belong to the same window
SAMPLE_EVERY_S = 300       # an unchanged value is recorded again after this long
KEEP_S = 8 * 86400
PRUNE_BYTES = 1 << 20
STATUSLINE_TAIL_BYTES = 256 << 10
OK, NO_DATA, UNUSED, LIMIT = 0, 1, 3, 4


def env_num(name, default):
    text = os.environ.get(name, "").strip()
    try:
        return float(text) if text else default
    except ValueError:
        return default


def now():
    text = os.environ.get("MAG_TEST_NOW", "").strip()
    return float(text) if text else time.time()


def samples_path():
    if os.environ.get("MAG_USAGE_FILE"):
        return os.environ["MAG_USAGE_FILE"]
    state = os.environ.get("MAG_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"),
        "mac-agent-guards")
    return os.path.join(state, "usage-samples.jsonl")


# -- samples --------------------------------------------------------------------------------------------------
def valid(s):
    return isinstance(s, dict) and s.get("w") in NAMES and all(
        isinstance(s.get(k), (int, float)) and not isinstance(s.get(k), bool) for k in ("t", "p", "r"))


def read_samples(path, tail_bytes=None):
    cut = False
    try:
        with open(path, "rb") as fh:
            if tail_bytes:
                fh.seek(0, os.SEEK_END)
                cut = fh.tell() > tail_bytes
                fh.seek(max(0, fh.tell() - tail_bytes))
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = data.splitlines()
    if cut:
        lines = lines[1:]   # the first line of a tail may be cut
    out = []
    for line in lines:
        try:
            s = json.loads(line)
        except ValueError:
            continue
        if valid(s):
            out.append(s)
    return out


def from_status_json(data):
    """[(window key, used %, resets_at)] from the status line JSON; windows that are missing are skipped."""
    limits = data.get("rate_limits") if isinstance(data, dict) else None
    found = []
    if not isinstance(limits, dict):
        return found
    for key, *_ in WINDOWS:
        w = limits.get(key)
        if not isinstance(w, dict):
            continue
        p, r = w.get("used_percentage"), w.get("resets_at")
        if isinstance(p, bool) or isinstance(r, bool) or not isinstance(p, (int, float)) \
                or not isinstance(r, (int, float)):
            continue
        found.append((key, float(p), int(r)))
    return found


def new_samples(values, known, t):
    """Samples worth writing: a value that rose, a new window, or the same value after SAMPLE_EVERY_S."""
    latest = {}
    for s in known:
        if s["w"] not in latest or s["t"] >= latest[s["w"]]["t"]:
            latest[s["w"]] = s
    out = []
    for key, p, r in values:
        if r <= t:
            continue   # a window that has already reset is stale data
        prev = latest.get(key)
        if prev and abs(prev["r"] - r) <= RESET_SLACK_S and p <= prev["p"] and t - prev["t"] < SAMPLE_EVERY_S:
            continue
        out.append({"t": round(t, 1), "w": key, "p": p, "r": r})
    return out


def append(path, samples, t):
    if not samples:
        return
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(s, separators=(",", ":")) + "\n" for s in samples))
        if os.path.getsize(path) > PRUNE_BYTES:
            prune(path, t)
    except OSError:
        pass   # a status line must never fail because of its notes


def prune(path, t):
    lock = path + ".lock"
    try:
        os.mkdir(lock)
    except OSError:
        try:
            if time.time() - os.stat(lock).st_mtime > 60:
                os.rmdir(lock)   # left behind by a crash; the next call prunes
        except OSError:
            pass
        return
    try:
        keep = [s for s in read_samples(path) if s["t"] >= t - KEEP_S]
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(s, separators=(",", ":")) + "\n" for s in keep))
        os.replace(tmp, path)
    finally:
        os.rmdir(lock)


# -- forecast -------------------------------------------------------------------------------------------------
def highest_until(window, x):
    """The highest used % seen at or before time x (window: samples of one window, sorted by time)."""
    seen = [s["p"] for s in window if s["t"] <= x]
    return max(seen) if seen else window[0]["p"]


def forecast(samples, key, t, cfg):
    """A dict describing one window, or None if there is no sample for it."""
    length, span, min_span = next((w[2], w[3], w[4]) for w in WINDOWS if w[0] == key)
    mine = sorted((s for s in samples if s["w"] == key), key=lambda s: s["t"])
    if not mine:
        return None
    reset = max(s["r"] for s in mine)
    window = [s for s in mine if abs(s["r"] - reset) <= RESET_SLACK_S]
    last_seen = max(s["t"] for s in samples)
    f = {"key": key, "reset": reset, "last_seen": last_seen}
    if reset <= t:
        f["state"] = "IDLE" if key == "five_hour" and t - reset >= cfg["idle_s"] else "RESET"
        return f
    used = max(s["p"] for s in window)
    last_rise = min(s["t"] for s in window if s["p"] >= used)
    hours_left = (reset - t) / 3600
    end = t if t - last_seen <= cfg["idle_s"] else last_seen
    start = max(end - span, window[0]["t"])
    if end - start >= min_span:
        pace = max(0.0, (highest_until(window, end) - highest_until(window, start)) / ((end - start) / 3600))
        source = f"last {duration(end - start)}"
    else:
        elapsed = max(900.0, t - (reset - length))
        pace = used / (elapsed / 3600)
        source = "since the window started"
    projected = used + pace * hours_left
    f.update(used=used, last_rise=last_rise, hours_left=hours_left, pace=pace, source=source,
             projected=min(100.0, projected), limit_at=None)
    if used >= 100:
        f["state"], f["limit_at"] = "LIMIT", t
    elif projected > 100 and pace > 0:
        f["state"], f["limit_at"] = "LIMIT", t + (100 - used) / pace * 3600
    elif key == "five_hour" and t - last_rise >= cfg["idle_s"] and projected < cfg["target"]:
        f["state"] = "IDLE"
    elif projected < cfg["target"] and hours_left <= (cfg["late_h"] if key == "five_hour" else cfg["week_late_h"]):
        f["state"] = "LOW"
    else:
        f["state"] = "OK"
    return f


def config():
    return {"target": env_num("MAG_USAGE_TARGET_PCT", 80), "idle_s": env_num("MAG_USAGE_IDLE_MIN", 30) * 60,
            "late_h": env_num("MAG_USAGE_LATE_H", 2.5), "week_late_h": env_num("MAG_USAGE_WEEK_LATE_H", 24)}


def exit_code(results):
    states = {f["state"] for f in results}
    if "LIMIT" in states:
        return LIMIT
    if states & {"IDLE", "LOW"}:
        return UNUSED
    return OK


# -- text -----------------------------------------------------------------------------------------------------
def duration(seconds):
    m = int(seconds // 60)
    if m < 60:
        return f"{m} min"
    if m < 48 * 60:
        return f"{m // 60} h {m % 60:02d} min"
    return f"{m // 1440} d {m % 1440 // 60} h"


def clock(ts, t):
    return time.strftime("%a %H:%M" if ts - t > 20 * 3600 else "%H:%M", time.localtime(ts))


def short(f, t):
    label = next(w[1] for w in WINDOWS if w[0] == f["key"])
    if f["state"] in ("RESET", "IDLE") and "used" not in f:
        text = f"{label} reset {clock(f['reset'], t)}"
        return text + (f" idle {duration(t - f['reset'])}" if f["state"] == "IDLE" else "")
    text = f"{label} {f['used']:.0f}%"
    if f["state"] == "LIMIT":
        return text + f" LIMIT ~{clock(f['limit_at'], t)} (reset {clock(f['reset'], t)})"
    text += f" -> {f['projected']:.0f}% @{clock(f['reset'], t)}"
    if f["state"] == "IDLE":
        text += f" idle {duration(t - f['last_rise'])}"
    elif f["state"] == "LOW":
        text += " LOW"
    return text


def long(f, t):
    name = NAMES[f["key"]]
    if "used" not in f:
        text = f"{name}: reset at {clock(f['reset'], t)}; no usage seen since"
        if f["state"] == "IDLE":
            text += f" ({duration(t - f['reset'])}) -> IDLE: the account has had no work since the reset"
        return text
    text = (f"{name}: {f['used']:.0f}% used, resets {clock(f['reset'], t)} (in {duration(f['reset'] - t)}); "
            f"pace {f['pace']:.1f}%/h ({f['source']}); forecast {f['projected']:.0f}% at the reset")
    if f["state"] == "LIMIT":
        if f["limit_at"] <= t:
            return text + " -> LIMIT reached"
        return text + (f" -> LIMIT around {clock(f['limit_at'], t)}, {duration(f['reset'] - f['limit_at'])} "
                       f"before the reset")
    if f["state"] == "IDLE":
        return text + (f" -> IDLE: no new usage seen for {duration(t - f['last_rise'])}; about "
                       f"{100 - f['projected']:.0f}% of this window would go unused")
    if f["state"] == "LOW":
        return text + f" -> LOW: about {100 - f['projected']:.0f}% of this window will go unused"
    return text


def results_for(samples, t, cfg):
    return [f for f in (forecast(samples, key, t, cfg) for key, *_ in WINDOWS) if f]


def statusline(argv):
    raw = sys.stdin.read()
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = {}
    t, path = now(), samples_path()
    known = read_samples(path, STATUSLINE_TAIL_BYTES)
    fresh = new_samples(from_status_json(data), known, t)
    append(path, fresh, t)
    if argv == ["--record-only"]:
        return 0
    results = results_for(known + fresh, t, config())
    print(" | ".join(short(f, t) for f in results) if results else "usage: no data yet")
    return 0


def report():
    t, cfg = now(), config()
    samples = read_samples(samples_path())
    results = results_for(samples, t, cfg)
    if not results:
        print(f"usage-forecast: no samples yet in {samples_path()}. Configure the status line (see the README); "
              f"rate limits appear for claude.ai subscribers after the first response of a session.")
        return NO_DATA
    last_seen = max(s["t"] for s in samples)
    print(f"== usage forecast (one account; last status line sample {duration(t - last_seen)} ago)")
    for f in results:
        print(long(f, t))
    code = exit_code(results)
    if t - last_seen > cfg["idle_s"]:
        print("note: no recent samples - only sessions that use this status line and receive a response report "
              "usage; usage from other places shows up with their next response")
    return code


def main(argv):
    if argv[:1] == ["statusline"] and argv[1:] in ([], ["--record-only"]):
        return statusline(argv[1:])
    if argv == ["report"]:
        return report()
    sys.stderr.write("usage: usage_forecast.py statusline [--record-only] | report\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
