"""UDP socket for the Presto messages that also works in WSL2.

WSL2 normally sits behind a NAT network of its own: a broadcast from there
never reaches the LAN, and mirrored networking doesn't work everywhere. So in
WSL broadcasts are handed to a small Python process on the Windows side
(`python.exe`, reading hex lines from stdin), which sends them out on each of
Windows' network interfaces, wherever the laptop is. Unicast to a fixed target
gets through the NAT and is sent directly.

Every packet also goes over USB when a Presto is plugged in (pyserial needed,
in WSL on the Windows side: `python.exe -m pip install pyserial`), for
networks the Presto can't join. Frames are "\x1e" + five digit length + JSON;
a {"type": "time"} frame before each one sets the Presto's clock. The port is
opened per packet, so mpremote can still take it in between.
"""

import glob
import os
import shutil
import socket
import subprocess

BROADCAST = "255.255.255.255"

# writes packets to a Presto on USB; runs natively and inside the relay
USB = r"""
import json, os, time
try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = None


def _frame(data):
    return b"\x1e%05d" % len(data) + data


class USBLink:
    # status: a file for {"port", "ok": last good write, "err"}, e.g. for an
    # indicator; written on changes and at least every 20 s

    def __init__(self, status=None):
        self.port = None
        self.next_scan = 0
        self.status = status
        self.ok = 0
        self.err = None
        self.written = (None, 0)

    def report(self, now):
        if not self.status:
            return
        key = (self.port, self.err)
        if key == self.written[0] and now - self.written[1] < 20:
            return
        try:
            with open(self.status + ".tmp", "w") as f:
                json.dump({"port": self.port, "ok": int(self.ok), "err": self.err, "ts": int(now)}, f)
            os.replace(self.status + ".tmp", self.status)
            self.written = (key, now)
        except OSError:
            pass

    def send(self, data):
        if serial is None:
            return
        now = time.time()
        try:
            self._send(data, now)
        finally:
            self.report(now)

    def _send(self, data, now):
        if self.port is None:
            if now < self.next_scan:
                return
            self.next_scan = now + 5
            self.port = next((p.device for p in list_ports.comports() if p.vid == 0x2E8A), None)
            if self.port is None:
                self.err = "not plugged in"
                return
        # the time goes with every packet (~30 B): a Presto that just started
        # or missed one shows the clock right away
        out = _frame(json.dumps({"type": "time", "utc": int(now)}).encode()) + _frame(data)
        try:
            with serial.Serial(self.port, write_timeout=1) as s:
                s.write(out)
            self.ok, self.err = now, None
        except (OSError, ValueError, serial.SerialException) as e:
            self.err = "busy" if "ermission" in str(e) or "denied" in str(e) else "write failed"
            self.port = None  # unplugged or busy (mpremote): look again later
"""

# runs on Windows: one line "port hexdata broadcast" per packet; broadcasts go
# out on every interface (the addresses are looked up per packet, the network
# may change), every packet goes to USB
RELAY = USB + r"""
import os, queue, socket, sys, threading
usb = USBLink(sys.argv[1] if len(sys.argv) > 1 else None)
# USB in a thread of its own: a write the driver never finishes (the Presto
# stopped reading) must neither hold up the broadcasts nor keep this process
# alive after the poller is gone; while it hangs, packets are dropped
usb_queue = queue.Queue(maxsize=20)


def usb_worker():
    while True:
        usb.send(usb_queue.get())


threading.Thread(target=usb_worker, daemon=True).start()
for line in iter(sys.stdin.buffer.readline, b""):
    try:
        port, data, broadcast = line.split()
        data = bytes.fromhex(data.decode())
        try:
            usb_queue.put_nowait(data)
        except queue.Full:
            pass
        if broadcast != b"1":
            continue
        ips = {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
    except Exception:
        continue
    for ip in ips:
        if ip.startswith(("127.", "169.254.")):
            continue
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind((ip, 0))
            s.sendto(data, ("255.255.255.255", int(port)))
            s.close()
        except OSError:
            pass
# the poller is gone: give the last packets (its goodbye) a moment, then end
# even if a USB write hangs
end = time.time() + 3
while not usb_queue.empty() and time.time() < end:
    time.sleep(0.05)
os._exit(0)
"""


def windows_python():
    """Windows' python.exe when running in WSL, else None."""
    if not os.path.exists("/proc/sys/fs/binfmt_misc/WSLInterop"):
        return None
    found = os.environ.get("PRESTO_WINDOWS_PYTHON") or shutil.which("python.exe") or shutil.which("py.exe")
    if found:
        return found
    # a service (systemd) doesn't have the Windows folders on its PATH
    for pattern in ("/mnt/c/Users/*/AppData/Local/Programs/Python/Python3*/python.exe",
                    "/mnt/c/Users/*/AppData/Local/Programs/Python/Launcher/py.exe",
                    "/mnt/c/Windows/py.exe"):
        hits = sorted(glob.glob(pattern))
        if hits:
            return hits[-1]
    return None


class Sender:
    """Like a UDP socket with SO_BROADCAST: just `sendto` and `close`.
    usb_status: file for the USB link's state (see USBLink)."""

    def __init__(self, usb_status=None):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.python = windows_python()
        self.relay = None
        self.usb = None
        self.relay_args = []
        if not self.python:  # in WSL the relay writes to USB on the Windows side
            scope = {}
            exec(USB, scope)
            self.usb = scope["USBLink"](usb_status)
        elif usb_status:
            try:  # the relay writes it from Windows
                win = subprocess.run(["wslpath", "-w", usb_status], capture_output=True, text=True, timeout=5)
                if win.returncode == 0:
                    self.relay_args = [win.stdout.strip()]
            except (OSError, subprocess.SubprocessError):
                pass

    def sendto(self, data, addr):
        host, port = addr
        if not self.python:
            self.usb.send(data)
            return self.sock.sendto(data, addr)
        broadcast = host == BROADCAST
        if not broadcast:
            self.sock.sendto(data, addr)
        if self.relay is None or self.relay.poll() is not None:  # (re)start it
            self.relay = subprocess.Popen([self.python, "-c", RELAY, *self.relay_args], stdin=subprocess.PIPE,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.relay.stdin.write(b"%d %s %d\n" % (port, data.hex().encode(), broadcast))
            self.relay.stdin.flush()
        except OSError:  # relay died, the next packet starts a new one
            self.relay = None
        return len(data)

    def close(self):
        """Waits until the relay has sent everything (short-lived callers)."""
        if self.relay:
            try:
                self.relay.stdin.close()
                self.relay.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                self.relay.kill()
        self.sock.close()
