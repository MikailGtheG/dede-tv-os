#!/usr/bin/env python3
"""Camera module: when recordings are fetched, how much is buffered, upload."""
import http.server
import importlib.machinery
import importlib.util
import json
import os
import shutil
import tempfile
import sys
import threading
import time
import types
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "build/config/includes.chroot/usr/local/libexec/dede-camera-backup"
loader = importlib.machinery.SourceFileLoader("dede_camera_backup", str(SCRIPT))
cam = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(cam)

GB = 1024 ** 3
DAY0 = 1_765_000_800  # 2025-12-06 06:00:00 UTC


class FakeCamera:
    def __init__(self, free_share, clips, capacity=100 * GB, clip_bytes=GB):
        self.capacity, self.free_share = capacity, free_share
        self.recordings, self.clip_bytes, self.fetched = clips, clip_bytes, []
        self.deletable, self.delete_fails, self.deleted = True, False, []

    def can_delete(self):
        return self.deletable

    def delete(self, clips):
        if self.delete_fails:
            raise OSError("camera busy")
        self.deleted.extend(clips)

    def sd(self):
        return {"video_total_space_accurate": f"{self.capacity}B",
                "video_free_space_accurate": f"{int(self.capacity * self.free_share)}B"}

    def clips(self, since):
        return [c for c in self.recordings if c[0] >= since]

    def fetch(self, start, end, target):
        self.fetched.append(start)
        with open(target, "wb") as out:
            out.truncate(self.clip_bytes)
        return True


class FakeCloud:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def upload(self, camera, file):
        if self.fail:
            raise OSError("Nextcloud PUT 507")
        self.sent.append((camera, file.name))


def clips(count, minutes=10):
    return [(DAY0 + i * 600, DAY0 + i * 600 + minutes * 60) for i in range(count)]


class RoundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = cam.Store(Path(self.tmp.name) / "garten")
        self.limit = lambda capacity: int(capacity * cam.BUFFER_SHARE)

    def run_round(self, camera, cloud, now=DAY0 + 3600):
        return cam.round_for("Garten", camera, self.store, cloud, now=now, limit_for=self.limit)

    def test_nothing_happens_while_the_card_has_room(self):
        camera, cloud = FakeCamera(0.20, clips(5)), FakeCloud()
        status = self.run_round(camera, cloud)
        self.assertEqual((camera.fetched, cloud.sent, status["fetched"]), ([], [], 0))

    def test_card_nearly_full_buffer_takes_15_percent_then_uploads(self):
        camera, cloud = FakeCamera(0.05, clips(30)), FakeCloud()
        status = self.run_round(camera, cloud)
        # 15 % of 100 GB, clips of 1 GB: 15 fetched (oldest first), then the
        # full buffer goes to Nextcloud.
        self.assertEqual(len(camera.fetched), 15)
        self.assertEqual(camera.fetched, [c[0] for c in clips(15)])
        self.assertEqual(len(cloud.sent), 15)
        self.assertEqual(cloud.sent[0], ("Garten", "20251206-060000Z-600s.mp4"))
        self.assertEqual(self.store.state["last_end"], clips(15)[-1][1])
        self.assertTrue(status["full"])
        # Next round: uploaded clips make room for the next ones.
        status = self.run_round(camera, cloud)
        self.assertEqual(camera.fetched[15], clips(30)[15][0])
        self.assertLessEqual(self.store.used(), 15 * GB)
        self.assertEqual(len(self.store.unsent()), 0)

    def test_uploaded_clips_are_deleted_on_the_camera(self):
        camera, cloud = FakeCamera(0.10, clips(3)), FakeCloud()
        self.run_round(camera, cloud)
        self.assertEqual(camera.deleted, [])          # not uploaded yet
        camera.free_share = 0.35
        status = self.run_round(camera, cloud)
        self.assertEqual(camera.deleted, clips(3))
        self.assertEqual((status["deleted"], self.store.state["to_delete"]), (3, []))

    def test_failed_upload_deletes_nothing(self):
        camera = FakeCamera(0.35, [])
        (self.store.dir / cam.clip_name(*clips(1)[0])).write_bytes(b"x")
        self.run_round(camera, FakeCloud(fail=True))
        self.assertEqual(camera.deleted, [])

    def test_failed_delete_is_retried_and_unsupported_is_dropped(self):
        camera, cloud = FakeCamera(0.35, []), FakeCloud()
        (self.store.dir / cam.clip_name(*clips(1)[0])).write_bytes(b"x")
        camera.delete_fails = True
        status = self.run_round(camera, cloud)
        self.assertEqual(status["error"], "delete")
        self.assertEqual(self.store.state["to_delete"], [list(clips(1)[0])])
        camera.delete_fails = False
        self.run_round(camera, cloud)
        self.assertEqual(camera.deleted, clips(1))
        (self.store.dir / cam.clip_name(*clips(2)[1])).write_bytes(b"x")
        camera.deletable = False
        status = self.run_round(camera, cloud)
        self.assertEqual((camera.deleted, self.store.state["to_delete"]), (clips(1), []))
        self.assertNotIn("error", status)

    def test_delete_request_is_the_apps(self):
        sent = []
        v4 = types.ModuleType("tapo_v4.tapo_v4")

        class TapoV4Error(Exception):
            pass

        v4.TapoV4Error = TapoV4Error

        class Api:
            def get_device_info(self):
                return {"mac": "5C-E9-31-00-11-22"}

            def request(self, method, params=None):
                sent.append((method, params))
                if params["playback_delete"]["device_list"][0]["device_mac"] != "5CE931001122":
                    raise TapoV4Error(-40106)
                return {}

        camera = cam.Camera.__new__(cam.Camera)
        camera.api = Api()
        with mock.patch.dict(sys.modules, {"tapo_v4": types.ModuleType("tapo_v4"), "tapo_v4.tapo_v4": v4}):
            camera.delete([(10, 70)])
        self.assertEqual(sent[0], ("deleteVideosBatched", {"playback_delete": {"device_list": [
            {"device_mac": "5C-E9-31-00-11-22", "record_list": [{"start_time": 10, "end_time": 70}]}]}}))
        self.assertEqual(sent[1][1]["playback_delete"]["device_list"][0]["device_mac"], "5CE931001122")

    def test_buffer_waits_until_full_or_room_or_a_day(self):
        camera, cloud = FakeCamera(0.10, clips(3)), FakeCloud()
        self.run_round(camera, cloud)
        self.assertEqual((len(camera.fetched), cloud.sent), (3, []))
        camera.free_share = 0.35          # card has 30 % free again: send
        self.run_round(camera, cloud)
        self.assertEqual(len(cloud.sent), 3)

    def test_old_unsent_clip_is_sent_after_a_day(self):
        camera, cloud = FakeCamera(0.10, clips(1)), FakeCloud()
        self.run_round(camera, cloud)
        clip = self.store.clips()[0]
        os.utime(clip, (0, clip.stat().st_mtime - cam.MAX_AGE_S - 10))
        camera.recordings = []
        self.run_round(camera, cloud, now=clip.stat().st_mtime + cam.MAX_AGE_S + 20)
        self.assertEqual(len(cloud.sent), 1)

    def test_failed_upload_keeps_everything(self):
        camera, cloud = FakeCamera(0.05, clips(20)), FakeCloud(fail=True)
        status = self.run_round(camera, cloud)
        self.assertEqual(status["error"], "upload")
        self.assertEqual(len(self.store.unsent()), 15)
        status = self.run_round(camera, cloud)
        self.assertEqual(len(camera.fetched), 15)   # no room: nothing overwritten

    def test_unreadable_card(self):
        camera = FakeCamera(0.05, clips(2))
        camera.sd = lambda: {}
        self.assertEqual(self.run_round(camera, FakeCloud())["error"], "sd")


