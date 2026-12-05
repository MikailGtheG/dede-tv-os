"""Video frames for the console's live picture (dede-live).

Kodi hands its rendered video over (RenderCapture) while dede-live marks
the picture as wanted. A grab of the X screen only saw a frozen buffer on
real graphics, where Kodi flips pages.
"""
import os
import socket
import time

RUNTIME = os.environ.get("DEDE_LIVE_RUNTIME", "/run/dede-live")
WANTED = os.path.join(RUNTIME, "wanted")
FEED = os.path.join(RUNTIME, "feed.sock")
WIDTH, HEIGHT = 640, 360
FPS = 10
IDLE_S = 10


def wanted(path=None, now=None):
    try:
        age = (time.time() if now is None else now) - os.stat(path or WANTED).st_mtime
    except OSError:
        return False
    return 0 <= age < IDLE_S


def fit(aspect):
    """(width, height) of the picture inside 640x360, even numbers."""
    if not aspect or aspect <= 0:
        return WIDTH, HEIGHT
    if aspect >= WIDTH / HEIGHT:
        return WIDTH, max(2, min(HEIGHT, round(WIDTH / aspect / 2) * 2))
    return max(2, min(WIDTH, round(HEIGHT * aspect / 2) * 2)), HEIGHT


def letterbox(image, width, height):
    """BGRA `image` of width x height centred on a black 640x360 frame."""
    if (width, height) == (WIDTH, HEIGHT):
        return bytes(image)
    frame = bytearray(WIDTH * HEIGHT * 4)
    left, top = (WIDTH - width) // 2, (HEIGHT - height) // 2
    row = width * 4
    for y in range(height):
        start = ((top + y) * WIDTH + left) * 4
        frame[start:start + row] = image[y * row:(y + 1) * row]
    return bytes(frame)


BLACK = bytes(WIDTH * HEIGHT * 4)


def run(monitor, capture_factory, playing):
    """Send frames while wanted; black (twice a second) without video."""
    sender = None
    capture = None
    while not monitor.abortRequested():
        if not wanted():
            if sender is not None:
                sender.close()
                sender = None
            if monitor.waitForAbort(0.5):
                break
            continue
        started = time.monotonic()
        try:
            if sender is None:
                sender = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sender.settimeout(5)
                sender.connect(FEED)
            frame, pause = BLACK, 0.5
            if playing():
                if capture is None:
                    capture = capture_factory()
                width, height = fit(capture.getAspectRatio())
                capture.capture(width, height)
                image = capture.getImage(1000)
                if image and len(image) == width * height * 4:
                    frame, pause = letterbox(image, width, height), 1 / FPS
            sender.sendall(frame)
        except OSError:
            if sender is not None:
                sender.close()
            sender, pause = None, 2
        if monitor.waitForAbort(max(0.0, pause - (time.monotonic() - started))):
            break
    if sender is not None:
        sender.close()
