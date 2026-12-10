#!/usr/bin/env python3
"""Regression tests for dede-tv-guard (remote-control state C)."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import socket
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "build/config/includes.chroot/usr/local/lib/dede-tv"
os.environ["DEDE_TV_LIB"] = str(LIB)
sys.path.insert(0, str(LIB))
import dede_kodi_rpc  # noqa: E402

loader = importlib.machinery.SourceFileLoader(
    "dede_tv_guard", str(ROOT / "build/config/includes.chroot/usr/local/libexec/dede-tv-guard"))
spec = importlib.util.spec_from_loader(loader.name, loader)
guard_module = importlib.util.module_from_spec(spec)
loader.exec_module(guard_module)


class FakeKodi:
    def __init__(self):
        self.window = guard_module.WINDOW_FULLSCREEN
        self.playing = False
        self.position = 0
        self.caching = False
        self.calls = []
        # Own channels as Kodi sorts them (last watched first).
        self.own = [{"channelid": 51, "channelnumber": 7, "lastplayed": "2026-12-01"},
                    {"channelid": 50, "channelnumber": 5, "lastplayed": ""}]

    def __call__(self, method, params=None, timeout=5.0):
        self.calls.append((method, params))
        if method == "GUI.GetProperties":
            return {"currentwindow": {"id": self.window}}
        if method == "Player.GetActivePlayers":
            return [{"playerid": 1, "type": "video"}] if self.playing else []
        if method == "Player.GetProperties":
            ms = self.position
            return {"time": {"hours": 0, "minutes": ms // 60000,
                             "seconds": ms // 1000 % 60, "milliseconds": ms % 1000}}
        if method == "XBMC.GetInfoBooleans":
            return {"Player.Caching": self.caching}
        if method == "PVR.GetChannelGroups":
            return {"channelgroups": [{"channelgroupid": 1, "label": "Alle Sender"},
                                      {"channelgroupid": 7, "label": "Eigene Sender"}]}
        if method == "PVR.GetChannels":
            assert params["channelgroupid"] == 7
            return {"channels": list(self.own)}
        if method in ("Player.Open", "Input.Back", "GUI.SetFullscreen"):
            return "OK"
        raise AssertionError(method)

    def opened(self):
        return [p["item"]["channelid"] for m, p in self.calls if m == "Player.Open"]

    def count(self, method):
        return sum(1 for m, _ in self.calls if m == method)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def on_play(item):
    return {"jsonrpc": "2.0", "method": "Player.OnPlay",
            "params": {"data": {"item": item, "player": {"playerid": 1}}, "sender": "xbmc"}}


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.kodi = FakeKodi()
        self.clock = Clock()
        self.guard = guard_module.Guard(call=self.kodi, clock=self.clock)
        self.logs = []
        guard_module.log = self.logs.append

    def run_for(self, seconds, step=2):
        end = self.clock.now + seconds
        while self.clock.now < end:
            self.guard.tick()
            self.clock.now += step

    def test_dead_channel_retried_with_bounded_backoff(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 90}))
        self.kodi.window = guard_module.WINDOW_HOME
        self.run_for(400, step=1)
        opens = [t for t in self.kodi.opened()]
        self.assertTrue(opens and set(opens) == {90})
        # 5, 10, 20, 40, 60, 60, ... seconds apart => about 9 retries in 400 s.
        self.assertTrue(6 <= len(opens) <= 10, len(opens))
        self.assertTrue(any("external stream unavailable" in line for line in self.logs))

    def test_no_retry_before_first_backoff(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 3}))
        self.kodi.window = guard_module.WINDOW_HOME
        self.run_for(4, step=1)
        self.assertEqual(self.kodi.opened(), [])

    def test_kodi_error_dialog_closed_and_nothing_else_done(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 90}))
        self.kodi.window = guard_module.WINDOW_OK_DIALOG
        self.guard.tick()
        self.assertEqual([m for m, _ in self.kodi.calls], ["GUI.GetProperties", "Input.Back"])

    def test_back_is_never_sent_without_the_error_dialog(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 90}))
        for window in (guard_module.WINDOW_HOME, guard_module.WINDOW_FULLSCREEN,
                       guard_module.WINDOW_CHANNEL_LIST):
            self.kodi.window = window
            self.run_for(30, step=1)
        self.assertEqual(self.kodi.count("Input.Back"), 0)

    def test_open_channel_list_pauses_retries(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 90}))
        self.kodi.window = guard_module.WINDOW_CHANNEL_LIST
        self.run_for(120, step=1)
        self.assertEqual(self.kodi.opened(), [])

    def test_viewer_choice_replaces_target_and_resets_backoff(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 90}))
        self.kodi.window = guard_module.WINDOW_HOME
        self.run_for(80, step=1)
        self.guard.on_notification(on_play({"type": "channel", "id": 6}))
        before = len(self.kodi.opened())
        # The new channel gets its time to open, then the first backoff.
        self.run_for(guard_module.OPEN_GRACE_S + 6, step=1)
        self.assertEqual(self.kodi.opened()[before:], [6])

    def test_own_retry_notification_does_not_reset_backoff(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 90}))
        self.kodi.window = guard_module.WINDOW_HOME
        self.run_for(guard_module.OPEN_GRACE_S + 6, step=1)
        self.guard.on_notification(on_play({"type": "channel", "id": 90}))
        self.assertEqual(self.guard.attempts, 1)

    def test_recovery_returns_to_fullscreen_and_resets(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 4}))
        self.kodi.window = guard_module.WINDOW_HOME
        self.run_for(30, step=1)
        self.kodi.playing = True
        for _ in range(3):
            self.kodi.position += 2000
            self.guard.tick()
            self.clock.now += 2
        self.assertGreaterEqual(self.kodi.count("GUI.SetFullscreen"), 1)
        self.assertFalse(self.guard.failing)
        self.assertEqual(self.guard.attempts, 0)

    def test_frozen_position_restarts_channel(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 2}))
        self.kodi.playing = True
        self.run_for(28, step=2)
        self.assertEqual(self.kodi.opened(), [])
        self.run_for(10, step=2)
        self.assertEqual(self.kodi.opened(), [2])

    def test_endless_buffering_restarts_even_if_programme_clock_advances(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 2}))
        self.kodi.playing = True
        self.kodi.caching = True
        for _ in range(20):
            self.kodi.position += 2000
            self.guard.tick()
            self.clock.now += 2
        self.assertEqual(self.kodi.opened(), [2])

    def test_smooth_playback_never_retried(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 2}))
        self.kodi.playing = True
        for _ in range(200):
            self.kodi.position += 2000
            self.guard.tick()
            self.clock.now += 2
        self.assertEqual(self.kodi.opened(), [])

    def test_non_channel_playback_is_not_retried(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 2}))
        self.guard.on_notification(on_play({"type": "movie", "id": 9}))
        self.kodi.window = guard_module.WINDOW_HOME
        self.run_for(120, step=1)
        self.assertEqual(self.kodi.opened(), [])

    def test_natural_end_continues_at_once_without_failure(self):
        # A local 24/7 channel's film ended: open the channel again right
        # away (next film), no 5 s backoff, no "unavailable" message.
        self.guard.on_notification(on_play({"type": "channel", "id": 5}))
        self.guard.on_notification({"jsonrpc": "2.0", "method": "Player.OnStop",
                                    "params": {"data": {"end": True, "item": {"type": "channel", "id": 5}}}})
        self.kodi.window = guard_module.WINDOW_HOME
        self.guard.tick()
        self.assertEqual(self.kodi.opened(), [5])
        self.assertFalse(any("unavailable" in line for line in self.logs))
        self.assertTrue(any("programme item ended, continuing" in line for line in self.logs))

    def test_slow_continuation_is_not_opened_twice(self):
        # Seen in a one-core VM: the next film needed more than 2 s, the
        # guard called the channel unavailable and opened it again, which
        # aborted the first attempt and ended in a loop.
        self.guard.on_notification(on_play({"type": "channel", "id": 1}))
        self.guard.on_notification({"jsonrpc": "2.0", "method": "Player.OnStop",
                                    "params": {"data": {"end": True}}})
        self.kodi.window = guard_module.WINDOW_HOME
        self.run_for(guard_module.OPEN_GRACE_S - 1, step=1)
        self.assertEqual(self.kodi.opened(), [1])
        self.assertFalse(any("unavailable" in line for line in self.logs))
        self.kodi.playing = True
        self.run_for(10, step=1)
        self.assertEqual(self.kodi.opened(), [1])

    def test_viewer_choice_gets_time_to_open(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 7}))
        self.kodi.window = guard_module.WINDOW_HOME
        self.run_for(guard_module.OPEN_GRACE_S - 1, step=1)
        self.assertEqual(self.kodi.opened(), [])
        self.run_for(10, step=1)
        self.assertEqual(self.kodi.opened(), [7])

    def test_user_stop_or_failure_is_not_treated_as_programme_end(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 5}))
        self.guard.on_notification({"method": "Player.OnStop", "params": {"data": {"end": False}}})
        self.kodi.window = guard_module.WINDOW_HOME
        self.guard.tick()
        self.assertEqual(self.kodi.opened(), [])

    def test_new_choice_cancels_pending_continuation(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 5}))
        self.guard.on_notification({"method": "Player.OnStop", "params": {"data": {"end": True}}})
        self.guard.on_notification(on_play({"type": "channel", "id": 2}))
        self.kodi.playing = True
        self.guard.tick()
        self.assertEqual(self.kodi.opened(), [])

    def test_malformed_notifications_ignored(self):
        for document in ({"method": "Player.OnPlay"}, {"method": "Player.OnPlay", "params": None},
                         on_play({"type": "channel", "id": "90"}), {"method": "GUI.OnScreensaverActivated"}):
            self.guard.on_notification(document)
        self.assertIsNone(self.guard.target)


class PersistentConnectionTests(unittest.TestCase):
    def pair(self):
        kodi, client = socket.socketpair()
        return kodi, dede_kodi_rpc.Connection(sock=client)

    def test_replies_matched_and_notifications_queued_on_one_socket(self):
        kodi, connection = self.pair()
        # Kodi sends a notification, a stale reply and a fragment first.
        kodi.sendall(b'{"jsonrpc":"2.0","method":"Player.OnPlay","params":{"data":{"item":{"type":"channel","id":5}}}}'
                     b'{"jsonrpc":"2.0","id":1,"result":"stale"}'
                     b'{"jsonrpc":"2.0","id":50001,"res')
        kodi.sendall(b'ult":{"currentwindow":{"id":12005}}}')
        result = connection.call("GUI.GetProperties", {"properties": ["currentwindow"]})
        self.assertEqual(result, {"currentwindow": {"id": 12005}})
        request = kodi.recv(4096)
        self.assertIn(b'"id":50001', request)
        self.assertEqual([d["method"] for d in connection.notifications()], ["Player.OnPlay"])
        kodi.sendall(b'{"jsonrpc":"2.0","method":"Player.OnStop","params":{}}')
        self.assertEqual([d["method"] for d in connection.notifications(wait=1)], ["Player.OnStop"])
        kodi.close()
        connection.close()

    def test_error_reply_and_timeout(self):
        kodi, connection = self.pair()
        kodi.sendall(b'{"jsonrpc":"2.0","id":50001,"error":{"code":-32601}}')
        with self.assertRaisesRegex(dede_kodi_rpc.RpcError, "-32601"):
            connection.call("Nope")
        with self.assertRaisesRegex(dede_kodi_rpc.RpcError, "no bounded reply"):
            connection.call("Slow", timeout=0.2)
        kodi.close()
        with self.assertRaises(ConnectionError):
            connection.notifications(wait=1)
        connection.close()

    def test_guard_uses_a_single_connection(self):
        source = (ROOT / "build/config/includes.chroot/usr/local/libexec/dede-tv-guard").read_text()
        run = source[source.index("def run():"):]
        self.assertIn("guard.call = connection.call", run)
        self.assertNotIn("rpc(", run)



class FallbackTests(unittest.TestCase):
    """No internet or provider down: own channels instead of no picture."""

    def setUp(self):
        self.kodi = FakeKodi()
        self.clock = Clock()
        self.reachable = False
        self.probes = 0
        self.notices = []
        guard_module.log = lambda message: None

        def probe():
            self.probes += 1
            return self.reachable
        self.guard = guard_module.Guard(call=self.kodi, clock=self.clock, probe=probe,
                                        notify=self.notices.append)

    def run_for(self, seconds, step=2):
        end = self.clock.now + seconds
        while self.clock.now < end:
            self.guard.tick()
            self.clock.now += step

    def start(self, channel):
        self.guard.on_notification(on_play({"type": "channel", "id": channel}))

    def until_fallback(self, limit=120):
        """Ticks until an own channel is opened; it then plays. Seconds taken."""
        started = self.clock.now
        while self.clock.now - started < limit:
            self.guard.tick()
            self.clock.now += 2
            if self.kodi.opened() and self.kodi.opened()[-1] in (50, 51):
                self.kodi.playing = True
                return self.clock.now - started
        self.fail("no fallback")

    def test_unreachable_source_plays_the_last_watched_own_channel(self):
        self.start(3)
        self.run_for(guard_module.OPEN_GRACE_S + 10)
        self.assertEqual(self.kodi.opened()[-1:], [3], "only retries before the fallback time")
        self.until_fallback()
        self.assertEqual(self.kodi.opened()[-1], 51)
        self.assertEqual(self.notices, ["offline"])
        # It plays: nothing else happens, no second notice.
        for _ in range(30):
            self.kodi.position += 2000
            self.guard.tick()
            self.clock.now += 2
        self.assertEqual(self.kodi.opened()[-1], 51)
        self.assertEqual(self.notices, ["offline"])

    def test_dead_channel_with_reachable_source_is_no_outage(self):
        self.reachable = True
        self.start(90)
        self.run_for(200)
        self.assertNotIn(51, self.kodi.opened())
        self.assertNotIn(50, self.kodi.opened())
        self.assertEqual(self.notices, [])
        self.assertGreater(self.probes, 1)

    def test_comeback_is_only_noted_the_channel_stays(self):
        self.start(3)
        self.until_fallback()
        self.assertEqual(self.kodi.opened()[-1], 51)
        self.reachable = True
        for _ in range(60):
            self.kodi.position += 2000
            self.guard.tick()
            self.clock.now += 2
        self.assertEqual(self.notices, ["offline", "online"])
        self.assertEqual(self.kodi.opened()[-1], 51, "no switch back")
        # A brief blip counts once reachable twice in a row only.
        self.assertEqual(self.notices.count("online"), 1)

    def test_viewer_choice_during_outage_falls_back_again_without_new_notice(self):
        self.start(3)
        first = self.until_fallback()
        self.assertLessEqual(first, guard_module.OPEN_GRACE_S + guard_module.FALLBACK_AFTER_S + 4)
        self.kodi.playing = False
        self.start(2)
        again = self.until_fallback()
        self.assertLessEqual(again, guard_module.OPEN_GRACE_S + 4, "outage known: no extra wait")
        self.assertEqual(self.kodi.opened()[-1], 51)
        self.assertEqual(self.notices, ["offline"])

    def test_own_channel_that_does_not_play_is_skipped(self):
        self.start(3)
        self.run_for(60)
        self.start(51)  # the fallback started; it never shows a picture
        self.run_for(guard_module.OPEN_GRACE_S + 30)
        self.assertEqual(self.kodi.opened()[-1], 50)

    def test_own_channel_playing_again_is_a_candidate_again(self):
        # A film change on the own channel looked like a failure; once it
        # plays on, it must not stay excluded (the viewer's next channel
        # choice during the outage fell back to nothing).
        self.start(3)
        self.until_fallback()
        self.guard.tried.add(51)
        for _ in range(3):
            self.kodi.position += 2000
            self.guard.tick()
            self.clock.now += 2
        self.assertNotIn(51, self.guard.tried)

    def test_without_own_channels_it_keeps_retrying(self):
        self.kodi.own = []
        self.start(3)
        self.run_for(120)
        self.assertEqual(set(self.kodi.opened()), {3})
        self.assertEqual(self.notices, ["offline"])

    def test_probe_reads_only_the_m3u_address(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "iptv.conf"
            guard_module.IPTV_CONFIG = config
            self.assertIsNone(guard_module.source_reachable())
            config.write_text("M3U_URL=file:///etc/passwd\n")
            self.assertIsNone(guard_module.source_reachable())
            server = socket.socket()
            server.bind(("127.0.0.1", 0))
            port = server.getsockname()[1]
            server.close()  # nothing listens: refused
            config.write_text(f"M3U_URL=http://127.0.0.1:{port}/list.m3u\n")
            self.assertIs(guard_module.source_reachable(), False)

if __name__ == "__main__":
    unittest.main()
