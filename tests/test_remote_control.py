#!/usr/bin/env python3
"""dede-remote (learned keys, volume) and the remote-* / volume requests of dede-admin-apply."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIBEXEC = ROOT / "build/config/includes.chroot/usr/local/libexec"
os.environ.setdefault("DEDE_TV_LIB", str(ROOT / "build/config/includes.chroot/usr/local/lib/dede-tv"))


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Event:
    def __init__(self, code, value, type_=1, at=None):
        self.type, self.code, self.value = type_, code, value
        if at is not None:
            self.timestamp = lambda: at


class FakeDevice:
    def __init__(self, events):
        self.events, self.path = events, "/dev/input/event9"

    def read(self):
        return iter(self.events)


class FakeKodi:
    def __init__(self, volume=50):
        self.volume, self.calls = volume, []

    def call(self, method, params=None, timeout=5.0):
        self.calls.append((method, params))
        if method == "Application.GetProperties":
            return {"volume": self.volume}
        if method == "Application.SetVolume":
            self.volume = params["volume"]
        return "OK"

    def close(self):
        pass


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.system(f"rm -rf '{self.tmp}'"))
        self.remote = load("dede_remote", LIBEXEC / "dede-remote")

    def config(self, text):
        path = self.tmp / "remote-control.conf"
        path.write_text(text)
        return self.remote.read_config(path)

    def test_reads_only_valid_lines(self):
        config = self.config("DEVICE=1d57:ad03\nKEY_115=volume-up\nKEY_114=volume-down\n"
                             "KEY_28=rm -rf\nKEY_9999=ok\nDEVICE=../x\nVOLUME_START=30\nVOLUME_MAX=70\n")
        self.assertEqual(config, {"device": "1d57:ad03", "keys": {115: "volume-up", 114: "volume-down"},
                                  "start": 30, "max": 70})
        self.assertEqual(self.config("VOLUME_START=90\nVOLUME_MAX=60\n")["start"], 60)
        self.assertEqual(self.remote.read_config(self.tmp / "missing")["keys"], {})

    def test_volume_never_above_the_maximum(self):
        step = self.remote.volume_step
        self.assertEqual(step(70, "volume-up", 72), 72)
        self.assertEqual(step(40, "volume-up", 80), 45)
        self.assertEqual(step(3, "volume-down", 80), 0)

    def test_assigned_keys_act_and_others_do_nothing(self):
        remote = self.remote.Remote({"device": "1d57:ad03", "start": 40, "max": 60,
                                     "keys": {115: "volume-up", 103: "up", 28: "ok"}})
        remote.kodi = FakeKodi(volume=58)
        remote.handle(FakeDevice([Event(115, 1), Event(115, 2), Event(103, 1), Event(103, 2),
                                  Event(28, 1), Event(28, 2), Event(30, 1), Event(272, 1),
                                  Event(0, 0, type_=2)]))
        self.assertEqual(remote.kodi.volume, 60)
        calls = [(m, (p or {}).get("button")) for m, p in remote.kodi.calls
                 if m != "Application.GetProperties"]
        self.assertEqual(calls, [("Application.SetVolume", None), ("Application.SetVolume", None),
                                 ("Input.ButtonEvent", "up"), ("Input.ButtonEvent", "return")])

    def test_held_key_moves_one_step(self):
        remote = self.remote.Remote({"device": "1d57:ad03", "start": 40, "max": 80,
                                     "keys": {103: "up", 104: "channel-up", 115: "volume-up"}})
        remote.kodi = FakeKodi(volume=40)
        # Slow, firm press: repeats, and a remote that lets go and presses again
        # while the key is still held. Then a real second press later.
        remote.handle(FakeDevice([Event(103, 1, at=0.0), *(Event(103, 2, at=0.5 + i / 10) for i in range(8)),
                                  Event(103, 0, at=1.4), Event(103, 1, at=1.5), Event(103, 0, at=2.0),
                                  Event(104, 1, at=2.1), Event(104, 2, at=2.7), Event(104, 0, at=2.8),
                                  Event(103, 1, at=3.0), Event(103, 0, at=3.2),
                                  Event(115, 1, at=4.0), Event(115, 2, at=4.5), Event(115, 0, at=4.6)]))
        buttons = [p["button"] for m, p in remote.kodi.calls if m == "Input.ButtonEvent"]
        self.assertEqual(buttons, ["up", "pageup", "up"])
        self.assertEqual(remote.kodi.volume, 50, "volume still repeats while held")

    def test_error_replies_keep_the_connection(self):
        import dede_kodi_rpc as rpc  # the module dede-remote imports (DEDE_TV_LIB)
        remote = self.remote.Remote({"device": None, "keys": {}, "start": 40, "max": 80})

        class Failing(FakeKodi):
            def call(self, method, params=None, timeout=5.0):
                raise rpc.RpcError(f"{method}: error -32602")
        remote.kodi = Failing()
        remote.act("ok")
        self.assertIsNotNone(remote.kodi, "an error reply must not drop the connection")

    def test_console_presses_act_within_limits(self):
        import socket
        remote = self.remote.Remote({"device": None, "keys": {}, "start": 40, "max": 60})
        remote.kodi = FakeKodi(volume=58)
        path = self.tmp / "press.sock"
        remote.open_press(path)
        self.addCleanup(remote.press.close)
        self.assertEqual(path.stat().st_mode & 0o777, 0o660)
        sender = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(sender.close)
        for message in (b"volume-up", b"channel-up\n", b"rm -rf /", b"digit-6"):
            sender.sendto(message, str(path))
            remote.pressed()
        self.assertEqual(remote.kodi.volume, 60)
        self.assertEqual([p["button"] for m, p in remote.kodi.calls if m == "Input.ButtonEvent"],
                         ["pageup", "six"])
        remote.kodi.calls.clear()
        remote.presses.clear()
        for _ in range(30):
            sender.sendto(b"ok", str(path))
            remote.pressed()
        self.assertEqual(len(remote.kodi.calls), self.remote.PRESSES_PER_S)

    def test_start_volume_is_written_before_kodi_starts(self):
        start = load("dede_start_volume", LIBEXEC / "dede-start-volume")
        settings = self.tmp / "guisettings.xml"
        settings.write_text('<settings version="2"><setting id="a">1</setting>'
                            '<audio><mute>true</mute><fvolumelevel>1.000000</fvolumelevel></audio></settings>')
        self.assertEqual(start.configured(self.tmp / "missing"), 40)
        conf = self.tmp / "remote-control.conf"
        conf.write_text("VOLUME_START=90\nVOLUME_MAX=55\n")
        self.assertEqual(start.configured(conf), 55)
        self.assertTrue(start.apply(55, settings))
        audio = ET.parse(settings).getroot().find("audio")
        self.assertEqual((audio.findtext("mute"), audio.findtext("fvolumelevel")), ("false", "0.55"))
        self.assertFalse(start.apply(55, settings))
        link = self.tmp / "link.xml"
        link.symlink_to(settings)
        self.assertFalse(start.apply(10, link))


class ApplyRemoteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: os.system(f"rm -rf '{self.tmp}'"))
        self.state = self.tmp / "state"
        (self.state / "requests").mkdir(parents=True)
        self.runtime = self.tmp / "run"
        self.runtime.mkdir()
        self.conf = self.tmp / "etc" / "remote-control.conf"
        systemctl = self.tmp / "systemctl"
        systemctl.write_text(f"#!/bin/sh\necho \"$@\" >> '{self.tmp / 'systemctl.log'}'\n")
        systemctl.chmod(0o755)
        env = {"DEDE_ADMIN_STATE": str(self.state), "DEDE_REMOTE_CONTROL_CONFIG": str(self.conf),
               "DEDE_REMOTE_RUNTIME": str(self.runtime), "DEDE_REMOTE_BIN": str(LIBEXEC / "dede-remote"),
               "DEDE_SYSTEMCTL": str(systemctl), "DEDE_VIRTUAL_SYNC": str(LIBEXEC / "dede-virtual-sync")}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in old.items()])
        self.apply = load("dede_admin_apply_remote", LIBEXEC / "dede-admin-apply")
        self.remote = load("dede_remote_check", LIBEXEC / "dede-remote")

    def request(self, request_id="0" * 31 + "1", **body):
        (self.state / "requests" / f"{request_id}.json").write_text(json.dumps({"id": request_id, **body}))
        self.apply.main()
        return json.loads((self.state / "results" / f"{request_id}.json").read_text())

    def fake_daemon(self, answer):
        """Answer the next learn request like dede-remote does."""
        def run():
            learn = self.runtime / "learn"
            for _ in range(100):
                if learn.exists():
                    request = json.loads(learn.read_text())
                    learn.unlink()
                    (self.runtime / "learned.json").write_text(json.dumps({"id": request["id"], **answer}))
                    return
                time.sleep(0.05)
        thread = threading.Thread(target=run)
        thread.start()
        return thread

    def test_volume(self):
        self.assertTrue(self.request(kind="volume", start=30, max=70)["ok"])
        self.assertEqual(self.remote.read_config(self.conf)["max"], 70)
        self.assertIn("restart --no-block dede-remote.service", (self.tmp / "systemctl.log").read_text())
        for start, maximum in ((80, 70), (0, 5), (-1, 50), ("30", 70), (30, 101)):
            self.assertEqual(self.request(kind="volume", start=start, max=maximum)["error"], "bad-request")

    def test_learn_assigns_the_pressed_key(self):
        thread = self.fake_daemon({"code": 115, "key": "KEY_VOLUMEUP", "device": "1d57:ad03",
                                   "device_name": "G10S\x1b[31m"})
        result = self.request(kind="remote-learn", action="volume-up")
        thread.join()
        self.assertEqual((result["ok"], result["key"], result["device_name"]),
                         (True, "KEY_VOLUMEUP", "G10S[31m"))
        self.assertEqual(self.remote.read_config(self.conf)["keys"], {115: "volume-up"})
        # The same key for another action moves it; one key, one action.
        thread = self.fake_daemon({"code": 115, "key": "KEY_VOLUMEUP", "device": "1d57:ad03"})
        self.assertTrue(self.request("0" * 31 + "2", kind="remote-learn", action="channel-up")["ok"])
        thread.join()
        self.assertEqual(self.remote.read_config(self.conf)["keys"], {115: "channel-up"})
        # Another remote: the old remote's keys are forgotten.
        thread = self.fake_daemon({"code": 28, "key": "KEY_ENTER", "device": "0b05:1234"})
        self.assertTrue(self.request("0" * 31 + "3", kind="remote-learn", action="ok")["ok"])
        thread.join()
        config = self.remote.read_config(self.conf)
        self.assertEqual((config["device"], config["keys"]), ("0b05:1234", {28: "ok"}))

    def test_learn_without_a_key_press(self):
        self.remote.LEARN_TIMEOUT_S = 0
        self.apply.load_module = lambda name, path: self.remote
        self.assertEqual(self.request(kind="remote-learn", action="ok")["error"], "no-key")
        self.assertEqual(self.request(kind="remote-learn", action="shutdown")["error"], "bad-request")

    def test_clear(self):
        self.conf.parent.mkdir()
        self.conf.write_text("DEVICE=1d57:ad03\nKEY_115=volume-up\nKEY_28=ok\n")
        self.assertTrue(self.request(kind="remote-clear", action="ok")["ok"])
        self.assertEqual(self.remote.read_config(self.conf)["keys"], {115: "volume-up"})
        self.assertTrue(self.request("0" * 31 + "2", kind="remote-clear", all=True)["ok"])
        self.assertEqual(self.remote.read_config(self.conf)["device"], None)


if __name__ == "__main__":
    unittest.main()
