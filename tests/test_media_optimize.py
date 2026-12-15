#!/usr/bin/env python3
"""Film optimiser: loudness, picture for the graphics card, safe replace."""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "build/config/includes.chroot/usr/local/libexec/dede-media-optimize"
loader = importlib.machinery.SourceFileLoader("dede_media_optimize", str(SCRIPT))
media = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(media)

IVY_BRIDGE = """vainfo: Driver version: Intel i965 driver for Intel(R) Ivybridge Mobile - 2.4.1
      VAProfileMPEG2Simple            :	VAEntrypointVLD
      VAProfileH264ConstrainedBaseline:	VAEntrypointVLD
      VAProfileH264ConstrainedBaseline:	VAEntrypointEncSlice
      VAProfileH264Main               :	VAEntrypointVLD
      VAProfileH264Main               :	VAEntrypointEncSlice
      VAProfileH264High               :	VAEntrypointVLD
      VAProfileH264High               :	VAEntrypointEncSlice
      VAProfileH264StereoHigh         :	VAEntrypointVLD
      VAProfileVC1Simple              :	VAEntrypointVLD
"""
KABY_LAKE = IVY_BRIDGE + """      VAProfileHEVCMain               :	VAEntrypointVLD
      VAProfileHEVCMain               :	VAEntrypointEncSlice
      VAProfileHEVCMain10             :	VAEntrypointVLD
      VAProfileVP9Profile0            :	VAEntrypointVLD
"""
HEVC_DECODE_ONLY = IVY_BRIDGE + "      VAProfileHEVCMain               :\tVAEntrypointVLD\n"


class PlanTests(unittest.TestCase):
    def test_exact_size_limits(self):
        for size in (850, 1000, 1150):
            self.assertTrue(media.in_budget(1000, size))
        for size in (849, 1151):
            self.assertFalse(media.in_budget(1000, size))
        self.assertFalse(media.in_budget(0, 0))

    def test_real_device_probe(self):
        with mock.patch.object(media, "run", return_value=mock.Mock(stdout=KABY_LAKE)):
            self.assertEqual(media.plan(media.capabilities())[0], "hevc")

    def test_old_intel_gets_slow_h264(self):
        caps = media.capabilities(IVY_BRIDGE)
        self.assertEqual(caps, {"decode": {"h264"}, "encode": {"h264"}})
        target, args = media.plan(caps)
        self.assertEqual(target, "h264")
        self.assertIn("libx264", args)
        self.assertIn("slow", args)

    def test_newer_intel_gets_h265(self):
        target, args = media.plan(media.capabilities(KABY_LAKE))
        self.assertEqual((target, args[args.index("-c:v") + 1]), ("hevc", "libx265"))

    def test_without_an_encoder_the_cpu_converts(self):
        self.assertEqual(media.plan(media.capabilities(HEVC_DECODE_ONLY))[1][1], "libx265")
        target, args = media.plan(media.capabilities(""))
        self.assertEqual((target, args[1]), ("h264", "libx264"))

    def test_what_a_film_needs(self):
        film = {"audio": "opus", "video": "vp9", "pix_fmt": "yuv420p", "done": ""}
        self.assertEqual(media.needs(film, "h264"), (True, True))
        film.update(audio="aac", done="a1")
        self.assertEqual(media.needs(film, "h264"), (False, True))
        film.update(video="h264")
        self.assertEqual(media.needs(film, "h264"), (False, False))
        self.assertEqual(media.needs(film, "hevc"), (False, False))  # H.264 stays
        film.update(pix_fmt="yuv420p10le")
        self.assertEqual(media.needs(film, "h264"), (False, True))   # 10-bit H.264: no decoder


