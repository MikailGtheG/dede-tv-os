"""Clock line and Ezan of the Kodi service (service.dede-setup/prayer.py)."""
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

ADDON = Path(__file__).resolve().parents[1] / "build/config/includes.chroot/usr/share/kodi/addons/service.dede-setup"
sys.path.insert(0, str(ADDON))
import prayer  # noqa: E402

DAY = {"imsak": "06:24", "gunes": "08:20", "ogle": "12:31", "ikindi": "14:12", "aksam": "16:31", "yatsi": "18:14"}
DAYS = {"2026-12-12": DAY, "2026-12-13": DAY, "2026-12-14": DAY}


class Home:
    def __init__(self):
        self.props = {}

    def setProperty(self, key, value):
        self.props[key] = value

    def clearProperty(self, key):
        self.props.pop(key, None)


class Kodi:
    """Active players and the calls made."""

    def __init__(self, video=None):
        self.video, self.audio, self.calls = video, False, []

    def __call__(self, method, params):
        self.calls.append((method, params))
        if method == "Player.GetActivePlayers":
            return ([{"type": "video", "playerid": 1}] if self.video else []) \
                + ([{"type": "audio", "playerid": 0}] if self.audio else [])
        if method == "Player.GetItem":
            return {"item": self.video}
        if method == "Player.Stop":
            if params["playerid"] == 1:
                self.video = None
            else:
                self.audio = False
        if method == "Player.Open":
            if "file" in params["item"] and params["item"]["file"].endswith(".mp3"):
                self.audio = True
            else:
                self.video = {"type": "channel", "id": params["item"].get("channelid")}
        return "OK"


class ClockTests(unittest.TestCase):
    def test_only_the_current_vakit(self):
        at = dt.datetime(2026, 12, 13, 15, 0)
        self.assertEqual(prayer.clock_line(at, DAYS, "tr"), ("15:00", "Pazar, 13 Aralık", "İkindi vakti"))
        self.assertEqual(prayer.clock_line(at, DAYS, "de")[1:], ("Sonntag, 13. Dezember", "İkindi-Zeit"))
        # After midnight it is still Yatsı (from the day before).
        self.assertEqual(prayer.clock_line(dt.datetime(2026, 12, 13, 2, 5), DAYS, "tr")[2], "Yatsı vakti")
        self.assertEqual(prayer.clock_line(dt.datetime(2026, 12, 13, 23, 0), DAYS, "en")[2], "Yatsı time")
        self.assertEqual(prayer.clock_line(dt.datetime(2026, 12, 13, 7, 0), DAYS, "tr")[2], "İmsak vakti")

    def test_without_times_only_the_part_of_the_day(self):
        self.assertEqual(prayer.clock_line(dt.datetime(2026, 12, 13, 15, 0), {}, "de")[2], "Nachmittag")
        self.assertEqual(prayer.clock_line(dt.datetime(2026, 12, 13, 23, 30), {}, "tr")[2], "Gece")
        self.assertEqual(prayer.clock_line(dt.datetime(2026, 12, 13, 9, 0), {}, "xx")[1], "Sunday, 13 December")

    def test_ezan_due_once_within_its_window(self):
        done, on = set(), {"ikindi", "aksam"}
        self.assertIsNone(prayer.due(dt.datetime(2026, 12, 13, 14, 11), DAYS, on, done))
        self.assertEqual(prayer.due(dt.datetime(2026, 12, 13, 14, 12, 30), DAYS, on, done), "ikindi")
        done.add((dt.date(2026, 12, 13), "ikindi"))
        self.assertIsNone(prayer.due(dt.datetime(2026, 12, 13, 14, 12, 40), DAYS, on, done))
        self.assertIsNone(prayer.due(dt.datetime(2026, 12, 13, 12, 31, 10), DAYS, on, done))  # Öğle off
        self.assertIsNone(prayer.due(dt.datetime(2026, 12, 13, 16, 33), DAYS, on, done))     # too late

    def test_times_only_for_the_configured_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            times, config = Path(tmp, "times.json"), Path(tmp, "prayer.json")
            times.write_text(json.dumps({"place_id": "11007", "days": DAYS}))
            config.write_text(json.dumps({"place_id": "11007", "ezan": {"ogle": True, "aksam": False, "x": True}}))
            self.assertEqual(prayer.load(times, config), (DAYS, {"ogle"}))
            config.write_text(json.dumps({"place_id": "11008", "ezan": {"ogle": True}}))
            self.assertEqual(prayer.load(times, config), ({}, set()))


