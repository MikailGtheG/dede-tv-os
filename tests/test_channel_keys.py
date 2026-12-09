#!/usr/bin/env python3
"""Kodi setup service: channel keys (keys.py), also while nothing plays."""
import importlib.machinery
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADDON = ROOT / "build/config/includes.chroot/usr/share/kodi/addons/service.dede-setup"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_offline_channels import Home, Kodi, offline  # noqa: E402

loader = importlib.machinery.SourceFileLoader("dede_keys", str(ADDON / "keys.py"))
keys = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(keys)
keys.DIGIT_WAIT_S = 0.05


class AllChannels(Kodi):
    """Kodi fake plus the whole line-up: 1 trt1 (10), 2 atv (20), 5 own (50), 7 own (70)."""

    def rpc(self, text):
        request = json.loads(text)
        if request["method"] == "PVR.GetChannels" and request["params"]["channelgroupid"] == "alltv":
            return json.dumps({"result": {"channels": [
                {"channelid": 70, "channelnumber": 7}, {"channelid": 10, "channelnumber": 1},
                {"channelid": 50, "channelnumber": 5}, {"channelid": 20, "channelnumber": 2}]}})
        if request["method"] == "Player.Open":
            self.opened.append(request["params"]["item"]["channelid"])
            return json.dumps({"result": "OK"})
        return super().rpc(text)


class KeysTests(unittest.TestCase):
    def setUp(self):
        self.kodi, self.logs, self.is_playing = AllChannels(), [], True
        tmp = tempfile.mkdtemp()
        self.own = offline.Offline(self.kodi.rpc, self.kodi.builtins.append, Home(),
                                   f"{tmp}/keymaps/dede-offline.xml", self.logs.append)
        self.keys = keys.Keys(self.own, self.kodi.rpc, self.kodi.builtins.append,
                              lambda: self.is_playing, self.logs.append)

    def wait_digits(self):
        timer = self.keys.timer
        if timer is not None:
            timer.join(2)

    def test_while_playing_kodi_switches(self):
        self.keys.handle("channel-next")
        self.keys.handle("channel-previous")
        self.keys.handle("digit-3")
        self.assertEqual(self.kodi.builtins, ["Action(ChannelUp)", "Action(ChannelDown)", "Action(Number3)"])
        self.assertEqual(self.kodi.opened, [])

    def test_while_a_channel_opens_the_keys_still_switch(self):
        self.is_playing = False
        self.keys.on_play(json.dumps({"item": {"id": 20, "type": "channel"}, "player": {"playerid": 1}}))
        self.keys.handle("channel-next")       # 2 -> 5
        self.keys.handle("channel-previous")   # 5 -> 2
        self.assertEqual(self.kodi.opened, [50, 20])
        self.keys.handle("digit-0")
        self.keys.handle("digit-7")
        self.wait_digits()
        self.assertEqual(self.kodi.opened[-1], 70)
        self.keys.handle("digit-9")
        self.wait_digits()
        self.assertEqual(self.kodi.opened[-1], 70, "no channel 9")
        self.assertIn("DEDE_KEYS: no channel 9", self.logs)
        self.assertEqual(self.kodi.builtins, [])

    def test_offline_only_own_channels(self):
        self.own.update(True)
        self.kodi.playing = 1
        self.keys.handle("channel-next")       # 1 -> 5
        self.keys.handle("digit-2")            # internet channel: nothing
        self.wait_digits()
        self.keys.handle("digit-7")
        self.wait_digits()
        self.assertEqual(self.kodi.opened, [50, 70])
        self.keys.handle("select", "2")
        self.assertEqual(self.kodi.builtins, ["Action(reloadkeymaps)"])

    def test_bad_messages_do_nothing(self):
        for message in ("digit-", "digit-12", "digit-x", "reboot", ""):
            self.keys.handle(message)
        self.keys.on_play("not json")
        self.assertEqual((self.kodi.opened, self.kodi.builtins), ([], []))


if __name__ == "__main__":
    unittest.main()
