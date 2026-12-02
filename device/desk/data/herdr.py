# Agent and pipeline status from Herdr on the PC, and today's daily note.
#
# herdr-plugin/notify.py sends {"status": "working", "list": [...]} to UDP
# port 47474 on every agent change, and herdr-plugin/pipelines.py sends
# {"type": "pipelines", ...} and {"type": "day", ...} (herdr-plugin/daynote.py)
# every 30 s plus the agent status again. When Herdr
# closes the poller says goodbye ("none"); if the PC just goes away the status
# fades out after a few minutes without updates.
#
# Without a usable WiFi (an office network the Presto can't join) the same
# packets arrive over USB: herdr-plugin/udp.py writes them to the serial port
# as frames "\x1e" + five digit length + JSON, plus {"type": "time", "utc": ..}
# for the clock. Read as whole blocks: byte by byte takes ~80 ms per KB.

import json
import machine
import network
import select
import socket
import sys
import time

from desk.data import ha

PORT = 47474
AGENT_STALE_MS = 3 * 60 * 1000
PIPE_STALE_MS = 3 * 60 * 1000  # the poller sends every 30 s
WAITING_STATES = ("running", "pending", "created", "preparing", "waiting_for_resource", "scheduled")

agent_status = None  # combined: working, blocked, done, idle
agent_list = []  # [{"w": workspace, "k": kind, "s": status, "t": title}, ...]
pipe_status = None  # combined: running, failed, success
pipe_items = []  # [{"w": space, "n": MR or branch, "s": status, ...}, ...]
pipe_rx = 0
day = None  # today's daily note: {"date", "note": 0/1, "place", "events": [{"t", "n", "x"}], "tasks": [{"n", "x"}]}
usage = None  # Claude's limits: {"ts", "5h": {"p": percent, "r": "18:00"}, "7d": {...}}

# Beeps come from changes of single agents and pipelines, not from the combined
# status, so one finishing while another keeps running is heard too. The main
# loop plays them and clears them.
agent_beep = None  # "done" or "alert"
pipe_beep = None  # "pipe_start", "pipe_ok" or "pipe_fail"
_agent_seen = {}  # (workspace, kind) -> last status
_pipe_seen = {}  # (space, MR or branch) -> last status

# Pipelines seen running or waiting since boot, with their last status, for
# the icons in the scene: [[(space, MR or branch), status], ...], oldest first
recent_pipes = []
MAX_RECENT = 12  # two columns in the scene (scene.PIPE_ROWS)

_wlan = network.WLAN(network.STA_IF)
_sock = None
_stdin = select.poll()
_stdin.register(sys.stdin, select.POLLIN)
_read = sys.stdin.buffer.read
FRAME = b"\x1e"
MAX_FRAMES = 8  # per call, so a flood can't stall the animation
clock_set = False  # the RTC was set from a time frame


def _watch_agents(entries):
    global _agent_seen, agent_beep
    seen = {}
    for a in entries:
        key = (a.get("w"), a.get("k"))
        s, before = a.get("s"), _agent_seen.get(key)
        seen[key] = s
        if before is None or s == before:
            continue
        if s == "blocked":
            agent_beep = "alert"
        elif before == "working" and s in ("done", "idle") and agent_beep != "alert":
            agent_beep = "done"
    _agent_seen = seen


def _watch_pipes(items):
    global _pipe_seen, pipe_beep
    seen = {}
    for it in items:
        key = (it.get("w"), it.get("n"))
        s, before = it.get("s"), _pipe_seen.get(key)
        seen[key] = s
        if before is None or s == before:
            continue
        if s == "failed":
            pipe_beep = "pipe_fail"  # the most important one wins
        elif s == "success" and before in WAITING_STATES and pipe_beep != "pipe_fail":
            pipe_beep = "pipe_ok"
        elif s in WAITING_STATES and before not in WAITING_STATES and not pipe_beep:
            pipe_beep = "pipe_start"
    _pipe_seen = seen
    _track_pipes(items)


def _track_pipes(items):
    """Remember pipelines once they run; keep their last status after that."""
    for it in items:
        key, s = (it.get("w"), it.get("n")), it.get("s")
        for entry in recent_pipes:
            if entry[0] == key:
                entry[1] = s
                break
        else:
            if s in WAITING_STATES:
                recent_pipes.append([key, s])
    while len(recent_pipes) > MAX_RECENT:  # drop the oldest finished one
        for i, (_, s) in enumerate(recent_pipes):
            if s not in WAITING_STATES:
                del recent_pipes[i]
                break
        else:
            del recent_pipes[0]


# Several computers can run Herdr at the same time: every message names its
# computer ("src"), each one's status is kept apart and they are shown merged.
AGENT_ORDER = ("blocked", "working", "done", "idle", "unknown")  # the combined status: the first one found
_agents = {}  # src -> [status, list, received]
_pipes = {}  # src -> [status, items, received]
_days = {}  # src -> [message, received]
_usage = {}  # src -> [message, received]; the limits are per account, the newest wins


def _urgency(item):
    s = item.get("s")
    return 0 if s in WAITING_STATES else 1 if s == "failed" else 2


