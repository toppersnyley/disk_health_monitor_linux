"""Tray icon and details window. Runs as the desktop user, only reads the status file."""

import argparse
import json
import sys
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk, Pango  # noqa: E402

try:
    gi.require_version("XApp", "1.0")
    from gi.repository import XApp
except (ValueError, ImportError):
    XApp = None

from .collector import STATUS, load_json, save_json  # noqa: E402
from .health import CRIT, LABELS, OK, RANK, UNKNOWN, WARN, apply_ignored  # noqa: E402

APP_ID = "org.diskhealth.Monitor"
ICONS = Path(__file__).resolve().parent.parent / "icons"
TITLES = {OK: "Healthy", WARN: "Needs attention", CRIT: "Critical", UNKNOWN: "Unknown"}
# What this user chose to ignore: disk id -> finding id -> value
IGNORED = Path(GLib.get_user_config_dir()) / "disk-health-monitor" / "ignored.json"
POLL = 5  # seconds


def icon(level):
    return str(ICONS / f"disk-{level}.svg")


def load(path):
    """Return the status, with an 'unknown' overall level if it can't be trusted."""
    try:
        with open(path) as f:
            status = json.load(f)
    except (OSError, ValueError):
        return {"overall": UNKNOWN, "disks": [], "errors": [
            "No data yet. Is the disk-health-monitor service running?"]}
    apply_ignored(status, load_json(IGNORED, {}))
    age = time.time() - status["time"]
    if age > 2 * status["interval"] + 120:
        status["overall"] = UNKNOWN
        status["errors"].insert(0, f"Data is {int(age // 60)} minutes old: the "
                                   "disk-health-monitor service has stopped or hangs.")
    return status


def set_ignored(disk, finding, ignore):
    ignored = load_json(IGNORED, {})
    marks = ignored.setdefault(disk["id"], {})
    if ignore:
        marks[finding["id"]] = finding["value"]
    else:
        marks.pop(finding["id"], None)
    save_json(IGNORED, ignored, 0o600)


def human_size(size):
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{size:.0f} {unit}" if size >= 10 or unit == "B" else f"{size:.1f} {unit}"
        size /= 1000


def summary(status):
    lines = [f"Disk health: {TITLES[status['overall']]}"]
    for d in status["disks"]:
        temp = f", {d['temperature']} °C" if d["temperature"] is not None else ""
        lines.append(f"{d['name']} ({d['model']}): {TITLES[d['level']]}{temp}")
        lines += [f"    • {f['text']}" for f in d["findings"][:3]]
    return "\n".join(lines + status["errors"])


def facts(d):
    rows = [("Temperature", f"{d['temperature']} °C" if d["temperature"] is not None else "–"),
            ("Kernel I/O errors (7 days)", str(len(d["io_error_times"])))]
    rows += [(LABELS[k], str(v)) for k, v in d["counters"].items()]
    if d["wear"] is not None:
        rows.append(("Endurance used", f"{d['wear']} %"))
    if d["hours"] is not None:
        rows.append(("Powered on", f"{d['hours']} h ({d['hours'] / 8766:.1f} years)"))
    if d["serial"]:
        rows.append(("Serial number", d["serial"]))
    if d["checked"]:
        rows.append(("Last read", time.strftime("%x %H:%M", time.localtime(d["checked"]))))
    return rows


def label(text, css=None, **props):
    w = Gtk.Label(label=text, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, **props)
    if css:
        w.get_style_context().add_class(css)
    return w


def finding_row(d, f, ignored, on_ignore):
    mark = "Ignored: " if ignored else "✖ " if f["level"] == CRIT else "⚠ "
    row = Gtk.Box(spacing=10)
    row.pack_start(label(mark + f["text"], "dim-label" if ignored else None), True, True, 0)
    if "id" in f:
        button = Gtk.Button(label="Stop ignoring" if ignored else "Ignore", valign=Gtk.Align.CENTER)
        if not ignored:
            button.set_tooltip_text("Hide this until something new is reported")
        button.connect("clicked", lambda _: on_ignore(d, f, not ignored))
        row.pack_end(button, False, False, 0)
    return row


def disk_card(d, on_ignore):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=12)
    head = Gtk.Box(spacing=10)
    head.add(Gtk.Image.new_from_pixbuf(load_pixbuf(d["level"], 32)))
    names = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    title = label("")
    title.set_markup(f"<b>{GLib.markup_escape_text(d['model'])}</b>  –  {TITLES[d['level']]}")
    names.add(title)
    names.add(label(f"/dev/{d['name']} · {human_size(d['size'])} {d['kind']}"
                    + (" · USB" if d["usb"] else ""), "dim-label"))
    head.add(names)
    box.add(head)
    for f in d["findings"]:
        box.add(finding_row(d, f, False, on_ignore))
    for f in d["ignored"]:
        box.add(finding_row(d, f, True, on_ignore))
    if d["note"]:
        box.add(label(d["note"], "dim-label"))
    grid = Gtk.Grid(column_spacing=18, row_spacing=2)
    for i, (key, value) in enumerate(facts(d)):
        grid.attach(label(key, "dim-label"), 0, i, 1, 1)
        grid.attach(label(value), 1, i, 1, 1)
    box.add(grid)
    frame = Gtk.Frame()
    frame.add(box)
    return frame


