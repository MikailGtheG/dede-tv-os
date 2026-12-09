"""Publish to the skin: the administration's setup code and address, and
the guard's short notice when the internet goes away or comes back. Also
keeps the chosen sound output (audio.py), handles the channel keys (keys.py,
own channels only while offline: offline.py) and closes an untouched
channel list."""
import os
import re
import time

import xbmc
import xbmcgui
import xbmcvfs

import audio
import keys
import offline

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
    def __init__(self, channel_keys):
        super().__init__()
        self.keys = channel_keys

    def onNotification(self, sender, method, data):
        if sender == "dede":
            self.keys.handle(method.partition(".")[2], xbmc.getInfoLabel("ListItem.ChannelNumberLabel"))
        elif method == "Player.OnPlay":
            self.keys.on_play(data)


def run():
    home = xbmcgui.Window(HOME_WINDOW)
    own = offline.Offline(
        xbmc.executeJSONRPC, xbmc.executebuiltin, home,
        xbmcvfs.translatePath("special://profile/keymaps/dede-offline.xml"),
        lambda text: xbmc.log(text, xbmc.LOGINFO))
    monitor = Monitor(keys.Keys(
        own, xbmc.executeJSONRPC, xbmc.executebuiltin,
        # While Kodi switches it still names the old channel as playing.
        lambda: xbmc.getCondVisibility("PVR.IsPlayingTV + Player.HasVideo + !Player.Caching"),
        lambda text: xbmc.log(text, xbmc.LOGINFO)))
    shown = None
    tone = os.path.join(xbmcvfs.translatePath("special://temp/"), "dede-test-tone.wav")
    tested, tick = None, 0
    while not monitor.abortRequested():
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
        notice = read_notice()
        if notice != home.getProperty("dede.notice"):
            home.setProperty("dede.notice", notice)
        try:
            own.update(offline.read_offline(NOTICE_FILE))
        except (OSError, ValueError, TypeError, AttributeError) as error:
            xbmc.log(f"DEDE_OFFLINE: {type(error).__name__}", xbmc.LOGWARNING)
        if xbmc.getCondVisibility(f"Window.IsActive(pvrosdchannels) + System.IdleTime({LIST_IDLE_S})"):
            xbmc.executebuiltin("Dialog.Close(pvrosdchannels)")
            xbmc.log(f"DEDE_LIST: closed after {LIST_IDLE_S} s without a key", xbmc.LOGINFO)
        if monitor.waitForAbort(1):
            break
    home.clearProperty("dede.setup.code")
    home.clearProperty("dede.setup.url")
    home.clearProperty("dede.notice")
    own.update(False)


if __name__ == "__main__":
    run()
