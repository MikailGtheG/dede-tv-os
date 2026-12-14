#!/usr/bin/env python3
"""dede-install: copies exactly the boot image and refuses unsuitable disks."""
import importlib.machinery
import importlib.util
import json
import os
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIBEXEC = ROOT / "build/config/includes.chroot/usr/local/libexec"
LIB = ROOT / "build/config/includes.chroot/usr/local/lib/dede-tv"
GIB = 1 << 30


def iso_image(path, blocks):
    """A file with an ISO 9660 primary volume descriptor for `blocks` 2 KiB blocks."""
    data = bytearray(blocks * 2048 + 4096)  # trailing bytes must not be copied
    descriptor = bytearray(2048)
    descriptor[0:6] = b"\x01CD001"
    struct.pack_into("<I", descriptor, 80, blocks)
    struct.pack_into("<H", descriptor, 128, 2048)
    data[32768:32768 + 2048] = descriptor
    data[-4096:] = b"X" * 4096
    path.write_bytes(bytes(data))


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.calls = self.tmp / "calls"
        for name in ("findmnt", "lsblk", "losetup", "blockdev", "udevadm", "sfdisk", "partx",
                     "mkfs.ext4", "mount", "umount", "cp"):
            tool = self.bin / name
            tool.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                f"open({str(self.calls)!r}, 'a').write(' '.join(sys.argv) + '\\n')\n"
                f"answers = json.load(open({str(self.tmp / 'answers.json')!r}))\n"
                "key = ' '.join(sys.argv[1:])\n"
                "for prefix, reply in answers.get(sys.argv[0].rsplit('/', 1)[-1], {}).items():\n"
                "    if key.startswith(prefix):\n        print(reply)\n        break\n")
            tool.chmod(0o755)
        (self.tmp / "cmdline").write_text("boot=live persistence persistence-label=dede-data\n")
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "DEDE_LIB": str(LIB),
               "DEDE_LIBEXEC": str(LIBEXEC), "DEDE_CMDLINE": str(self.tmp / "cmdline"),
               "DEDE_INSTALL_STATE": str(self.tmp / "install.conf")}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in old.items()])
        loader = importlib.machinery.SourceFileLoader("dede_install", str(LIBEXEC / "dede-install"))
        self.install = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(self.install)
        self.iso = self.tmp / "dede.iso"
        iso_image(self.iso, 40)

    def answer(self, **tools):
        (self.tmp / "answers.json").write_text(json.dumps(tools))

    def cd_boot(self, target_size=16 * GIB, mounted=None, kind="disk"):
        self.answer(
            findmnt={"": "/dev/loop0"},
            losetup={"": str(self.iso)},
            sfdisk={"-J": json.dumps({"partitiontable": {"label": "dos", "partitions": []}})},
            lsblk={
                "-J -o NAME,TYPE,PKNAME /dev/loop0": json.dumps({"blockdevices": [{"name": "loop0", "type": "loop"}]}),
                "-J -b -o NAME,TYPE,PKNAME,RO,RM,SIZE /dev/loop0": json.dumps(
                    {"blockdevices": [{"name": "loop0", "type": "loop"}]}),
                "-J -b -o NAME,TYPE,RO,SIZE,MOUNTPOINTS /dev/sdb": json.dumps({"blockdevices": [{
                    "name": "sdb", "type": kind, "ro": False, "size": target_size,
                    "children": [{"name": "sdb1", "mountpoints": [mounted]}]}]}),
            })

    def test_source_is_the_iso_file_and_only_its_volume_is_copied(self):
        self.cd_boot()
        path, size = self.install.source_image()
        self.assertEqual((path, size), (str(self.iso), 40 * 2048))
        target = self.tmp / "disk"
        target.write_bytes(b"\xff" * (100 * 2048))
        self.install.copy(path, str(target), size)
        data = target.read_bytes()
        self.assertEqual(data[:size], self.iso.read_bytes()[:size])
        self.assertEqual(data[size:], b"\xff" * (100 * 2048 - size))
        self.assertIn("blockdev --rereadpt", self.calls.read_text())

    def test_busy_reread_recovers_then_settles_before_partitioning(self):
        busy = subprocess.CalledProcessError(1, ["blockdev"],
                                             stderr="blockdev: ioctl error on BLKRRPART: Device or resource busy")
        ok = subprocess.CompletedProcess([], 0, "")
        with patch.object(subprocess, "run", side_effect=[ok, busy, ok, ok]) as run, \
                patch.object(self.install.time, "sleep") as sleep:
            self.install.reread_partitions("/dev/sdb")
        sleep.assert_called_once()
        settle = ["udevadm", "settle"]
        reread = ["blockdev", "--rereadpt", "/dev/sdb"]
        self.assertEqual([list(c.args[0]) for c in run.call_args_list], [settle, reread, reread, settle])
        self.assertEqual(run.call_args_list[1].kwargs["env"]["LC_ALL"], "C")

    def test_busy_retries_are_bounded_and_other_errors_propagate(self):
        for message, count in (("BLKRRPART: Device or resource busy", 6),
                               ("BLKRRPART: Input/output error", 1), ("open: Device or resource busy", 1)):
            error = subprocess.CalledProcessError(1, ["blockdev"], stderr=message)
            with self.subTest(message=message), patch.object(self.install, "run"), \
                    patch.object(subprocess, "run", side_effect=error) as run, \
                    patch.object(self.install.time, "sleep") as sleep, \
                    self.assertRaises(subprocess.CalledProcessError) as caught:
                self.install.reread_partitions("/dev/sdb")
            self.assertIs(caught.exception, error)
            self.assertEqual(run.call_count, count)
            self.assertEqual(sleep.call_count, count - 1)

    def test_partitions_of_a_used_stick_behind_the_image_are_dropped(self):
        # Real sfdisk on a disk file: the image's partition stays, the
        # stick's own dede-boot and dede-data behind it go.
        (self.bin / "sfdisk").unlink()
        disk = self.tmp / "stick.img"
        disk.write_bytes(bytes(64 << 20))
        subprocess.run(["sfdisk", "-q", str(disk)], check=True, input=(
            "label: dos\nstart=2048, size=8192, type=83\n"
            "start=20480, size=20480, type=83\nstart=40960, size=40960, type=83\n"), text=True)
        self.install.drop_partitions_behind(str(disk), 10 * 1024 * 1024)
        parts = json.loads(subprocess.run(["sfdisk", "-J", str(disk)], capture_output=True,
                                          text=True, check=True).stdout)["partitiontable"]["partitions"]
        self.assertEqual([p["start"] for p in parts], [2048])

    def test_unsuitable_targets_are_refused(self):
        for kwargs, reason in (({"target_size": 4 * GIB}, "target-too-small"),
                               ({"mounted": "/srv"}, "target-in-use"),
                               ({"kind": "rom"}, "bad-target")):
            with self.subTest(kwargs=kwargs):
                self.cd_boot(**kwargs)
                with self.assertRaises(self.install.Failed) as caught:
                    self.install.check_target("/dev/sdb", 40 * 2048)
                self.assertEqual(str(caught.exception), reason)
        self.cd_boot()
        self.install.check_target("/dev/sdb", 40 * 2048)
        with self.assertRaises(self.install.Failed):
            self.install.check_target("/dev/sdb; rm -rf /", 40 * 2048)

    def test_the_boot_disk_itself_is_refused(self):
        self.answer(findmnt={"": "/dev/sdb1"}, lsblk={
            "-J -b -o NAME,TYPE,PKNAME,RO,RM,SIZE /dev/sdb1": json.dumps(
                {"blockdevices": [{"name": "sdb1", "type": "part", "pkname": "sdb"}]}),
            "-J -b -o NAME,TYPE,RO,SIZE,MOUNTPOINTS /dev/sdb": json.dumps({"blockdevices": [{
                "name": "sdb", "type": "disk", "ro": False, "size": 16 * GIB}]})})
        with self.assertRaises(self.install.Failed) as caught:
            self.install.check_target("/dev/sdb", 40 * 2048)
        self.assertEqual(str(caught.exception), "target-in-use")

    def test_failure_is_reported_for_the_console(self):
        self.cd_boot(target_size=GIB)
        self.assertEqual(self.install.main(["/dev/sdb"]), 1)
        self.assertIn("INSTALL_STATE=failed", (self.tmp / "install.conf").read_text())
        self.assertIn("INSTALL_MESSAGE=target-too-small", (self.tmp / "install.conf").read_text())


if __name__ == "__main__":
    unittest.main()
