#!/usr/bin/env python3
"""dede-live: frames on demand from a (fake) ffmpeg, stopped when idle."""
import importlib.machinery
import importlib.util
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIVE = ROOT / "build/config/includes.chroot/usr/local/libexec/dede-live"


def load():
    loader = importlib.machinery.SourceFileLoader("dede_live", str(LIVE))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


# Writes numbered fake JPEGs, 20 per second.
FAKE_FFMPEG = r'''
import sys, time
n = 0
while True:
    n += 1
    sys.stdout.buffer.write(b"\xff\xd8" + str(n).encode() + b"\xff\x00\xff\xd9")
    sys.stdout.buffer.flush()
    time.sleep(0.05)
'''


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.live = load()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.system(f"rm -rf '{self.tmp}'"))
        (self.tmp / "ffmpeg.py").write_text(FAKE_FFMPEG)
        self.grabber = self.live.Grabber([sys.executable, str(self.tmp / "ffmpeg.py")])
        self.addCleanup(self.stop)

    def stop(self):
        if self.grabber.process:
            self.grabber.process.kill()
            self.grabber.process.wait()

    def test_split_frames(self):
        frames, rest = self.live.split_frames(b"xx\xff\xd8a\xff\x00\xff\xd9\xff\xd8b\xff\xd9\xff\xd8c")
        self.assertEqual(frames, [b"\xff\xd8a\xff\x00\xff\xd9", b"\xff\xd8b\xff\xd9"])
        self.assertEqual(rest, b"\xff\xd8c")
        self.assertEqual(self.live.split_frames(b"no picture"), ([], b""))

    def test_each_request_gets_a_newer_frame(self):
        first = self.grabber.next_frame()
        second = self.grabber.next_frame()
        self.assertTrue(first.startswith(b"\xff\xd8") and first.endswith(b"\xff\xd9"))
        self.assertGreater(int(second[2:-4]), int(first[2:-4]))

    def test_stops_when_nobody_watches(self):
        self.assertIsNotNone(self.grabber.next_frame())
        process = self.grabber.process
        self.grabber.stop_when_idle()
        self.assertIsNone(process.poll(), "still watched")
        self.grabber.wanted -= self.live.IDLE_S + 1
        self.grabber.stop_when_idle()
        self.assertIsNotNone(process.poll())
        deadline = time.monotonic() + 5
        while self.grabber.process is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNone(self.grabber.process)

    def test_no_picture_without_ffmpeg(self):
        grabber = self.live.Grabber([str(self.tmp / "missing")])
        self.assertIsNone(grabber.next_frame(timeout=0.5))

    def test_socket_serves_one_frame_per_connection(self):
        path = self.tmp / "live.sock"
        threading.Thread(target=self.live.serve, args=(self.grabber, path), daemon=True).start()
        deadline = time.monotonic() + 5
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(path.stat().st_mode & 0o777, 0o660)
        for _ in range(2):
            with socket.socket(socket.AF_UNIX) as conn:
                conn.connect(str(path))
                data = b""
                while chunk := conn.recv(4096):
                    data += chunk
            self.assertTrue(data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"))


if __name__ == "__main__":
    unittest.main()
