#!/usr/bin/env python3
"""Kodi setup service: sound output watcher."""
import importlib.machinery
import importlib.util
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADDON = ROOT / "build/config/includes.chroot/usr/share/kodi/addons/service.dede-setup"


def load(name):
    loader = importlib.machinery.SourceFileLoader(f"dede_{name}", str(ADDON / f"{name}.py"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


audio = load("audio")

# /proc/asound/card0/eld#3.0 of the MacBook with a TV on HDMI.
ELD_TV = "monitor_present\t\t1\neld_valid\t\t1\nmonitor_name\t\tBeyond TV\nsad_count\t\t8\n"
ELD_NONE = "monitor_present\t\t0\neld_valid\t\t0\n"


class AudioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.system(f"rm -rf '{self.tmp}'"))
        card = self.tmp / "asound" / "card0"
        card.mkdir(parents=True)
        (card / "id").write_text("PCH\n")
        (card / "eld#3.0").write_text(ELD_TV)
        (card / "eld#3.1").write_text(ELD_NONE)
        (self.tmp / "asound" / "cards").write_text("not a card\n")
        self.config = self.tmp / "audio.conf"
        audio.ASOUND, audio.CONFIG = str(self.tmp / "asound"), str(self.config)
        self.setting = "ALSA:@"
        self.log = []

    def execute(self, text):
        request = json.loads(text)
        if request["method"] == "Settings.SetSettingValue":
            self.setting = request["params"]["value"]
            return json.dumps({"result": True})
        return json.dumps({"result": {"value": self.setting}})

    def test_outputs_name_the_tv(self):
        self.assertEqual(audio.outputs(), [
            {"key": "hdmi:PCH:0", "present": True, "name": "Beyond TV", "device": "ALSA:hdmi:CARD=PCH,DEV=0"},
            {"key": "hdmi:PCH:1", "present": False, "name": "", "device": "ALSA:hdmi:CARD=PCH,DEV=1"}])

    def test_tv_restart_puts_the_sound_back_on_hdmi(self):
        self.assertTrue(audio.apply(self.execute, self.log.append))  # auto: TV present
        self.assertEqual(self.setting, "ALSA:hdmi:CARD=PCH,DEV=0")
        self.assertFalse(audio.apply(self.execute, self.log.append), "nothing to change")
        # TV off: Kodi falls back by itself; the watcher waits for the TV.
        (self.tmp / "asound/card0/eld#3.0").write_text(ELD_NONE)
        self.setting = "Default"
        self.assertFalse(audio.apply(self.execute, self.log.append))
        self.assertEqual(self.setting, "Default")
        (self.tmp / "asound/card0/eld#3.0").write_text(ELD_TV)
        self.assertTrue(audio.apply(self.execute, self.log.append))
        self.assertEqual(self.setting, "ALSA:hdmi:CARD=PCH,DEV=0")
        self.assertIn("DEDE_AUDIO: sound output ALSA:hdmi:CARD=PCH,DEV=0 (was Default)", self.log)

    def test_chosen_output(self):
        self.config.write_text("AUDIO_OUTPUT=internal\n")
        audio.apply(self.execute, self.log.append)
        self.assertEqual(self.setting, "ALSA:@")
        self.config.write_text("AUDIO_OUTPUT=hdmi:PCH:1\n")  # nothing plugged in there
        self.assertFalse(audio.apply(self.execute, self.log.append))
        for bad in ("AUDIO_OUTPUT=hdmi:../x:0\n", "AUDIO_OUTPUT=x\n", ""):
            self.config.write_text(bad)
            self.assertEqual(audio.choice(), "auto")
        self.config.unlink()
        self.assertEqual(audio.choice(), "auto")

    def test_test_tone_once_per_request(self):
        request = self.tmp / "audio-test"
        self.assertIsNone(audio.test_requested(None, str(request)))
        request.write_text("x")
        stamp = audio.test_requested(None, str(request))
        self.assertIsNotNone(stamp)
        self.assertIsNone(audio.test_requested(stamp, str(request)), "already played")
        self.assertIsNone(audio.test_requested(None, str(request), now=time.time() + 60), "too old")
        tone = self.tmp / "tone.wav"
        audio.write_tone(str(tone))
        with wave.open(str(tone)) as sound:
            self.assertEqual((sound.getnchannels(), sound.getframerate()), (2, 48000))
            self.assertAlmostEqual(sound.getnframes() / 48000, 1.2, places=2)


if __name__ == "__main__":
    unittest.main()
