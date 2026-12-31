"""Root service: reads SMART data and kernel I/O errors, writes a status file."""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import health

CONFIG = "/etc/disk-health-monitor.json"
STATUS = "/run/disk-health-monitor/status.json"
STATE = "/var/lib/disk-health-monitor/state.json"
SYS_BLOCK = Path("/sys/block")
TICK = 15           # seconds between looks at the kernel log
TIMEOUT = 60        # for one smartctl call
STANDBY_EXIT = 3    # value we ask smartctl to exit with if the disk sleeps
MAX_EVENTS = 1000   # remembered I/O errors per disk

DISK = re.compile(r"(sd[a-z]+|hd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")
IO_ERROR = re.compile(r"(?P<what>[\w/ ]+) error, dev (?P<dev>[\w-]+), sector \d+(?: op \S*\((?P<op>\w+)\))?")


def io_error_device(message):
    """Device named in a kernel I/O error message, or None if irrelevant."""
    m = IO_ERROR.search(message)
    if not m:
        return None
    what = m["what"].strip()
    if what.endswith(("operation not supported", "space allocation")):
        return None
    # Drives rejecting TRIM is a missing feature, not a fault.
    if what.endswith("critical target") and m["op"] in ("DISCARD", "WRITE_ZEROES"):
        return None
    return m["dev"]


def read(path, default=""):
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return default


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        print(f"Ignoring {path}: {e}", file=sys.stderr)
        return default


def save_json(path, data, mode):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
        os.fchmod(f.fileno(), mode)
    os.replace(tmp, path)


def list_disks():
    disks = {}
    for dev in sorted(SYS_BLOCK.iterdir()):
        size = int(read(dev / "size", "0") or 0) * 512
        if not DISK.match(dev.name) or not size:  # size 0: empty card reader
            continue
        ident = next(filter(None, map(read, (
            dev / "wwid", dev / "device/wwid", dev / "device/serial", dev / "device/cid"))), dev.name)
        disks[dev.name] = {
            "name": dev.name,
            "key": f"{ident}|{size}",
            "model": read(dev / "device/model") or read(dev / "device/name") or dev.name,
            "serial": "",
            "size": size,
            "usb": "/usb" in os.path.realpath(dev),
            "kind": "NVMe" if dev.name.startswith("nvme")
                    else "HDD" if read(dev / "queue/rotational") == "1" else "SSD",
        }
    return disks


class KernelLog:
    """Reads new /dev/kmsg records; remembers its position across restarts."""

    def __init__(self, state):
        self.state = state
        boot = read("/proc/sys/kernel/random/boot_id")
        if state.get("boot") != boot:
            state.update(boot=boot, seq=-1)
        self.error = None
        try:
            self.fd = os.open("/dev/kmsg", os.O_RDONLY | os.O_NONBLOCK)
        except OSError as e:
            self.fd = None
            self.error = f"Cannot read the kernel log, I/O errors are not monitored: {e}"

    def new_errors(self):
        """Yield (timestamp, device) for each new I/O error."""
        while self.fd is not None:
            try:
                record = os.read(self.fd, 8192).decode(errors="replace")
            except BlockingIOError:
                return
            except BrokenPipeError:  # records were overwritten; continue with the oldest
                continue
            except OSError as e:
                self.error = f"Cannot read the kernel log: {e}"
                return
            head, _, message = record.partition(";")
            fields = head.split(",")
            seq = int(fields[1])
            # Facility 0 = kernel; userspace may also write to kmsg.
            if seq <= self.state["seq"] or int(fields[0]) >> 3:
                continue
            self.state["seq"] = seq
            dev = io_error_device(message.split("\n", 1)[0])
            if dev:
                yield time.time() - time.monotonic() + int(fields[2]) / 1e6, dev


