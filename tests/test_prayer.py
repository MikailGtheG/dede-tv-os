"""dede-prayer: Diyanet times and place lists from ezanvakti.emushaf.net."""
import http.server
import importlib.machinery
import importlib.util
import json
import tempfile
import threading
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "build/config/includes.chroot/usr/local/libexec/dede-prayer"
loader = importlib.machinery.SourceFileLoader("dede_prayer", str(SCRIPT))
prayer = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(prayer)

DAY = {"HicriTarihUzun": "1 Recep 1448", "MiladiTarihKisa": "10.12.2026", "Aksam": "16:31",
       "Gunes": "08:20", "Ikindi": "14:12", "Imsak": "06:24", "Ogle": "12:31", "Yatsi": "18:14"}
ANSWERS = {
    "/vakitler/11007": [DAY, {**DAY, "MiladiTarihKisa": "11.12.2026", "Ogle": "25:00"}, "x"],
    "/ulkeler": [{"UlkeAdi": "TÜRKİYE", "UlkeID": "2"}, {"UlkeAdi": "ALMANYA", "UlkeID": "13"},
                 {"UlkeAdi": "<b>", "UlkeID": "../1"}],
    "/sehirler/13": [{"SehirAdi": "NORDRHEIN-WESTFALEN", "SehirID": "859"}],
}


class Api(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ANSWERS:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(ANSWERS[self.path]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class PrayerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Api)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        prayer.API = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_times_keep_only_complete_days(self):
        prayer.fetch_times("11007", root=self.root)
        stored = json.loads((self.root / "times.json").read_text())
        self.assertEqual(stored["place_id"], "11007")
        self.assertEqual(list(stored["days"]), ["2026-12-10"])
        self.assertEqual(stored["days"]["2026-12-10"]["ikindi"], "14:12")
        self.assertFalse(prayer.due("11007", root=self.root))
        self.assertTrue(prayer.due("11008", root=self.root))

    def test_failed_fetch_keeps_the_stored_times(self):
        prayer.fetch_times("11007", root=self.root)
        with self.assertRaises(OSError):
            prayer.fetch_times("99", root=self.root)
        self.assertEqual(json.loads((self.root / "times.json").read_text())["place_id"], "11007")

    def test_place_lists_on_request(self):
        places = self.root / "places"
        places.mkdir()
        for name in ("want-ulkeler", "want-sehirler-13", "want-ilceler-1", "want-../x"):
            (places / name.replace("/", "_")).touch()
        prayer.answer_wanted(root=self.root)
        self.assertEqual(json.loads((places / "ulkeler.json").read_text()),
                         [{"id": "13", "name": "ALMANYA"}, {"id": "2", "name": "TÜRKİYE"}])
        self.assertEqual(json.loads((places / "sehirler-13.json").read_text())[0]["id"], "859")
        self.assertEqual(json.loads((places / "ilceler-1.json").read_text()), {"error": True})
        self.assertEqual(sorted(p.name for p in places.glob("want-*")), [])

    def test_place_id_from_config(self):
        config = self.root / "prayer.json"
        config.write_text('{"place_id": "11007"}')
        self.assertEqual(prayer.place_id(config), "11007")
        config.write_text('{"place_id": "1; rm"}')
        self.assertEqual(prayer.place_id(config), "")


if __name__ == "__main__":
    unittest.main()
