"""Resolve a Dede TV local 24/7 channel to "the film running now, at the right spot".

Called by Kodi when the viewer switches to a local channel (IPTV Simple
stream URL plugin://plugin.video.dede-virtual/?channel=NAME). The schedule
lives in dede-tv-core; this resolver only asks it which file plays now and
where, and hands Kodi that file with a resume point. Nothing runs while
nobody watches, and nothing is transcoded.

With ad breaks the core answers parts: a film part that ends at a break
is published to service.dede-setup (Home properties dede.virtual.file and
dede.virtual.cut, the end in Unix ms), which opens the channel again there
so the spot plays; after the spot the film goes on where it stopped.
"""
import json
import os
import subprocess
import sys
import time
import urllib.parse

CORE = "/usr/local/bin/dede-tv-core"
MEDIA_ROOT = "/srv/dede-tv/media"
HOME = os.environ.get("HOME", "/home/dede")
DB = os.path.join(HOME, ".local", "share", "dede-tv", "channels.db")
DURATIONS = os.path.join(HOME, ".local", "share", "dede-tv", "virtual-durations.json")
SYNC = "/usr/local/libexec/dede-virtual-sync"
# Re-reading the folders on a failed resolve: at most this often, with a
# small probe budget, and never while another sync runs.
RESYNC_STAMP = os.path.join(os.path.dirname(DB), "resync-stamp")
RESYNC_EVERY_S = 600


# Opening a film in its last seconds ends in Kodi's "Playback failed" (it
# reaches the end before the picture starts), e.g. when playback lagged the
# schedule; skipping up to 10 s of an ending is the better trade.
NEAR_END_S = 10.0


class Part(tuple):
    """(file, position_seconds) plus the part's end (Unix ms, or None) and
    whether the player has to stop the file there for a break."""

    def __new__(cls, path, position, until_ms=None, interrupt=False):
        part = super().__new__(cls, (path, position))
        part.until_ms, part.interrupt = until_ms, interrupt
        return part


def current_playback(name, run=subprocess.run, clock=time.monotonic):
    """Return (file, position_seconds) from dede-tv-core, or raise ValueError."""
    if not name or len(name.encode()) > 92 or any(ord(c) < 0x20 for c in name):
        raise ValueError("invalid channel name")
    started = clock()
    # Kodi's Python decodes with the session locale, which can be ASCII;
    # film names like "Üçgen.mp4" would then fail.
    result = run([CORE, "--db", DB, "segment", name, MEDIA_ROOT],
                 capture_output=True, text=True, encoding="utf-8", timeout=8, check=False)
    # Process start-up dominates the call and the core reads the clock near
    # its end, so hand Kodi the position for now: add the whole call time.
    latency = max(0.0, clock() - started)
    if result.returncode != 0:
        raise ValueError("channel not available")
    reply = json.loads(result.stdout)
    request = reply["request"] if "request" in reply else reply
    params = request["params"]
    path = params["item"]["file"]
    # dede-tv-core already validated the file against the approved media root.
    if not isinstance(path, str) or not path.startswith(MEDIA_ROOT + "/"):
        raise ValueError("unexpected media path")
    resume = params["options"]["resume"]
    position = (int(resume["hours"]) * 3600 + int(resume["minutes"]) * 60
                + int(resume["seconds"]) + int(resume["milliseconds"]) / 1000.0)
    until = reply.get("until_ms")
    return Part(path, position + latency, until if isinstance(until, int) else None,
                reply.get("interrupt") is True)


def cached_duration(path):
    """Measured length in seconds from dede-virtual-sync's cache, or None."""
    try:
        with open(DURATIONS, encoding="utf-8") as source:
            cache = json.load(source)
        for key, value in cache.items():
            if key.split("|", 1)[0] == path and isinstance(value, int) and value > 0:
                return value / 1000.0
    except (OSError, ValueError, AttributeError):
        pass
    return None


def duration_seconds(path, position):
    """Kodi honours a resume point only with a total time; use the measured one."""
    length = cached_duration(path)
    return length if length is not None else position + 1.0


def resync_due(now):
    """True at most once per RESYNC_EVERY_S (marks the time)."""
    try:
        last = os.stat(RESYNC_STAMP).st_mtime
    except OSError:
        last = 0.0
    if 0 <= now - last < RESYNC_EVERY_S:
        return False
    try:
        os.close(os.open(RESYNC_STAMP, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))
        os.utime(RESYNC_STAMP, (now, now))
    except OSError:
        pass
    return True


def resynced(name, current, run=subprocess.run, now=time.time):
    """The core's part; once more after re-reading the folders when its file
    is gone (the film optimiser renamed it, or a spot was deleted)."""
    try:
        return current(name)
    except ValueError:
        if not resync_due(now()):
            raise
        env = dict(os.environ, DEDE_VIRTUAL_PROBE_BUDGET_S="10", DEDE_VIRTUAL_SYNC_NOWAIT="1")
        run(["/usr/bin/python3", SYNC], capture_output=True, timeout=45, check=False, env=env)
        return current(name)


def resolve(name, current=current_playback, sleep=time.sleep, run=subprocess.run):
    """(file, position); a film about to end is skipped to its successor.

    Wait for the transition instead and ask the core again.
    """
    part = resynced(name, current, run)
    path, position = part
    length = cached_duration(path)
    if getattr(part, "interrupt", False) and part.until_ms is not None:
        remaining = part.until_ms / 1000.0 - time.time()
    else:
        remaining = None if length is None else length - position
    if remaining is not None and remaining < NEAR_END_S:
        sleep(max(0.0, remaining) + 0.3)
        part = current(name)
    return part


def publish_cut(home, part):
    """Tell service.dede-setup where this film part ends for a break."""
    if getattr(part, "interrupt", False) and part.until_ms is not None:
        home.setProperty("dede.virtual.file", part[0])
        home.setProperty("dede.virtual.cut", str(part.until_ms))
    else:
        home.clearProperty("dede.virtual.cut")
        home.clearProperty("dede.virtual.file")


def channel_from_argv(argv):
    query = urllib.parse.parse_qs(argv[2].lstrip("?")) if len(argv) > 2 else {}
    values = query.get("channel", [])
    return values[0] if len(values) == 1 else ""


def main(argv):
    import xbmc
    import xbmcgui
    import xbmcplugin
    handle = int(argv[1])
    name = channel_from_argv(argv)
    try:
        part = resolve(name)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        xbmc.log(f"DEDE_VIRTUAL: cannot resolve local channel ({type(error).__name__})", xbmc.LOGWARNING)
        xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        return
    path, position = part
    publish_cut(xbmcgui.Window(10000), part)
    item = xbmcgui.ListItem(label=name, path=path)
    tag = item.getVideoInfoTag()
    tag.setTitle(name)
    if position >= 1.0:
        tag.setResumePoint(position, duration_seconds(path, position))
    kind = " (ad)" if os.path.dirname(path).endswith("/werbung") else ""
    xbmc.log(f"DEDE_VIRTUAL: {name} -> {os.path.basename(path)}{kind} @ {position:.1f}s", xbmc.LOGINFO)
    xbmcplugin.setResolvedUrl(handle, True, item)


if __name__ == "__main__":
    main(sys.argv)
