"""Pure assessment logic: smartctl JSON + kernel error times -> level and findings."""

OK, UNKNOWN, WARN, CRIT = "ok", "unknown", "warning", "critical"
RANK = {OK: 0, UNKNOWN: 0, WARN: 1, CRIT: 2}

DAY = 86400
WINDOW = 7 * DAY  # "recent" for counter growth and kernel I/O errors

DEFAULTS = {
    "interval": 300,             # seconds between SMART reads
    "temp_hdd": [50, 60],        # warning, critical (deg C)
    "temp_ssd": [60, 70],
    "temp_nvme": [70, 80],       # used when the drive reports no limits itself
    "bad_sectors_critical": 100,
    "io_errors_critical": 10,    # kernel I/O errors within 24 h
    "wear_warning": 90,          # percent of rated endurance used
}

# Counters which mean damaged media: any -> warning, many or growing -> critical.
MEDIA = {
    "reallocated": "Reallocated (bad) sectors",
    "pending": "Pending (unreadable) sectors",
    "uncorrectable": "Offline uncorrectable sectors",
    "reported_uncorrect": "Reported uncorrectable errors",
    "media_errors": "Media errors",
    "grown_defects": "Grown defects",
    "scsi_uncorrected": "Uncorrected read/write errors",
}
# Lifetime counters which are often old news: only growth matters.
GROWTH = {
    "crc_errors": "Interface CRC errors (check the cable)",
    "ata_errors": "Entries in the drive's error log",
}
LABELS = {**MEDIA, **GROWTH}

# id -> (counter, text the attribute name must contain). The name check matters:
# SSD vendors reuse ids (e.g. Crucial's harmless 197 Current_Pending_ECC_Cnt).
ATA_ATTRS = {
    5: ("reallocated", "reallocat"),
    187: ("reported_uncorrect", "uncorrect"),
    197: ("pending", "pending_sector"),
    198: ("uncorrectable", "uncorrect"),
    199: ("crc_errors", "crc"),
}
NVME_WARNINGS = [
    (0x01, CRIT, "Spare capacity is below the drive's threshold"),
    (0x02, WARN, "Drive reports a temperature outside its limits"),
    (0x04, CRIT, "Drive reports degraded reliability"),
    (0x08, CRIT, "Drive has switched to read-only mode"),
    (0x10, CRIT, "Volatile memory backup failed"),
]


def worst(levels):
    """Overall level. Disks that can't be assessed don't mask or raise others."""
    levels = list(levels)
    bad = [x for x in levels if RANK[x]]
    if bad:
        return max(bad, key=RANK.get)
    return OK if OK in levels else UNKNOWN


def parse(data):
    """Reduce smartctl JSON to the values we use. None if it holds no health data."""
    nvme = data.get("nvme_smart_health_information_log")
    attrs = (data.get("ata_smart_attributes") or {}).get("table") or []
    passed = (data.get("smart_status") or {}).get("passed")
    if nvme is None and not attrs and passed is None:
        return None

    counters, failing = {}, []
    out = {"passed": passed, "counters": counters, "failing": failing,
           "temperature": (data.get("temperature") or {}).get("current"),
           "hours": (data.get("power_on_time") or {}).get("hours")}

    for a in attrs:
        name = a.get("name", "")
        counter, needle = ATA_ATTRS.get(a.get("id"), (None, None))
        raw = (a.get("raw") or {}).get("value")
        # Values beyond 32 bits are vendor-packed fields, not counts.
        if counter and needle in name.lower() and raw is not None and raw < 2**32:
            counters[counter] = raw
        if a.get("when_failed") == "now" and "temperature" not in name.lower():
            failing.append(name)

    log = data.get("ata_smart_error_log") or {}
    for kind in ("extended", "summary"):
        if "count" in log.get(kind, {}):
            counters["ata_errors"] = log[kind]["count"]
            break

    tests = ((data.get("ata_smart_self_test_log") or {}).get("standard") or {}).get("table")
    if tests:
        out["selftest_failed"] = (tests[0].get("status") or {}).get("passed") is False

    if nvme is not None:
        counters["media_errors"] = nvme.get("media_errors", 0)
        out["critical_warning"] = nvme.get("critical_warning", 0)
        out["wear"] = nvme.get("percentage_used")
        out["spare"] = nvme.get("available_spare")
        if out["temperature"] is None:
            out["temperature"] = nvme.get("temperature")
        limits = data.get("nvme_composite_temperature_threshold") or {}
        if limits.get("warning"):
            warning = limits["warning"]
            out["temp_limits"] = [warning, max(limits.get("critical") or 0, warning)]

    if "scsi_grown_defect_list" in data:
        counters["grown_defects"] = data["scsi_grown_defect_list"]
    scsi = data.get("scsi_error_counter_log")
    if scsi:
        counters["scsi_uncorrected"] = sum(
            v.get("total_uncorrected_errors", 0) for v in scsi.values() if isinstance(v, dict))
    return out