class ThrottleTests(unittest.TestCase):
    def test_pauses_while_others_are_busy_and_resumes_when_quiet(self):
        machine = {"busy": 0, "total": 0, "own": 0}

        def sample(pid=None):
            return machine["own"] if pid else (machine["busy"], machine["total"])

        def tick(others, own):
            machine["total"] += 100
            machine["busy"] += others + own
            machine["own"] += own
            return throttle.step(1)

        throttle = media.Throttle(sample)
        states = [tick(10, 85) for _ in range(5)]
        self.assertFalse(any(states))          # the converter itself does not count
        states = [tick(95, 5) for _ in range(4)]
        self.assertEqual(states, [False, False, True, True])
        states = [tick(40, 0) for _ in range(16)]
        self.assertEqual(states[:14], [True] * 14)
        self.assertFalse(states[-1])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class ConvertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name, "film")
        self.folder.mkdir()

    def make(self, name, video, audio, volume="0.05"):
        path = self.folder / name
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=4",
                        "-f", "lavfi", "-i", f"sine=frequency=440:duration=4,volume={volume}",
                        "-shortest", "-c:v", video, "-c:a", audio, str(path)], check=True)
        return path

    def test_quiet_vp9_film_becomes_even_h264_mkv(self):
        film = self.make("Ders Üçgen.webm", "libvpx-vp9", "libopus")
        (self.folder / ".dede-order").write_text("Erster.mp4\nDers Üçgen.webm\n")
        target, args = media.plan(media.capabilities(""))
        progress = []
        report = lambda value, paused: progress.append(value)  # noqa: E731
        original = film.stat().st_size
        self.assertEqual(media.optimise(film, target, args, report), "picture")
        mkv = self.folder / "Ders Üçgen.mkv"
        self.assertFalse(film.exists())
        self.assertTrue(media.in_budget(original, mkv.stat().st_size))
        self.assertEqual((self.folder / ".dede-order").read_text(), "Erster.mp4\nDers Üçgen.mkv\n")
        info = media.probe(mkv)
        self.assertEqual((info["video"], info["audio"], info["done"]), ("h264", "aac", "a1+v-h264"))
        self.assertAlmostEqual(info["duration"], 4.0, delta=0.2)
        self.assertEqual(media.optimise(mkv, target, args, report), "fine")
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), [".dede-order", "Ders Üçgen.mkv"])
        self.assertTrue(any(p and p > 0.5 for p in progress))
        # Evened out: about -16 LUFS now, the 5 % sine was far quieter.
        measured = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(mkv), "-af",
                                   "loudnorm=print_format=json", "-f", "null", "-"],
                                  capture_output=True, text=True).stderr
        loud = float(json.loads(measured[measured.rindex("{"):measured.rindex("}") + 1])["input_i"])
        self.assertAlmostEqual(loud, -16, delta=1.5)

    def test_two_pass_hevc_without_audio(self):
        path = self.folder / "vp9.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=480x270:rate=25:d=5", "-c:v", "libvpx-vp9",
                        "-b:v", "500k", str(path)], check=True)
        original = path.stat().st_size
        target, args = media.plan(media.capabilities(KABY_LAKE))
        self.assertEqual(media.optimise(path, target, args, lambda *_: None), "picture")
        self.assertEqual(media.probe(path)["video"], "hevc")
        self.assertTrue(media.in_budget(original, path.stat().st_size))

    def test_out_of_range_never_replaces_upload(self):
        film = self.folder / "original.webm"
        film.write_bytes(b"x" * 100000)
        info = dict(video="vp9", pix_fmt="yuv420p", audio=None, done="", duration=1)
        rates = []

        def fake_convert(args, *_):
            if args[-1] != "-":
                rates.append(int(args[args.index("-b:v") + 1]))
                Path(args[-1]).write_bytes(b"y" * 120000)
            return True

        with mock.patch.object(media, "probe", return_value=info), \
                mock.patch.object(media, "convert", side_effect=fake_convert):
            self.assertEqual(media.optimise(film, *media.plan(media.capabilities("")),
                                            lambda *_: None), "failed")
        self.assertEqual(len(rates), 3)
        self.assertGreater(rates[0], rates[1])
        self.assertEqual(film.read_bytes(), b"x" * 100000)
        self.assertEqual(list(self.folder.iterdir()), [film])

    def test_mp4_keeps_its_name(self):
        film = self.make("Film.mp4", "libx264", "aac", volume="0.5")
        original = film.stat().st_size

        def video_hash():
            return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(film), "-map",
                                            "0:v:0", "-c:v", "copy", "-f", "hash", "-"])

        before = video_hash()
        target, args = media.plan(media.capabilities(""))
        self.assertEqual(media.optimise(film, target, args, lambda *a: None), "sound")
        self.assertTrue(media.in_budget(original, film.stat().st_size))
        self.assertEqual(video_hash(), before)
        self.assertEqual(media.optimise(film, target, args, lambda *a: None), "fine")

    def test_small_film_disk_keeps_a_tenth_free(self):
        film = self.make("Film.mp4", "libx264", "aac", volume="0.5")
        target, args = media.plan(media.capabilities(""))
        live = 1 << 30  # a live system's film space
        for free, expected in ((50 << 20, "failed"), (900 << 20, "sound")):
            disk = shutil._ntuple_diskusage(live, live - free, free)
            with mock.patch.object(media.shutil, "disk_usage", return_value=disk):
                self.assertEqual(media.optimise(film, target, args, lambda *a: None), expected, free)

    def test_broken_film_is_left_alone(self):
        film = self.folder / "Kaputt.mkv"
        film.write_bytes(b"not a film" * 100)
        target, args = media.plan(media.capabilities(""))
        self.assertEqual(media.optimise(film, target, args, lambda *a: None), "failed")
        self.assertEqual(film.read_bytes(), b"not a film" * 100)
        self.assertEqual([p.name for p in self.folder.iterdir()], ["Kaputt.mkv"])


if __name__ == "__main__":
    unittest.main()
