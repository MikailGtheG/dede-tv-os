#!/usr/bin/env python3
"""Regression tests for dede-tv-guard (remote-control state C)."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import socket
import sys
import unittest
import tempfile
from unittest.mock import patch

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
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.request = Path(tmp) / "channel-request"
        self.enterContext(patch.object(guard_module, "REQUEST", self.request))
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
        self.assertTrue(self.guard.failing)
        for _ in range(guard_module.RECOVERY_STABLE_S // 2 + 1):
            self.kodi.position += 2000
            self.guard.tick()
            self.clock.now += 2
        self.assertFalse(self.guard.failing)
        self.assertEqual(self.guard.attempts, 0)

    def test_transient_recovery_preserves_failure_history(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 4}))
        self.run_for(30, step=1)
        since = self.guard.failing_since
        self.assertIsNotNone(since)
        self.kodi.playing = True
        for _ in range(5):
            self.kodi.position += 2000
            self.guard.tick()
            self.clock.now += 2
        self.assertEqual(self.guard.failing_since, since)
        self.kodi.playing = False
        self.guard.tick()
        self.assertIsNone(self.guard.healthy_since)
        self.assertEqual(self.guard.failing_since, since)

    def test_constant_live_clock_does_not_restart_channel(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 2}))
        self.kodi.playing = True
        self.run_for(28, step=2)
        self.assertEqual(self.kodi.opened(), [])
        self.run_for(10, step=2)
        self.assertEqual(self.kodi.opened(), [])

    def test_clock_that_stops_after_running_restarts_channel(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 2}))
        self.kodi.playing = True
        self.clock.now += guard_module.OPEN_GRACE_S
        for _ in range(10):
            self.kodi.position += 2000
            self.guard.tick()
            self.clock.now += 2
        self.assertEqual(self.kodi.opened(), [])
        self.run_for(guard_module.FROZEN_S + 4)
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

    def test_channel_key_after_eof_wins_before_onplay(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 70}))
        self.guard.on_notification({"method": "Player.OnStop", "params": {"data": {"end": True}}})
        self.clock.now += 0.138
        self.request.write_text(f"{self.clock.now} 10")
        self.run_for(guard_module.OPEN_GRACE_S - 1, step=1)
        self.assertEqual(self.guard.target, 10)
        self.assertEqual(self.kodi.opened(), [], "do not interrupt the viewer's open")
        self.run_for(10, step=1)
        self.assertEqual(self.kodi.opened(), [10], "retry only the new channel")

    def test_old_channel_stop_after_new_play_is_ignored(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 10}))
        self.guard.on_notification({"method": "Player.OnStop", "params": {"data": {
            "end": True, "item": {"type": "channel", "id": 70}}}})
        self.guard.tick()
        self.assertEqual(self.kodi.opened(), [])

    def test_stale_or_invalid_requests_do_not_block_natural_continuation(self):
        for request in ("999 10", "1001 10", "invalid"):
            with self.subTest(request=request):
                self.guard.on_notification(on_play({"type": "channel", "id": 70}))
                self.request.write_text(request)
                if request == "1001 10":
                    self.clock.now += guard_module.OPEN_GRACE_S + 1
                self.guard.on_notification({"method": "Player.OnStop", "params": {"data": {"end": True}}})
                self.kodi.calls.clear()
                self.guard.tick()
                self.assertEqual(self.kodi.opened(), [70])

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

class FakeChannels:
    def __init__(self, by_number):
        self.by_number = by_number

    def get(self):
        return self.by_number


class FakeDead:
    def __init__(self, dead=None):
        self.dead, self.saved = dict(dead or {}), []

    def get(self):
        return self.dead

    def protected(self, key, now):
        return False

    def save(self, dead):
        self.dead = dict(dead)
        self.saved.append(dict(dead))


class DeadKodi(FakeKodi):
    """Internet channels 1-4 (ids 11-14), own channel 5 (id 50)."""

    def __call__(self, method, params=None, timeout=5.0):
        if method == "PVR.GetChannelDetails":
            self.calls.append((method, params))
            return {"channeldetails": {"channelnumber": params["channelid"] - 10}}
        if method == "PVR.GetChannels" and params.get("channelgroupid") == "alltv":
            self.calls.append((method, params))
            return {"channels": [{"channelid": 10 + n, "channelnumber": n} for n in range(1, 5)]
                    + [{"channelid": 50, "channelnumber": 5}]}
        return super().__call__(method, params, timeout)


class DeadChannelTests(unittest.TestCase):
    def setUp(self):
        self.kodi = DeadKodi()
        self.clock = Clock()
        self.answers = {f"http://tv.example/{n}.m3u8": True for n in range(1, 5)}
        self.source = True
        self.dead = FakeDead()
        self.guard = guard_module.Guard(
            call=self.kodi, clock=self.clock, probe=lambda: self.source, notify=lambda kind: None,
            channels=FakeChannels({n: (f"iptv:c{n}", f"http://tv.example/{n}.m3u8") for n in range(1, 5)}),
            alive=lambda url: self.answers[url], dead=self.dead, wall=lambda: 1_765_000_000,
            worker=guard_module.Inline(), sleep=lambda s: None)
        self.logs = []
        guard_module.log = self.logs.append

    def fail_to_open(self, channelid):
        self.guard.on_notification(on_play({"type": "channel", "id": channelid}))
        self.kodi.window = guard_module.WINDOW_OK_DIALOG
        self.guard.tick()
        self.kodi.window = guard_module.WINDOW_FULLSCREEN
        self.clock.now += 2
        self.guard.tick()

    def test_late_failure_cannot_interrupt_a_working_player(self):
        from concurrent.futures import Future
        from unittest.mock import Mock
        future = Future()
        self.guard.worker = Mock()
        self.guard.worker.submit.return_value = future
        self.fail_to_open(12)
        self.kodi.playing = True
        future.set_result(True)
        self.guard.tick()
        self.assertEqual(self.dead.saved, [])
        self.assertEqual(self.kodi.opened(), [])

    def test_explicit_retry_restores_playing_channel(self):
        self.dead.dead = {"iptv:c2": 1}
        self.guard.offline = True
        self.guard.on_notification(on_play({"type": "channel", "id": 12}))
        self.kodi.playing = True
        self.run_for(4)
        self.assertIn("iptv:c2", self.dead.dead)
        self.run_for(6)
        self.assertFalse(self.guard.offline)
        self.assertEqual(self.dead.dead, {})

    def test_three_definitive_failures_required(self):
        from unittest.mock import Mock
        for replies, expected in (([False, True], None), ([None], None),
                                  ([False, False, True], None), ([False] * 3, "gone")):
            self.guard.alive = Mock(side_effect=replies)
            self.assertEqual(self.guard.gone("example"), expected)
            self.assertEqual(self.guard.alive.call_count, len(replies))

    def test_reordered_duplicate_ids_keep_original_keys(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            lib = guard_module.dede_lineup
            h, entries = lib.parse_m3u('#EXTINF:-1 tvg-id="X",HD\nhttp://hd\n'
                                       '#EXTINF:-1 tvg-id="X",SD\nhttp://sd\n')
            entries = lib.assign(entries, [], {"order": ["iptv:X#2", "iptv:X"], "blocked": set()})
            (root / "list").write_text(lib.render_m3u(h, entries))
            (root / "summary").write_text(lib.summary(entries))
            with patch.object(lib, "SUMMARY", root / "summary"):
                self.assertEqual(guard_module.Channels(root / "list").get()[1], ("iptv:X#2", "http://sd"))

    def test_recheck_at_two_five_and_fifteen_minutes(self):
        from unittest.mock import Mock
        self.guard.alive = Mock(return_value=False)
        self.dead.dead = {"iptv:c2": 1000}
        self.guard.wall = self.clock
        for seconds, count in [(119, 0), (120, 1), (250, 1), (300, 2), (890, 2), (900, 3)]:
            self.clock.now = 1000 + seconds
            self.guard.revive(self.clock.now)
            self.assertEqual(self.guard.alive.call_count, count)

    def test_dead_channel_noted_and_next_one_opened_at_once(self):
        self.answers["http://tv.example/2.m3u8"] = False
        self.fail_to_open(12)
        self.assertEqual(self.dead.dead, {"iptv:c2": 1_765_000_000})
        self.assertEqual(self.kodi.opened(), [13])
        self.assertIn("channel 2 dead, skipped until it answers again", self.logs)

    def test_next_channel_skips_dead_ones_and_wraps(self):
        self.dead.dead = {"iptv:c1": 1}
        self.answers["http://tv.example/4.m3u8"] = False
        self.fail_to_open(14)
        self.assertEqual(self.kodi.opened(), [50])
        self.dead.dead["iptv:c4"] = 1
        self.kodi.calls.clear()
        self.guard.next_channel(self.clock.now, 5)
        self.assertEqual(self.kodi.opened(), [12])

    def run_for(self, seconds, step=2):
        end = self.clock.now + seconds
        while self.clock.now < end:
            self.guard.tick()
            self.clock.now += step

    def test_buffering_with_answering_address_is_not_greyed_early(self):
        # Opa's TV: channel 9 kept "loading" with 391 retries in 6.5 hours.
        self.guard.on_notification(on_play({"type": "channel", "id": 12}))
        self.kodi.playing, self.kodi.caching = True, True
        self.run_for(guard_module.STALL_S + guard_module.GIVE_UP_S + 10)
        self.assertEqual(self.dead.saved, [])
        self.assertEqual(set(self.kodi.opened()), {12})

    def test_channel_that_never_opens_is_not_greyed_early(self):
        self.fail_to_open(12)
        self.run_for(guard_module.GIVE_UP_S + 4)
        self.assertEqual(self.dead.saved, [])
        self.assertEqual(set(self.kodi.opened()), {12})

    def test_long_buffering_with_answering_address_is_skipped_once(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 12}))
        self.kodi.playing, self.kodi.caching = True, True
        self.run_for(guard_module.STUCK_AFTER_S + 120)
        self.assertEqual(list(self.dead.dead), ["iptv:c2"])
        self.assertIn(13, self.kodi.opened())
        # Channel 3 fails the same way: a general fault, so it stays.
        self.run_for(guard_module.STUCK_AFTER_S + 120)
        self.assertEqual(list(self.dead.dead), ["iptv:c2"])
        self.assertEqual(self.kodi.opened()[-1], 13)

    def test_channel_that_never_opens_is_skipped_after_minutes(self):
        self.fail_to_open(12)
        self.run_for(guard_module.STUCK_AFTER_S + 120)
        self.assertEqual(list(self.dead.dead), ["iptv:c2"])
        self.assertEqual(self.kodi.opened()[-1], 13)

    def test_stuck_channel_is_not_revived_before_its_hold(self):
        from unittest.mock import Mock
        self.guard.alive = Mock(return_value=True)
        self.dead.dead = {"iptv:c2": 1000}
        self.guard.stuck = {"iptv:c2": 1000}
        self.guard.wall = self.clock
        self.clock.now = 1000 + guard_module.STUCK_HOLD_S - 10
        self.guard.revive(self.clock.now)
        self.assertEqual(self.guard.alive.call_count, 0)
        self.clock.now = 1000 + guard_module.STUCK_HOLD_S
        self.guard.revive(self.clock.now)
        self.assertGreater(self.guard.alive.call_count, 0)

    def test_no_picture_during_an_outage_is_no_dead_channel(self):
        self.source = False
        self.guard.on_notification(on_play({"type": "channel", "id": 12}))
        self.kodi.playing, self.kodi.caching = True, True
        self.run_for(guard_module.STALL_S + guard_module.GIVE_UP_S + 10)
        self.assertEqual(self.dead.saved, [])
        self.assertEqual(self.kodi.opened()[-1], 50)  # own channel instead

    def test_own_channel_without_picture_is_retried_not_skipped(self):
        self.guard.on_notification(on_play({"type": "channel", "id": 50}))
        self.kodi.playing, self.kodi.caching = True, True
        self.run_for(guard_module.STALL_S + guard_module.GIVE_UP_S + 10)
        self.assertEqual(self.dead.saved, [])

    def test_answering_address_is_not_dead(self):
        self.fail_to_open(12)
        self.assertEqual(self.dead.saved, [])
        self.assertEqual(self.kodi.opened(), [])

    def test_unreachable_source_is_no_dead_channel(self):
        self.answers["http://tv.example/2.m3u8"] = False
        self.source = False
        self.fail_to_open(12)
        self.assertEqual(self.dead.saved, [])

    def test_local_channel_number_collision_never_greyed(self):
        self.kodi.own = [{"channelid": 12, "channelnumber": 2}]
        self.answers["http://tv.example/2.m3u8"] = False
        self.fail_to_open(12)
        self.run_for(180)
        self.assertEqual(self.dead.saved, [])
        self.assertEqual(set(self.kodi.opened()), {12})

    def test_own_channel_is_never_noted_dead(self):
        self.fail_to_open(50)
        self.assertEqual(self.dead.saved, [])

    def test_waits_for_opening_without_kodi_giving_up(self):
        self.answers["http://tv.example/2.m3u8"] = False
        self.guard.on_notification(on_play({"type": "channel", "id": 12}))
        self.clock.now += guard_module.OPEN_GRACE_S - 4
        self.guard.tick()
        self.assertEqual(self.dead.saved, [])
        self.clock.now += 6
        self.guard.tick()
        self.assertIn("iptv:c2", self.dead.dead)

    def test_dead_channel_comes_back_after_answering_twice(self):
        self.dead.dead = {"iptv:c2": 1, "iptv:c3": 1, "iptv:gone": 1}
        self.answers["http://tv.example/3.m3u8"] = False
        self.clock.now += guard_module.REVIVE_EVERY_S
        self.guard.revive(self.clock.now)
        self.assertEqual(self.dead.dead, {"iptv:c3": 1, "iptv:gone": 1})
        self.assertIn("channel 2 answers again", self.logs)

    def test_one_answer_is_not_enough_to_come_back(self):
        self.dead.dead = {"iptv:c2": 1}
        replies = iter([True, False])
        self.guard.alive = lambda url: next(replies)
        self.clock.now += guard_module.REVIVE_EVERY_S
        self.guard.revive(self.clock.now)
        self.assertEqual(self.dead.saved, [])

    def test_viewer_leaving_during_the_check_is_not_switched(self):
        import concurrent.futures
        later = concurrent.futures.Future()

        class Worker:
            def submit(self, job, *args):
                later.args = args
                return later

        self.guard.worker = Worker()
        self.answers["http://tv.example/2.m3u8"] = False
        self.fail_to_open(12)
        self.assertEqual(self.dead.saved, [])
        # Kodi's error dialogs are still closed while the address is checked.
        self.kodi.window = guard_module.WINDOW_OK_DIALOG
        self.guard.tick()
        self.assertEqual(self.kodi.count("Input.Back"), 2)
        self.kodi.window = guard_module.WINDOW_FULLSCREEN
        self.guard.on_notification(on_play({"type": "channel", "id": 13}))
        later.set_result(self.guard.gone(*later.args))
        self.guard.tick()
        self.assertEqual(self.dead.saved, [])
        self.assertEqual(self.kodi.opened(), [])

    def test_no_revival_checks_before_their_time(self):
        self.dead.dead = {"iptv:c2": 1}
        self.guard.alive = lambda url: self.fail("probed too early")
        self.guard.revive(self.clock.now + 60)


class ChannelAliveTests(unittest.TestCase):
    def serve(self, body, status=200):
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_hls_playlist_answers(self):
        base = self.serve(b"#EXTM3U\n#EXT-X-VERSION:3\n")
        self.assertTrue(guard_module.channel_alive(base + "/live/index.m3u8"))

    def test_error_page_instead_of_playlist_is_dead(self):
        base = self.serve(b"<html>gone</html>")
        self.assertFalse(guard_module.channel_alive(base + "/live/index.m3u8"))

    def test_http_error_is_dead(self):
        base = self.serve(b"", status=404)
        self.assertFalse(guard_module.channel_alive(base + "/x.m3u8"))

    def test_provider_rejection_is_inconclusive(self):
        base = self.serve(b"", status=403)
        self.assertIsNone(guard_module.channel_alive(base + "/live"))
        with tempfile.TemporaryDirectory() as d:
            config = Path(d) / "iptv"
            config.write_text("M3U_URL=" + base + "/list")
            with patch.object(guard_module, "IPTV_CONFIG", config):
                self.assertIsNone(guard_module.source_reachable())

    def test_refused_connection_is_inconclusive(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.assertIsNone(guard_module.channel_alive(f"http://127.0.0.1:{port}/x.m3u8", timeout=2))


class ViewingTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.wall = [1_765_000_000.0]
        self.viewing = guard_module.Viewing(self.dir, wall=lambda: self.wall[0])
        self.names = {11: (1, "iptv:trt1", "TRT 1"), 50: (5, "own:Film", "Film, \"neu\"")}

    def play(self, channel, seconds, step=2):
        for _ in range(int(seconds / step)):
            self.wall[0] += step
            self.viewing.add(channel, step, self.names.__getitem__)

    def rows(self, month="2025-12"):
        import csv
        with open(self.dir / f"viewing-{month}.csv", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))

    def test_one_line_per_channel_and_five_minutes(self):
        self.play(11, 700)
        self.play(50, 60)
        self.play(None, 30)
        rows = self.rows()
        self.assertEqual([(r["number"], r["key"], r["seconds"]) for r in rows],
                         [("1", "iptv:trt1", "300"), ("1", "iptv:trt1", "300"),
                          ("1", "iptv:trt1", "100"), ("5", "own:Film", "60")])
        self.assertEqual(rows[3]["name"], 'Film, "neu"')
        self.assertEqual(int(rows[1]["start"]) - int(rows[0]["start"]), 300)
        self.assertEqual(rows[0]["start_utc"], "2025-12-06T05:46:40Z")
        self.assertEqual((self.dir / "viewing-2025-12.csv").stat().st_mode & 0o777, 0o640)

    def test_nothing_counted_without_a_picture(self):
        self.play(None, 600)
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_old_months_go(self):
        for month in ("2024-10", "2024-11", "2024-12", "2025-11", "notes"):
            (self.dir / f"viewing-{month}.csv").write_text("x\n")
        self.play(11, 10)
        self.play(None, 2)
        left = sorted(p.name for p in self.dir.iterdir())
        self.assertEqual(left, ["viewing-2024-12.csv", "viewing-2025-11.csv", "viewing-2025-12.csv",
                                "viewing-notes.csv"])

    def test_guard_counts_only_while_the_picture_runs(self):
        kodi, clock = FakeKodi(), Clock()

        class Stats:
            seen = []

            def add(self, channel, seconds, describe):
                self.seen.append((channel, seconds))

        stats = Stats()
        guard = guard_module.Guard(call=kodi, clock=clock, stats=stats)
        guard.on_notification(on_play({"type": "channel", "id": 4}))
        kodi.playing = True
        for _ in range(3):
            kodi.position += 2000
            guard.tick()
            clock.now += 2
        kodi.playing = False
        guard.tick()
        self.assertEqual(stats.seen, [(4, 0.0), (4, 2.0), (4, 2.0), (None, 2.0)])


if __name__ == "__main__":
    unittest.main()
