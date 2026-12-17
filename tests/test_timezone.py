#!/usr/bin/env python3
"""dede-timezone: /etc/localtime follows the console's setting."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "build/config/includes.chroot/usr/local/libexec/dede-timezone"
UNIT = ROOT / "build/config/includes.chroot/etc/systemd/system/dede-timezone.service"


class TimezoneTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.dir)], check=False))
        for zone, data in (("Europe/Berlin", b"TZif2"), ("Europe/Istanbul", b"TZif2"),
                           ("UTC", b"TZif2"), ("Europe/Fake", b"text")):
            (self.dir / "zoneinfo" / zone).parent.mkdir(parents=True, exist_ok=True)
            (self.dir / "zoneinfo" / zone).write_bytes(data)
        (self.dir / "etc").mkdir()

    def run_with(self, setting):
        config = self.dir / "timezone.conf"
        if setting is None:
            config.unlink(missing_ok=True)
        else:
            config.write_text(setting)
        subprocess.run(["sh", str(SCRIPT)], check=True, capture_output=True,
                       env=dict(os.environ, DEDE_TIMEZONE_CONFIG=str(config),
                                DEDE_ZONEINFO=str(self.dir / "zoneinfo"), DEDE_ETC=str(self.dir / "etc")))
        return Path(os.readlink(self.dir / "etc" / "localtime")).relative_to(self.dir / "zoneinfo").as_posix()

    def test_setting_is_followed(self):
        self.assertEqual(self.run_with("Europe/Istanbul\n"), "Europe/Istanbul")
        self.assertEqual((self.dir / "etc" / "timezone").read_text(), "Europe/Istanbul\n")
        self.assertEqual(self.run_with("UTC"), "UTC")

    def test_missing_or_bad_setting_means_berlin(self):
        for setting in (None, "", "../../etc/passwd", "Europe/../../x", "Europe/Nowhere",
                        "Europe/Fake", "Europe/Berlin; rm -rf /", "x" * 100):
            self.assertEqual(self.run_with(setting), "Europe/Berlin", setting)

    def test_runs_before_the_tv(self):
        unit = UNIT.read_text()
        self.assertIn("Before=sysinit.target", unit)
        for service in ("dede-kodi.service", "dede-prayer.service", "dede-tv-admin.service"):
            self.assertIn(service, unit)


if __name__ == "__main__":
    unittest.main()
