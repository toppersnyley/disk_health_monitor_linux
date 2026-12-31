- Made with Claude -

# Disk Health Monitor

A panel icon for Cinnamon (and other desktops with a system tray) showing the
overall health of your disks.

| Icon | Meaning |
|---|---|
| green ✓ | healthy |
| yellow ! | needs attention |
| red ✕ | critical: back up now |
| grey ? | no data, or the background service isn't running |

Hover for a summary, click for details, right-click for the menu. You get a
desktop notification when a disk gets worse.

## Install

    sudo ./install.sh              # tells you if packages are missing
    disk-health-tray &             # or log out and in; it starts automatically
    sudo ./install.sh --uninstall

Needs smartmontools 7+, Python 3 with PyGObject, GTK 3 and XApp. Works with
systemd and OpenRC.

## How it works

SMART data is only readable by root, so there are two parts:

* `disk-health-collector`, a root service, runs `smartctl` every 5 minutes, checks
  the kernel log for I/O errors every 15 seconds, and writes
  `/run/disk-health-monitor/status.json`. It only reads from the disks.
* `disk-health-tray` runs as your user and displays that file.
  `disk-health-tray --print` prints the summary in a terminal.

## What is checked

| Check | Yellow | Red |
|---|---|---|
| SMART self-assessment, latest self-test | | failed |
| Bad sectors (reallocated, pending, uncorrectable), media errors | any | 100 or more, or growth within 7 days |
| Kernel I/O errors | any in 7 days | 10 or more in 24 h |
| Temperature, HDD / SATA SSD | 50 / 60 °C | 60 / 70 °C |
| Temperature, NVMe | the drive's own limit, else 70 °C | its own limit, else 80 °C |
| NVMe critical warnings | temperature | low spare, degraded, read-only |
| SSD endurance used (NVMe) | 90 % | |
| Cable (CRC) errors, drive error log | growth within 7 days | |
| Disk not answering / disappearing (not USB) | not answering | disappeared |

## Ignoring errors

USB disks in particular can log harmless I/O errors around sleep and resume. The
**Ignore** button in the details window hides what has been reported so far; the
disk alarms again when a new error occurs or the counter changes. **Stop ignoring**
undoes it. This works for I/O errors, bad sectors and other error counters, but not
for a failed SMART assessment, overheating or a vanished disk. The choice is stored
per user in `~/.config/disk-health-monitor/ignored.json`.

## Settings

Optional `/etc/disk-health-monitor.json`; restart the service afterwards. Defaults:

    {"interval": 300, "temp_hdd": [50, 60], "temp_ssd": [60, 70], "temp_nvme": [70, 80],
     "bad_sectors_critical": 100, "io_errors_critical": 10, "wear_warning": 90}

## Limitations

* Many USB sticks, SD cards and virtual disks have no SMART data. They show as
  "unknown", but I/O errors are still counted.
* Disks behind hardware RAID controllers are not queried.
* Sleeping disks are not woken up, but frequent checks may keep some disks from
  falling asleep. Raise `interval` if that happens.
* If you remove an internal disk on purpose while running, restart the service to
  clear the "disappeared" alarm.

## Tests

    python3 -m unittest discover -s tests -t .
