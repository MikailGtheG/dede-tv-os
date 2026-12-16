"""Publish to the skin: the administration's setup code and address, and
the guard's short notice when the internet goes away or comes back. Also
keeps the chosen sound output (audio.py), handles the channel keys (keys.py,
own channels only while offline: offline.py) and closes an untouched
channel list. The clock line and the Ezan come from prayer.py, ad breaks on
own channels from adbreak.py."""
import os
import queue
import re
import time

import xbmc
import xbmcgui
import xbmcvfs

import adbreak
import audio
import keys
import offline
import prayer

CODE_FILE = "/run/dede-tv-admin/setup-code"
PORT = 8080
HOME_WINDOW = 10000
NOTICE_FILE = "/run/dede-tv-guard/notice"
NOTICE_S = 10
# The channel list closes after this long without a key press.
LIST_IDLE_S = 20


def read_code(path=CODE_FILE):
    """'1234 5678' while a valid code is published, else ''."""
    try:
        with open(path, encoding="ascii") as handle:
            code = handle.read(16).strip()
    except (OSError, UnicodeDecodeError):
        return ""
    if not re.fullmatch(r"[0-9]{8}", code):
        return ""
    return code[:4] + " " + code[4:]


def address(ip):
    if not ip or ip.startswith("127.") or ip == "0.0.0.0":
        return ""
    host = f"[{ip}]" if ":" in ip else ip
    return f"http://{host}:{PORT}"


def read_notice(path=NOTICE_FILE, now=None):
    """'offline' or 'online' during the first NOTICE_S seconds after the
    guard noted it, else ''."""
    try:
        with open(path, encoding="ascii") as handle:
            kind, _, stamp = handle.read(64).strip().partition(" ")
        since = (time.time() if now is None else now) - int(stamp)
    except (OSError, UnicodeDecodeError, ValueError):
        return ""
    return kind if kind in ("offline", "online") and 0 <= since < NOTICE_S else ""


class Monitor(xbmc.Monitor):
    """Only queues: Kodi calls this from another thread, and JSON-RPC from
    there next to the main loop's calls deadlocked the service."""

    def __init__(self):
        super().__init__()
        self.events = queue.Queue()

    def onNotification(self, sender, method, data):
        if sender == "dede" or method in ("Player.OnPlay", "Player.OnAVStart"):
            self.events.put((sender, method, data))


def handle_events(monitor, channel_keys):
    while True:
        try:
            sender, method, data = monitor.events.get_nowait()
        except queue.Empty:
            return
        if sender == "dede":
            channel_keys.handle(method.partition(".")[2], xbmc.getInfoLabel("ListItem.ChannelNumberLabel"))
        elif method == "Player.OnPlay":
            channel_keys.on_play(data)
        else:
            channel_keys.on_av_start()


def run():
    home = xbmcgui.Window(HOME_WINDOW)
    own = offline.Offline(
        xbmc.executeJSONRPC, xbmc.executebuiltin, home,
        xbmcvfs.translatePath("special://profile/keymaps/dede-offline.xml"),
        lambda text: xbmc.log(text, xbmc.LOGINFO))
    channel_keys = keys.Keys(own, xbmc.executeJSONRPC, home,
                             lambda text: xbmc.log(text, xbmc.LOGINFO))
    prayers = prayer.Prayer(lambda method, params: channel_keys.call(method, params), home,
                            lambda text: xbmc.log(text, xbmc.LOGINFO),
                            lambda: xbmc.getLanguage(xbmc.ISO_639_1))
    player = xbmc.Player()
    breaks = adbreak.Breaks(xbmc.executeJSONRPC, home,
                            lambda: player.getPlayingFile() if player.isPlayingVideo() else "",
                            lambda text: xbmc.log(text, xbmc.LOGINFO))
    monitor = Monitor()
    shown = None
    tone = os.path.join(xbmcvfs.translatePath("special://temp/"), "dede-test-tone.wav")
    tested, tick, beat = None, 0, 0
    while not monitor.abortRequested():
        # Keys every quarter second, everything else once a second.
        handle_events(monitor, channel_keys)
        channel_keys.tick(time.monotonic())
        try:
            breaks.tick()
        except (RuntimeError, ValueError, TypeError, AttributeError) as error:
            xbmc.log(f"DEDE_ADS: {type(error).__name__}", xbmc.LOGWARNING)
        beat += 1
        if beat % 4:
            if monitor.waitForAbort(0.25):
                break
            continue
        tick += 1
        if tick % 2 == 0:
            try:
                audio.apply(xbmc.executeJSONRPC, lambda text: xbmc.log(text, xbmc.LOGINFO))
            except (ValueError, TypeError, AttributeError):
                pass
        requested = audio.test_requested(tested)
        if requested is not None:
            tested = requested
            if not os.path.exists(tone):
                audio.write_tone(tone)
            xbmc.playSFX(tone, False)
            xbmc.log("DEDE_AUDIO: test tone", xbmc.LOGINFO)
        code = read_code()
        url = address(xbmc.getIPAddress()) if code else ""
        if (code, url) != shown:
            home.setProperty("dede.setup.url", url)
            home.setProperty("dede.setup.code", code)
            shown = (code, url)
        try:
            prayers.tick()
        except (OSError, ValueError, TypeError, AttributeError) as error:
            xbmc.log(f"DEDE_PRAYER: {type(error).__name__}", xbmc.LOGWARNING)
        notice = read_notice()
        if notice != home.getProperty("dede.notice"):
            home.setProperty("dede.notice", notice)
        try:
            own.update(offline.read_offline(NOTICE_FILE), offline.read_dead())
        except (OSError, ValueError, TypeError, AttributeError) as error:
            xbmc.log(f"DEDE_OFFLINE: {type(error).__name__}", xbmc.LOGWARNING)
        if xbmc.getCondVisibility(f"Window.IsActive(pvrosdchannels) + System.IdleTime({LIST_IDLE_S})"):
            xbmc.executebuiltin("Dialog.Close(pvrosdchannels)")
            xbmc.log(f"DEDE_LIST: closed after {LIST_IDLE_S} s without a key", xbmc.LOGINFO)
        if monitor.waitForAbort(0.25):
            break
    home.clearProperty("dede.setup.code")
    home.clearProperty("dede.setup.url")
    home.clearProperty("dede.notice")
    home.clearProperty("dede.number")
    breaks.clear()
    prayers.stop()
    own.update(False)


if __name__ == "__main__":
    run()