class HelperTests(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(cam.size_bytes("119453777920B"), 119453777920)
        self.assertEqual(cam.size_bytes("119.1MB"), int(119.1 * 1024 ** 2))
        self.assertEqual(cam.size_bytes("1GB"), GB)
        self.assertIsNone(cam.size_bytes("viel"))
        self.assertEqual(cam.card_space({"total_space": "1GB", "free_space": "512MB"}), (GB, 512 * 1024 ** 2))

    def test_names(self):
        self.assertEqual(cam.clip_name(DAY0, DAY0 + 66), "20251206-060000Z-66s.mp4")
        self.assertEqual(cam.clip_start("20251206-060000Z-66s.mp4"), DAY0)
        self.assertEqual(cam.slug("Garten / Hof"), "Garten-Hof")

    def test_relay_fetches_asked_recordings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "requests").mkdir()
            local = time.strftime("%Y-%m-%dT%H:%M", time.localtime(DAY0))
            (root / "requests" / "a.json").write_text(json.dumps({"camera": "Hof", "local": local,
                                                                   "minutes": 1}))
            (root / "requests" / "b.json").write_text("kaputt")
            (root / "requests" / "c.json").write_text(json.dumps({"camera": "Hof", "local": local,
                                                                   "minutes": 300}))
            camera = FakeCamera(0.5, [])
            disk = shutil._ntuple_diskusage(100 * GB, 50 * GB, 50 * GB)
            with mock.patch.object(cam.shutil, "disk_usage", return_value=disk):
                cam.relay({"Hof": camera}, root)
            self.assertEqual(camera.fetched, [DAY0])
            self.assertTrue((root / "Hof" / "relay" / "20251206-060000Z-60s.mp4").exists())
            self.assertEqual(list((root / "requests").iterdir()), [])


class NextcloudTests(unittest.TestCase):
    def setUp(self):
        self.files, self.calls = {}, []
        files, calls = self.files, self.calls

        class Dav(http.server.BaseHTTPRequestHandler):
            def reply(self, code, body=b""):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_MKCOL(self):
                calls.append(("MKCOL", self.path))
                self.reply(405 if self.path in files else 201)
                files.setdefault(self.path, b"")

            def do_PUT(self):
                calls.append(("PUT", self.path, self.headers.get("Authorization")))
                files[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
                self.reply(201)

            def do_PROPFIND(self):
                size = len(files.get(self.path, b""))
                self.reply(207, f"<d:multistatus><d:getcontentlength>{size}</d:getcontentlength>"
                                "</d:multistatus>".encode())

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Dav)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def test_upload_into_dated_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp, "20251206-060000Z-60s.mp4")
            clip.write_bytes(b"x" * 1000)
            cloud = cam.Nextcloud(self.url, "dede", "app-pass", "Dede TV/Kameras")
            cloud.upload("Garten", clip)
        put = [c for c in self.calls if c[0] == "PUT"][0]
        self.assertEqual(put[1], "/remote.php/dav/files/dede/Dede%20TV/Kameras/Garten/2025-12-06/"
                                 "20251206-060000Z-60s.mp4")
        self.assertTrue(put[2].startswith("Basic "))
        self.assertEqual(len(self.files[put[1]]), 1000)


if __name__ == "__main__":
    unittest.main()
