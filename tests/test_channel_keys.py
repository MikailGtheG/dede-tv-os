#!/usr/bin/env python3
"""Kodi setup service: channel keys (keys.py), also while nothing plays."""
import importlib.machinery
import importlib.util
import json
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADDON = ROOT / "build/config/includes.chroot/usr/share/kodi/addons/service.dede-setup"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_offline_channels import Home, Kodi, offline  # noqa: E402

loader = importlib.machinery.SourceFileLoader("dede_keys", str(ADDON / "keys.py"))
keys = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(keys)


class AllChannels(Kodi):
    """Kodi fake plus the whole line-up: 1 trt1 (10), 2 atv (20), 5 own (50), 7 own (70)."""
    player, picture, stopped = True, True, 0

    def rpc(self, text):
        request = json.loads(text)
        if request["method"] == "PVR.GetChannels" and request["params"]["channelgroupid"] == "alltv":
            return json.dumps({"result": {"channels": [
                {"channelid": 70, "channelnumber": 7}, {"channelid": 10, "channelnumber": 1},
                {"channelid": 50, "channelnumber": 5}, {"channelid": 20, "channelnumber": 2}]}})
        if request["method"] == "Player.GetItem" and "properties" not in request["params"]:
            return json.dumps({"result": {"item": {"type": "channel", "id": getattr(self, "rpc_item_id", 0)}}})
        if request["method"] == "Player.GetActivePlayers":
            return json.dumps({"result": [{"playerid": 1, "type": "video"}] if self.player else []})
        if request["method"] == "XBMC.GetInfoBooleans":
            return json.dumps({"result": {"Player.HasVideo": self.picture}})
        if request["method"] == "Player.Stop":
            self.stopped += 1
            self.player = False
            return json.dumps({"result": "OK"})
        if request["method"] == "Player.Open":
            self.opened.append(request["params"]["item"]["channelid"])
            self.player = True
            return json.dumps({"result": "OK"})
        return super().rpc(text)


class KeysTests(unittest.TestCase):
    def setUp(self):
        self.kodi, self.logs, self.home = AllChannels(), [], Home()
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(keys, "REQUEST", Path(tmp) / "channel-request"))
        self.own = offline.Offline(self.kodi.rpc, self.kodi.builtins.append, self.home,
                                   f"{tmp}/keymaps/dede-offline.xml", self.logs.append)
        self.keys = keys.Keys(self.own, self.kodi.rpc, self.home, self.logs.append)

    def wait_digits(self):
        self.keys.tick(time.monotonic() + keys.DIGIT_WAIT_S)

    def test_choice_is_visible_before_open(self):
        rpc = self.keys.rpc

        def observe(text):
            if json.loads(text)["method"] == "Player.Open":
                stamp, channel = keys.REQUEST.read_text().split()
                self.assertEqual(int(channel), 10)
                self.assertLessEqual(float(stamp), time.monotonic())
            return rpc(text)

        self.keys.rpc = observe
        self.keys.handle("digit-0")
        self.keys.handle("digit-1")
        self.wait_digits()
        self.assertEqual(self.kodi.opened, [10])

    def test_channel_keys_switch_at_once(self):
        self.keys.on_play(json.dumps({"item": {"id": 20, "type": "channel"}, "player": {"playerid": 1}}))
        self.keys.handle("channel-next")       # 2 -> 5
        self.keys.handle("channel-previous")   # 5 -> 2
        self.keys.handle("channel-previous")   # 2 -> 1
        self.keys.handle("channel-previous")   # 1 -> 7 (around)
        self.assertEqual(self.kodi.opened, [50, 20, 10, 70])
        self.assertEqual(self.kodi.builtins, [])

    def test_a_channel_still_opening_is_stopped_first(self):
        self.keys.on_play(json.dumps({"item": {"id": 20, "type": "channel"}}))
        self.keys.handle("channel-next")        # 2 still opening: stop, then 5
        self.assertEqual((self.kodi.stopped, self.kodi.opened), (1, [50]))
        self.keys.on_av_start()
        self.keys.handle("channel-next")        # 5 plays: straight to 7
        self.assertEqual((self.kodi.stopped, self.kodi.opened), (1, [50, 70]))
        self.keys.handle("channel-next")        # 7 has not started yet
        self.assertEqual((self.kodi.stopped, self.kodi.opened), (2, [50, 70, 10]))

    def test_current_channel_from_kodi_when_unknown(self):
        self.kodi.playing = 2
        self.kodi.rpc_item_id = 20
        self.keys.handle("channel-next")
        self.assertEqual(self.kodi.opened, [50])

    def test_digits_show_and_switch(self):
        self.keys.handle("digit-0")
        self.assertEqual(self.home.props["dede.number"], "0")
        self.keys.handle("digit-7")
        self.assertEqual(self.home.props["dede.number"], "07")
        self.keys.tick(time.monotonic())
        self.assertEqual(self.kodi.opened, [], "waits for more digits")
        self.wait_digits()
        self.assertNotIn("dede.number", self.home.props)
        self.assertEqual(self.kodi.opened, [70])
        self.keys.handle("digit-9")
        self.wait_digits()
        self.assertEqual(self.kodi.opened, [70], "no channel 9")
        self.assertIn("DEDE_KEYS: no channel 9", self.logs)

    def test_offline_only_own_channels(self):
        self.own.update(True)
        self.keys.on_play(json.dumps({"item": {"id": 10, "type": "channel"}}))
        self.keys.handle("channel-next")       # 1 -> 5 (own only)
        self.keys.handle("digit-2")            # internet channel: nothing
        self.wait_digits()
        self.keys.handle("digit-7")
        self.wait_digits()
        self.assertEqual(self.kodi.opened, [50, 70])
        self.keys.handle("select", "2")
        self.assertEqual(self.kodi.builtins, ["Action(reloadkeymaps)"])

    def test_dead_channels_are_skipped(self):
        self.own.update(False, [2, 5])
        self.keys.on_play(json.dumps({"item": {"id": 10, "type": "channel"}}))
        self.keys.handle("channel-next")       # 1 -> 7 (2 and 5 dead)
        self.keys.handle("digit-2")            # dead: nothing
        self.wait_digits()
        self.assertEqual(self.kodi.opened, [70])
        self.assertIn("DEDE_KEYS: no channel 2", self.logs)

    def test_bad_messages_do_nothing(self):
        for message in ("digit-", "digit-12", "digit-x", "reboot", ""):
            self.keys.handle(message)
        self.keys.on_play("not json")
        self.assertEqual((self.kodi.opened, self.kodi.builtins), ([], []))


if __name__ == "__main__":
    unittest.main()