class PrayerTickTests(unittest.TestCase):
    def test_due_prayer_and_test_show_their_vakit(self):
        from unittest import mock
        at = [dt.datetime(2026, 12, 13, 14, 12, 20)]
        home = Home()
        p = prayer.Prayer(lambda m, params: None, home, lambda text: None, lambda: "tr", now=lambda: at[0])
        p.days, p.switched_on, p.loaded_at = DAYS, {"ikindi"}, 1e12
        with mock.patch.object(p.ezan, "start") as start, \
                mock.patch.object(prayer, "test_requested", side_effect=[None, 5.0]):
            p.tick(mono=1e12)
            start.assert_called_once_with("İkindi", "ikindi", "14:12")
            at[0] = dt.datetime(2026, 12, 13, 21, 0)
            p.tick(mono=1e12)
            self.assertEqual(start.call_args.args, ("Yatsı", "yatsi", "18:14"))
        self.assertEqual(home.props["dede.clock.vakit"], "Yatsı vakti")


class EzanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name, "ezan.mp3")
        self.file.write_bytes(b"ID3")
        self.now = [0.0]
        self.home = Home()

    def ezan(self, kodi):
        return prayer.Ezan(kodi, self.home, lambda text: None, clock=lambda: self.now[0])

    def test_channel_stops_ezan_plays_channel_comes_back(self):
        kodi = Kodi(video={"type": "channel", "id": 7})
        ezan = self.ezan(kodi)
        self.assertTrue(ezan.start("İkindi", "ikindi", "14:12", path=str(self.file)))
        self.assertEqual((self.home.props["dede.ezan"], self.home.props["dede.ezan.key"],
                          self.home.props["dede.ezan.time"]), ("İkindi", "ikindi", "14:12"))
        self.assertIn(("Player.Stop", {"playerid": 1}), kodi.calls)
        self.assertIn(("Player.Open", {"item": {"file": str(self.file)}}), kodi.calls)
        self.now[0] = 60
        ezan.tick()
        self.assertTrue(ezan.active())
        kodi.audio = False                       # the Ezan ended
        ezan.tick()
        self.assertFalse(ezan.active())
        for name in ("dede.ezan", "dede.ezan.key", "dede.ezan.time"):
            self.assertNotIn(name, self.home.props)
        self.assertEqual(kodi.calls[-1], ("Player.Open", {"item": {"channelid": 7}}))

    def test_viewer_choosing_a_channel_ends_the_ezan(self):
        kodi = Kodi(video={"type": "channel", "id": 7})
        ezan = self.ezan(kodi)
        ezan.start("Akşam", path=str(self.file))
        kodi.video = {"type": "channel", "id": 3}
        ezan.tick()
        self.assertFalse(ezan.active())
        self.assertNotIn(("Player.Open", {"item": {"channelid": 7}}), kodi.calls)

    def test_no_file_no_ezan(self):
        kodi = Kodi(video={"type": "channel", "id": 7})
        self.assertFalse(self.ezan(kodi).start("Öğle", path=str(self.file) + ".missing"))
        self.assertEqual(kodi.calls, [])

    def test_own_channel_comes_back_by_file(self):
        kodi = Kodi(video={"type": "unknown", "file": "plugin://plugin.video.dede-virtual/?ch=5"})
        ezan = self.ezan(kodi)
        ezan.start("Yatsı", path=str(self.file))
        kodi.audio = False
        self.now[0] = 10
        ezan.tick()
        self.assertEqual(kodi.calls[-1], ("Player.Open", {"item": {"file": "plugin://plugin.video.dede-virtual/?ch=5"}}))


if __name__ == "__main__":
    unittest.main()
