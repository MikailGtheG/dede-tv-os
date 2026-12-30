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


class MemoryLimitTests(unittest.TestCase):
    GENERATOR = ROOT / "build/config/includes.chroot/usr/lib/systemd/system-generators/dede-media-memory"

    def limits(self, total_kb):
        with tempfile.TemporaryDirectory() as folder:
            meminfo = Path(folder) / "meminfo"
            meminfo.write_text(f"MemTotal:       {total_kb} kB\nMemFree:  1 kB\n")
            subprocess.run(["sh", str(self.GENERATOR), folder], check=True,
                           env=dict(os.environ, DEDE_MEMINFO=str(meminfo)))
            return (Path(folder) / "dede-media.service.d/50-memory.conf").read_text()

    def test_half_the_ram_within_bounds(self):
        self.assertIn("MemoryMax=1024M", self.limits(1_000_000))
        self.assertIn("MemoryMax=3906M", self.limits(8_000_000))
        self.assertIn("MemoryHigh=3124M", self.limits(8_000_000))
        self.assertIn("MemoryMax=6144M", self.limits(32_000_000))

    def test_unreadable_meminfo_keeps_the_unit_default(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(["sh", str(self.GENERATOR), folder], check=True,
                           env=dict(os.environ, DEDE_MEMINFO=str(Path(folder) / "missing")))
            self.assertFalse((Path(folder) / "dede-media.service.d").exists())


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

    def test_old_intel_uses_slow_cpu_h264(self):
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
        self.assertEqual((info["video"], info["audio"], info["done"]), ("h264", "aac", f"a1+v-h264+original-{original}"))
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

    def frames(self, path):
        return subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                        "frame=pts_time", "-of", "csv=p=0", str(path)],
                                       text=True).replace(",", "").split()

    def long_film(self):
        path = self.folder / "Uzun.webm"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=12",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=12,volume=0.05", "-c:v", "libvpx-vp9",
                        "-g", "40", "-b:v", "600k", "-c:a", "libopus", str(path)], check=True)
        return path

    def test_long_film_continues_after_an_interruption(self):
        for caps, codec in ((IVY_BRIDGE, "h264"), (KABY_LAKE, "hevc")):
            with self.subTest(codec), mock.patch.multiple(media, LONG_S=5, PART_S=3):
                film = self.long_film()
                before, original = self.frames(film), film.stat().st_size
                target, args = media.plan(media.capabilities(caps))
                real, calls, progress = media.convert, [], []

                def cut_off(cmd, *rest, **kwargs):
                    calls.append(cmd)
                    if len(calls) == 4:   # power cut in the second part's second pass
                        raise KeyboardInterrupt
                    return real(cmd, *rest, **kwargs)

                with mock.patch.object(media, "convert", side_effect=cut_off), \
                        self.assertRaises(KeyboardInterrupt):
                    media.optimise(film, target, args, lambda *_: None)
                self.assertTrue(film.exists())
                media.drop_stale_work(self.folder.parent)     # the service starts again
                calls.clear()
                with mock.patch.object(media, "convert", side_effect=lambda *a, **k: (calls.append(a[0]),
                                                                                     real(*a, **k))[1]), \
                        mock.patch.object(media, "loudness", side_effect=AssertionError("measured again")):
                    self.assertEqual(media.optimise(film, target, args, lambda v, _: progress.append(v)), "picture")
                parts = len({c[c.index("-ss") + 1] for c in calls if "-ss" in c})
                self.assertEqual(parts, 3)
                self.assertEqual(len(calls), 2 * parts + 1)   # the first part was kept
                done = [p for p in progress if p is not None]
                self.assertEqual(done, sorted(done))
                self.assertGreater(done[0], 0.2)
                mkv = self.folder / "Uzun.mkv"
                after = self.frames(mkv)
                self.assertEqual(len(after), len(before))     # no frame lost or doubled at a cut
                offset = float(after[0]) - float(before[0])
                for old, new in zip(before, after):
                    self.assertAlmostEqual(float(new) - float(old), offset, delta=0.003)
                self.assertLess(abs(offset), 0.1)
                info = media.probe(mkv)
                self.assertEqual((info["video"], info["audio"]), (codec, "aac"))
                self.assertLessEqual(mkv.stat().st_size, original * 1.15)
                self.assertEqual(subprocess.run(["ffmpeg", "-v", "error", "-i", str(mkv), "-f", "null", "-"],
                                                capture_output=True, text=True).stderr, "")
                self.assertEqual(list((self.folder.parent / media.WORK).iterdir()), [])
                mkv.unlink()

    def test_a_request_waits_for_one_part_only(self):
        film, request = self.long_film(), self.folder.parent / ".dede-recompress"
        target, args = media.plan(media.capabilities(IVY_BRIDGE))
        with mock.patch.multiple(media, LONG_S=5, PART_S=3, REQUEST=request):
            request.touch()
            with self.assertRaises(media.Later):
                media.optimise(film, target, args, lambda *_: None)
            request.unlink()
            self.assertEqual(media.optimise(film, target, args, lambda *_: None), "picture")

    def test_work_of_missing_or_changed_films_is_removed(self):
        film, root = self.make("a.webm", "libvpx-vp9", "libopus"), self.folder.parent
        folder = media.parts_folder(film)
        (root / media.WORK / "pass-old").mkdir()
        media.drop_stale_work(root)
        self.assertEqual(list((root / media.WORK).iterdir()), [folder])
        film.write_bytes(b"other")
        media.drop_stale_work(root)
        self.assertEqual(list((root / media.WORK).iterdir()), [])

    def test_sound_alone_may_shrink_the_film(self):
        # PCM (or AC3/DTS) sound is most of the file; the picture is copied.
        path = self.folder / "pcm.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=4",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-c:v", "libx264",
                        "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-ac", "2", "-c:a", "pcm_s16le",
                        str(path)], check=True)
        original = path.stat().st_size
        target, args = media.plan(media.capabilities(KABY_LAKE))
        result = media.optimise(path, "h264", args, lambda *_: None)
        self.assertEqual(result, "sound")
        self.assertLess(path.stat().st_size, original * 0.85)
        self.assertEqual(media.probe(path)["audio"], "aac")

    def test_two_pass_hevc_without_audio(self):
        path = self.folder / "vp9.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=480x270:rate=25:d=5", "-c:v", "libvpx-vp9",
                        "-b:v", "500k", str(path)], check=True)
        original = path.stat().st_size
        target, args = media.plan(media.capabilities(HEVC_DECODE_ONLY))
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

    def legacy_film(self):
        path = self.folder / "Alt.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=480x270:rate=25:d=5",
                        "-f", "lavfi", "-i", "sine=frequency=530:duration=5", "-c:v", "libx264",
                        "-preset", "ultrafast", "-crf", "8", "-pix_fmt", "yuv420p", "-c:a", "aac",
                        "-metadata", "comment=dede-tv:a1+v-h264", str(path)], check=True)
        return path

    def test_two_pass_budget_correction_rebuilds_statistics(self):
        path = self.folder / "old.mkv"
        path.write_bytes(b"x" * 1000000)
        info = dict(video="vp9", pix_fmt="yuv420p", audio=None, done="", duration=5)
        target, args = media.plan(media.capabilities(IVY_BRIDGE))
        calls = []

        def run(cmd, *_):
            calls.append(cmd)
            self.assertIn("libx264", cmd)
            self.assertIn("slow", cmd)
            if cmd[-1] != "-":
                Path(cmd[-1]).write_bytes(b"x" * (1200000 if len(calls) == 2 else 1000000))
            return True

        with mock.patch.object(media, "probe", return_value=info), \
                mock.patch.object(media, "verified", return_value=True), \
                mock.patch.object(media, "convert", side_effect=run):
            self.assertEqual(media.optimise(path, target, args, lambda *_: None), "picture")
        self.assertEqual([cmd[cmd.index("-pass") + 1] for cmd in calls], ["1", "2", "1", "2"])
        rates = [int(cmd[cmd.index("-b:v") + 1]) for cmd in calls]
        self.assertEqual(rates[0], rates[1])
        self.assertEqual(rates[2], rates[3])
        self.assertLess(rates[2], rates[0])

    def test_legacy_increases_budget_until_quality_passes(self):
        path = self.legacy_film()
        source = path.stat()
        target, args = media.plan(media.capabilities(KABY_LAKE))
        info = media.probe(path)
        sizes = []

        def fake_encode(path, work, container, info, target, video, audio_filter, done, size, *_):
            self.assertIn("libx265", video)
            self.assertIsNone(audio_filter)
            sizes.append(size)
            work.write_bytes(b"x" * size)
            return True

        done = "a1+v-hevc+compact1"
        with mock.patch.object(media, "encode", side_effect=fake_encode), \
                mock.patch.object(media, "verified", return_value=True), \
                mock.patch.object(media, "probe", side_effect=[info, dict(info, done=done), dict(info, done=done)]), \
                mock.patch.object(media, "similar", side_effect=[False, True]):
            self.assertEqual(media.shrink(path, source, target, args, lambda *_: None), "saved")
        self.assertEqual(sizes, [source.st_size * p // 100 for p in (35, 50)])
        self.assertEqual(path.stat().st_size, sizes[-1])

    def test_old_quality_encoding_inflation_can_be_reversed(self):
        upload = self.folder / "upload.mkv"
        old = self.folder / "old.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=1280x720:rate=25:d=8", "-c:v", "libvpx-vp9",
                        "-threads", "4", "-speed", "5", "-b:v", "1200k", str(upload)], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(upload), "-c:v", "libx264",
                        "-preset", "medium", "-crf", "20", "-metadata", "comment=dede-tv:v-h264",
                        str(old)], check=True)
        inflated = old.stat().st_size
        self.assertGreater(inflated, upload.stat().st_size * 2)
        target, args = media.plan(media.capabilities(IVY_BRIDGE))
        self.assertEqual(media.shrink(old, old.stat(), target, args, lambda *_: None), "saved")
        self.assertLessEqual(old.stat().st_size, inflated * 0.6)
        self.assertEqual(media.probe(old)["done"], "v-h264+compact1")

    def test_legacy_job_runs_once_and_copies_sound(self):
        path = self.legacy_film()
        root = self.folder.parent
        request = root / ".dede-recompress"
        state_file = root / ".dede-media-state.json"
        size = path.stat().st_size
        entry = {"size": size, "mtime": path.stat().st_mtime, "result": "fine", "target": "h264"}
        state = {"film/Alt.mkv": entry}
        self.assertFalse(media.legacy_candidate(dict(entry, original_size=size), path.stat()))
        self.assertFalse(media.legacy_candidate(dict(entry, size=size + 1), path.stat()))
        self.assertFalse(media.legacy_candidate({}, path.stat()))
        self.assertTrue(media.legacy_candidate(dict(entry, compact="kept"), path.stat()))
        self.assertFalse(media.legacy_candidate(dict(entry, compact="kept", compact_version=2), path.stat()))
        self.assertFalse(media.legacy_candidate(dict(entry, compact="saved"), path.stat()))
        entry["compact"] = "kept"  # retry a rejected v1.6.4 conversion

        def audio_hash():
            return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-map",
                                            "0:a:0", "-c:a", "copy", "-f", "hash", "-"])

        before = audio_hash()
        target, args = media.plan(media.capabilities(KABY_LAKE))
        with mock.patch.multiple(media, MEDIA=root, REQUEST=request, STATE=state_file), \
                mock.patch.object(media, "films", return_value=[path]):
            request.touch()
            published = []
            media.compact_existing(state, target, args, lambda **kw: published.append(kw))
            self.assertFalse(request.exists())
            self.assertEqual(entry["compact"], "saved")
            self.assertLessEqual(path.stat().st_size, size * 0.8)
            self.assertEqual(media.saved_bytes(media.load_state()), size - path.stat().st_size)
            self.assertEqual(media.probe(path)["done"], "a1+v-hevc+compact1")
            self.assertEqual(audio_hash(), before)
            self.assertEqual((published[-1]["films"], published[-1]["ready"], published[-1]["failed"]),
                             (1, 1, []))
            request.touch()
            with mock.patch.object(media, "shrink") as shrink:
                media.compact_existing(media.load_state(), target, args, lambda **kw: None)
                shrink.assert_not_called()

    def test_legacy_quality_gate_and_rejection_keep_original(self):
        path = self.legacy_film()
        source = path.stat()
        original = path.read_bytes()
        black = self.folder / "black.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=black:size=480x270:rate=25:d=5", "-c:v", "libx264", str(black)], check=True)
        self.assertFalse(media.similar(path, black, 5, lambda *_: None))
        target, args = media.plan(media.capabilities(""))
        with mock.patch.object(media, "similar", return_value=False) as compare:
            self.assertEqual(media.shrink(path, source, target, args, lambda *_: None), "kept")
            self.assertGreaterEqual(compare.call_count, 1)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(list(self.folder.glob("*.part")))

    def test_legacy_rejects_small_savings_and_new_tags(self):
        path = self.legacy_film()
        source = path.stat()
        target, args = media.plan(media.capabilities(""))
        info = media.probe(path)
        for tag in ("a1", "a1+v-h264+original-1000", "a1+v-h264+compact1"):
            with mock.patch.object(media, "probe", return_value=dict(info, done=tag)):
                self.assertEqual(media.shrink(path, source, target, args, lambda *_: None), "skip")

        def too_large(path, work, *args):
            work.write_bytes(b"x" * (source.st_size * 80 // 100 + 1))
            return True

        with mock.patch.object(media, "encode", side_effect=too_large):
            self.assertEqual(media.shrink(path, source, target, args, lambda *_: None), "kept")
        self.assertTrue(media.same_file(path, source))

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
