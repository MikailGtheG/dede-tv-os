#!/usr/bin/env python3
"""dede-admin-apply: requests from the console are re-validated as root."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
LIBEXEC = ROOT / "build/config/includes.chroot/usr/local/libexec"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.system(f"rm -rf '{self.tmp}'"))
        self.media = self.tmp / "media"
        (self.media / "film").mkdir(parents=True)
        (self.media / "neu").mkdir()
        self.state = self.tmp / "state"
        (self.state / "requests").mkdir(parents=True)
        self.config = self.tmp / "etc" / "virtual-channels.conf"
        self.restarted = self.tmp / "restarted"
        env = {"DEDE_ADMIN_STATE": str(self.state), "DEDE_VIRTUAL_CONFIG": str(self.config),
               "DEDE_MEDIA_ROOT": str(self.media), "DEDE_VIRTUAL_SYNC": str(LIBEXEC / "dede-virtual-sync"),
               "DEDE_APPLY_RESTART": f"touch {self.restarted}",
               "DEDE_UI_CONFIG": str(self.tmp / "etc" / "ui.conf"),
               "DEDE_IPTV_CONFIG": str(self.tmp / "etc" / "iptv.conf"),
               "DEDE_IPTV_PROVISION": str(LIBEXEC / "dede-iptv-provision"),
               "DEDE_REMOTE_CONFIG": str(self.tmp / "etc" / "remote.conf"),
               "DEDE_WG_DIR": str(self.tmp / "wireguard"),
               "DEDE_WG": str(self.fake_wg()),
               "DEDE_SYSTEMCTL": str(self.fake_systemctl()),
               "DEDE_TAILSCALE": str(self.fake_tailscale()),
               "DEDE_TS_CONFIG": str(self.tmp / "etc" / "tailscale.conf"),
               "DEDE_TS_FLAG": str(self.tmp / "etc" / "tailscale.enabled"),
               "DEDE_TS_WAIT": "0",
               "DEDE_APPLY_REBOOT": f"touch {self.tmp / 'rebooted'}",
               "DEDE_PROC_UPTIME": str(self.tmp / "uptime"),
               "DEDE_OS_RELEASE": str(self.tmp / "os-release"),
               "DEDE_KODI_LOG": str(self.tmp / "kodi.log"),
               "DEDE_DURATIONS": str(self.tmp / "durations.json"),
               "DEDE_JOURNALCTL": str(self.fake_journal()),
               "DEDE_VERSION_FILE": str(self.tmp / "version"),
               "DEDE_DEVMODE_RUN": str(self.tmp / "devmode"),
               "DEDE_AUDIO_CONFIG": str(self.tmp / "etc" / "audio.conf"),
               "DEDE_SSH_KEYGEN": str(self.fake_keygen()),
               "DEDE_LINEUP": str(self.tmp / "etc" / "lineup.json"),
               "DEDE_LINEUP_DIR": str(self.tmp / "lineup"),
               "DEDE_CAMERA_CONFIG": str(self.tmp / "etc" / "cameras.json"),
               "DEDE_CAMERA_PUBLIC": str(self.tmp / "etc" / "cameras-public.json"),
               "DEDE_PRAYER_CONFIG": str(self.tmp / "etc" / "prayer.json"),
               "DEDE_ZONEINFO": str(self.fake_zoneinfo()),
               "DEDE_TIMEZONE_CONFIG": str(self.tmp / "etc" / "timezone"),
               "DEDE_ADS_CONFIG": str(self.tmp / "etc" / "ads.json")}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in old.items()])
        self.apply = load("dede_admin_apply", LIBEXEC / "dede-admin-apply")
        self.sync = load("dede_virtual_sync_for_apply", LIBEXEC / "dede-virtual-sync")

    def fake_zoneinfo(self):
        root = self.tmp / "zoneinfo"
        for name in ("Europe/Berlin", "Europe/Istanbul", "UTC"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(b"TZif2 fake")
        (root / "Europe/Broken").write_bytes(b"nope")
        return root

    def fake_wg(self):
        """genkey: random key; pubkey: a key derived from stdin, like wg(8)."""
        path = self.tmp / "wg"
        path.write_text("#!/usr/bin/env python3\nimport base64, hashlib, os, sys\n"
                        "data = os.urandom(32) if sys.argv[1] == 'genkey' else "
                        "hashlib.sha256(sys.stdin.read().strip().encode()).digest()\n"
                        "print(base64.b64encode(data).decode())\n")
        path.chmod(0o755)
        return path

    def fake_keygen(self):
        """ssh-keygen -f FILE: a private and a public key file."""
        path = self.tmp / "ssh-keygen"
        path.write_text("#!/bin/sh\nfor last; do :; done\n"
                        "printf 'PRIVATE KEY\\n' > \"$last\"\n"
                        "printf 'ssh-ed25519 AAAAtest dede-tv-dev\\n' > \"$last.pub\"\n")
        path.chmod(0o755)
        return path

    def fake_journal(self):
        path = self.tmp / "journalctl"
        path.write_text("#!/bin/sh\necho '[   12.5] tv dede-iptv: loading https://user:pw@iptv.example/get.php?token=GEHEIM'\n"
                        "printf '[   13.0] tv dede-kodi: started\\033[31m\\n'\n")
        path.chmod(0o755)
        return path

    def fake_tailscale(self):
        """status prints self.ts_status; up/logout are logged and may change it."""
        self.ts_status = self.tmp / "ts-status.json"
        self.ts_status.write_text(json.dumps({"BackendState": "NoState"}))
        self.ts_log = self.tmp / "ts.log"
        path = self.tmp / "tailscale"
        path.write_text(
            "#!/usr/bin/env python3\nimport json, sys\n"
            f"status, log = {str(self.ts_status)!r}, {str(self.ts_log)!r}\n"
            "open(log, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
            "data = json.load(open(status))\n"
            "if sys.argv[1] == 'status':\n    print(json.dumps(data.get('_status', data)))\n"
            "elif sys.argv[1] == 'up' and '_after_up' in data:\n"
            "    json.dump(data['_after_up'], open(status, 'w'))\n")
        path.chmod(0o755)
        return path

    def fake_systemctl(self):
        self.units = self.tmp / "systemctl.log"
        path = self.tmp / "systemctl"
        path.write_text(f"#!/bin/sh\necho \"$*\" >> '{self.units}'\n"
                        "case \"$1\" in\n"
                        "  is-active) case \"$2\" in dede-kodi.service) echo active;;"
                        " wg-quick@dede0.service) echo '<b>';; *) echo inactive;; esac;;\n"
                        "  --failed) printf 'dede-tv-guard.service loaded failed failed Guard\\n"
                        "bad;unit loaded failed failed x\\n';;\n"
                        "esac\n")
        path.chmod(0o755)
        return path

    def request(self, channels, request_id="0" * 31 + "1", **extra):
        body = {"id": request_id, "kind": "virtual-channels", "channels": channels, **extra}
        (self.state / "requests" / f"{request_id}.json").write_text(json.dumps(body))
        self.apply.main()
        self.assertFalse((self.state / "requests" / f"{request_id}.json").exists())
        return json.loads((self.state / "results" / f"{request_id}.json").read_text())

    def test_restart_only_when_the_picture_changes(self):
        self.assertTrue(self.request([{"name": "Neu", "number": 7, "folder": "neu"}])["ok"])
        self.assertFalse(self.restarted.exists(), "empty channel must not restart the TV")
        (self.media / "neu" / "a.mp4").write_bytes(b"x")
        self.assertTrue(self.request([{"name": "Neu", "number": 7, "folder": "neu"}], refresh=True)["ok"])
        self.assertTrue(self.restarted.exists())
        self.restarted.unlink()
        self.assertTrue(self.request([])["ok"])
        self.assertTrue(self.restarted.exists(), "removing a channel on air must restart")
        self.assertEqual(self.request([], refresh="yes")["error"], "bad-request")

    def test_valid_list_is_written_and_tv_restarted(self):
        (self.media / "film" / "a.mkv").write_bytes(b"x")
        result = self.request([{"name": "Çizgi = Spaß", "number": 7, "folder": "neu"},
                               {"name": "Dede Film", "number": 5, "folder": "film"}])
        self.assertEqual(result, {"id": "0" * 31 + "1", "ok": True})
        self.assertTrue(self.restarted.exists())
        read = self.sync.read_config(self.config, require_root_owner=False)
        self.assertEqual(read, [{"name": "Dede Film", "number": 5, "folder": "film"},
                                {"name": "Çizgi = Spaß", "number": 7, "folder": "neu"}])
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)

    def test_empty_list_removes_all_channels(self):
        self.assertTrue(self.request([])["ok"])
        self.assertEqual(self.sync.read_config(self.config, require_root_owner=False), [])

    def test_invalid_requests_change_nothing(self):
        self.config.parent.mkdir()
        self.config.write_text("[Alt]\nnumber = 3\nfolder = film\n")
        (self.media / "link").symlink_to(self.tmp)
        cases = [
            ([{"name": "A[1]", "number": 7, "folder": "neu"}], "invalid-name"),
            ([{"name": "pvr:1", "number": 7, "folder": "neu"}], "invalid-name"),
            ([{"name": " A", "number": 7, "folder": "neu"}], "invalid-name"),
            ([{"name": "A", "number": 0, "folder": "neu"}], "invalid-number"),
            ([{"name": "A", "number": True, "folder": "neu"}], "invalid-number"),
            ([{"name": "A", "number": 7, "folder": "neu"}, {"name": "B", "number": 7, "folder": "film"}],
             "duplicate-number"),
            ([{"name": "A", "number": 7, "folder": "../etc"}], "invalid-folder"),
            ([{"name": "A", "number": 7, "folder": "fehlt"}], "invalid-folder"),
            ([{"name": "A", "number": 7, "folder": "link"}], "invalid-folder"),
            ([{"name": "A", "number": 7, "folder": "neu", "extra": 1}], "bad-request"),
            ("nope", "bad-request"),
        ]
        for channels, code in cases:
            with self.subTest(code=code, channels=channels):
                self.assertEqual(self.request(channels), {"id": "0" * 31 + "1", "ok": False, "error": code})
        self.assertEqual(self.config.read_text(), "[Alt]\nnumber = 3\nfolder = film\n")
        self.assertFalse(self.restarted.exists())

    def test_unknown_kind_and_mismatched_id(self):
        self.assertEqual(self.request([], kind="shell")["error"], "unknown-kind")
        rid = "a" * 32
        (self.state / "requests" / f"{rid}.json").write_text(json.dumps({"id": "b" * 32, "kind": "virtual-channels", "channels": []}))
        self.apply.main()
        self.assertEqual(json.loads((self.state / "results" / f"{rid}.json").read_text())["error"], "bad-request")

    def language(self, value, **extra):
        rid = "d" * 32
        body = {"id": rid, "kind": "language", "language": value, **extra}
        (self.state / "requests" / f"{rid}.json").write_text(json.dumps(body))
        self.apply.main()
        return json.loads((self.state / "results" / f"{rid}.json").read_text())

    def send(self, body):
        rid = "e" * 32
        (self.state / "requests" / f"{rid}.json").write_text(json.dumps({"id": rid, **body}))
        self.apply.main()
        return json.loads((self.state / "results" / f"{rid}.json").read_text())

    def test_lineup_is_written_and_restarts_the_tv(self):
        order = ["own:Kara Murat TV", "iptv:trt1.tr", "iptv:kanal7.tr"]
        self.assertTrue(self.send({"kind": "lineup", "order": order, "blocked": ["iptv:kanal7.tr"]})["ok"])
        path = self.tmp / "etc" / "lineup.json"
        self.assertEqual(json.loads(path.read_text()), {"order": order, "blocked": ["iptv:kanal7.tr"]})
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertTrue(self.restarted.exists())

    def test_invalid_lineup_requests(self):
        for body in ({"order": ["x:1"], "blocked": []}, {"order": "iptv:a", "blocked": []},
                     {"order": ["iptv:a", "iptv:a"], "blocked": []}, {"order": ["iptv:\n"], "blocked": []},
                     {"order": [], "blocked": [], "more": 1}, {"order": []}):
            self.assertEqual(self.send({"kind": "lineup", **body})["error"], "bad-request", body)
        self.assertFalse((self.tmp / "etc" / "lineup.json").exists())

    def test_dead_channel_released(self):
        (self.tmp / "lineup").mkdir()
        dead = self.tmp / "lineup" / "dead.json"
        dead.write_text(json.dumps({"iptv:a": 1, "iptv:b": 2}))
        from test_tv_guard import guard_module
        store = guard_module.DeadStore(dead)
        stale = dict(store.get())
        old = os.umask(0o077)
        try:
            self.assertTrue(self.send({"kind": "dead-release", "key": "iptv:a"})["ok"])
        finally:
            os.umask(old)
        self.assertEqual(dead.stat().st_mode & 0o777, 0o644)
        now = int(time.time())
        self.assertTrue(store.protected("iptv:a", now + 890))
        self.assertFalse(store.protected("iptv:a", now + 901))
        store.save(stale)
        store.get()
        store.save(stale)  # late result must not undo the manual release
        self.assertEqual(json.loads(dead.read_text()), {"iptv:b": 2})
        self.assertTrue(self.send({"kind": "dead-release", "key": "iptv:zzz"})["ok"])
        self.assertEqual(self.send({"kind": "dead-release", "key": "../x"})["error"], "bad-request")
        self.assertFalse(self.restarted.exists())

    def cameras(self, enabled=True, password="geheim", nc_password="app-pass", url="https://cloud.example"):
        return {"kind": "cameras", "enabled": enabled,
                "nextcloud": {"url": url, "user": "mikail", "password": nc_password, "folder": "Dede/Kameras"},
                "cameras": [{"name": "Garten", "host": "192.168.0.40", "password": password}]}

    def test_camera_module_keeps_secrets_from_the_console(self):
        (self.tmp / "etc").mkdir(exist_ok=True)
        old_umask = os.umask(0o077)  # as in dede-admin-apply.service
        try:
            self.assertTrue(self.send(self.cameras())["ok"])
        finally:
            os.umask(old_umask)
        self.assertEqual((self.tmp / "etc" / "cameras.json").stat().st_mode & 0o777, 0o640)
        secret = json.loads((self.tmp / "etc" / "cameras.json").read_text())
        public = (self.tmp / "etc" / "cameras-public.json").read_text()
        self.assertEqual(secret["cameras"][0]["password"], "geheim")
        self.assertEqual(secret["nextcloud"]["password"], "app-pass")
        self.assertNotIn("geheim", public)
        self.assertNotIn("app-pass", public)
        self.assertTrue(json.loads(public)["cameras"][0]["password_set"])
        self.assertIn("restart dede-camera.service", self.units.read_text())
        # Empty passwords keep the stored ones; switching off stops the service.
        self.assertTrue(self.send(self.cameras(enabled=False, password="", nc_password=""))["ok"])
        secret = json.loads((self.tmp / "etc" / "cameras.json").read_text())
        self.assertEqual((secret["cameras"][0]["password"], secret["nextcloud"]["password"]),
                         ("geheim", "app-pass"))
        self.assertIn("stop dede-camera.service", self.units.read_text())

    def test_invalid_camera_requests(self):
        bad = [self.cameras(url="http://cloud.example"), self.cameras(url="https://x?y=1")]
        broken = self.cameras()
        broken["cameras"][0]["host"] = "a b"
        bad.append(broken)
        twice = self.cameras()
        twice["cameras"] *= 2
        bad.append(twice)
        folder = self.cameras()
        folder["nextcloud"]["folder"] = "../x"
        bad.append(folder)
        for body in bad:
            self.assertEqual(self.send(body)["error"], "bad-request", body)
        self.assertFalse((self.tmp / "etc" / "cameras.json").exists())

    def prayer(self, place="11007", name="DUISBURG", **ezan):
        return {"kind": "prayer", "place_id": place, "place_name": name,
                "ezan": {"imsak": False, "ogle": True, "ikindi": True, "aksam": True, "yatsi": True} | ezan}

    def test_prayer_place_and_ezan_switches(self):
        self.assertTrue(self.send(self.prayer(imsak=True))["ok"])
        config = json.loads((self.tmp / "etc" / "prayer.json").read_text())
        self.assertEqual((config["place_id"], config["place_name"], config["ezan"]["imsak"]),
                         ("11007", "DUISBURG", True))
        self.assertIn("restart dede-prayer.service", self.units.read_text())
        bad = [self.prayer(place="11007/../1"), self.prayer(place="1234567"), self.prayer(name="<b>"),
               self.prayer(fajr=True), {**self.prayer(), "extra": 1}]
        broken = self.prayer()
        broken["ezan"]["ogle"] = "ja"
        bad.append(broken)
        for body in bad:
            self.assertEqual(self.send(body)["error"], "bad-request", body)

    def test_ad_breaks_are_written_and_restart_the_tv(self):
        body = {"kind": "ads", "interval_min": 15, "channels": ["Kara Murat TV", "Kara Murat TV"],
                "priorities": {"Bäcker Yılmaz": 9}}
        self.assertTrue(self.send(body)["ok"])
        path = self.tmp / "etc" / "ads.json"
        self.assertEqual(json.loads(path.read_text()), {"interval_min": 15, "channels": ["Kara Murat TV"],
                                                        "priorities": {"Bäcker Yılmaz": 9}})
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertTrue(self.restarted.exists())
        for bad in ({"interval_min": 0}, {"interval_min": "15"}, {"channels": "x"},
                    {"channels": ["a\nb"]}, {"priorities": {"a": 11}}, {"priorities": {"../x": 5}},
                    {"extra": 1}):
            self.assertEqual(self.send({**body, **bad})["error"], "bad-request", bad)

    def test_time_zone_is_written_and_restarts_only_on_change(self):
        request = {"kind": "timezone", "zone": "Europe/Istanbul"}
        self.assertTrue(self.send(request)["ok"])
        config = self.tmp / "etc" / "timezone"
        self.assertEqual(config.read_text(), "Europe/Istanbul\n")
        self.assertEqual(config.stat().st_mode & 0o777, 0o640)
        self.assertIn("restart dede-timezone.service", self.units.read_text())
        self.assertTrue(self.restarted.exists())
        self.assertIn("try-restart --no-block dede-prayer.service", self.units.read_text())
        self.restarted.unlink()
        self.assertTrue(self.send(request)["ok"])
        self.assertFalse(self.restarted.exists(), "same zone must not restart")
        for zone in ("../../etc/passwd", "Europe/../../x", "Europe/Nowhere", "Europe/Broken",
                     "europe/berlin", "", None):
            self.assertEqual(self.send({"kind": "timezone", "zone": zone})["error"], "bad-request", zone)
        self.assertEqual(self.send({**request, "x": 1})["error"], "bad-request")

    def test_language_is_written_and_restarts_only_on_change(self):
        ui = self.tmp / "etc" / "ui.conf"
        self.assertTrue(self.language("tr")["ok"])
        self.assertIn("LANGUAGE=tr\n", ui.read_text())
        self.assertEqual(ui.stat().st_mode & 0o777, 0o640)
        self.assertTrue(self.restarted.exists())
        self.restarted.unlink()
        self.assertTrue(self.language("tr")["ok"])
        self.assertFalse(self.restarted.exists(), "same language must not restart")
        # German is the default: choosing it on a fresh device changes nothing.
        ui.unlink()
        self.assertTrue(self.language("de")["ok"])
        self.assertFalse(self.restarted.exists())

    def test_invalid_language_requests(self):
        for value, extra in (("fr", {}), ("../x", {}), (None, {}), ("tr", {"extra": 1})):
            self.assertEqual(self.language(value, **extra)["error"], "bad-request")
        self.assertFalse((self.tmp / "etc" / "ui.conf").exists())

    def iptv(self, m3u, epg="", **extra):
        rid = "e" * 32
        body = {"id": rid, "kind": "iptv", "m3u_url": m3u, "epg_url": epg, **extra}
        (self.state / "requests" / f"{rid}.json").write_text(json.dumps(body))
        self.apply.main()
        return json.loads((self.state / "results" / f"{rid}.json").read_text())

    def test_iptv_source_is_written_and_restarts_only_on_change(self):
        conf = self.tmp / "etc" / "iptv.conf"
        url = "https://tv.example/get.php?user=a&token=x%20y"
        self.assertTrue(self.iptv(url, "http://10.0.2.2:8089/epg.xml")["ok"])
        self.assertEqual(conf.read_text(), f"M3U_URL={url}\nEPG_URL=http://10.0.2.2:8089/epg.xml\n")
        self.assertEqual(conf.stat().st_mode & 0o777, 0o640)
        self.assertTrue(self.restarted.exists())
        self.restarted.unlink()
        self.assertTrue(self.iptv(url, "http://10.0.2.2:8089/epg.xml")["ok"])
        self.assertFalse(self.restarted.exists())
        self.assertTrue(self.iptv(url)["ok"])
        self.assertEqual(conf.read_text(), f"M3U_URL={url}\n")

    def test_invalid_iptv_sources_are_refused(self):
        for m3u, epg, code in (
            ("", "", "invalid-address"),
            ("ftp://tv.example/x.m3u", "", "invalid-address"),
            ("file:///etc/shadow", "", "invalid-address"),
            ("https://tv.example/a b.m3u", "", "invalid-address"),
            ("http://localhost:9090/", "", "local-address"),
            ("http://127.0.0.1/x.m3u", "", "local-address"),
            ("http://[::1]/x.m3u", "", "local-address"),
            ("http://169.254.169.254/latest", "", "local-address"),
            ("https://tv.example/x.m3u", "http://127.0.0.1/epg", "local-address"),
        ):
            with self.subTest(m3u=m3u, epg=epg):
                self.assertEqual(self.iptv(m3u, epg)["error"], code)
        self.assertEqual(self.iptv("https://tv.example/x.m3u", extra=1)["error"], "bad-request")
        self.assertFalse((self.tmp / "etc" / "iptv.conf").exists())
        self.assertFalse(self.restarted.exists())

    def test_restore_checks_everything_then_writes_and_restarts_once(self):
        etc = self.tmp / "etc"
        self.apply.REMOTE_BIN = LIBEXEC / "dede-remote"
        self.apply.REMOTE_CONTROL_CONFIG = etc / "remote-control.conf"
        self.apply.IPV6_CONFIG = etc / "ipv6.conf"
        good = {"language": "tr",
                "channels": [{"name": "Dede Film", "number": 5, "folder": "film"}],
                "iptv": {"m3u_url": "https://tv.example/l.m3u?token=t", "epg_url": ""},
                "remote": {"device": "1d57:ad03", "keys": {"volume-up": 115, "ok": 28},
                           "start": 30, "max": 70},
                "ipv6": {"router": "fritzbox", "name": "opa.myfritz.net"}}
        for part, bad in (("language", "xx"), ("channels", [{"name": "A", "number": 5, "folder": "../x"}]),
                          ("iptv", {"m3u_url": "http://127.0.0.1/x", "epg_url": ""}),
                          ("remote", {"device": None, "keys": {"reboot": 1}, "start": 1, "max": 50}),
                          ("remote", {"device": None, "keys": {}, "start": 60, "max": 50}),
                          ("ipv6", {"router": "other", "name": ""})):
            with self.subTest(part=part):
                answer = self.remote("restore", "2" * 32, **{**good, part: bad})
                self.assertFalse(answer["ok"])
                self.assertFalse(etc.exists() and any(etc.iterdir()), "nothing written")
        self.assertFalse(self.restarted.exists())
        self.assertEqual(self.remote("restore", "3" * 32, **good, extra=1)["error"], "bad-request")

        self.assertTrue(self.remote("restore", "4" * 32, **good)["ok"])
        self.assertEqual((etc / "ui.conf").read_text().splitlines()[-1], "LANGUAGE=tr")
        self.assertIn("[Dede Film]", self.config.read_text())
        self.assertEqual((etc / "iptv.conf").read_text(), "M3U_URL=https://tv.example/l.m3u?token=t\n")
        remote = (etc / "remote-control.conf").read_text()
        self.assertIn("KEY_115=volume-up", remote)
        self.assertIn("VOLUME_MAX=70", remote)
        self.assertIn("ROUTER=fritzbox", (etc / "ipv6.conf").read_text())
        self.assertTrue(self.restarted.exists())
        # Parts missing in a backup stay as they are.
        self.restarted.unlink()
        self.assertTrue(self.remote("restore", "5" * 32, language=None, channels=[], iptv=None,
                                    remote=None, ipv6=None)["ok"])
        self.assertIn("LANGUAGE=tr", (etc / "ui.conf").read_text())
        self.assertNotIn("Dede Film", self.config.read_text())

    def remote(self, kind, request_id, **fields):
        body = {"id": request_id, "kind": kind, **fields}
        (self.state / "requests" / f"{request_id}.json").write_text(json.dumps(body))
        self.apply.main()
        return json.loads((self.state / "results" / f"{request_id}.json").read_text())

    def test_wireguard_devices_are_added_once_and_removed(self):
        tunnel = self.tmp / "wireguard" / "dede0.conf"
        remote = self.tmp / "etc" / "remote.conf"
        first = self.remote("wireguard-add", "1" * 32, name="Handy Mikail", endpoint="haus.example.org")
        self.assertTrue(first["ok"], first)
        peer = first["peer"]
        self.assertIn("Address = 10.77.0.2/32", peer)
        self.assertIn("Endpoint = haus.example.org:51820", peer)
        self.assertIn("AllowedIPs = 10.77.0.1/32", peer)
        private = peer.split("PrivateKey = ")[1].split("\n")[0]
        # Only the device's public key stays on the TV.
        for kept in (tunnel, remote, self.tmp / "wireguard" / "dede0.key"):
            self.assertNotIn(private, kept.read_text())
        self.assertEqual(tunnel.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.tmp / "wireguard" / "dede0.key").stat().st_mode & 0o777, 0o600)
        self.assertEqual(remote.stat().st_mode & 0o777, 0o640)
        self.assertIn("ListenPort = 51820", tunnel.read_text())
        self.assertIn("AllowedIPs = 10.77.0.2/32", tunnel.read_text())
        self.assertIn("WG_ENDPOINT=haus.example.org:51820\n", remote.read_text())
        server_key = (self.tmp / "wireguard" / "dede0.key").read_text()

        second = self.remote("wireguard-add", "2" * 32, name="Tablet Ayşe", endpoint="[2001:db8::1]:4500")
        self.assertIn("Address = 10.77.0.3/32", second["peer"])
        self.assertIn("Endpoint = [2001:db8::1]:4500", second["peer"])
        self.assertEqual((self.tmp / "wireguard" / "dede0.key").read_text(), server_key)
        server_public = first["peer"].split("[Peer]\nPublicKey = ")[1].split("\n")[0]
        self.assertIn(f"PublicKey = {server_public}", second["peer"])
        self.assertEqual(self.units.read_text(), f"restart {self.apply.WG_UNIT}\n" * 2)

        self.assertEqual(self.remote("wireguard-remove", "3" * 32, address="10.77.0.9")["error"],
                         "unknown-device")
        self.assertTrue(self.remote("wireguard-remove", "4" * 32, address="10.77.0.2")["ok"])
        self.assertNotIn("10.77.0.2", tunnel.read_text() + remote.read_text())
        self.assertIn("Tablet Ayşe", remote.read_text())
        self.assertTrue(self.remote("wireguard-remove", "5" * 32, address="10.77.0.3")["ok"])
        self.assertFalse(tunnel.exists())
        self.assertTrue(self.units.read_text().endswith(f"stop {self.apply.WG_UNIT}\n"))
        self.assertNotIn("WG_DEVICE", remote.read_text())
        # The next device gets the lowest free address again.
        again = self.remote("wireguard-add", "6" * 32, name="Laptop", endpoint="203.0.113.7")
        self.assertIn("Address = 10.77.0.2/32", again["peer"])

    def test_invalid_wireguard_requests_change_nothing(self):
        for fields in (
            {"name": "", "endpoint": "haus.example.org"},
            {"name": "a\nb", "endpoint": "haus.example.org"},
            {"name": "x" * 33, "endpoint": "haus.example.org"},
            {"name": "<b>", "endpoint": "haus.example.org"},
            {"name": "Handy", "endpoint": "haus.example.org:0"},
            {"name": "Handy", "endpoint": "haus.example.org:"},
            {"name": "Handy", "endpoint": "http://haus.example.org"},
            {"name": "Handy", "endpoint": "2001:db8::1"},
            {"name": "Handy", "endpoint": "1234"},
            {"name": "Handy", "endpoint": "haus.example.org", "extra": 1},
            {"name": 7, "endpoint": "haus.example.org"},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.remote("wireguard-add", "7" * 32, **fields)["error"], "bad-request")
        self.assertEqual(self.remote("wireguard-remove", "8" * 32, address="10.77.0.2", x=1)["error"],
                         "bad-request")
        self.assertFalse((self.tmp / "wireguard").exists())
        self.assertFalse((self.tmp / "etc" / "remote.conf").exists())
        self.assertFalse(self.units.exists())

    def test_tailscale_sign_in_link_status_and_sign_out(self):
        conf = self.tmp / "etc" / "tailscale.conf"
        link = "https://login.tailscale.com/a/1a2b3c4d"
        self.ts_status.write_text(json.dumps({"BackendState": "NeedsLogin", "_after_up": {
            "BackendState": "NeedsLogin", "AuthURL": link}}))
        result = self.remote("tailscale-login", "a" * 32)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["login"], link)
        self.assertTrue((self.tmp / "etc" / "tailscale.enabled").exists())
        self.assertIn("start tailscaled.service", self.units.read_text())
        self.assertIn("up --hostname=dede-tv --accept-dns=false --timeout=5s", self.ts_log.read_text())
        self.assertEqual(conf.read_text().splitlines()[1:], ["TS_STATE=NeedsLogin"])
        # The owner signed in on the phone.
        self.ts_status.write_text(json.dumps({"BackendState": "Running", "Self": {
            "TailscaleIPs": ["100.101.102.103", "fd7a:115c:a1e0::1"]}}))
        self.assertTrue(self.remote("tailscale-status", "b" * 32)["ok"])
        self.assertEqual(conf.read_text().splitlines()[1:],
                         ["TS_STATE=Running", "TS_ADDRESS=100.101.102.103"])
        again = self.remote("tailscale-login", "c" * 32)
        self.assertTrue(again["ok"])
        self.assertNotIn("login", again)
        self.assertTrue(self.remote("tailscale-logout", "d" * 32)["ok"])
        self.assertFalse((self.tmp / "etc" / "tailscale.enabled").exists())
        self.assertTrue(self.units.read_text().endswith("stop tailscaled.service\n"))
        self.assertEqual(conf.read_text().splitlines()[1:], ["TS_STATE=Stopped"])
        self.assertTrue(self.remote("tailscale-status", "e" * 32)["ok"])
        self.assertEqual(conf.read_text().splitlines()[1:], ["TS_STATE=Stopped"])

    def test_tailscale_without_link_or_with_bad_data_is_refused(self):
        for status in ({"BackendState": "NeedsLogin"},
                       {"BackendState": "NeedsLogin", "AuthURL": "http://login.example/x"},
                       {"BackendState": "NeedsLogin", "AuthURL": "https://x.example/a b"},
                       {"BackendState": "<b>", "AuthURL": "javascript:alert(1)"}):
            with self.subTest(status=status):
                self.ts_status.write_text(json.dumps(status))
                self.assertEqual(self.remote("tailscale-login", "f" * 32)["error"], "tailscale-unreachable")
        self.ts_status.write_text(json.dumps({"BackendState": "Running", "Self": {
            "TailscaleIPs": ["8.8.8.8", "not an ip"]}}))
        self.assertTrue(self.remote("tailscale-status", "f" * 32)["ok"])
        self.assertEqual((self.tmp / "etc" / "tailscale.conf").read_text().splitlines()[1:],
                         ["TS_STATE=Running"])
        self.assertEqual(self.remote("tailscale-login", "f" * 32, x=1)["error"], "bad-request")

    def test_sound_output_is_validated_and_written(self):
        self.assertTrue(self.remote("audio", "a" * 31 + "1", output="hdmi:PCH:0")["ok"])
        self.assertIn("AUDIO_OUTPUT=hdmi:PCH:0\n", (self.tmp / "etc" / "audio.conf").read_text())
        for bad in ("hdmi:PCH:0\nX=1", "hdmi:../x:0", "speaker", 3):
            with self.subTest(output=bad):
                self.assertEqual(self.remote("audio", "a" * 31 + "2", output=bad)["error"], "bad-request")
        self.assertIn("AUDIO_OUTPUT=hdmi:PCH:0\n", (self.tmp / "etc" / "audio.conf").read_text())

    def test_devmode_key_is_answered_once_and_gone_when_off(self):
        on = self.remote("devmode-on", "d" * 32)
        self.assertEqual(on["key"], "PRIVATE KEY\n")
        run = self.tmp / "devmode"
        self.assertEqual((run / "authorized_keys").read_text(), "ssh-ed25519 AAAAtest dede-tv-dev\n")
        self.assertEqual((run / "authorized_keys").stat().st_mode & 0o777, 0o600)
        self.assertAlmostEqual(int((run / "until").read_text()), time.time() + 8 * 3600, delta=60)
        self.assertIn("restart dede-devmode-ssh.service dede-devmode-off.timer", self.units.read_text())
        self.assertEqual(self.remote("devmode-on", "c" * 32, x=1)["error"], "bad-request")
        # Off, also by the timer: SSH stops, the key is forgotten everywhere.
        self.apply.devmode_off()
        self.assertIn("stop dede-devmode-ssh.service dede-devmode-off.timer", self.units.read_text())
        self.assertFalse((run / "authorized_keys").exists() or (run / "until").exists())
        answer = json.loads((self.state / "results" / f"{'d' * 32}.json").read_text())
        self.assertTrue(answer["ok"])
        self.assertNotIn("key", answer)
        self.assertTrue(self.remote("devmode-off", "e" * 32)["ok"])

    def test_diagnostics_report(self):
        (self.tmp / "uptime").write_text("7384.21 1234.00\n")
        (self.tmp / "os-release").write_text('PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n')
        report = self.remote("diagnostics", "9" * 32)["report"]
        self.assertEqual(report["uptime_s"], 7384)
        self.assertEqual(report["system"], "Debian GNU/Linux 13 (trixie)")
        self.assertEqual(report["units"], {"tv": "active", "guard": "inactive", "console": "inactive",
                                           "tailscale": "inactive", "wireguard": "unknown"})
        self.assertEqual(report["failed"], ["dede-tv-guard.service"])
        self.assertGreater(report["media_total_mb"], 0)
        self.assertEqual(self.remote("diagnostics", "9" * 32, x=1)["error"], "bad-request")

    def test_diagnostics_support_text_has_logs_films_and_no_secrets(self):
        (self.tmp / "version").write_text("0.1.0-test.2\n")
        (self.tmp / "kodi.log").write_text("info noise\nwarning <general>: DEDE_VIRTUAL: dedeneu -> a.mp4 @ 3.0s\n")
        media = self.apply.MEDIA_ROOT
        (self.tmp / "durations.json").write_text(json.dumps({
            f"{media}/dedeneu/Test Film.mp4|123|456": 7500, "/etc/passwd|1|1": 5, f"{media}/x.mp4|1|1": "bad"}))
        report = self.remote("diagnostics", "9" * 32)["report"]
        text = "\n".join(report["log"])
        self.assertIn("dede-kodi: started", text)
        self.assertIn("https://iptv.example/…", text)
        for secret in ("GEHEIM", "user:pw", "get.php", "\x1b"):
            self.assertNotIn(secret, text)
        self.assertIn("DEDE_VIRTUAL: dedeneu -> a.mp4", text)
        self.assertNotIn("info noise", text)
        self.assertEqual(report["films"], [{"file": "dedeneu/Test Film.mp4", "seconds": 7.5}])
        self.assertEqual(report["boot"]["version"], "0.1.0-test.2")
        self.assertIn(report["boot"]["medium"], ("cd", "image-file", "disk", "unknown"))

    def test_update_requests_start_the_update_services(self):
        for kind in ("update-check", "update-install", "measure"):
            self.assertTrue(self.remote(kind, "c" * 32)["ok"])
            self.assertTrue(self.units.read_text().endswith(f"start --no-block dede-{kind}.service\n"))
        self.assertEqual(self.remote("update-install", "c" * 32, x=1)["error"], "bad-request")

    def test_install_starts_the_installer_for_a_plain_disk_name(self):
        self.assertTrue(self.remote("install", "d" * 32, disk="sda")["ok"])
        self.assertTrue(self.units.read_text().endswith("start --no-block dede-install@sda.service\n"))
        self.assertTrue(self.remote("install", "d" * 32, disk="nvme0n1")["ok"])
        for bad in ("sda1", "../sda", "sda;reboot", "", "loop0", 7):
            with self.subTest(disk=bad):
                self.assertEqual(self.remote("install", "e" * 32, disk=bad)["error"], "bad-request")

    def test_restart_tv_and_device(self):
        self.assertTrue(self.remote("restart-tv", "a" * 32)["ok"])
        self.assertTrue(self.restarted.exists())
        self.assertFalse((self.tmp / "rebooted").exists())
        self.assertTrue(self.remote("reboot", "b" * 32)["ok"])
        self.assertTrue((self.tmp / "rebooted").exists())

    def test_symlinked_or_badly_named_requests_are_dropped(self):
        target = self.tmp / "elsewhere.json"
        target.write_text(json.dumps({"id": "c" * 32, "kind": "virtual-channels", "channels": []}))
        (self.state / "requests" / f"{'c' * 32}.json").symlink_to(target)
        (self.state / "requests" / "../escape.json".replace("../", "x")).write_text("{}")
        self.apply.main()
        self.assertEqual(json.loads((self.state / "results" / f"{'c' * 32}.json").read_text())["error"], "bad-request")
        self.assertEqual(list((self.state / "requests").iterdir()), [])
        self.assertTrue(target.exists())
        self.assertFalse(self.config.exists())


if __name__ == "__main__":
    unittest.main()