def _merge():
    """The combined status of all computers."""
    global agent_status, agent_list, pipe_status, pipe_items, pipe_rx, day, usage
    agents, states = [], []
    for src in sorted(_agents):
        status, items, _ = _agents[src]
        agents += items
        states.append(status)
    agent_status = next((s for s in AGENT_ORDER if s in states), None)
    # waiting for you and working first: the pages, icons and LEDs only have
    # room for the first few, and with several computers a busy agent could
    # otherwise fall off the end
    rank = {s: i for i, s in enumerate(AGENT_ORDER)}
    agents = [agents[i] for i in sorted(range(len(agents)), key=lambda i: (rank.get(agents[i].get("s"), 9), i))]
    _watch_agents(agents)
    agent_list = agents
    # two computers with the same repo open report the same pipelines: the
    # newest report of each wins (same pipeline id, or same space, name and title)
    items, states, pipe_rx, seen = [], [], 0, {}
    for src in sorted(_pipes, key=lambda src: _pipes[src][2]):
        status, its, rx = _pipes[src]
        for it in its:
            keys = [k for k in (it.get("i"), (it.get("w"), it.get("n"), it.get("t"))) if k]
            at = next((seen[k] for k in keys if k in seen), None)
            if at is None:
                at = len(items)
                items.append(it)
            else:
                items[at] = it
            for k in keys:
                seen[k] = at
        states.append(status)
        pipe_rx = rx
    items.sort(key=_urgency)  # running ones first, then failed (sort is stable)
    pipe_status = "running" if "running" in states else "failed" if "failed" in states else \
        "success" if states else None
    _watch_pipes(items)
    pipe_items = items
    if not _pipes:
        recent_pipes.clear()
    notes = sorted(_days.values(), key=lambda v: (bool(v[0].get("note")), v[1]))  # one with a note wins
    day = notes[-1][0] if notes else None
    newest = sorted(_usage.values(), key=lambda v: v[0].get("ts", 0))
    usage = newest[-1][0] if newest else None


def _receive(msg, now):
    src = msg.get("src", "")
    kind = msg.get("type")
    if kind == "usage":
        if "5h" in msg or "7d" in msg:
            _usage[src] = [msg, now]
        else:  # Herdr closed there
            _usage.pop(src, None)
    elif kind == "day":
        if msg.get("date"):
            _days[src] = [msg, now]
        else:  # no date: Herdr closed there
            _days.pop(src, None)
    elif kind == "ha":
        ha.receive(msg, now)
    elif kind == "time":
        global clock_set
        t = time.gmtime(int(msg["utc"]))
        machine.RTC().datetime((t[0], t[1], t[2], t[6], t[3], t[4], t[5], 0))
        clock_set = True
    elif kind == "pipelines":
        if msg["status"] == "none":  # no pipelines there, or Herdr closed
            _pipes.pop(src, None)
        else:
            _pipes[src] = [msg["status"], msg.get("items", []), now]
    elif msg["status"] == "none":
        _agents.pop(src, None)
    else:
        _agents[src] = [msg["status"], msg.get("list", []), now]


def _handle(data, now):
    try:
        _receive(json.loads(data), now)
        return True
    except (ValueError, KeyError, TypeError, OverflowError):
        return False


def _poll_udp(now):
    global _sock
    if _sock is None:
        if not _wlan.isconnected():
            return False
        try:
            _sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            _sock.bind(("0.0.0.0", PORT))
            _sock.setblocking(False)
        except OSError:
            _sock = None
            return False
    changed = False
    while True:
        try:
            data = _sock.recv(4096)  # pipeline lists are ~1 KB, a smaller buffer drops them
        except OSError:
            break
        changed = _handle(data, now) or changed
    return changed


def _poll_usb(now):
    """Frames from the PC over USB; anything else on the line is skipped."""
    changed = False
    frames = 0
    while frames < MAX_FRAMES and _stdin.poll(0):
        if _read(1) != FRAME:
            continue
        try:
            size = int(_read(5))
        except ValueError:
            continue
        frames += 1
        changed = _handle(_read(size), now) or changed
    return changed


def poll(now):
    """Read every waiting packet without blocking; forget computers that went
    quiet."""
    changed = _poll_udp(now)
    changed = _poll_usb(now) or changed
    for table, stale_ms in ((_agents, AGENT_STALE_MS), (_pipes, PIPE_STALE_MS), (_days, PIPE_STALE_MS),
                            (_usage, PIPE_STALE_MS)):
        for src in [src for src, v in table.items() if time.ticks_diff(now, v[-1]) > stale_ms]:
            del table[src]
            changed = True
    if changed:
        _merge()


def next_event(t):
    """The appointment that comes next (or started less than 15 min ago) and
    isn't ticked off, for the local time t (None: the first open one)."""
    if not day or not day.get("note"):
        return None
    minute = t[3] * 60 + t[4] - 15 if t else -1
    for e in day["events"]:
        hh, mm = e["t"].split(":")
        if not e.get("x") and int(hh) * 60 + int(mm) >= minute:
            return e
    return None


def minutes_until(e, t):
    hh, mm = e["t"].split(":")
    return int(hh) * 60 + int(mm) - (t[3] * 60 + t[4])


def pipes_fresh(now):
    """Did the poller send anything lately?"""
    return bool(pipe_rx and time.ticks_diff(now, pipe_rx) < PIPE_STALE_MS)


def progress():
    """Share of jobs done (0..1) over all running pipelines together, or None."""
    done = total = 0
    for it in pipe_items:
        if it.get("s") == "running" and "/" in it.get("p", ""):
            d, t = (int(v) for v in it["p"].split("/"))
            done, total = done + d, total + t
    return done / total if total else None
