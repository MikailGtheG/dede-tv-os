#!/usr/bin/env python3
"""Channel line-up: order, blocked channels, playlists and the console list."""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "build/config/includes.chroot/usr/local/lib/dede-tv"
APPLY = ROOT / "build/config/includes.chroot/usr/local/libexec/dede-lineup-apply"
PROVISION = ROOT / "build/config/includes.chroot/usr/local/libexec/dede-iptv-provision"
sys.path.insert(0, str(LIB))
import dede_lineup  # noqa: E402

IPTV = """#EXTM3U x-tvg-url="https://epg.example/g.xml"
#EXTINF:-1 tvg-id="trt1.tr" tvg-chno="1" group-title="Ulusal",TRT 1
https://tv.example/trt1/index.m3u8
#EXTINF:-1 tvg-id="kanal7.tr" tvg-chno="2",Kanal 7
#KODIPROP:inputstream=inputstream.adaptive
https://tv.example/k7/index.m3u8
#EXTINF:-1 tvg-id="" tvg-name="CNN Türk",CNN Türk
https://tv.example/cnn/index.m3u8
"""
OWN = """#EXTM3U
#EXTINF:-1 tvg-id="virtual-1" tvg-chno="8" tvg-name="Kara Murat TV" group-title="Eigene Sender" realtime="false",Kara Murat TV
plugin://plugin.video.dede-virtual/?channel=Kara%20Murat%20TV
#EXTINF:-1 tvg-id="virtual-2" tvg-chno="9" tvg-name="Kemal Sunal TV" group-title="Eigene Sender" realtime="false",Kemal Sunal TV
plugin://plugin.video.dede-virtual/?channel=Kemal%20Sunal%20TV
"""


def numbers(entries):
    return [(e["key"], e["number"]) for e in entries]


class ParseTests(unittest.TestCase):
    def test_keys_names_numbers_and_extra_lines(self):
        header, entries = dede_lineup.parse_m3u(IPTV)
        self.assertEqual(header, ['#EXTM3U x-tvg-url="https://epg.example/g.xml"'])
        self.assertEqual(numbers(entries), [("iptv:trt1.tr", 1), ("iptv:kanal7.tr", 2),
                                            ("iptv:CNN Türk", None)])
        self.assertEqual(entries[1]["extra"], ["#KODIPROP:inputstream=inputstream.adaptive"])
        self.assertEqual(entries[2]["name"], "CNN Türk")

    def test_comma_inside_quotes_is_not_the_name(self):
        _, entries = dede_lineup.parse_m3u('#EXTINF:-1 group-title="A, B",Sender\nhttp://x/1\n')
        self.assertEqual(entries[0]["name"], "Sender")

    def test_same_id_twice_gets_distinct_keys(self):
        _, entries = dede_lineup.parse_m3u('#EXTINF:-1 tvg-id="a",X\nhttp://x/1\n'
                                           '#EXTINF:-1 tvg-id="a",Y\nhttp://x/2\n')
        self.assertEqual([e["key"] for e in entries], ["iptv:a", "iptv:a#2"])

    def test_number_set_or_added(self):
        self.assertEqual(dede_lineup.with_number('#EXTINF:-1 tvg-chno="4",A', 7), '#EXTINF:-1 tvg-chno="7",A')
        self.assertEqual(dede_lineup.with_number("#EXTINF:-1,A", 3), '#EXTINF:-1 tvg-chno="3",A')
        self.assertEqual(dede_lineup.with_number('#EXTINF:-1 tvg-id="x",A', 3),
                         '#EXTINF:-1 tvg-chno="3" tvg-id="x",A')