class Smartctl:
    def __init__(self):
        self.stuck = {}   # device -> smartctl process that never finished
        self.types = {}   # disk key -> extra -d arguments that worked

    def _run(self, name, extra):
        proc = subprocess.Popen(
            ["smartctl", "--json=c", "-n", f"standby,{STANDBY_EXIT}", "-i", "-H", "-A",
             "-l", "error", "-l", "selftest", *extra, f"/dev/{name}"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        try:
            out, _ = proc.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            # Don't wait for it: a process blocked on a dying disk can't be killed.
            proc.kill()
            self.stuck[name] = proc
            raise
        try:
            return proc.returncode, json.loads(out)
        except ValueError:
            return proc.returncode, {}

    def query(self, disk):
        """Return (state, json); state is ok, standby, none or timeout."""
        name, key = disk["name"], disk["key"]
        if name in self.stuck:
            if self.stuck[name].poll() is None:
                return "timeout", {}
            del self.stuck[name]
        attempts = [self.types.get(key, [])]
        if disk["usb"] and not attempts[0]:
            attempts.append(["-d", "sat"])  # for USB bridges smartctl doesn't know
        data = {}
        try:
            for extra in attempts:
                code, data = self._run(name, extra)
                if code == STANDBY_EXIT:
                    return "standby", data
                if health.parse(data):
                    self.types[key] = extra
                    return "ok", data
        except subprocess.TimeoutExpired:
            return "timeout", {}
        return "none", data


class Collector:
    def __init__(self, cfg, status_path, state_path):
        self.cfg, self.status_path, self.state_path = cfg, status_path, state_path
        self.state = load_json(state_path, {})
        self.known = self.state.setdefault("disks", {})  # key -> persistent data
        self.kmsg = KernelLog(self.state)
        self.smartctl = Smartctl()
        self.disks = {}   # name -> info, for all disks seen since the service started

    def record(self, key):
        return self.known.setdefault(key, {"history": [], "io_errors": []})

    def scan(self):
        present = list_disks()
        for name, disk in list(self.disks.items()):
            if name not in present:
                if disk["usb"]:
                    del self.disks[name]
                else:
                    disk["missing"] = True
        for name, disk in present.items():
            # A disk that came back under another name isn't missing any more.
            for old in [n for n, d in self.disks.items() if d["key"] == disk["key"] and n != name]:
                if self.disks[old].get("missing"):
                    del self.disks[old]
            self.disks[name] = disk
            self.read_smart(disk)

    def read_smart(self, disk):
        rec = self.record(disk["key"])
        now = time.time()
        disk["state"], data = self.smartctl.query(disk) if shutil.which("smartctl") else ("none", {})
        if disk["state"] == "ok":
            rotation = data.get("rotation_rate")
            kind = disk["kind"]
            if kind != "NVMe" and rotation is not None:
                kind = "HDD" if rotation else "SSD"
            rec["last"] = {
                "smart": health.parse(data), "checked": now, "kind": kind,
                "model": data.get("model_name") or data.get("scsi_model_name") or disk["model"],
                "serial": data.get("serial_number", ""),
            }
            rec["growth"] = health.update_history(
                rec["history"], rec["last"]["smart"]["counters"], now)
        elif disk["state"] == "none":
            messages = (data.get("smartctl") or {}).get("messages") or []
            disk["reason"] = next((m["string"] for m in messages if m.get("string")), "")

    def read_kernel_log(self):
        """Attribute new I/O errors to disks. True if there were any."""
        changed = False
        for when, dev in self.kmsg.new_errors():
            if dev in self.disks:
                errors = self.record(self.disks[dev]["key"])["io_errors"]
                errors.append(when)
                del errors[:-MAX_EVENTS]
                changed = True
        return changed

    def report(self, disk, now):
        rec = self.record(disk["key"])
        rec["io_errors"] = [t for t in rec["io_errors"] if t > now - health.WINDOW]
        last = rec.get("last") or {}
        smart = last.get("smart")
        info = {k: last.get(k) or disk[k] for k in ("model", "serial", "kind")}
        standby = disk["state"] == "standby"
        # Old readings are still valid for a sleeping disk, but not for a failing query.
        usable = smart if disk["state"] in ("ok", "standby") else None
        level, findings = health.assess(
            usable, info["kind"],
            rec.get("growth", {}), rec["io_errors"], now, self.cfg, standby)

        def override(new_level, text):
            findings.insert(0, {"level": new_level, "text": text})
            return health.worst([level, new_level])

        if disk.get("missing"):
            level = override(health.CRIT, "Disk disappeared from the system while it was running")
        elif disk["state"] == "timeout":
            level = override(health.WARN, f"Disk did not answer a SMART query within {TIMEOUT} s")
        note = {"standby": "Asleep: showing the last known values",
                "none": "No SMART data" + (f": {disk.get('reason')}" if disk.get("reason") else "")}
        return {
            "id": disk["key"], "name": disk["name"], "size": disk["size"], "usb": disk["usb"], **info,
            "level": level, "base_level": health.OK if usable else health.UNKNOWN,
            "findings": findings, "note": note.get(disk["state"], ""),
            "temperature": smart["temperature"] if smart and disk["state"] == "ok"
                           and not disk.get("missing") else None,
            "hours": smart["hours"] if smart else None,
            "wear": smart.get("wear") if smart else None,
            "counters": smart["counters"] if smart else {},
            "io_error_times": rec["io_errors"],
            "checked": last.get("checked"),
        }

    def write(self):
        now = time.time()
        disks = [self.report(d, now) for _, d in sorted(self.disks.items())]
        errors = [self.kmsg.error] if self.kmsg.error else []
        if not shutil.which("smartctl"):
            errors.append("smartctl not found: please install smartmontools")
        save_json(self.status_path, {
            "time": now, "interval": self.cfg["interval"], "errors": errors,
            "io_errors_critical": self.cfg["io_errors_critical"],
            "overall": health.worst(d["level"] for d in disks), "disks": disks}, 0o644)
        save_json(self.state_path, self.state, 0o600)

    def run(self, once=False):
        next_scan = 0
        while True:
            due = time.monotonic() >= next_scan
            if due:
                self.scan()
                next_scan = time.monotonic() + self.cfg["interval"]
            if self.read_kernel_log() or due:
                self.write()
            if once:
                return
            time.sleep(TICK)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", default=CONFIG)
    p.add_argument("--status-file", default=STATUS)
    p.add_argument("--state-file", default=STATE)
    p.add_argument("--once", action="store_true", help="check once and exit")
    args = p.parse_args()
    if os.geteuid():
        sys.exit("The collector must run as root to read SMART data.")
    cfg = {**health.DEFAULTS, **load_json(args.config, {})}
    cfg["interval"] = max(cfg["interval"], 30)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    Collector(cfg, args.status_file, args.state_file).run(args.once)


if __name__ == "__main__":
    main()