def update_history(history, counters, now):
    """Record counters in place; return their growth over the recent window."""
    if not history or history[-1][1] != counters or now - history[-1][0] >= DAY / 4:
        history.append([now, dict(counters)])
    # Keep one sample from before the window as the baseline.
    while len(history) > 1 and history[1][0] <= now - WINDOW:
        history.pop(0)
    growth = {}
    for name, value in counters.items():
        base = next((s[name] for _, s in history if name in s), value)
        growth[name] = max(0, value - base)
    return growth


def io_finding(times, now, critical):
    """Finding for kernel I/O errors at the given (recent, non-empty) times."""
    today = sum(t > now - DAY for t in times)
    return {"id": "io_errors", "value": max(times), "level": CRIT if today >= critical else WARN,
            "text": f"{len(times)} kernel I/O error(s) in the last 7 days, {today} in the last 24 h"}


def apply_ignored(status, ignored):
    """Move findings the user chose to ignore to disk["ignored"]; recompute levels.

    `ignored` maps disk id -> finding id -> value when it was ignored. That covers
    only what was known then: a changed counter or a newer I/O error counts again.
    """
    for d in status["disks"]:
        marks = ignored.get(d["id"], {})
        active, d["ignored"] = [], []
        for f in d["findings"]:
            mark = marks.get(f.get("id"))
            if mark is not None and f["id"] == "io_errors":
                fresh = [t for t in d["io_error_times"] if t > mark]
                if fresh:
                    f = io_finding(fresh, status["time"], status["io_errors_critical"])
                    f["text"] += " (without ignored ones)"
                    mark = None
            elif mark != f.get("value"):
                mark = None
            (active if mark is None else d["ignored"]).append(f)
        d["findings"] = active
        d["level"] = worst([d["base_level"]] + [f["level"] for f in active])
    status["overall"] = worst(d["level"] for d in status["disks"])


def assess(smart, kind, growth, io_errors, now, cfg=DEFAULTS, standby=False):
    """Return (level, findings). `io_errors` is a list of timestamps.

    Findings with an "id" and "value" can be ignored by the user.
    """
    found = []

    def add(level, text, **ident):
        found.append({"level": level, "text": text, **ident})

    recent = [t for t in io_errors if t > now - WINDOW]
    if recent:
        found.append(io_finding(recent, now, cfg["io_errors_critical"]))

    if smart:
        warning_bits = smart.get("critical_warning")
        if warning_bits is not None:
            # More precise than "passed", which is false even for mere heat.
            for bit, level, text in NVME_WARNINGS:
                if warning_bits & bit:
                    add(level, text)
        elif smart["passed"] is False:
            add(CRIT, "SMART self-assessment FAILED: back up and replace this disk")
        for name in smart["failing"]:
            add(WARN, f"Attribute {name} is below its failure threshold")
        if smart.get("selftest_failed"):
            add(CRIT, "The most recent SMART self-test failed")

        for name, value in smart["counters"].items():
            grown = growth.get(name, 0)
            suffix = f" (+{grown} in the last 7 days)" if grown else ""
            if name in MEDIA and value:
                bad = grown or value >= cfg["bad_sectors_critical"]
                add(CRIT if bad else WARN, f"{MEDIA[name]}: {value}{suffix}",
                    id=name, value=value)
            elif name in GROWTH and grown:
                add(WARN, f"{GROWTH[name]}: {value}{suffix}", id=name, value=value)

        wear = smart.get("wear")
        if wear is not None and wear >= cfg["wear_warning"]:
            add(WARN, f"{wear}% of rated write endurance used")

        temp = smart.get("temperature")
        if temp is not None and not standby:
            hot, very_hot = smart.get("temp_limits") or cfg["temp_" + kind.lower()]
            if temp >= hot:
                level = CRIT if temp >= very_hot else WARN
                add(level, f"Temperature is {temp} °C (limit {hot} °C)")

    found.sort(key=lambda f: -RANK[f["level"]])
    if found:
        return found[0]["level"], found
    return (OK if smart else UNKNOWN), found
