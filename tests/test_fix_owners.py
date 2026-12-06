#!/usr/bin/env python3
"""dede-fix-owners: data written by an image with other user numbers."""
import grp
import os
import pwd
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "build/config/includes.chroot/usr/local/libexec/dede-fix-owners"


@unittest.skipUnless(os.geteuid() == 0, "chown needs root")
class FixOwnersTests(unittest.TestCase):
    def test_old_numbers_are_given_to_the_running_images_users(self):
        # Stand-ins for dede, dede-admin and group dede of the running image.
        tv, admin = pwd.getpwnam("nobody"), pwd.getpwnam("daemon")
        group = grp.getgrgid(tv.pw_gid)
        with tempfile.TemporaryDirectory() as root:
            home = Path(root, "home/dede/.kodi")
            media = Path(root, "srv/dede-tv/media/film")
            settings = Path(root, "etc/dede-tv")
            for folder in (home, media, settings / "devmode"):
                folder.mkdir(parents=True)
            (home / "guisettings.xml").write_text("x")
            (settings / "iptv.conf").write_text("x")
            # An older image: Kodi's user was 988, the console's 989.
            for path in (home.parent, home, home / "guisettings.xml"):
                os.chown(path, 988, 988)
            for path in (media.parent, media):
                os.chown(path, 989, 988)
            os.chown(settings / "iptv.conf", 0, 988)
            os.chown(settings / "devmode", 0, 0)
            env = {**os.environ, "DEDE_OWNERS_ROOT": root, "DEDE_OWNERS_TV": tv.pw_name,
                   "DEDE_OWNERS_ADMIN": admin.pw_name, "DEDE_OWNERS_GROUP": group.gr_name}
            run = lambda: subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True,
                                         text=True, check=True).stdout
            out = run()
            self.assertEqual(os.stat(home / "guisettings.xml")[4:6], (tv.pw_uid, group.gr_gid))
            self.assertEqual(os.stat(media)[4:6], (admin.pw_uid, group.gr_gid))
            self.assertEqual(os.stat(settings / "iptv.conf")[4:6], (0, group.gr_gid))
            self.assertEqual(os.stat(settings / "devmode")[4:6], (0, 0), "root-only stays root's")
            self.assertIn(f"DEDE_OWNERS: /home/dede now {tv.pw_name}", out)
            self.assertEqual(run(), "", "nothing to do the second time")


if __name__ == "__main__":
    unittest.main()
