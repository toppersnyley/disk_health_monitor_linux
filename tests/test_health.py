import errno
import unittest
from unittest import mock

from diskhealth import collector, health
from diskhealth.health import CRIT, DAY, OK, UNKNOWN, WARN

NOW = 1_800_000_000


def ata(temp=35, passed=True, **raw):
    names = {"realloc": (5, "Reallocated_Sector_Ct"), "pending": (197, "Current_Pending_Sector"),
             "ecc": (197, "Current_Pending_ECC_Cnt"), "crc": (199, "UDMA_CRC_Error_Count")}
    table = [{"id": names[k][0], "name": names[k][1], "when_failed": "", "raw": {"value": v}}
             for k, v in raw.items()]
    return {"smart_status": {"passed": passed}, "temperature": {"current": temp},
            "ata_smart_attributes": {"table": table}}


def nvme(temp=40, **log):
    return {"smart_status": {"passed": not log.get("critical_warning")},
            "temperature": {"current": temp},
            "nvme_smart_health_information_log": {"critical_warning": 0, "media_errors": 0,
                                                  "percentage_used": 3, **log}}


def level(data, kind="HDD", growth=None, io=(), **kw):
    return health.assess(health.parse(data), kind, growth or {}, io, NOW, **kw)[0]


class Assess(unittest.TestCase):
    def test_ata(self):
        self.assertEqual(level(ata(realloc=0, pending=0)), OK)
        self.assertEqual(level(ata(passed=False)), CRIT)
        self.assertEqual(level(ata(realloc=8)), WARN)
        self.assertEqual(level(ata(realloc=8), growth={"reallocated": 1}), CRIT)
        self.assertEqual(level(ata(realloc=500)), CRIT)
        self.assertEqual(level(ata(pending=1)), WARN)
        self.assertEqual(level(ata(ecc=1)), OK)
        self.assertEqual(level(ata(crc=90)), OK)
        self.assertEqual(level(ata(crc=90), growth={"crc_errors": 2}), WARN)

    def test_failed_selftest(self):
        d = ata()
        d["ata_smart_self_test_log"] = {"standard": {"table": [{"status": {"passed": False}}]}}
        self.assertEqual(level(d), CRIT)

    def test_temperature(self):
        self.assertEqual([level(ata(t)) for t in (49, 50, 60)], [OK, WARN, CRIT])
        self.assertEqual(level(ata(55), "SSD"), OK)
        self.assertEqual(level(ata(65), standby=True), OK)
        d = nvme(75)
        self.assertEqual(level(d, "NVMe"), WARN)
        d["nvme_composite_temperature_threshold"] = {"warning": 82, "critical": 85}
        self.assertEqual(level(d, "NVMe"), OK)

    def test_nvme(self):
        self.assertEqual(level(nvme(), "NVMe"), OK)
        self.assertEqual(level(nvme(critical_warning=2), "NVMe"), WARN)
        self.assertEqual(level(nvme(critical_warning=4), "NVMe"), CRIT)
        self.assertEqual(level(nvme(media_errors=1), "NVMe"), WARN)
        self.assertEqual(level(nvme(percentage_used=95), "NVMe"), WARN)

    def test_io_errors(self):
        self.assertEqual(level(ata(), io=[NOW - 60]), WARN)
        self.assertEqual(level(ata(), io=[NOW - 60] * 10), CRIT)
        self.assertEqual(level(ata(), io=[NOW - 8 * DAY] * 10), OK)
        self.assertEqual(level({}, io=[NOW - 60]), WARN)
        self.assertEqual(level({}), UNKNOWN)

    def test_worst(self):
        self.assertEqual(health.worst([OK, UNKNOWN]), OK)
        self.assertEqual(health.worst([UNKNOWN, WARN, CRIT, OK]), CRIT)
        self.assertEqual(health.worst([]), UNKNOWN)

    def test_ignored(self):
        def status(times, realloc, base=OK):
            _, findings = health.assess(health.parse(ata(realloc=realloc)), "HDD", {}, times, NOW)
            return {"time": NOW, "io_errors_critical": 10, "disks": [
                {"id": "x", "base_level": base, "findings": findings, "io_error_times": times}]}

        def check(s, ignored):
            health.apply_ignored(s, ignored)
            return s["overall"], len(s["disks"][0]["findings"]), len(s["disks"][0]["ignored"])

        old = [NOW - 100] * 20
        both = {"x": {"io_errors": NOW - 100, "reallocated": 8}}
        self.assertEqual(check(status(old, 8), {}), (CRIT, 2, 0))
        self.assertEqual(check(status(old, 8), {"y": both["x"]}), (CRIT, 2, 0))
        self.assertEqual(check(status(old, 8), both), (OK, 0, 2))
        self.assertEqual(check(status(old, 0, UNKNOWN), both), (UNKNOWN, 0, 1))
        self.assertEqual(check(status(old, 9), both), (WARN, 1, 1))
        # One newer error: only that one counts, so no longer critical.
        self.assertEqual(check(status(old + [NOW - 5], 8), both), (WARN, 1, 1))
        # Findings without an id (e.g. overheating) can't be ignored.
        s = status([], 0)
        s["disks"][0]["findings"] = [{"level": CRIT, "text": "hot"}]
        self.assertEqual(check(s, {"x": {"io_errors": 1}}), (CRIT, 1, 0))

    def test_history(self):
        h = []
        self.assertEqual(health.update_history(h, {"a": 5}, NOW), {"a": 0})
        self.assertEqual(health.update_history(h, {"a": 7}, NOW + DAY), {"a": 2})
        for day in range(2, 9):
            growth = health.update_history(h, {"a": 7}, NOW + day * DAY)
        self.assertEqual(growth, {"a": 0})
        self.assertLessEqual(len(h), 9)


class KernelLog(unittest.TestCase):
    def test_messages(self):
        dev = collector.io_error_device
        self.assertEqual(dev("blk_update_request: I/O error, dev sda, sector 5 op 0x0:(READ) flags 0x0"), "sda")
        self.assertEqual(dev("critical medium error, dev nvme0n1, sector 5 op 0x0:(READ) flags"), "nvme0n1")
        self.assertEqual(dev("blk_update_request: I/O error, dev sdb, sector 5"), "sdb")
        self.assertIsNone(dev("critical target error, dev sda, sector 5 op 0x3:(DISCARD) flags"))
        self.assertIsNone(dev("operation not supported error, dev sda, sector 5 op 0x9:(WRITE_ZEROES)"))
        self.assertIsNone(dev("Buffer I/O error on dev sda1, logical block 0"))

    def test_reading(self):
        records = [b"3,7,1000000,-;I/O error, dev sda, sector 1 op 0x0:(READ)\n SUBSYSTEM=x\n",
                   BrokenPipeError(errno.EPIPE, ""),
                   b"11,8,1000000,-;I/O error, dev sda, sector 1\n",   # from userspace
                   b"3,9,1000000,-;I/O error, dev sdb, sector 1\n", BlockingIOError()]
        state = {}
        with mock.patch("os.open", return_value=99), mock.patch("os.read", side_effect=records):
            log = collector.KernelLog(state)
            self.assertEqual([d for _, d in log.new_errors()], ["sda", "sdb"])
        with mock.patch("os.open", return_value=99), mock.patch("os.read", side_effect=records):
            self.assertEqual(list(collector.KernelLog(state).new_errors()), [])


if __name__ == "__main__":
    unittest.main()
