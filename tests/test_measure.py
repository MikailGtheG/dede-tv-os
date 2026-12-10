#!/usr/bin/env python3
"""dede-measure: channel start report for the console."""
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "build/config/includes.chroot/usr/local/libexec/dede-measure"


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class MeasureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.system(f"rm -rf '{self.tmp}'"))
        web = self.tmp / "web"
        web.mkdir()
        (web / "seg1.ts").write_bytes(os.urandom(300_000))
        (web / "master.m3u8").write_text(
            "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\nlow.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=6000000\nhigh.m3u8\n")
        (web / "high.m3u8").write_text("#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nseg1.ts\n")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(web)))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        base = f"http://user:GEHEIM@127.0.0.1:{self.server.server_port}"
        (web / "list.m3u").write_text(
            f"#EXTM3U\n#EXTINF:-1,TRT 1\n{base}/master.m3u8?token=GEHEIM\n"
            f"#EXTINF:-1,Direkt\n{base}/seg1.ts\n")
        self.conf = self.tmp / "iptv.conf"
        self.conf.write_text(f"M3U_URL=http://127.0.0.1:{self.server.server_port}/list.m3u\n")
        (self.tmp / "version").write_text("1.0.4\n")

    def run_tool(self):
        env = dict(os.environ, DEDE_IPTV_CONFIG=str(self.conf),
                   DEDE_MEASURE_REPORT=str(self.tmp / "report.txt"),
                   DEDE_VERSION_FILE=str(self.tmp / "version"))
        subprocess.run([sys.executable, str(TOOL)], env=env, check=True, timeout=120)
        return (self.tmp / "report.txt").read_text()

    def test_report_without_credentials(self):
        report = self.run_tool()
        self.assertIn("Dede TV 1.0.4", report)
        self.assertIn("Adressen enden auf: m3u8 (1), ts (1)", report)
        self.assertIn("== TRT 1  (Server 127.0.0.1)", report)
        self.assertIn("HLS mit 2 Qualitaeten: 2.0, 6.0 Mbit/s", report)
        self.assertIn("ein Segment (6 s Video): 0.3 MB", report)
        self.assertIn("Fertig", report)
        self.assertNotIn("GEHEIM", report)
        self.assertNotIn("user", report)
        self.assertEqual(oct((self.tmp / "report.txt").stat().st_mode & 0o777), "0o644")

    def test_unreadable_list_still_gives_a_report(self):
        self.conf.write_text("M3U_URL=http://127.0.0.1:9/none.m3u\n")
        report = self.run_tool()
        self.assertIn("Senderliste nicht lesbar", report)
        self.assertIn("Fertig", report)


if __name__ == "__main__":
    unittest.main()
