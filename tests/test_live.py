#!/usr/bin/env python3
"""dede-live: Kodi's raw frames become JPEGs on demand, stopped when idle."""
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


# One numbered fake JPEG per raw frame read from stdin.
FAKE_FFMPEG = r'''
import sys
size, n = int(sys.argv[1]), 0
while len(sys.stdin.buffer.read(size)) == size:
    n += 1
    sys.stdout.buffer.write(b"\xff\xd8" + str(n).encode() + b"\xff\x00\xff\xd9")
    sys.stdout.buffer.flush()
'''


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.live = load()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.system(f"rm -rf '{self.tmp}'"))
        (self.tmp / "ffmpeg.py").write_text(FAKE_FFMPEG)
        self.grabber = self.live.Grabber([sys.executable, str(self.tmp / "ffmpeg.py"),
                                          str(self.live.FRAME_BYTES)])
        self.addCleanup(self.stop)
        # Kodi: 20 raw frames per second for as long as the test runs.
        self.feeding = threading.Event()
        self.addCleanup(self.feeding.set)

        def kodi():
            while not self.feeding.wait(0.05):
                self.grabber.feed(bytes(self.live.FRAME_BYTES))
        threading.Thread(target=kodi, daemon=True).start()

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

    def test_ffmpeg_reads_kodis_raw_frames(self):
        argv = self.live.command()
        self.assertEqual(argv[argv.index("-f") + 1], "rawvideo")
        self.assertEqual(argv[argv.index("-s") + 1], "640x360")
        self.assertEqual(argv[argv.index("-r") + 1], "10")
        self.assertNotIn("x11grab", argv)

    def test_frames_from_kodis_socket_reach_ffmpeg(self):
        self.feeding.set()  # only the socket feeds this grabber
        path = self.tmp / "feed.sock"
        threading.Thread(target=self.live.receive, args=(self.grabber, path), daemon=True).start()
        deadline = time.monotonic() + 5
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(path.stat().st_mode & 0o777, 0o660)
        with socket.socket(socket.AF_UNIX) as kodi:
            kodi.connect(str(path))
            stop = threading.Event()

            def send():
                while not stop.wait(0.05):
                    try:
                        kodi.sendall(bytes(self.live.FRAME_BYTES))
                    except OSError:
                        return
            threading.Thread(target=send, daemon=True).start()
            try:
                first = self.grabber.next_frame()
                second = self.grabber.next_frame()
            finally:
                stop.set()
        self.assertGreater(int(second[2:-4]), int(first[2:-4]))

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