def load_pixbuf(level, size):
    from gi.repository import GdkPixbuf
    return GdkPixbuf.Pixbuf.new_from_file_at_size(icon(level), size, size)


class App(Gtk.Application):
    def __init__(self, path, show):
        super().__init__(application_id=APP_ID)
        self.path, self.show_at_start = path, show
        self.status, self.window, self.tray = None, None, None
        self.levels = None  # disk id -> level at the last update

    def do_activate(self):
        if self.tray:            # started a second time: show the running instance
            self.show_window()
            return
        self.hold()              # keep running without a window
        self.menu = Gtk.Menu()
        for text, action in (("Show details", self.show_window), ("Quit", self.quit)):
            item = Gtk.MenuItem(label=text)
            item.connect("activate", lambda _, a=action: a())
            self.menu.append(item)
        self.menu.show_all()
        if XApp:
            self.tray = XApp.StatusIcon()
            self.tray.set_name("disk-health-monitor")
            self.tray.set_secondary_menu(self.menu)
            self.tray.connect("activate", lambda _i, button, _t: button == 1 and self.show_window())
        else:
            self.tray = Gtk.StatusIcon()
            self.tray.connect("activate", lambda _: self.show_window())
            self.tray.connect("popup-menu", lambda i, b, t: self.menu.popup(
                None, None, Gtk.StatusIcon.position_menu, i, b, t))
        self.update()
        GLib.timeout_add_seconds(POLL, self.update)
        if self.show_at_start:
            self.show_window()

    def update(self):
        status = load(self.path)
        if status != self.status:
            self.status = status
            if XApp:
                self.tray.set_icon_name(icon(status["overall"]))
            else:
                self.tray.set_from_file(icon(status["overall"]))
            self.tray.set_tooltip_text(summary(status))
            self.notify_changes()
            self.fill_window()
        return GLib.SOURCE_CONTINUE

    def notify_changes(self):
        """Notify when a disk gets worse, and at login about critical disks."""
        first = self.levels is None
        old = self.levels or {}
        self.levels = dict(old)
        for d in self.status["disks"]:
            before = old.get(d["id"], WARN if first else OK)
            self.levels[d["id"]] = d["level"]
            if RANK[d["level"]] > RANK[before]:
                n = Gio.Notification.new(f"{d['model']} ({d['name']}): {TITLES[d['level']]}")
                n.set_body("\n".join(f["text"] for f in d["findings"]))
                n.set_icon(Gio.FileIcon.new(Gio.File.new_for_path(icon(d["level"]))))
                if d["level"] == CRIT:
                    n.set_priority(Gio.NotificationPriority.URGENT)
                self.send_notification(d["id"], n)

    def on_ignore(self, disk, finding, ignore):
        set_ignored(disk, finding, ignore)
        # Later, because the update destroys the button that was clicked.
        GLib.idle_add(lambda: self.update() and False)

    def show_window(self):
        if not self.window:
            self.window = Gtk.ApplicationWindow(application=self, title="Disk Health",
                                                default_width=520, default_height=600)
            self.window.connect("destroy", lambda _: setattr(self, "window", None))
            self.fill_window()
        self.window.present()

    def fill_window(self):
        if not self.window:
            return
        self.window.set_icon(load_pixbuf(self.status["overall"], 48))
        scroll = self.window.get_child()
        position = scroll.get_vadjustment().get_value() if scroll else 0
        if scroll:
            scroll.destroy()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=12)
        for text in self.status["errors"]:
            box.add(label("⚠ " + text))
        for d in sorted(self.status["disks"], key=lambda d: -RANK[d["level"]]):
            box.add(disk_card(d, self.on_ignore))
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.add(box)
        self.window.add(scroll)
        scroll.show_all()
        GLib.idle_add(lambda: scroll.get_vadjustment().set_value(position) and False)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--status-file", default=STATUS)
    p.add_argument("--show", action="store_true", help="open the details window at start")
    p.add_argument("--print", action="store_true", help="print a summary and exit")
    args = p.parse_args()
    if args.print:
        print(summary(load(args.status_file)))
        return
    GLib.set_prgname(APP_ID)
    GLib.set_application_name("Disk Health Monitor")
    sys.exit(App(args.status_file, args.show).run([]))


if __name__ == "__main__":
    main()
