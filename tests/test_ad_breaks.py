#!/usr/bin/env python3
"""service.dede-setup: the channel is opened again where a film part ends."""
import json
import sys
import unittest
from pathlib import Path

ADDON = Path(__file__).resolve().parents[1] / "build/config/includes.chroot/usr/share/kodi/addons/service.dede-setup"
sys.path.insert(0, str(ADDON))
import adbreak  # noqa: E402


class Home:
    def __init__(self):
        self.props = {}

    def getProperty(self, key):
        return self.props.get(key, "")

    def setProperty(self, key, value):
        self.props[key] = value

    def clearProperty(self, key):
        self.props.pop(key, None)


class BreakTests(unittest.TestCase):
    def setUp(self):
        self.home, self.calls, self.now, self.file = Home(), [], [1000], "/m/film/a.mkv"
        self.item = {"type": "channel", "id": 9}
        self.players = [[{"playerid": 1}], []]

        def rpc(text):
            request = json.loads(text)
            self.calls.append((request["method"], request["params"]))
            if request["method"] == "Player.GetActivePlayers":
                return json.dumps({"result": self.players.pop(0) if self.players else []})
            return json.dumps({"result": {"item": self.item} if request["method"] == "Player.GetItem" else "OK"})
        self.breaks = adbreak.Breaks(rpc, self.home, lambda: self.file, lambda text: None,
                                     now_ms=lambda: self.now[0], sleep=lambda s: None)
        self.home.setProperty("dede.virtual.file", "/m/film/a.mkv")
        self.home.setProperty("dede.virtual.cut", "5000")

    def opened(self):
        return [p for m, p in self.calls if m == "Player.Open"]

    def test_channel_opens_again_at_the_cut(self):
        self.breaks.tick()
        self.assertEqual(self.opened(), [])
        self.now[0] = 5000
        self.breaks.tick()
        self.assertEqual(self.opened(), [{"item": {"channelid": 9}}])
        # Kodi ignores opening the channel that plays: stopped first.
        methods = [m for m, _ in self.calls]
        self.assertLess(methods.index("Player.Stop"), methods.index("Player.Open"))
        self.assertEqual(methods.count("Player.GetActivePlayers"), 2)
        self.assertEqual(self.home.props, {})
        self.breaks.tick()
        self.assertEqual(len(self.opened()), 1)

    def test_nothing_happens_when_something_else_plays(self):
        self.now[0] = 6000
        self.file = "pvr://stream"
        self.breaks.tick()
        self.assertEqual(self.opened(), [])
        self.assertEqual(self.home.props, {})

    def test_broken_property_is_dropped(self):
        self.home.setProperty("dede.virtual.cut", "soon")
        self.breaks.tick()
        self.assertEqual((self.opened(), self.home.props), ([], {}))


if __name__ == "__main__":
    unittest.main()
