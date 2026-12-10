#!/usr/bin/env python3
"""Kodi setup service: sound output watcher and live picture frames."""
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
live = load("live")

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


class LiveTests(unittest.TestCase):
    def test_fit_and_letterbox(self):
        self.assertEqual(live.fit(16 / 9), (640, 360))
        self.assertEqual(live.fit(4 / 3), (480, 360))
        self.assertEqual(live.fit(2.39), (640, 268))
        self.assertEqual(live.fit(0), (640, 360))
        frame = live.letterbox(b"\xff" * (480 * 360 * 4), 480, 360)
        self.assertEqual(len(frame), 640 * 360 * 4)
        self.assertEqual(frame[:80 * 4], bytes(80 * 4))  # black bar left
        self.assertEqual(frame[80 * 4:560 * 4], b"\xff" * (480 * 4))

    def test_frames_only_while_wanted(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.system(f"rm -rf '{tmp}'"))
        live.WANTED, live.FEED = str(tmp / "wanted"), str(tmp / "feed.sock")
        server = socket.socket(socket.AF_UNIX)
        server.bind(live.FEED)
        server.listen(1)
        server.settimeout(5)

        class Monitor:
            stop = threading.Event()

            def abortRequested(self):
                return self.stop.is_set()

            def waitForAbort(self, seconds):
                return self.stop.wait(seconds)

        class Capture:
            def getAspectRatio(self):
                return 16 / 9

            def capture(self, width, height):
                self.size = (width, height)

            def getImage(self, msecs):
                return bytearray(b"\x10" * (self.size[0] * self.size[1] * 4))

        monitor = Monitor()
        self.addCleanup(monitor.stop.set)
        threading.Thread(target=live.run, args=(monitor, Capture, lambda: True), daemon=True).start()
        time.sleep(0.8)
        Path(live.WANTED).touch()
        conn, _ = server.accept()
        conn.settimeout(5)
        data = b""
        started = time.monotonic()
        while len(data) < 3 * live.WIDTH * live.HEIGHT * 4:
            data += conn.recv(1 << 20)
        self.assertLess(time.monotonic() - started, 1.0, "about 10 frames per second")
        self.assertEqual(data[:16], b"\x10" * 16)
        conn.close()
        server.close()


if __name__ == "__main__":
    unittest.main()
