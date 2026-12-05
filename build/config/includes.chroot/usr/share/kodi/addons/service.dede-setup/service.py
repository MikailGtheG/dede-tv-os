"""Publish to the skin: the administration's setup code and address, and
the guard's short notice when the internet goes away or comes back. Also
keeps the chosen sound output (audio.py) and feeds the console's live
picture (live.py)."""
import os
import re
import threading
import time

import xbmc
import xbmcgui
import xbmcvfs

import audio
import live

CODE_FILE = "/run/dede-tv-admin/setup-code"
PORT = 8080
HOME_WINDOW = 10000
NOTICE_FILE = "/run/dede-tv-guard/notice"
NOTICE_S = 10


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


def run():
    monitor = xbmc.Monitor()
    home = xbmcgui.Window(HOME_WINDOW)
    shown = None
    player = xbmc.Player()
    threading.Thread(target=live.run, args=(monitor, xbmc.RenderCapture, player.isPlayingVideo,
                                            lambda text: xbmc.log(text, xbmc.LOGINFO)),
                     daemon=True).start()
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
        if monitor.waitForAbort(1):
            break
    home.clearProperty("dede.setup.code")
    home.clearProperty("dede.setup.url")
    home.clearProperty("dede.notice")


if __name__ == "__main__":
    run()
