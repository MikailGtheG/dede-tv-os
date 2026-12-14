#!/usr/bin/env python3
"""Kodi setup service while offline: own channels only (offline.py)."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADDON = ROOT / "build/config/includes.chroot/usr/share/kodi/addons/service.dede-setup"
loader = importlib.machinery.SourceFileLoader("dede_offline", str(ADDON / "offline.py"))
offline = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(offline)


class Home:
    def __init__(self):
        self.props = {}

    def setProperty(self, key, value):
        self.props[key] = value

    def clearProperty(self, key):
        self.props.pop(key, None)


class Kodi:
    """Channels 1 trt1, 2 atv (internet); 5 Dede Film, 7 Dede Neu (own)."""

    def __init__(self, playing=1):
        self.playing, self.opened, self.builtins = playing, [], []

    def rpc(self, text):
        request = json.loads(text)
        method, params = request["method"], request["params"]
        if method == "PVR.GetChannelGroups":
            result = {"channelgroups": [{"channelgroupid": 1, "label": "Alle"},
                                        {"channelgroupid": 9, "label": "Eigene Sender"}]}
        elif method == "PVR.GetChannels":
            assert params["channelgroupid"] == 9
            result = {"channels": [{"channelid": 70, "channelnumber": 7},
                                   {"channelid": 50, "channelnumber": 5}]}
        elif method == "Player.GetItem":
            result = {"item": {"type": "channel", "channelnumber": self.playing}}
        elif method == "Player.Open":
            channel = params["item"]["channelid"]
            self.opened.append(channel)
            self.playing = {50: 5, 70: 7}[channel]
            result = "OK"
        else:
            raise AssertionError(method)
        return json.dumps({"jsonrpc": "2.0", "id": 1, "result": result})


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.system(f"rm -rf '{self.tmp}'"))
        self.kodi, self.home, self.logs = Kodi(), Home(), []
        self.keymap = self.tmp / "keymaps" / "dede-offline.xml"
        self.own = offline.Offline(self.kodi.rpc, self.kodi.builtins.append, self.home,
                                   str(self.keymap), self.logs.append)

    def test_reads_the_guard_state(self):
        notice = self.tmp / "notice"
        notice.write_text("offline 1000\n")
        self.assertTrue(offline.read_offline(notice))
        notice.write_text("online 1000\n")
        self.assertFalse(offline.read_offline(notice))
        self.assertFalse(offline.read_offline(self.tmp / "missing"))

    def test_offline_keymap_and_grey_list(self):
        self.own.update(True)
        root = ET.fromstring(self.keymap.read_text())
        self.assertIsNone(root.find("FullscreenLiveTV"), "channel keys always go to keys.py")
        self.assertEqual(root.find("PVROSDChannels/keyboard/return").text, "NotifyAll(dede,select)")
        self.assertEqual(self.home.props["dede.offline"], "1")
        self.assertEqual((self.home.props["dede.own.1"], self.home.props["dede.own.2"],
                          self.home.props["dede.own.3"]), ("5", "7", ""))
        self.assertEqual(self.kodi.builtins, ["Action(reloadkeymaps)"])
        self.own.update(True)
        self.assertEqual(self.kodi.builtins, ["Action(reloadkeymaps)"], "keymaps load once")
        self.own.update(False)
        self.assertFalse(self.keymap.exists())
        self.assertNotIn("dede.offline", self.home.props)
        self.assertEqual(self.kodi.builtins, ["Action(reloadkeymaps)"] * 2)

    def test_stale_keymap_goes_at_start(self):
        self.keymap.parent.mkdir()
        self.keymap.write_text("<keymap/>")
        self.own.update(False)
        self.assertFalse(self.keymap.exists())
        self.assertEqual(self.kodi.builtins, ["Action(reloadkeymaps)"])

    def test_channel_keys_move_between_own_channels(self):
        self.own.update(True)
        self.own.step(1)       # from 1 (internet) up: 5
        self.own.step(1)       # 5 -> 7
        self.own.step(1)       # 7 -> 5 (around)
        self.own.step(-1)      # 5 -> 7
        self.assertEqual(self.kodi.opened, [50, 70, 50, 70])
        self.kodi.playing = 6
        self.own.step(-1)      # from 6 down: 5
        self.assertEqual(self.kodi.opened[-1], 50)

    def test_a_single_own_channel_stays(self):
        self.own.update(True)
        self.own.own = self.own.own[:1]
        self.kodi.playing = 5
        self.own.step(1)
        self.assertEqual(self.kodi.opened, [])

    def test_explicit_offline_retry(self):
        self.own.update(True)
        self.own.handle("select", "2")
        self.assertEqual(self.kodi.builtins[-1], "Action(Select)")
        self.own.handle("select", "7")
        self.assertEqual(self.kodi.builtins[-1], "Action(Select)")

    def test_nothing_happens_online(self):
        self.own.update(False)
        self.own.handle("select", "2")
        self.assertEqual(self.kodi.opened, [])

    def test_dead_channels_grey_but_selectable_online(self):
        self.own.update(False, [2])
        self.assertTrue(self.keymap.exists())
        self.assertEqual(self.home.props["dede.dead.1"], "2")
        self.assertNotIn("dede.offline", self.home.props)
        self.own.handle("select", "2")
        self.assertEqual(self.kodi.builtins[-1], "Action(Select)")
        self.own.handle("select", "1")
        self.assertEqual(self.kodi.builtins[-1], "Action(Select)")
        self.own.update(False, [])
        self.assertFalse(self.keymap.exists())
        self.assertEqual(self.home.props["dede.dead.1"], "")

    def test_full_list_and_local_collision(self):
        listed = [{"key": f"iptv:{n}", "number": n} for n in range(1, 2001)]
        (self.tmp / "dead.json").write_text(json.dumps({e["key"]: 1 for e in listed}))
        (self.tmp / "channels.json").write_text(json.dumps({"channels": listed}))
        self.own.update(False, offline.read_dead(str(self.tmp)))
        self.assertEqual(self.home.props["dede.dead.2000"], "2000")
        listed.append({"key": "own:film", "number": 2})
        (self.tmp / "channels.json").write_text(json.dumps({"channels": listed}))
        self.own.update(False, offline.read_dead(str(self.tmp)))
        self.assertNotIn(2, self.own.dead)
        self.assertEqual(self.home.props["dede.dead.2000"], "")
        self.assertEqual(self.home.props["dede.dead.21"], "22")

    def test_dead_numbers_from_the_guard_and_the_line_up(self):
        (self.tmp / "dead.json").write_text(json.dumps({"iptv:atv": 1, "iptv:gone": 2}))
        (self.tmp / "channels.json").write_text(json.dumps({"channels": [
            {"key": "iptv:trt1", "number": 1}, {"key": "iptv:atv", "number": 2},
            {"key": "iptv:gone", "number": None}]}))
        self.assertEqual(offline.read_dead(str(self.tmp)), [2])
        self.assertEqual(offline.read_dead(str(self.tmp / "missing")), [])


if __name__ == "__main__":
    unittest.main()