class AssignTests(unittest.TestCase):
    def lists(self):
        return dede_lineup.parse_m3u(IPTV)[1], dede_lineup.parse_m3u(OWN, "own")[1]

    def test_without_lineup_numbers_stay(self):
        iptv, own = self.lists()
        self.assertEqual(numbers(dede_lineup.assign(iptv, own, None)),
                         [("iptv:trt1.tr", 1), ("iptv:kanal7.tr", 2), ("own:Kara Murat TV", 8),
                          ("own:Kemal Sunal TV", 9), ("iptv:CNN Türk", None)])

    def test_order_numbers_visible_channels_from_one(self):
        iptv, own = self.lists()
        lineup = {"order": ["own:Kemal Sunal TV", "iptv:kanal7.tr", "iptv:trt1.tr", "own:Kara Murat TV"],
                  "blocked": {"iptv:kanal7.tr"}}
        self.assertEqual(numbers(dede_lineup.assign(iptv, own, lineup)),
                         [("own:Kemal Sunal TV", 1), ("iptv:kanal7.tr", None), ("iptv:trt1.tr", 2),
                          ("own:Kara Murat TV", 3), ("iptv:CNN Türk", 4)])

    def test_unknown_keys_in_lineup_are_ignored(self):
        iptv, own = self.lists()
        lineup = {"order": ["iptv:gone", "iptv:trt1.tr", "iptv:trt1.tr"], "blocked": set()}
        self.assertEqual([n for _, n in numbers(dede_lineup.assign(iptv, own, lineup))], [1, 2, 3, 4, 5])


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name, "home")
        self.data = self.home / ".local/share/dede-tv"
        self.data.mkdir(parents=True)
        self.instances = self.home / ".kodi/userdata/addon_data/pvr.iptvsimple"
        self.instances.mkdir(parents=True)
        self.shared = Path(self.tmp.name, "lineup")
        self.shared.mkdir()
        self.lineup = Path(self.tmp.name, "lineup.json")

    def run_apply(self):
        env = dict(os.environ, HOME=str(self.home), DEDE_TV_LIB=str(LIB),
                   DEDE_LINEUP=str(self.lineup), DEDE_LINEUP_DIR=str(self.shared))
        return subprocess.run([sys.executable, str(APPLY)], env=env, capture_output=True, text=True)

    def setup_local(self):
        (self.data / "iptv-source.m3u").write_text(IPTV)
        (self.data / "virtual.m3u").write_text(OWN)
        (self.instances / "instance-settings-1.xml").write_text(
            f'<setting id="m3uPath">{self.data / "iptv.m3u"}</setting>')
        (self.instances / "instance-settings-2.xml").write_text(
            f'<setting id="m3uPath">{self.data / "virtual.m3u"}</setting>')

    def test_playlists_follow_order_and_leave_blocked_out(self):
        self.setup_local()
        self.lineup.write_text(json.dumps({"order": ["own:Kara Murat TV", "iptv:trt1.tr"],
                                           "blocked": ["iptv:kanal7.tr"]}))
        result = self.run_apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        _, iptv = dede_lineup.parse_m3u((self.data / "iptv.m3u").read_text())
        _, own = dede_lineup.parse_m3u((self.data / "virtual.m3u").read_text(), "own")
        self.assertEqual(numbers(iptv), [("iptv:trt1.tr", 2), ("iptv:CNN Türk", 4)])
        self.assertEqual(numbers(own), [("own:Kara Murat TV", 1), ("own:Kemal Sunal TV", 3)])
        self.assertIn("#KODIPROP", (self.data / "iptv-source.m3u").read_text())
        self.assertEqual(oct((self.data / "iptv.m3u").stat().st_mode & 0o777), "0o600")
        listed = json.loads((self.shared / "channels.json").read_text())["channels"]
        self.assertEqual([(c["name"], c["number"]) for c in listed],
                         [("Kara Murat TV", 1), ("TRT 1", 2), ("Kanal 7", None), ("Kemal Sunal TV", 3),
                          ("CNN Türk", 4)])
        self.assertNotIn("tv.example", (self.shared / "channels.json").read_text())

    def test_applying_twice_gives_the_same_playlists(self):
        self.setup_local()
        self.lineup.write_text(json.dumps({"order": ["iptv:kanal7.tr"], "blocked": []}))
        self.run_apply()
        first = (self.data / "virtual.m3u").read_text()
        self.run_apply()
        self.assertEqual((self.data / "virtual.m3u").read_text(), first)

    def test_remote_playlist_keeps_provider_numbers(self):
        self.setup_local()
        (self.instances / "instance-settings-1.xml").write_text('<setting id="m3uUrl">x</setting>')
        self.lineup.write_text(json.dumps({"order": ["own:Kemal Sunal TV"], "blocked": []}))
        self.run_apply()
        _, own = dede_lineup.parse_m3u((self.data / "virtual.m3u").read_text(), "own")
        self.assertEqual([e["number"] for e in own], [8, 9])
        self.assertFalse((self.data / "iptv.m3u").exists())


class ProvisionFetchTests(unittest.TestCase):
    def setUp(self):
        loader = importlib.machinery.SourceFileLoader("dede_iptv_provision", str(PROVISION))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.module = importlib.util.module_from_spec(spec)
        loader.exec_module(self.module)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        data = Path(self.tmp.name, "data")
        self.module.DATA = data
        self.module.SOURCE_COPY = data / "iptv-source.m3u"
        self.module.SOURCE_ID = data / "iptv-source.id"
        self.module.PLAYLIST = data / "iptv.m3u"

    def serve(self, body):
        import http.server
        import threading
        agents = self.agents = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                agents.append(self.headers.get("User-Agent", ""))
                if agents[-1].startswith("Python-urllib"):
                    self.send_response(403)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/list.m3u"

    def test_fetched_copy_makes_kodi_read_the_file(self):
        url = self.serve(IPTV.encode())
        self.assertTrue(self.module.fetch_copy(url))
        self.assertEqual(self.module.SOURCE_COPY.read_text(), IPTV)
        rendered = self.module.render({"M3U_URL": url}, local=True)
        self.assertIn(f'<setting id="m3uPath">{self.module.PLAYLIST}</setting>', rendered)
        self.assertNotIn(url, rendered)

    def test_last_copy_used_when_offline_but_only_for_the_same_source(self):
        url = self.serve(IPTV.encode())
        self.module.fetch_copy(url)
        dead = "http://127.0.0.1:9/list.m3u"
        self.assertFalse(self.module.fetch_copy(dead, timeout=2))
        self.module.SOURCE_ID.write_text(self.module.source_id(dead) + "\n")
        self.assertTrue(self.module.fetch_copy(dead, timeout=2))

    def test_large_playlist_with_kodi_user_agent(self):
        # Providers may refuse Python's user agent; lists of many channels
        # are larger than a few MB.
        big = IPTV + "".join(f"#EXTINF:-1,Extra {n}\nhttp://tv.example/x{n}.m3u8\n" for n in range(120_000))
        url = self.serve(big.encode())
        self.assertTrue(self.module.fetch_copy(url))
        self.assertGreater(self.module.SOURCE_COPY.stat().st_size, 4 * 1024 * 1024)
        self.assertTrue(self.agents[0].startswith("Kodi/"))

    def test_no_playlist_is_not_kept(self):
        url = self.serve(b"<html>login</html>")
        self.assertFalse(self.module.fetch_copy(url))
        self.assertFalse(self.module.SOURCE_COPY.exists())


if __name__ == "__main__":
    unittest.main()
