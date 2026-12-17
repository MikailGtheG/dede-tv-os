#!/usr/bin/env python3
"""End-to-end TV test against a running QEMU guest (P0 acceptance).

Drives the guest only through its virtual keyboard (QEMU monitor
"sendkey") and judges every step from real screen captures:

  0. The start screen shows while the device starts
  1. TV starts by itself and shows channel 01 (no key pressed)
  2. CH+ (Page Up) twice -> 02 -> 03, CH- (Page Down) -> 02
  3. Back on live TV keeps the picture (no Kodi navigation)
  4. OK opens the channel list over the still-visible picture
  5. Down + OK switches to the highlighted channel and closes the list
  6. OK then Back closes the list without switching
  7. Digit 6 switches directly to channel 06
  8. After a Kodi crash (killed by the CI guest) channel 06 returns alone
  9. Dead channel 90: Dede no-picture screen, guard notices, OK plays 01
 10. Source outage (HTTP 503): own channel 05 plays by itself, a channel
     chosen meanwhile falls back to 05, the loss and the return are noted
     and 05 stays until the viewer chooses 01
 11. Kodi hung (SIGSTOP by the CI guest): watchdog restart, 01 returns
 11a. Network link down: 05 again until the link is back, then 01 by key
 12. Local 24/7 channel 05: plays at the scheduled position, continues
     with the next film, and its time runs on while the viewer is away
 12a. Own channel 05 plays without sound sync errors of seconds
 12b. The console's live picture moves (640x360); the sound output
     chosen in the console reaches Kodi, and a test tone plays
 13. Developer mode: on only with the password, the key once, SSH with
     the key only, and off closes SSH again
 14. No capture shows a stock Kodi dialog or splash

Usage: qemu_tv_e2e.py MONITOR_SOCKET OUTPUT_DIR LABEL [tv|persistence|stick]
"persistence" runs the disk scenario instead (run_persistence), "stick" the
installation from a stick that already ran Dede TV (run_stick).
Prints DEDE_E2E lines; exit status 0 only if every step passed.
"""
import base64
import html
import http.client
import json
import os
import socket
import struct
import subprocess
import tempfile
import sys
import re
import time
import urllib.parse
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import check_qemu_channel as channel_check  # noqa: E402
from check_qemu_tv_visual import classify as stock_kodi_check, read_ppm  # noqa: E402

FIRST_PICTURE_TIMEOUT = int(os.environ.get("DEDE_E2E_FIRST_PICTURE_TIMEOUT", "240"))
TOTAL_STEPS = 92
HANG_TIMEOUT = int(os.environ.get("DEDE_E2E_HANG_TIMEOUT", "420"))
PAUSE_FLAG = os.environ.get("DEDE_E2E_PAUSE_FLAG", "/tmp/dede-iptv-outage")
SERIAL_LOG = os.environ.get("DEDE_E2E_SERIAL_LOG", "/dev/null")
ADMIN_URL = os.environ.get("DEDE_E2E_ADMIN_URL", "http://127.0.0.1:18080")
ADMIN_PASSWORD = "Dede-CI-Passwort-1"
UPLOAD_FILM = os.environ.get("DEDE_E2E_UPLOAD_FILM", "")
# The guest reaches the runner's test IPTV server as 10.0.2.2 (QEMU user net).
IPTV_SWITCH_URL = "http://10.0.2.2:8089/dede-test.m3u"
# The runner reaches the guest's WireGuard port through a QEMU UDP forward.
WG_ENDPOINT = os.environ.get("DEDE_E2E_WG_ENDPOINT", "127.0.0.1:51821")
WG_DEVICE = "CI Laptop"
RESTART_TIMEOUT = int(os.environ.get("DEDE_E2E_RESTART_TIMEOUT", "240"))
SWITCH_TIMEOUT = int(os.environ.get("DEDE_E2E_SWITCH_TIMEOUT", "60"))


QMP = os.environ.get("DEDE_E2E_QMP", "")
# The runner reaches the guest's SSH port (developer mode) through a forward.
SSH_PORT = os.environ.get("DEDE_E2E_SSH_PORT", "18022")


def qmp(command, arguments):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(30)
        sock.connect(QMP)
        reader = sock.makefile("r")
        reader.readline()  # greeting
        for request in ({"execute": "qmp_capabilities"}, {"execute": command, "arguments": arguments}):
            sock.sendall(json.dumps(request).encode() + b"\n")
            while True:
                reply = json.loads(reader.readline())
                if "return" in reply or "error" in reply:
                    break
        if "error" in reply:
            raise RuntimeError(f"QMP {command}: {reply['error'].get('desc')}")


class Guest:
    def __init__(self, monitor, out_dir, label):
        self.monitor = monitor
        self.out = Path(out_dir)
        self.label = label
        self.steps = []
        self.shots = 0

    def check(self, step, ok):
        self.steps.append((step, ok))
        result = "PASS" if ok else "FAIL"
        print(f"DEDE_E2E_STEP: {self.label} {len(self.steps)} {step} {result}", flush=True)
        return ok

    def hmp(self, command):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            sock.connect(self.monitor)
            sock.sendall(command.encode() + b"\n")
            try:
                sock.recv(4096)
            except (TimeoutError, socket.timeout):
                pass

    def key(self, name, settle=1.5):
        print(f"DEDE_E2E: {self.label}: key {name}", flush=True)
        self.hmp(f"sendkey {name}")
        time.sleep(settle)

    def remote_key(self, qcode, settle=1.5):
        """Press a key on the USB keyboard "remote" only (QMP input-send-event)."""
        print(f"DEDE_E2E: {self.label}: remote key {qcode}", flush=True)
        for down in (True, False):
            qmp("input-send-event", {"device": "video0", "events": [
                {"type": "key", "data": {"down": down, "key": {"type": "qcode", "data": qcode}}}]})
            time.sleep(0.1)
        time.sleep(settle)

    def capture(self, name):
        self.shots += 1
        path = self.out / f"{self.label}-{self.shots:02d}-{name}.ppm"
        path.unlink(missing_ok=True)
        self.hmp(f"screendump {path}")
        deadline = time.monotonic() + 10
        while True:
            try:
                read_ppm(path)
                return path
            except (OSError, ValueError):
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"screendump {path} not completed") from None
                time.sleep(0.2)


def preview_png(ppm, width_out=480):
    """Downscaled PNG for the job log (artifacts may be unavailable)."""
    width, height, pixels = read_ppm(ppm)
    height_out = max(1, height * width_out // width)
    raw = bytearray()
    for y in range(height_out):
        raw.append(0)
        sy = y * height // height_out
        for x in range(width_out):
            offset = (sy * width + x * width // width_out) * 3
            raw += pixels[offset:offset + 3]

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width_out, height_out, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def half_size_png(ppm):
    """PNG at half resolution (2x2 average) for the documentation screenshots."""
    width, height, pixels = read_ppm(ppm)
    w2, h2 = width // 2, height // 2
    raw = bytearray()
    row = width * 3
    for y in range(h2):
        raw.append(0)
        top, bottom = 2 * y * row, (2 * y + 1) * row
        for x in range(w2):
            a = top + 6 * x
            b = bottom + 6 * x
            raw += bytes((pixels[a + c] + pixels[a + 3 + c] + pixels[b + c] + pixels[b + 3 + c]) // 4
                         for c in range(3))

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w2, h2, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


# Documentation screenshots (one boot mode is enough).
SHOT_LABEL = os.environ.get("DEDE_E2E_SHOT_LABEL", "uefi")


def log_preview(guest, ppm, step):
    data = base64.b64encode(preview_png(ppm)).decode()
    print(f"DEDE_E2E_PNG: {guest.label}/{step} {data}", flush=True)
    if guest.label == SHOT_LABEL:
        shot = base64.b64encode(half_size_png(ppm)).decode()
        print(f"DEDE_E2E_SHOT: {step} {shot}", flush=True)


def no_stock_kodi(ppm):
    try:
        stock_kodi_check(ppm)
    except SystemExit as exc:  # classify() exits on stock Kodi UI
        return str(exc)
    except ValueError as exc:
        return str(exc)
    return None


def judge(ppm, expected, mode):
    result = channel_check.analyse(ppm)
    stock = no_stock_kodi(ppm)
    if mode == "home":
        return stock is None and result["home"], result, stock
    if mode == "not":
        # A stock Kodi dialog is not a valid Dede TV outage state.
        # An outage must remove the expected picture, not silently switch to
        # another valid TV channel (which would mask a playback regression).
        return stock is None and result["channel"] is None, result, stock
    ok = stock is None and result["channel"] == expected
    panel = result["panel_distance_to_channel"]
    if ok and mode == "overlay":
        ok = panel is not None and panel >= channel_check.MAX_DISTANCE
    if ok and mode == "fullscreen":
        ok = panel is not None and panel < channel_check.MAX_DISTANCE
    return ok, result, stock


def wait_for(guest, step, expected, mode="fullscreen", timeout=None, interval=4):
    timeout = SWITCH_TIMEOUT if timeout is None else timeout
    started = time.monotonic()
    while True:
        ppm = guest.capture(step)
        ok, result, stock = judge(ppm, expected, mode)
        elapsed = time.monotonic() - started
        # Never allow a transient stock Kodi screen to pass unnoticed while
        # waiting for a later valid TV frame. Blank restart frames are normal.
        if stock is not None and not stock.startswith((
                "blank or black QEMU frame", "uniform QEMU frame")):
            print(f"DEDE_E2E: {guest.label}: FAIL {step} exposed stock Kodi UI: {stock}",
                  flush=True)
            log_preview(guest, ppm, f"{step}-stock-kodi")
            return False
        # During a source outage, switching to another playable channel is
        # a failure even if the original source disappears on a later frame.
        if mode == "not" and result["channel"] is not None and result["channel"] != expected:
            print(f"DEDE_E2E: {guest.label}: FAIL {step} switched to "
                  f"{result['channel']} instead of interrupting {expected}", flush=True)
            log_preview(guest, ppm, f"{step}-wrong-channel")
            return False
        if ok or elapsed >= timeout:
            status = "PASS" if ok else "FAIL"
            print(f"DEDE_E2E: {guest.label}: {status} {step} expected={expected} mode={mode} "
                  f"after={elapsed:.1f}s result={json.dumps(result, sort_keys=True)}"
                  + (f" stock_kodi={stock}" if stock else ""), flush=True)
            log_preview(guest, ppm, step)
            return ok
        os.unlink(ppm)
        guest.shots -= 1
        time.sleep(interval)


def run(guest):
    steps, check = guest.steps, guest.check

    # While the device starts, its start screen shows (not a black screen).
    check("boot-splash-shown", saw_splash(guest))
    if not check("autostart-channel-01", wait_for(guest, "autostart", "trt1",
                                                  timeout=FIRST_PICTURE_TIMEOUT, interval=6)):
        return steps  # nothing further can be judged without a picture
    # P3: first-time administration setup with the code shown on the TV.
    check("admin-tv-shows-setup-code",
          serial_contains("DEDE_CI_ADMIN: tv shows code", timeout=180)
          and setup_card_on_screen(guest, "trt1"))
    check("admin-setup-via-web", admin_setup())
    check("admin-tv-hides-code", serial_contains("DEDE_CI_ADMIN: tv code cleared", timeout=60))
    check("admin-sign-in", admin_sign_in())
    # Host names resolve (IPTV lists, updates and Tailscale need DNS).
    check("dns-resolves", serial_contains("DEDE_CI_DNS: ok", timeout=120))
    # Let the channel banner fade so it does not cover the sample regions.
    time.sleep(8)
    guest.key("pgup")
    check("ch-plus-to-02", wait_for(guest, "ch-plus-02", "atv"))
    guest.key("pgup")
    check("ch-plus-to-03", wait_for(guest, "ch-plus-03", "kanald"))
    guest.key("pgdn")
    check("ch-minus-to-02", wait_for(guest, "ch-minus-02", "atv"))
    time.sleep(6)
    guest.key("esc", settle=4)
    check("back-stays-on-tv", wait_for(guest, "back-on-tv", "atv", timeout=8))
    guest.key("ret", settle=2)
    check("ok-opens-list", wait_for(guest, "list-open", "atv", mode="overlay", timeout=20))
    guest.key("down")
    guest.key("ret")
    check("list-ok-switches-to-03", wait_for(guest, "list-select-03", "kanald"))
    time.sleep(6)
    guest.key("ret", settle=2)
    check("ok-reopens-list", wait_for(guest, "list-reopen", "kanald", mode="overlay", timeout=20))
    guest.key("esc", settle=2)
    check("back-closes-list", wait_for(guest, "list-closed", "kanald", timeout=15))
    # Left open without a key, the list closes by itself after 20 s.
    time.sleep(4)
    guest.key("ret", settle=2)
    check("list-closes-by-itself",
          wait_for(guest, "list-idle-open", "kanald", mode="overlay", timeout=15)
          and wait_for(guest, "list-idle-closed", "kanald", timeout=40)
          and serial_contains("DEDE_LIST: closed after 20 s", timeout=10))
    time.sleep(6)
    # Direct channel number entry switches by itself after a short pause.
    guest.key("6", settle=0.5)
    if not check("number-6-switches", wait_for(guest, "number-06", "teskilat")):
        return steps
    # The CI guest hard-kills Kodi once channel 06 plays (crash/power-loss
    # simulation). Kodi must restart and return to the last channel alone.
    if not check("crash-restart-resumes-06", wait_restart(guest, "teskilat")):
        return steps
    # A dead channel (90 answers 404 while the source answers) is noted as
    # dead and left for the next channel at once (91, frozen). The remote
    # works from there. Explicit selection can always retry channel 90.
    time.sleep(6)
    chosen = serial_count("DEDE_KEYS: channel 90")
    guest.key("9", settle=0.3)
    guest.key("0", settle=1)
    check("guard-detects-unavailable", serial_contains(
        "DEDE_GUARD: channel id", "external stream unavailable", timeout=90))
    check("dead-channel-switches-to-next",
          serial_contains("DEDE_GUARD: channel 90 dead", timeout=60)
          and serial_contains("DEDE_GUARD: switching to channel 91", timeout=10))
    time.sleep(4)
    guest.key("1", settle=1)
    check("number-1-after-dead-channel", wait_for(guest, "after-dead-01", "trt1"))
    time.sleep(6)
    guest.key("9", settle=0.3)
    guest.key("0", settle=1)
    check("dead-channel-number-retried",
          wait_serial_count("DEDE_KEYS: channel 90", chosen + 2, timeout=20)
          and wait_serial_count("DEDE_GUARD: switching to channel 91", 2, timeout=90))
    session = admin_session()
    check("dead-channel-released", session is not None and admin_release_dead(session, "Test Offline"))
    time.sleep(4)
    switched = serial_count("DEDE_GUARD: switching to channel 91")
    guest.key("9", settle=0.3)
    guest.key("0", settle=1)
    released = wait_serial_count("DEDE_KEYS: channel 90", chosen + 3, timeout=20)
    released = released and serial_contains("DEDE_GUARD: channel 90 manually released", timeout=60)
    time.sleep(4)
    released = released and serial_count("DEDE_GUARD: switching to channel 91") == switched
    guest.key("1", settle=1)
    check("released-channel-chosen-again", released and wait_for(guest, "released-then-01", "trt1"))
    # A channel whose server never answers (92) must not hold the remote:
    # the next channel comes at once, without waiting for any timeout.
    time.sleep(6)
    guest.key("9", settle=0.3)
    guest.key("2", settle=6)
    guest.key("2", settle=0.5)
    check("unreachable-channel-left-at-once", wait_for(guest, "unreachable-then-02", "atv", timeout=15))
    time.sleep(6)
    # Source outage (503 until the flag is removed): the TV must switch to an
    # own channel (05) by itself, note the loss top right, keep 05 when the
    # source is back and only note that. The viewer then returns with "1".
    time.sleep(6)
    flag = Path(PAUSE_FLAG)
    notices = serial_count("DEDE_CI_NOTICE: offline visible=True")
    try:
        flag.touch()
        fallback = wait_for(guest, "outage-own-channel", "dedefilm", timeout=240)
        check("outage-plays-own-channel", fallback
              and serial_contains("DEDE_GUARD: IPTV source unreachable", timeout=10))
        check("outage-notice-shown",
              wait_serial_count("DEDE_CI_NOTICE: offline visible=True", notices + 1, timeout=30))
        # Only own channels while offline: Up stays on 05 (the only one),
        # but a grey channel can be retried explicitly.
        check("outage-own-channels-only",
              serial_contains("DEDE_OFFLINE: only own channels", timeout=20))
        after_film_change()
        fallen = serial_count("DEDE_GUARD: playing own channel")
        guest.key("up", settle=8)
        check("outage-up-stays-own", wait_for(guest, "outage-up", "dedefilm", timeout=20)
              and serial_count("DEDE_GUARD: playing own channel") == fallen)
        guest.key("ret", settle=2)
        guest.key("up", settle=1)
        guest.key("ret", settle=2)
        check("outage-grey-retried",
              serial_contains("DEDE_OFFLINE: channel 4 selected", timeout=15)
              and wait_serial_count("DEDE_GUARD: playing own channel", fallen + 1, timeout=90)
              and wait_for(guest, "outage-grey", "dedefilm", timeout=45))
        after_film_change()
        fallen = serial_count("DEDE_GUARD: playing own channel")
        attempts = serial_count("DEDE_KEYS: channel 2")
        guest.key("2", settle=8)
        check("outage-number-retried",
              wait_serial_count("DEDE_KEYS: channel 2", attempts + 1, timeout=15)
              and wait_serial_count("DEDE_GUARD: playing own channel", fallen + 1, timeout=90)
              and wait_for(guest, "outage-number-own", "dedefilm", timeout=45)
              and serial_count("DEDE_CI_NOTICE: offline visible=True") == notices + 1)
    finally:
        # Do not poison later tests when capture/monitor operations fail.
        flag.unlink(missing_ok=True)
    check("source-back-noted",
          serial_contains("DEDE_GUARD: IPTV source reachable again", timeout=180)
          and serial_contains("DEDE_CI_NOTICE: online visible=True", timeout=30))
    check("own-channel-stays", wait_for(guest, "outage-stays-05", "dedefilm", timeout=20))
    if not check("outage-back-to-01", back_to_01(guest, "outage-back-01")):
        return steps
    # The CI guest now freezes Kodi (SIGSTOP): process alive, picture stuck.
    # The watchdog must restart it and channel 01 must return by itself.
    if not check("hang-watchdog-recovers-01", wait_restart(guest, "trt1", timeout=HANG_TIMEOUT)):
        return steps
    # No network at all (cable out): 05 again, and the TV notes the return.
    time.sleep(10)
    lost = serial_count("DEDE_GUARD: IPTV source unreachable")
    back = serial_count("DEDE_GUARD: IPTV source reachable again")
    guest.hmp("set_link net0 off")
    try:
        check("link-down-plays-own-channel",
              wait_for(guest, "link-down-own", "dedefilm", timeout=240)
              and wait_serial_count("DEDE_GUARD: IPTV source unreachable", lost + 1, timeout=90))
    finally:
        guest.hmp("set_link net0 on")
    check("link-up-noted",
          wait_serial_count("DEDE_GUARD: IPTV source reachable again", back + 1, timeout=300)
          and wait_for(guest, "link-up-stays-05", "dedefilm", timeout=20))
    check("link-back-to-01", back_to_01(guest, "link-back-01"))
    # P2: local 24/7 channel "Dede Film" on 05 (three 40 s films).
    time.sleep(6)
    sync_from = len(serial_lines())
    guest.key("5", settle=0.5)
    if not check("virtual-05-plays", wait_for(guest, "virtual-05", "dedefilm", timeout=90)):
        return steps
    # Programme guide: Kodi's "now" for 05 is the film the core schedules.
    check("virtual-epg-now-next", serial_contains("DEDE_CI_EPG: ok", timeout=120))
    # 120 s: a hand-over just before a film ends is skipped by the checker;
    # the next film's hand-over then decides.
    check("virtual-position-matches-schedule", virtual_positions_ok(minimum=1, timeout=120))
    # The running film ends within 40 s; the next one must follow by itself.
    started = serial_count("DEDE_VIRTUAL: Dede Film ->")
    time.sleep(45)
    os.unlink(guest.capture("virtual-film-end"))
    continued = serial_contains("DEDE_GUARD:", "programme item ended, continuing", timeout=60)
    # The last frame keeps the channel colour: wait until Kodi has resolved
    # the next film and opened it before pressing the next key.
    continued = continued and wait_serial_count("DEDE_VIRTUAL: Dede Film ->", started + 1, timeout=90)
    if continued:
        time.sleep(8)
    check("virtual-continues-next-film",
          continued and wait_for(guest, "virtual-next-film", "dedefilm", timeout=60))
    # Leave the channel and come back: its time must have kept running.
    before = serial_count("DEDE_CI_VIRTUAL: ok")
    sync_to = len(serial_lines())  # channel 06 is a live stream: not counted
    guest.key("pgup")
    away = wait_for(guest, "virtual-away-06", "teskilat")
    time.sleep(25)
    guest.key("pgdn")
    back = wait_for(guest, "virtual-back-05", "dedefilm")
    check("virtual-time-runs-while-away",
          away and back and virtual_positions_ok(minimum=before + 1, timeout=120))
    # Own channels play files, not live streams: Kodi must not pace them by
    # the live clock (stuttering sound, sync errors of many seconds).
    check("own-channel-sound-in-sync", own_channel_in_sync(sync_from, sync_to))
    # P3: an own channel created and filled from the administration console.
    session = admin_session()
    check("admin-create-channel-07", session is not None and admin_create_channel(session))
    # The upload sends the new film list to the TV by itself: it restarts
    # with channel 07 on air and resumes 05.
    check("admin-upload-film-sent-to-tv", session is not None and admin_upload(session))
    if not check("admin-tv-restarts-on-05", wait_restart(guest, "dedefilm")):
        return steps
    time.sleep(8)
    guest.key("0", settle=0.3)
    guest.key("7", settle=1)
    check("admin-channel-07-plays", wait_for(guest, "admin-07", "dedeneu", timeout=90))
    # Languages: German by default; Turkish chosen in the console reaches the TV.
    check("tv-language-german-by-default", serial_contains("DEDE_CI_LANGUAGE: German", timeout=30))
    check("tv-sounds-dede", serial_contains("DEDE_CI_SOUNDS: resource.uisounds.dede enabled=True mode=2",
                                            timeout=30))
    session = admin_session()
    check("admin-language-turkish", session is not None and admin_language(session, "tr"))
    turkish = wait_restart(guest, "dedeneu") and serial_contains("DEDE_CI_LANGUAGE: Turkish", timeout=120)
    if turkish:
        time.sleep(6)
        guest.key("ret", settle=3)
        log_preview(guest, guest.capture("channel-list-turkish"), "channel-list-turkish")
        guest.key("esc", settle=1)
    check("tv-language-turkish", turkish)
    # IPTV source changed in the console: the playlist without fault channels.
    session = admin_session()
    check("admin-iptv-source", session is not None and admin_iptv(session, IPTV_SWITCH_URL))
    switched = wait_restart(guest, "dedeneu")
    if switched:
        time.sleep(8)
        guest.key("0", settle=0.3)
        guest.key("1", settle=1)
        switched = wait_for(guest, "iptv-switched-01", "trt1", timeout=90)
    check("iptv-after-change-01-plays", switched)
    # Remote access: a WireGuard device made in the console reaches it
    # through a real tunnel from the runner, and no longer after removal.
    session = admin_session()
    peer = admin_wireguard_add(session) if session else None
    check("remote-wireguard-device", peer is not None)
    try:
        reached = peer is not None and tunnel_up(peer) and tunnel_reaches_console(timeout=90)
        check("remote-wireguard-tunnel", reached)
        removed = (reached and admin_wireguard_remove(session)
                   and not tunnel_reaches_console(timeout=20))
        check("remote-wireguard-removed", removed)
    finally:
        tunnel_down()
    if session:
        tailscale_probe(session)
    # Diagnostics and "restart the TV" from the console.
    session = admin_session()
    check("admin-diagnostics", session is not None and admin_diagnostics(session))
    check("admin-measurement", session is not None and admin_measurement(session))
    check("admin-restart-tv", session is not None and admin_maintenance(session, "restart-tv")
          and wait_restart(guest, "trt1"))
    # Developer mode: on only with the password, key once, SSH key-only, off.
    session = admin_session()
    key = session is not None and admin_devmode_on(session)
    check("devmode-on-with-password", bool(key))
    check("devmode-key-once", bool(key) and devmode_key_gone(session, key))
    check("devmode-ssh-key-only", bool(key) and devmode_ssh(key))
    check("network-one-dhcp-client", bool(key) and one_dhcp_client(key))
    check("devmode-off-closes-ssh", bool(key) and admin_devmode_off(session, key))
    # IPv6 remote access: the guest gets 2001:db8:1::/64 from QEMU. The name
    # is suggested for new WireGuard devices; DynDNS runs in its sandbox and
    # reports the (here unresolvable) provider back to the console.
    session = admin_session()
    check("ipv6-address-shown", session is not None and admin_page_contains(session, "/remote/ipv6", "2001:db8:1:"))
    check("ipv6-fritzbox-name", session is not None
          and admin_form(session, "/remote/ipv6", {"router": "fritzbox", "name": "dede-tv.test.myfritz.net"})
          and admin_page_contains(session, "/remote", 'value="dede-tv.test.myfritz.net:51820"'))
    check("dyndns-runs", session is not None
          and admin_form(session, "/remote/ipv6/dyndns", {"url": "https://update.invalid/?myipv6=<ipv6>"})
          and admin_page_contains(session, "/remote/ipv6", "(URLError)", timeout=120))
    # Remote control: a USB keyboard plugged in now plays the remote. Its keys
    # are learned in the console; only they act, and the volume stays under
    # the maximum.
    check("remote-start-volume", serial_contains("DEDE_CI_VOLUME: 40", timeout=30))
    # Bound to the display video0: QMP key events for video0 reach only this
    # keyboard, the monitor's sendkey keeps using the PS/2 keyboard.
    guest.hmp("device_add usb-kbd,id=remote,bus=xhci.0,display=video0")
    time.sleep(8)
    check("usb-not-a-power-switch", serial_contains("DEDE_CI_USB_INPUT:", timeout=30)
          and not usb_power_switch())
    session = admin_session()
    check("remote-learn-volume-up", session is not None and admin_learn(session, guest, "volume-up", "f1"))
    check("remote-learn-channel-up", session is not None and admin_learn(session, guest, "channel-up", "f2"))
    check("remote-volume-limit", session is not None and admin_volume(session, 50, 60))
    time.sleep(10)  # dede-remote restarts with the new keys and limit
    before = serial_count("DEDE_CI_VOLUME:")
    for _ in range(6):
        guest.remote_key("f1", settle=2)
    # The CI guest reports the volume every few seconds, later under load.
    deadline = time.monotonic() + 45
    while (seen := volumes_seen()[before:])[-1:] != [60] and time.monotonic() < deadline:
        time.sleep(2)
    print(f"DEDE_E2E: remote: volumes after the presses {seen}", flush=True)
    check("remote-volume-stays-at-max", bool(seen) and seen[-1] == 60 and max(seen) <= 60)
    guest.remote_key("f2")
    check("remote-channel-up", wait_for(guest, "remote-ch-up", "atv", timeout=SWITCH_TIMEOUT))
    # PageDown would switch back to 01; on the remote it is not assigned.
    guest.remote_key("pgdn")
    time.sleep(8)
    check("remote-unassigned-key-ignored", wait_for(guest, "remote-unassigned", "atv", timeout=10))
    # Remote in the browser: a press from the console and the live picture.
    session = admin_session()
    check("web-remote-channel-up", session is not None and web_key(session, "channel-up")
          and wait_for(guest, "web-ch-up", "kanald", timeout=SWITCH_TIMEOUT))
    check("web-live-picture", session is not None and live_picture(session, guest))
    # Sound output chosen in the console; a test tone through Kodi.
    check("audio-output-chosen", session is not None and admin_audio(session, "internal", "ALSA:@"))
    check("audio-test-tone", session is not None and admin_audio_test(session))
    # Backup: download, then restore it (preview, confirm); the TV restarts.
    backup = session is not None and backup_download(session)
    check("backup-download", bool(backup))
    check("backup-restore", bool(backup) and backup_restore(session, backup)
          and wait_restart(guest, "kanald"))
    # Films: a quiet VP9 film is evened out and converted for the graphics
    # card in the background (H.264 in QEMU: no graphics decoder), then
    # replaces the upload under the same name as .mkv.
    session = admin_session()
    check("film-upload-webm", session is not None
          and admin_upload(session, film=quiet_vp9_film(), name="Kurz Film.webm")
          and wait_restart(guest, "kanald"))
    check("films-optimized", session is not None and wait_for_optimized_films(session))
    # Viewing statistics: the time each channel ran, and the log as CSV.
    session = admin_session()
    check("stats-records-viewing", session is not None
          and admin_page_contains(session, "/stats", "<td>TRT 1</td>")
          and admin_page_contains(session, "/stats/viewing.csv", ",iptv:trt1.dede.test,TRT 1"))
    # Camera module: switched on with a camera that is not there; the
    # service reports it and the console never shows the password.
    session = admin_session()
    check("camera-module-reports", session is not None
          and admin_form(session, "/cameras", {"enabled": "1", "nc_url": "", "nc_user": "", "nc_password": "",
                                               "nc_folder": "", "cam_name_0": "Hof", "cam_host_0": "127.0.0.1",
                                               "cam_password_0": "kamera-geheim"})
          and admin_page_contains(session, "/cameras", 'class="warn"', timeout=300)
          and not admin_page_contains(session, "/cameras", "kamera-geheim"))
    # Ezan: an uploaded MP3, played on the TV from the console's test; the
    # channel stops for it and comes back afterwards.
    session = admin_session()
    check("ezan-plays-and-channel-returns", session is not None and admin_ezan(session)
          and wait_for(guest, "ezan-channel-back", "kanald", timeout=120))
    # Ad spots: a 4-minute film on channel 07 with a break after every
    # minute; the spot plays and the film continues where it stopped.
    session = admin_session()
    check("ad-break-plays-and-film-continues", session is not None and admin_ads(guest, session))
    guest.key("3", settle=1)
    wait_for(guest, "ads-back-to-kanald", "kanald", timeout=90)
    # Channel list: ATV moved before TRT 1, Show TV blocked; the TV restarts
    # with the new numbers (1 ATV, 4 Dede Film) and kanald keeps its 3.
    session = admin_session()
    check("lineup-saved", session is not None and admin_lineup(session, "ATV", "Show TV")
          and wait_restart(guest, "kanald"))
    time.sleep(8)
    guest.key("1", settle=1)
    numbered = wait_for(guest, "lineup-1-atv", "atv")
    time.sleep(6)
    guest.key("4", settle=1)
    numbered = numbered and wait_for(guest, "lineup-4-dedefilm", "dedefilm", timeout=90)
    check("lineup-new-numbers", numbered)
    time.sleep(6)
    guest.key("3", settle=1)
    check("lineup-3-kanald", wait_for(guest, "lineup-3-kanald", "kanald"))
    # Last, as it could switch the guest off: the power key of a USB keyboard.
    check("usb-power-key-ignored", usb_power_ignored(guest))
    return steps


PERSISTENCE_STEPS = 23
# More than the console's 128 MB memory limit; content does not matter.
LARGE_FILM = bytes(200 * 1024 * 1024)
IN_USE = "DEDE_DATA: nothing to do: data partition in use"


def run_persistence(guest):
    """Started from the ISO as a CD: install onto the empty disk from the
    console, then settings, sign-in and channel survive restarts, and signed
    updates install and roll back."""
    steps, check = guest.steps, guest.check

    if not check("cd-autostart-01", wait_for(guest, "cd-autostart", "trt1",
                                             timeout=FIRST_PICTURE_TIMEOUT, interval=6)):
        return steps
    check("cd-admin-setup", admin_setup())
    session = admin_session()
    turkish = serial_count("DEDE_CI_LANGUAGE: Turkish")
    check("cd-language-turkish", session is not None and admin_language(session, "tr")
          and wait_restart(guest, "trt1")
          and wait_serial_count("DEDE_CI_LANGUAGE: Turkish", turkish + 1, timeout=120))
    # Started from a CD, films live in memory: long ones are refused with a
    # hint to install (they used to break the console).
    check("cd-large-upload-refused", session is not None and admin_create_channel(session)
          and admin_upload(session, LARGE_FILM, "Gross.mkv", expect="needs-install"))
    if not check("installed-to-disk", session is not None and request_install(session, "sda")
                 and wait_for_install()):
        return steps
    # The owner removes the CD and restarts.
    guest.hmp("eject -f cdrom")
    guest.hmp("system_reset")
    if not check("data-partition-in-use", wait_serial_count(IN_USE, 1, timeout=900)):
        return steps
    check("disk-autostart-01", wait_for(guest, "disk-autostart", "trt1",
                                        timeout=FIRST_PICTURE_TIMEOUT, interval=6))
    check("installed-kept-turkish-and-password",
          wait_serial_count("DEDE_CI_LANGUAGE: Turkish", turkish + 2, timeout=180)
          and kept_admin_password())
    session = admin_session()
    # The upload sends the film list to the TV, which restarts.
    check("disk-large-upload", session is not None and admin_upload(session, LARGE_FILM, "Gross.mkv")
          and wait_restart(guest, "trt1"))
    time.sleep(8)
    guest.key("pgup", settle=2)
    switched = wait_for(guest, "disk-ch-02", "atv", timeout=SWITCH_TIMEOUT)
    time.sleep(10)  # the core stores the last channel
    turkish = serial_count("DEDE_CI_LANGUAGE: Turkish")
    check("disk-restart-device", switched and session is not None and request_reboot(session)
          and wait_serial_count(IN_USE, 2, timeout=900))
    check("kept-last-channel-02", wait_for(guest, "kept-02", "atv", timeout=FIRST_PICTURE_TIMEOUT,
                                           interval=6))
    check("kept-language-turkish", wait_serial_count("DEDE_CI_LANGUAGE: Turkish", turkish + 1,
                                                     timeout=180))
    check("kept-admin-password", kept_admin_password())
    # Signed A/B update from the console, then a broken one whose TV never
    # comes up: the TV must come back on the working image by itself.
    offer_update("good")
    check("update-found", update_offered("0.0.1-ci.update"))
    # The data as an older image with other user numbers left it (1.0.0 ->
    # 1.0.1 on a MacBook: Kodi could not open its home and the TV stayed
    # black). Set up over the developer mode's SSH; the running console
    # cannot read its settings from here on, the update fixes that.
    session = admin_session()
    key = session is not None and admin_devmode_on(session)
    shifted = bool(key) and ssh(key[1], command=(
        "chown -R 4242:4242 /home/dede && chown -R 4243:4242 /srv/dede-tv/media"
        " && find /etc/dede-tv ! -gid 0 -exec chgrp -h 4242 {} + && echo shifted"))[1].endswith("shifted")
    if key:
        admin_devmode_off(session, key)
    check("update-runs-slot-a", install_update()
          and serial_contains("DEDE_UPDATE: running slot a (0.0.1-ci.update)", timeout=1500)
          and serial_contains("DEDE_UPDATE: slot a confirmed", timeout=900))
    check("update-kept-channel-02", wait_for(guest, "update-02", "atv", timeout=FIRST_PICTURE_TIMEOUT,
                                             interval=6) and kept_admin_password())
    check("update-repairs-old-user-numbers", shifted
          and serial_contains("DEDE_OWNERS: /home/dede now dede:dede", timeout=10))
    offer_update("broken")
    check("broken-update-found", update_offered("0.0.2-ci.broken"))
    check("broken-update-rolled-back", install_update()
          and serial_contains("DEDE_UPDATE: slot b is not healthy", timeout=1500)
          and serial_contains("DEDE_UPDATE: update b:0.0.2-ci.broken did not start", "slot a",
                              timeout=900))
    check("rollback-tv-plays-02", wait_for(guest, "rollback-02", "atv", timeout=FIRST_PICTURE_TIMEOUT,
                                           interval=6) and update_failure_reported())
    # Start without network: the TV must come up on an own channel (05),
    # never on an empty screen, and note when the source is back.
    session = admin_session()
    restarts = serial_count(IN_USE)
    lost = serial_count("DEDE_GUARD: IPTV source unreachable")
    back = serial_count("DEDE_GUARD: IPTV source reachable again")
    rebooting = session is not None and request_reboot(session)
    guest.hmp("set_link net0 off")
    try:
        check("offline-boot-restarts", rebooting and wait_serial_count(IN_USE, restarts + 1, timeout=900))
        check("offline-boot-plays-own-channel",
              wait_for(guest, "offline-boot-05", "dedefilm", timeout=FIRST_PICTURE_TIMEOUT + 180,
                       interval=6)
              and wait_serial_count("DEDE_GUARD: IPTV source unreachable", lost + 1, timeout=10))
    finally:
        guest.hmp("set_link net0 on")
    check("offline-boot-source-back",
          wait_serial_count("DEDE_GUARD: IPTV source reachable again", back + 1, timeout=180)
          and wait_for(guest, "offline-boot-stays-05", "dedefilm", timeout=20))
    return steps


STICK_STEPS = 5


def run_stick(guest):
    """Started from a writable USB stick: the first start adds dede-boot and
    dede-data to the stick itself; installing to the disk must still work."""
    steps, check = guest.steps, guest.check

    if not check("stick-first-start-keeps-data", wait_serial_count(IN_USE, 1, timeout=1200)):
        return steps
    if not check("stick-autostart-01", wait_for(guest, "stick-autostart", "trt1",
                                                timeout=FIRST_PICTURE_TIMEOUT, interval=6)):
        return steps
    check("stick-admin-setup", admin_setup())
    session = admin_session()
    if not check("stick-installed-to-disk", session is not None and request_install(session, "sda")
                 and wait_for_install()):
        return steps
    in_use = serial_count(IN_USE)
    guest.hmp("device_del stick")
    time.sleep(5)
    guest.hmp("system_reset")
    check("disk-starts-without-stick", wait_serial_count(IN_USE, in_use + 1, timeout=900)
          and wait_for(guest, "disk-after-stick", "trt1", timeout=FIRST_PICTURE_TIMEOUT, interval=6))
    return steps


def offer_update(kind):
    """Point the runner's update server (DEDE_E2E_UPDATES/www) at a release."""
    root = Path(os.environ.get("DEDE_E2E_UPDATES", "/nonexistent"))
    for name in ("release.json", "release.json.sig", "dede.iso"):
        link = root / "www" / name
        temp = root / "www" / f".{name}"
        temp.unlink(missing_ok=True)
        temp.symlink_to(root / kind / name)
        os.replace(temp, link)
    print(f"DEDE_E2E: updates: offering {kind}", flush=True)


def update_page():
    session = admin_session()
    if session is None:
        return None, ""
    return session, admin_request("GET", "/updates", cookies=session[0])[2]


def update_offered(version):
    """Check from the console until it offers `version` (with an install button)."""
    try:
        session, _ = update_page()
        if session is None:
            return False
        admin_request("POST", "/updates/check", {"csrf": session[1]}, session[0])
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            page = admin_request("GET", "/updates", cookies=session[0])[2]
            if version in page and "/updates/install" in page:
                print(f"DEDE_E2E: updates: {version} offered", flush=True)
                return True
            time.sleep(4)
    except OSError as exc:
        print(f"DEDE_E2E: updates: {type(exc).__name__}: {exc}", flush=True)
        return False
    print(f"DEDE_E2E: updates: {version} not offered", flush=True)
    serial_contains("DEDE_UPDATE:", timeout=0)
    return False


def install_update():
    """Only the request: the TV downloads and restarts on its own."""
    try:
        session, _ = update_page()
        if session is None:
            return False
        status, location, _, _ = admin_request("POST", "/updates/install", {"csrf": session[1]},
                                               session[0])
    except OSError as exc:
        print(f"DEDE_E2E: updates: {type(exc).__name__}: {exc}", flush=True)
        return False
    ok = status == 303 and location == "/updates?n=started"
    print(f"DEDE_E2E: updates: install requested {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


def update_failure_reported():
    try:
        _, page = update_page()
    except OSError:
        return False
    ok = 'role="alert"' in page
    print(f"DEDE_E2E: updates: rollback reported {'PASS' if ok else 'FAIL'}", flush=True)
    return ok


def request_install(session, disk):
    """Choose the disk on the console's install page and confirm the erasing."""
    cookies, csrf = session
    try:
        page = admin_request("GET", "/install", cookies=cookies)[2]
        if f'value="{disk}"' not in page:
            print(f"DEDE_E2E: admin: {disk} not offered for installation", flush=True)
            return False
        status, location, _, _ = admin_request("POST", "/install", {"csrf": csrf, "disk": disk, "confirm": "1"},
                                               cookies)
    except OSError as exc:
        print(f"DEDE_E2E: admin: install {type(exc).__name__}: {exc}", flush=True)
        return False
    ok = status == 303 and location == "/install?n=started"
    print(f"DEDE_E2E: admin: install requested {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


def request_reboot(session):
    """Only the request is checked: the device goes down while it answers."""
    cookies, csrf = session
    try:
        status, location, _, _ = admin_request("POST", "/system/reboot", {"csrf": csrf}, cookies)
    except OSError as exc:
        print(f"DEDE_E2E: admin: reboot {type(exc).__name__}: {exc}", flush=True)
        return False
    ok = status == 303 and (location or "").startswith("/apply/")
    print(f"DEDE_E2E: admin: reboot requested {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


def kept_admin_password():
    """No new setup: the console asks for the password set before the restart."""
    try:
        status, location, _, _ = admin_request("GET", "/")
    except OSError as exc:
        print(f"DEDE_E2E: admin: {type(exc).__name__}: {exc}", flush=True)
        return False
    ok = status == 303 and location == "/login" and admin_session() is not None
    print(f"DEDE_E2E: admin: password kept {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


# Setup card (skin: dialog 1109, 920,40 560x280 of 1920x1080).
SETUP_CARD_RECT = (0.49, 0.05, 0.76, 0.28)


def setup_card_on_screen(guest, channel, timeout=20):
    """A dark card covers the top of the picture instead of the channel colour."""
    reference = channel_check.channel_colours()[channel]
    deadline = time.monotonic() + timeout
    while True:
        ppm = guest.capture("admin-setup-card")
        width, height, pixels = read_ppm(ppm)
        card = channel_check.mean_colour(width, height, pixels, SETUP_CARD_RECT)
        ok = channel_check.distance(card, reference) > 50 and max(card) < 110
        if ok or time.monotonic() >= deadline:
            print(f"DEDE_E2E: {guest.label}: {'PASS' if ok else 'FAIL'} setup card "
                  f"mean={tuple(round(v) for v in card)}", flush=True)
            log_preview(guest, ppm, "admin-setup-card")
            return ok
        os.unlink(ppm)
        guest.shots -= 1
        time.sleep(2)


def admin_request(method, path, form=None, cookies=None, origin=True):
    """(status, location, text, new cookies) from the guest's admin console."""
    url = urllib.parse.urlsplit(ADMIN_URL)
    connection = http.client.HTTPConnection(url.hostname, url.port, timeout=30)
    headers = {}
    if cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    body = None
    if form is not None:
        body = urllib.parse.urlencode(form)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        if origin:
            headers["Origin"] = origin if isinstance(origin, str) else ADMIN_URL
    try:
        connection.request(method, path, body=body, headers=headers)
        reply = connection.getresponse()
        text = reply.read().decode("utf-8", "replace")
    finally:
        connection.close()
    new = {}
    for header in reply.msg.get_all("Set-Cookie") or []:
        name, _, rest = header.partition("=")
        new[name] = rest.split(";", 1)[0]
    return reply.status, reply.getheader("Location"), text, new


def setup_code():
    try:
        text = Path(SERIAL_LOG).read_bytes().decode("utf-8", "replace")
    except OSError:
        return None
    codes = re.findall(r"DEDE_CI_ADMIN_CODE: ([0-9]{8})", text)
    return codes[-1] if codes else None


def admin_setup():
    """Wrong code refused, cross-site POST refused, right code sets the password."""
    code = setup_code()
    if code is None:
        print("DEDE_E2E: admin: no setup code on the serial console", flush=True)
        return False
    try:
        status, _, page, cookies = admin_request("GET", "/setup")
        token = cookies.get("dede_form", "")
        if status != 200 or "Einrichtungscode vom Fernseher" not in page or not token:
            print(f"DEDE_E2E: admin: setup page missing (status {status})", flush=True)
            return False
        wrong = "00000000" if code != "00000000" else "11111111"
        form = {"form": token, "code": wrong, "password": ADMIN_PASSWORD, "repeat": ADMIN_PASSWORD}
        _, _, page, _ = admin_request("POST", "/setup", form, cookies)
        if "Der Code stimmt nicht." not in page:
            print("DEDE_E2E: admin: wrong setup code was not refused", flush=True)
            return False
        form["code"] = code
        status, _, _, _ = admin_request("POST", "/setup", form, cookies, origin="http://evil.example")
        if status != 403:
            print(f"DEDE_E2E: admin: cross-site setup answered {status}", flush=True)
            return False
        _, _, page, new = admin_request("POST", "/setup", form, cookies)
        ok = "Das Passwort ist gespeichert." in page and bool(new.get("dede_session"))
        print(f"DEDE_E2E: admin: setup {'PASS' if ok else 'FAIL'}", flush=True)
        return ok
    except OSError as exc:
        print(f"DEDE_E2E: admin: {type(exc).__name__}: {exc}", flush=True)
        return False


def admin_session():
    """Signed-in cookies and the session's CSRF token, or None."""
    try:
        _, _, _, cookies = admin_request("GET", "/login")
        token = cookies.get("dede_form", "")
        status, _, _, new = admin_request(
            "POST", "/login", {"form": token, "password": ADMIN_PASSWORD}, cookies)
        session = {"dede_session": new.get("dede_session", "")}
        _, _, page, _ = admin_request("GET", "/", cookies=session)
        found = re.search(r'name="csrf" value="([0-9a-f]{64})"', page)
        if status != 303 or not found:
            print(f"DEDE_E2E: admin: no session (status {status})", flush=True)
            return None
        return session, found.group(1)
    except OSError as exc:
        print(f"DEDE_E2E: admin: {type(exc).__name__}: {exc}", flush=True)
        return None


def admin_create_channel(session):
    cookies, csrf = session
    status, location, _, _ = admin_request(
        "POST", "/channels/new", {"csrf": csrf, "name": "Dede Neu", "number": "7"}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    _, _, page, _ = admin_request("GET", "/channels", cookies=cookies)
    ok = ok and "Dede Neu" in page
    print(f"DEDE_E2E: admin: create channel 07 {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


def admin_upload(session, film=None, name="Ders Üçgen.mkv", expect="uploaded"):
    """Multipart upload exactly as a browser form sends it."""
    cookies, csrf = session
    try:
        film = Path(UPLOAD_FILM).read_bytes() if film is None else film
    except OSError:
        print("DEDE_E2E: admin: no upload film (DEDE_E2E_UPLOAD_FILM)", flush=True)
        return False
    boundary = "----dedeE2E" + os.urandom(8).hex()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"csrf\"\r\n\r\n{csrf}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"film\"; filename=\"{name}\"\r\n"
            f"Content-Type: video/x-matroska\r\n\r\n").encode() + film + f"\r\n--{boundary}--\r\n".encode()
    url = urllib.parse.urlsplit(ADMIN_URL)
    connection = http.client.HTTPConnection(url.hostname, url.port, timeout=300)
    try:
        connection.request("POST", "/channels/7/upload", body=body, headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}", "Origin": ADMIN_URL,
            "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())})
        reply = connection.getresponse()
        reply.read()
        location = reply.getheader("Location") or ""
    except OSError as exc:
        print(f"DEDE_E2E: admin: upload {type(exc).__name__}: {exc}", flush=True)
        return False
    finally:
        connection.close()
    _, _, page, _ = admin_request("GET", "/channels/7", cookies=cookies)
    if expect == "uploaded":
        # The console sends the new film list to the TV by itself.
        ok = (reply.status == 303 and location.startswith("/apply/") and location.endswith("?back=/channels/7")
              and admin_outcome(location, cookies) and name in page)
    else:
        ok = reply.status == 303 and location.endswith(f"?n={expect}") and name not in page
    print(f"DEDE_E2E: admin: upload {len(film)} bytes {'PASS' if ok else 'FAIL'} ({reply.status} {location})",
          flush=True)
    return ok


def quiet_vp9_film():
    """A short, quiet VP9/Opus film (bytes), made with the runner's ffmpeg."""
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "film.webm"
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:d=6",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=6,volume=0.05", "-shortest",
             "-c:v", "libvpx-vp9", "-b:v", "300k", "-c:a", "libopus", str(path)],
            capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            print(f"DEDE_E2E: admin: VP9 film not made: {result.stderr[-200:]}", flush=True)
            return b""
        return path.read_bytes()


def admin_language(session, code):
    """Choose a language; afterwards the console itself answers in it."""
    cookies, csrf = session
    status, location, _, _ = admin_request("POST", "/language", {"csrf": csrf, "language": code}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    _, _, page, _ = admin_request("GET", "/", cookies=cookies)
    ok = ok and ("Yönetim" in page if code == "tr" else True)
    print(f"DEDE_E2E: admin: language {code} {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


def admin_iptv(session, url):
    cookies, csrf = session
    status, location, _, _ = admin_request("POST", "/iptv", {"csrf": csrf, "m3u_url": url, "epg_url": ""}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    _, _, page, _ = admin_request("GET", "/iptv", cookies=cookies)
    ok = ok and "10.0.2.2:8089" in page and "dede-test.m3u" not in page
    print(f"DEDE_E2E: admin: IPTV source {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


def admin_wireguard_add(session):
    """The new device's configuration as shown once by the console, or None."""
    cookies, csrf = session
    status, location, _, _ = admin_request(
        "POST", "/remote/add", {"csrf": csrf, "name": WG_DEVICE, "endpoint": WG_ENDPOINT}, cookies)
    if status != 303 or not (location or "").startswith("/apply/") or not admin_outcome(location, cookies):
        print(f"DEDE_E2E: admin: WireGuard device FAIL ({status} {location})", flush=True)
        return None
    _, _, page, _ = admin_request("GET", location, cookies=cookies)
    found = re.search(r'<pre class="config">(.*?)</pre>', page, re.S)
    peer = html.unescape(found.group(1)) if found else ""
    request_id = location.split("/")[2].split("?")[0]
    admin_request("POST", f"/apply/{request_id}/forget", {"csrf": csrf}, cookies)
    _, _, again, _ = admin_request("GET", location, cookies=cookies)
    _, _, listed, _ = admin_request("GET", "/remote", cookies=cookies)
    ok = (f"Endpoint = {WG_ENDPOINT}" in peer and "<svg" in page and "PrivateKey" not in again
          and WG_DEVICE in listed)
    print(f"DEDE_E2E: admin: WireGuard device {'PASS' if ok else 'FAIL'} ({location})", flush=True)
    return peer if ok else None


def admin_wireguard_remove(session):
    cookies, csrf = session
    _, _, page, _ = admin_request("GET", "/remote", cookies=cookies)
    found = re.search(r'value="(10\.77\.0\.\d+)"', page)
    if not found:
        print("DEDE_E2E: admin: WireGuard device not listed", flush=True)
        return False
    status, location, _, _ = admin_request(
        "POST", "/remote/remove", {"csrf": csrf, "address": found.group(1)}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    _, _, listed, _ = admin_request("GET", "/remote", cookies=cookies)
    ok = ok and WG_DEVICE not in listed
    print(f"DEDE_E2E: admin: WireGuard removal {'PASS' if ok else 'FAIL'}", flush=True)
    return ok


def admin_diagnostics(session):
    """The report lists every part (rows are language-independent)."""
    cookies, csrf = session
    status, location, _, _ = admin_request("POST", "/system/diagnostics", {"csrf": csrf}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    page = admin_request("GET", location, cookies=cookies)[2] if ok else ""
    rows = re.findall(r'<div class="row film"><span>([^<]*)</span><span class="size">([^<]*)</span>', page)
    ok = ok and len(rows) >= 7 and {"Tailscale", "WireGuard"} <= {label for label, _ in rows}
    print(f"DEDE_E2E: admin: diagnostics {'PASS' if ok else 'FAIL'} {rows}", flush=True)
    return ok


def admin_measurement(session, timeout=300):
    """Channel start measurement: started from the console, the report comes
    as a download and names the test channels."""
    cookies, csrf = session
    status, location, _, _ = admin_request("POST", "/system/measure", {"csrf": csrf}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    report, status = "", None
    deadline = time.monotonic() + timeout
    while ok and time.monotonic() < deadline:
        status, _, report, _ = admin_request("GET", "/system/measure.txt", cookies=cookies)
        if status == 200 and "Fertig" in report:
            break
        time.sleep(10)
    ok = ok and "Sender in der Liste" in report and "== TRT 1" in report and "Fertig" in report
    print(f"DEDE_E2E: admin: measurement {'PASS' if ok else 'FAIL'} (HTTP {status}): {report[-600:]!r}",
          flush=True)
    return ok


def admin_devmode_on(session):
    """Wrong password refused; with the right one the key page offers the
    private key once. Returns (request id, key) or None."""
    cookies, csrf = session
    _, _, page, _ = admin_request("POST", "/system/devmode/on", {"csrf": csrf, "password": "falsch"}, cookies)
    # Language-independent (the console may be in Turkish by now).
    if 'role="alert"' not in page or 'action="/system/devmode/on"' not in page:
        print("DEDE_E2E: devmode: wrong password was not refused", flush=True)
        return None
    status, location, _, _ = admin_request(
        "POST", "/system/devmode/on", {"csrf": csrf, "password": ADMIN_PASSWORD}, cookies)
    if status != 303 or not (location or "").startswith("/apply/") or not admin_outcome(location, cookies):
        print(f"DEDE_E2E: devmode: switching on FAIL ({status} {location})", flush=True)
        return None
    request_id = location.split("/")[2].split("?")[0]
    _, _, page, _ = admin_request("GET", location, cookies=cookies)
    if f'action="/system/devmode/key/{request_id}"' not in page or 'class="devmode"' not in page:
        print("DEDE_E2E: devmode: no key page or no developer bar", flush=True)
        return None
    status, _, key, _ = admin_request("POST", f"/system/devmode/key/{request_id}", {"csrf": csrf}, cookies)
    ok = status == 200 and key.startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    print(f"DEDE_E2E: devmode: on and key downloaded {'PASS' if ok else 'FAIL'}", flush=True)
    return (request_id, key) if ok else None


def devmode_key_gone(session, key):
    cookies, csrf = session
    status, location, _, _ = admin_request("POST", f"/system/devmode/key/{key[0]}", {"csrf": csrf}, cookies)
    _, _, system, _ = admin_request("GET", "/system", cookies=cookies)
    ok = (status == 303 and location == "/system?n=dev-key-gone"
          and "ssh -i dede-tv-dev.key root@" in system and 'class="devmode"' in system)
    print(f"DEDE_E2E: devmode: key offered only once {'PASS' if ok else 'FAIL'} ({status} {location})",
          flush=True)
    return ok


def ssh(key, *options, command="true"):
    """(exit status, output) of an ssh login to the guest's forwarded port."""
    with tempfile.TemporaryDirectory() as work:
        identity = Path(work) / "key"
        identity.write_text(key)
        identity.chmod(0o600)
        result = subprocess.run(
            ["ssh", "-i", str(identity), "-p", SSH_PORT, "-o", "BatchMode=yes",
             "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
             "-o", "ConnectTimeout=20", "-o", "LogLevel=ERROR", *options, "root@127.0.0.1", command],
            capture_output=True, text=True, timeout=90)
    return result.returncode, (result.stdout + result.stderr).strip()


def devmode_ssh(key):
    """The key opens a root shell; a password is never asked for."""
    deadline = time.monotonic() + 90
    while True:
        status, output = ssh(key[1], command="echo dede-ssh-ok; systemctl is-active dede-devmode-off.timer")
        if status == 0 or time.monotonic() >= deadline:
            break
        time.sleep(5)
    _, refused = ssh(key[1], "-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=password")
    ok = status == 0 and "dede-ssh-ok\nactive" in output \
        and "Permission denied (publickey)" in refused
    print(f"DEDE_E2E: devmode: ssh {'PASS' if ok else 'FAIL'} ({status} {output[-120:]!r} / {refused[-80:]!r})",
          flush=True)
    return ok


def one_dhcp_client(key):
    """Only systemd-networkd configures the network: ifupdown's dhcpcd is off."""
    status, output = ssh(key[1], command="pidof dhcpcd >/dev/null && echo dhcpcd-running; "
                                         "systemctl is-enabled networking.service; "
                                         "networkctl list --no-legend | grep -c configured")
    ok = status == 0 and output.split() == ["masked", "1"]
    print(f"DEDE_E2E: network: one dhcp client {'PASS' if ok else 'FAIL'} ({status} {output[-120:]!r})",
          flush=True)
    return ok


def admin_devmode_off(session, key):
    cookies, csrf = session
    status, location, _, _ = admin_request("POST", "/system/devmode/off", {"csrf": csrf}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    _, _, system, _ = admin_request("GET", "/system", cookies=cookies)
    closed, output = ssh(key[1])
    ok = ok and 'class="devmode"' not in system and 'action="/system/devmode/on"' in system and closed != 0
    print(f"DEDE_E2E: devmode: off {'PASS' if ok else 'FAIL'} ({closed} {output[-80:]!r})", flush=True)
    return ok


def admin_maintenance(session, action):
    cookies, csrf = session
    status, location, _, _ = admin_request("POST", f"/system/{action}", {"csrf": csrf}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    print(f"DEDE_E2E: admin: {action} {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


def tailscale_probe(session):
    """Diagnostic only: finishing the sign-in needs a Tailscale account."""
    cookies, csrf = session
    try:
        status, location, _, _ = admin_request("POST", "/remote/tailscale/login", {"csrf": csrf}, cookies)
        if status == 303 and (location or "").startswith("/apply/"):
            admin_outcome(location, cookies, timeout=90)
            _, _, page, _ = admin_request("GET", location, cookies=cookies)
            found = re.search(r'href="(https://[^/"]+)/', page)
            print(f"DEDE_E2E: tailscale: sign-in link {'from ' + found.group(1) if found else 'missing'}",
                  flush=True)
    except OSError as exc:
        print(f"DEDE_E2E: tailscale: {type(exc).__name__}: {exc}", flush=True)


TUNNEL = "dedewg"


def tunnel_up(peer):
    """Bring the device's configuration up on the runner (needs root, ip, wg)."""
    fields = dict(re.findall(r"^(\w+) = (.+)$", peer, re.M))
    try:
        with tempfile.NamedTemporaryFile("w", delete=False) as key:
            key.write(fields["PrivateKey"] + "\n")
        os.chmod(key.name, 0o600)
        for command in (["ip", "link", "add", TUNNEL, "type", "wireguard"],
                        ["wg", "set", TUNNEL, "private-key", key.name, "peer", fields["PublicKey"],
                         "endpoint", fields["Endpoint"], "allowed-ips", fields["AllowedIPs"],
                         "persistent-keepalive", "5"],
                        ["ip", "address", "add", fields["Address"], "dev", TUNNEL],
                        ["ip", "link", "set", TUNNEL, "up"],
                        ["ip", "route", "replace", fields["AllowedIPs"], "dev", TUNNEL]):
            subprocess.run(command, check=True, capture_output=True, timeout=10)
        os.unlink(key.name)
        return True
    except (KeyError, OSError, subprocess.SubprocessError) as exc:
        print(f"DEDE_E2E: tunnel: cannot start: {type(exc).__name__}: {exc}", flush=True)
        return False


def tunnel_reaches_console(timeout):
    """True once the console answers at 10.77.0.1 through the tunnel."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        connection = http.client.HTTPConnection("10.77.0.1", 8080, timeout=4)
        try:
            connection.request("GET", "/login")
            reply = connection.getresponse()
            if reply.status == 200 and "Dede" in reply.read().decode("utf-8", "replace"):
                print("DEDE_E2E: tunnel: console reached at 10.77.0.1", flush=True)
                return True
        except OSError:
            pass
        finally:
            connection.close()
        time.sleep(2)
    print(f"DEDE_E2E: tunnel: console not reached within {timeout}s", flush=True)
    return False


def tunnel_down():
    subprocess.run(["ip", "link", "delete", TUNNEL], check=False, capture_output=True, timeout=10)


def admin_learn(session, guest, action, key):
    """Assign a key: ask the console, then press it on the remote."""
    cookies, csrf = session
    status, location, _, _ = admin_request("POST", "/controls/learn", {"csrf": csrf, "action": action}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/")
    if ok:
        # The helper may start waiting for the key only after a while: press
        # until it answers.
        for _ in range(8):
            time.sleep(3)
            guest.remote_key(key)
            ok = admin_outcome(location, cookies, timeout=3, quiet=True)
            if ok is not None:
                break
        _, _, page, _ = admin_request("GET", location, cookies=cookies)
        ok = bool(ok) and f"KEY_{key.upper()}" in page
    print(f"DEDE_E2E: admin: learn {action} = {key} {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


def admin_form(session, path, fields):
    """POST a console form and wait for the change to be applied."""
    cookies, csrf = session
    status, location, _, _ = admin_request("POST", path, {"csrf": csrf, **fields}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    print(f"DEDE_E2E: admin: {path} {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


def lineup_draft(page):
    """(channel names, order, blocked) of the console's channel list page."""
    names = [html.unescape(n) for n in re.findall(r'<span class="title">([^<]*)<span', page)]
    order = re.search(r'name="order" value="([^"]*)"', page)
    blocked = re.search(r'name="blocked" value="([^"]*)"', page)
    return names, order and order.group(1), blocked and blocked.group(1)


def admin_lineup(session, move_up, block):
    """Moves one channel a place up and blocks another in the console's
    channel list, then saves; True once the change is applied."""
    cookies, csrf = session
    status, _, page, _ = admin_request("GET", "/lineup", cookies=cookies)
    for act, name in (("up", move_up), ("toggle", block)):
        names, order, blocked = lineup_draft(page)
        if status != 200 or order is None or name not in names:
            print(f"DEDE_E2E: lineup: {name!r} not listed ({status}): {names}", flush=True)
            return False
        status, _, page, _ = admin_request(
            "POST", "/lineup", {"csrf": csrf, "order": order, "blocked": blocked,
                                "act": f"{act}:{names.index(name)}"}, cookies)
    names, order, blocked = lineup_draft(page)
    print(f"DEDE_E2E: lineup: draft {names} blocked {blocked!r}", flush=True)
    return status == 200 and admin_form(session, "/lineup", {"order": order, "blocked": blocked,
                                                             "act": "save"})


def admin_release_dead(session, name):
    """Releases the (only) dead channel, which must be `name`."""
    cookies, _ = session
    status, _, page, _ = admin_request("GET", "/lineup", cookies=cookies)
    names, order, blocked = lineup_draft(page)
    release = re.findall(r'name="release" value="([^"]+)" data-index="([0-9]+)"', page)
    listed = [names[order.split(",").index(i)] for _, i in release] if order else []
    if status != 200 or listed != [name]:
        print(f"DEDE_E2E: lineup: dead channels {listed} instead of {[name]} ({status})", flush=True)
        return False
    return admin_form(session, "/lineup", {"order": order, "blocked": blocked, "release": html.unescape(release[0][0])})


def wait_for_optimized_films(session, timeout=900, stall=360):
    """Watch both passes. A renamed MKV alone can still contain VP9."""
    cookies, _ = session
    start = last_change = time.monotonic()
    previous = None
    while True:
        status, _, files, _ = admin_request("GET", "/channels/7", cookies=cookies)
        summary, _, page, _ = admin_request("GET", "/channels", cookies=cookies)
        if status != 200 or summary != 200:
            print(f"DEDE_E2E: media: channel pages HTTP {status}, {summary}", flush=True)
            return False
        renamed = "Kurz Film.mkv" in files
        ready = re.search(r'role="status">(\d+ / \d+) ', page)
        percent = re.search(r'<progress max="100" value="(\d+)"', page)
        state = (renamed, ready[1] if ready else "-", percent[1] if percent else "-")
        now = time.monotonic()
        if state != previous:
            print(f"DEDE_E2E: media: mkv={renamed} ready={state[1]} progress={state[2]}%", flush=True)
            previous, last_change = state, now
        if renamed and state[1] == "2 / 2":
            return True
        if now - last_change >= stall or now - start >= timeout:
            print(f"DEDE_E2E: media: waited {now-start:.0f}s, unchanged {now-last_change:.0f}s", flush=True)
            return False
        time.sleep(10)


def admin_page_contains(session, path, text, timeout=0):
    cookies, _ = session
    deadline = time.monotonic() + timeout
    while True:
        status, _, page, _ = admin_request("GET", path, cookies=cookies)
        if status == 200 and text in page:
            return True
        if time.monotonic() >= deadline:
            shown = " ".join(re.sub(r"<[^>]+>", " ", page).split())[-400:]
            print(f"DEDE_E2E: admin: {path} without {text!r} ({status}): {shown}", flush=True)
            return False
        time.sleep(10)


def usb_power_switch():
    """True if a USB key device still carries logind's power-switch tag."""
    try:
        text = Path(SERIAL_LOG).read_bytes().decode("utf-8", "replace")
    except OSError:
        return True
    lines = re.findall(r"DEDE_CI_USB_INPUT: (\S+) tags=(\S*)", text)
    print(f"DEDE_E2E: usb input devices {lines}", flush=True)
    return any("power-switch" in tags for _, tags in lines)


def usb_power_ignored(guest):
    """A second USB keyboard (not the learned, grabbed remote): its power
    key must not switch the TV off."""
    try:
        guest.hmp("device_del remote")
        guest.hmp("device_add usb-kbd,id=power,bus=xhci.0,display=video0")
        time.sleep(8)
        guest.remote_key("power")
        time.sleep(15)
        return wait_for(guest, "usb-power", "kanald", timeout=30)
    except OSError as error:
        print(f"DEDE_E2E: power key: guest gone ({type(error).__name__})", flush=True)
        return False


def web_key(session, action):
    cookies, csrf = session
    status, _, _, _ = admin_request("POST", "/tv/key", {"csrf": csrf, "action": action, "js": "1"}, cookies)
    print(f"DEDE_E2E: admin: web key {action} {status}", flush=True)
    return status == 204


def jpeg_size(data):
    """(width, height) from a JPEG's frame header, or None."""
    if not (data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")):
        return None
    for marker in (b"\xff\xc0", b"\xff\xc2"):
        at = data.find(marker)
        if at > 0 and len(data) >= at + 9:
            return int.from_bytes(data[at + 7:at + 9], "big"), int.from_bytes(data[at + 5:at + 7], "big")
    return None


def live_frame(cookies):
    url = urllib.parse.urlsplit(ADMIN_URL)
    connection = http.client.HTTPConnection(url.hostname, url.port, timeout=30)
    try:
        connection.request("GET", "/tv/frame.jpg",
                           headers={"Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())})
        reply = connection.getresponse()
        return reply.status, reply.getheader("Content-Type"), reply.read()
    except OSError as error:
        return 0, None, str(error).encode()
    finally:
        connection.close()


def panel_mean(jpeg):
    """Mean colour of the area where the channel list opens (left third)."""
    import io
    from PIL import Image, ImageStat
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    width, height = image.size
    box = image.crop((int(width * 0.08), int(height * 0.40), int(width * 0.30), int(height * 0.60)))
    return ImageStat.Stat(box).mean


def live_picture(session, guest):
    """The live picture is what the TV shows (640x360 JPEGs): it moves (the
    test signal has a running clock) and shows the channel list too."""
    cookies, _ = session
    first = live_frame(cookies)
    time.sleep(2)
    second = live_frame(cookies)
    pressed = web_key(session, "ok") and wait_for(guest, "web-ok-list", "kanald", mode="overlay", timeout=20)
    # Under emulation the picture can lag the screen by a few frames.
    listed = live_frame(cookies)
    for _ in range(8):
        if not (pressed and listed[2].startswith(b"\xff\xd8") and second[2].startswith(b"\xff\xd8")) \
                or panel_change(second[2], listed[2]) > 30:
            break
        time.sleep(1)
        listed = live_frame(cookies)
    closed = web_key(session, "back") and wait_for(guest, "web-back-closes", "kanald", timeout=20)
    frames = [first, second, listed]
    for name, (_, _, data) in zip(("live-first", "live-second", "live-list"), frames):
        if data.startswith(b"\xff\xd8"):
            print(f"DEDE_E2E_SHOT: {name} {base64.b64encode(data).decode()}", flush=True)
    sizes = [jpeg_size(data) for _, _, data in frames]
    print(f"DEDE_E2E: admin: live picture {[(s, t, len(d)) for s, t, d in frames]} sizes {sizes}", flush=True)
    ok = (pressed and closed and all(s == 200 and t == "image/jpeg" for s, t, _ in frames)
          and all(size == (640, 360) for size in sizes) and first[2] != second[2])
    if ok:
        print(f"DEDE_E2E: admin: live picture list area {panel_mean(second[2])} -> "
              f"{panel_mean(listed[2])}", flush=True)
        ok = panel_change(second[2], listed[2]) > 30
    return ok


def panel_change(before, during):
    return sum(abs(a - b) for a, b in zip(panel_mean(before), panel_mean(during))) / 3


def is_splash(path):
    """Dede TV's start screen: dark anthracite corners, the light lion in the
    middle and the gold dots below."""
    width, height, pixels = read_ppm(path)

    def rgb(fx, fy):
        at = (int(fy * height) * width + int(fx * width)) * 3
        return pixels[at:at + 3]

    corners = [rgb(x, y) for x in (0.03, 0.97) for y in (0.03, 0.97)]
    dark = all(10 <= c <= 30 for pixel in corners for c in pixel)
    light = sum(1 for x in range(400, 601, 4) for y in range(250, 401, 4)
                if min(rgb(x / 1000, y / 1000)) > 180)
    return dark and light >= 40


def saw_splash(guest, timeout=150):
    """Watch the start until the splash shows, or the TV picture comes first.
    The CI step watches the first minute of the start already."""
    seen = os.environ.get("DEDE_E2E_SPLASH_SEEN", "")
    if seen and Path(seen).is_file():
        print(f"DEDE_E2E: {guest.label}: PASS boot splash (seen while starting)", flush=True)
        log_preview(guest, Path(seen), "boot-splash")
        return True
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        path = guest.capture("boot-splash")
        try:
            if is_splash(path):
                print(f"DEDE_E2E: {guest.label}: PASS boot splash", flush=True)
                log_preview(guest, path, "boot-splash")
                return True
            if judge(path, "trt1", "fullscreen")[0]:
                break
        finally:
            path.unlink(missing_ok=True)
            guest.shots -= 1
        time.sleep(2)
    print(f"DEDE_E2E: {guest.label}: FAIL boot splash not seen", flush=True)
    return False


def serial_lines():
    try:
        return Path(SERIAL_LOG).read_bytes().decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def own_channel_in_sync(start, end):
    """No "large audio sync error" of more than 5 s between the serial lines
    `start` and `end` (channel 05 only)."""
    errors = [float(m.group(1)) for line in serial_lines()[start:end]
              for m in [re.search(r"large audio sync error: (-?[0-9.]+)", line)] if m]
    big = [e for e in errors if abs(e) > 5000]
    print(f"DEDE_E2E: own channel sync errors {len(errors)}, of more than 5 s: {big[:5]}", flush=True)
    return not big


def admin_audio(session, output, device):
    """The controls page offers the outputs; Kodi follows the choice."""
    cookies, csrf = session
    _, _, page, _ = admin_request("GET", "/controls", cookies=cookies)
    if 'name="output" value="auto"' not in page or 'name="output" value="internal"' not in page:
        print("DEDE_E2E: admin: sound outputs not offered", flush=True)
        return False
    status, location, _, _ = admin_request("POST", "/controls/audio", {"csrf": csrf, "output": output}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    deadline = time.monotonic() + 30
    while ok:
        seen = [line.split("DEDE_CI_AUDIO: ", 1)[1].strip() for line in serial_lines() if "DEDE_CI_AUDIO: " in line]
        if seen and seen[-1] == device:
            break
        if time.monotonic() >= deadline:
            ok = False
            print(f"DEDE_E2E: admin: Kodi sound output {seen[-1:]} instead of {device}", flush=True)
        time.sleep(2)
    print(f"DEDE_E2E: admin: sound output {output} {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


def admin_ezan(session):
    """Upload a short MP3 as the Ezan and play it on the TV."""
    cookies, csrf = session
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "ezan.mp3"
        made = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=520:duration=4",
                               "-c:a", "libmp3lame", "-b:a", "64k", str(path)],
                              capture_output=True, text=True, timeout=120)
        if made.returncode != 0:
            print(f"DEDE_E2E: admin: Ezan MP3 not made: {made.stderr[-200:]}", flush=True)
            return False
        audio = path.read_bytes()
    boundary = "----dedeE2E" + os.urandom(8).hex()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"csrf\"\r\n\r\n{csrf}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"ezan\"; filename=\"ezan.mp3\"\r\n"
            f"Content-Type: audio/mpeg\r\n\r\n").encode() + audio + f"\r\n--{boundary}--\r\n".encode()
    url = urllib.parse.urlsplit(ADMIN_URL)
    connection = http.client.HTTPConnection(url.hostname, url.port, timeout=120)
    try:
        connection.request("POST", "/prayer/ezan", body=body, headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}", "Origin": ADMIN_URL,
            "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())})
        reply = connection.getresponse()
        reply.read()
        saved = reply.status == 303 and (reply.getheader("Location") or "").endswith("n=ezan-saved")
    except OSError as exc:
        print(f"DEDE_E2E: admin: Ezan upload {type(exc).__name__}: {exc}", flush=True)
        return False
    finally:
        connection.close()
    started = serial_count("DEDE_PRAYER: Ezan for ")
    ended = serial_count("DEDE_PRAYER: Ezan over, channel back")
    status, location, _, _ = admin_request("POST", "/prayer/test", {"csrf": csrf}, cookies)
    ok = (saved and status == 303 and location.endswith("n=ezan-test")
          and wait_serial_count("DEDE_PRAYER: Ezan for ", started + 1, timeout=60)
          and wait_serial_count("DEDE_PRAYER: Ezan over, channel back", ended + 1, timeout=120))
    print(f"DEDE_E2E: admin: Ezan {'PASS' if ok else 'FAIL'} (upload {'ok' if saved else 'failed'}, {status} {location})",
          flush=True)
    return ok


def made_video(seconds, source, name):
    """A small H.264/AAC MP4 (bytes) from an ffmpeg lavfi source."""
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / name
        made = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
             f"{source}{':' if '=' in source else '='}size=320x180:rate=10:d={seconds}",
             "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-shortest",
             "-c:v", "libx264", "-preset", "ultrafast", "-crf", "36", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "48k", str(path)], capture_output=True, text=True, timeout=300)
        if made.returncode != 0:
            print(f"DEDE_E2E: admin: {name} not made: {made.stderr[-200:]}", flush=True)
            return b""
        return path.read_bytes()


def admin_ads(guest, session):
    """Film, spot and settings from the console; then a break on channel 07."""
    cookies, csrf = session
    film = made_video(240, "testsrc2", "Lang.mp4")
    if not (film and admin_upload(session, film=film, name="Lang.mp4") and wait_restart(guest, "kanald")):
        return False
    spot = made_video(12, "color=c=yellow", "Spot.mp4")
    boundary = "----dedeE2E" + os.urandom(8).hex()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"csrf\"\r\n\r\n{csrf}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"film\"; filename=\"Spot.mp4\"\r\n"
            f"Content-Type: video/mp4\r\n\r\n").encode() + spot + f"\r\n--{boundary}--\r\n".encode()
    url = urllib.parse.urlsplit(ADMIN_URL)
    connection = http.client.HTTPConnection(url.hostname, url.port, timeout=120)
    try:
        connection.request("POST", "/ads/upload", body=body, headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}", "Origin": ADMIN_URL,
            "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())})
        reply = connection.getresponse()
        reply.read()
        # The upload sends the ad settings to the TV at once (it restarts).
        uploaded = reply.status == 303 and (reply.getheader("Location") or "").endswith("?back=/ads")
    except OSError as exc:
        print(f"DEDE_E2E: admin: spot upload {type(exc).__name__}: {exc}", flush=True)
        return False
    finally:
        connection.close()
    if not (uploaded and wait_restart(guest, "kanald")):
        print(f"DEDE_E2E: admin: ads not set up (upload {'ok' if uploaded else 'failed'})", flush=True)
        return False
    _, _, page, _ = admin_request("GET", "/ads", cookies=cookies)
    if not ('name="spot_0" value="Spot.mp4"' in page
            and admin_form(session, "/ads", {"interval": "1", "channel": "Dede Neu",
                                             "spot_0": "Spot.mp4", "prio_0": "5"})
            and wait_restart(guest, "kanald")):
        print("DEDE_E2E: admin: ads not set up (settings)", flush=True)
        return False
    breaks = serial_count("DEDE_ADS: break")
    seen = len(serial_lines())
    time.sleep(6)
    guest.key("0", settle=0.3)
    guest.key("7", settle=1)
    # One cycle is about 4.5 minutes: the long film, the short one and the spot.
    # Tuned in during a break, the spot plays at once (no cut needed).
    deadline = time.monotonic() + 450
    while serial_count("DEDE_ADS: break") <= breaks and not any(
            "DEDE_VIRTUAL: Dede Neu -> Spot.mp4 (ad)" in line for line in serial_lines()[seen:]):
        if time.monotonic() >= deadline:
            print("DEDE_E2E: admin: no ad break within 450 s", flush=True)
            return False
        time.sleep(5)
    deadline, spot_seen, resumed = time.monotonic() + 90, False, None
    while time.monotonic() < deadline and resumed is None:
        spot_seen = False
        for line in serial_lines()[seen:]:
            if "DEDE_VIRTUAL: Dede Neu -> Spot.mp4 (ad)" in line:
                spot_seen = True
                continue
            found = re.search(r"DEDE_VIRTUAL: Dede Neu -> Lang\.mp4 @ ([0-9.]+)s", line)
            if spot_seen and found:
                resumed = float(found.group(1))
        time.sleep(3)
        if spot_seen and resumed is None:
            capture = guest.capture("ad-spot")
            log_preview(guest, capture, "ad-spot")
            os.unlink(capture)
    # The film went on at its first minute (plus the start-up time).
    ok = spot_seen and resumed is not None and 59.0 <= resumed <= 75.0
    print(f"DEDE_E2E: admin: ad break {'PASS' if ok else 'FAIL'} (spot {spot_seen}, film again at {resumed})",
          flush=True)
    return ok


def admin_audio_test(session):
    cookies, csrf = session
    played = serial_count("DEDE_AUDIO: test tone")
    status, location, _, _ = admin_request("POST", "/controls/audio/test", {"csrf": csrf}, cookies)
    ok = status == 303 and wait_serial_count("DEDE_AUDIO: test tone", played + 1, timeout=30)
    print(f"DEDE_E2E: admin: test tone {'PASS' if ok else 'FAIL'} ({status} {location})", flush=True)
    return ok


def admin_raw(method, path, cookies, body=None, headers=None):
    """(status, Location, body bytes) for downloads and uploads."""
    url = urllib.parse.urlsplit(ADMIN_URL)
    connection = http.client.HTTPConnection(url.hostname, url.port, timeout=120)
    try:
        connection.request(method, path, body=body, headers={
            **(headers or {}), "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())})
        reply = connection.getresponse()
        return reply.status, reply.getheader("Location") or "", reply.read()
    except OSError as error:
        print(f"DEDE_E2E: admin: {method} {path} {type(error).__name__}: {error}", flush=True)
        return 0, "", b""
    finally:
        connection.close()


def backup_download(session):
    """The backup tar, if it holds the settings with channel 07."""
    import io
    import tarfile
    cookies, _ = session
    status, _, data = admin_raw("GET", "/system/backup", cookies)
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            manifest = json.load(tar.extractfile("dede-backup.json"))
    except (tarfile.TarError, KeyError, ValueError, TypeError) as error:
        print(f"DEDE_E2E: admin: backup {status} unreadable: {error}", flush=True)
        return None
    ok = status == 200 and any(c.get("number") == 7 and c.get("name") == "Dede Neu"
                               for c in manifest.get("channels", []))
    print(f"DEDE_E2E: admin: backup {status} {len(data)} bytes {'PASS' if ok else 'FAIL'}", flush=True)
    return data if ok else None


def backup_restore(session, backup):
    cookies, csrf = session
    boundary = "----dedeE2E" + os.urandom(8).hex()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"csrf\"\r\n\r\n{csrf}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"backup\"; filename=\"backup.tar\"\r\n"
            f"Content-Type: application/x-tar\r\n\r\n").encode() + backup + f"\r\n--{boundary}--\r\n".encode()
    status, preview, _ = admin_raw("POST", "/system/restore", cookies, body, {
        "Content-Type": f"multipart/form-data; boundary={boundary}", "Origin": ADMIN_URL})
    _, _, page, _ = admin_request("GET", preview, cookies=cookies) if preview.startswith("/system/restore/") \
        else (0, None, "", None)
    shown = "07 Dede Neu" in page
    status2, location, _, _ = admin_request("POST", preview, {"csrf": csrf}, cookies) if shown \
        else (0, "", "", None)
    ok = shown and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    print(f"DEDE_E2E: admin: restore {status} {preview} {status2} {location} {'PASS' if ok else 'FAIL'}",
          flush=True)
    return ok


def admin_volume(session, start, maximum):
    cookies, csrf = session
    status, location, _, _ = admin_request("POST", "/controls/volume",
                                           {"csrf": csrf, "start": str(start), "max": str(maximum)}, cookies)
    ok = status == 303 and (location or "").startswith("/apply/") and admin_outcome(location, cookies)
    print(f"DEDE_E2E: admin: volume {start}/{maximum} {'PASS' if ok else 'FAIL'}", flush=True)
    return ok


def volumes_seen():
    try:
        text = Path(SERIAL_LOG).read_bytes().decode("utf-8", "replace")
    except OSError:
        return []
    return [int(v) for v in re.findall(r"DEDE_CI_VOLUME: (\d+)", text)]


def admin_outcome(location, cookies, timeout=60, quiet=False):
    """Poll the apply page until the root helper answered; with quiet, None
    while it has not answered yet."""
    deadline = time.monotonic() + timeout
    while True:
        _, _, page, _ = admin_request("GET", location, cookies=cookies)
        # Language-independent: the console marks the outcome by role.
        if 'role="status"' in page:
            return True
        if 'role="alert"' in page:
            print(f"DEDE_E2E: admin: apply failed: {re.sub(r'<[^>]+>', ' ', page)[-200:]}", flush=True)
            return False
        if time.monotonic() >= deadline:
            break
        time.sleep(2)
    if quiet:
        return None
    print("DEDE_E2E: admin: apply timed out", flush=True)
    return False


def admin_sign_in():
    """Wrong password refused; the right one opens the administration."""
    try:
        status, location, _, _ = admin_request("GET", "/")
        if status != 303 or location != "/login":
            print(f"DEDE_E2E: admin: / without session gave {status} {location}", flush=True)
            return False
        _, _, _, cookies = admin_request("GET", "/login")
        token = cookies.get("dede_form", "")
        _, _, page, new = admin_request("POST", "/login", {"form": token, "password": "falsch"}, cookies)
        if "Das Passwort stimmt nicht." not in page or new.get("dede_session"):
            print("DEDE_E2E: admin: wrong password was not refused", flush=True)
            return False
        status, location, _, new = admin_request(
            "POST", "/login", {"form": token, "password": ADMIN_PASSWORD}, cookies)
        session = new.get("dede_session")
        if status != 303 or location != "/" or not session:
            print(f"DEDE_E2E: admin: sign-in gave {status} {location}", flush=True)
            return False
        status, _, page, _ = admin_request("GET", "/", cookies={"dede_session": session})
        ok = status == 200 and "Verwaltung" in page
        print(f"DEDE_E2E: admin: sign-in {'PASS' if ok else 'FAIL'}", flush=True)
        return ok
    except OSError as exc:
        print(f"DEDE_E2E: admin: {type(exc).__name__}: {exc}", flush=True)
        return False


def serial_count(needle):
    try:
        text = Path(SERIAL_LOG).read_bytes().decode("utf-8", "replace")
    except OSError:
        return 0
    return sum(1 for line in text.splitlines() if needle in line)


def wait_serial_count(needle, minimum, timeout=60):
    deadline = time.monotonic() + timeout
    while serial_count(needle) < minimum:
        if time.monotonic() >= deadline:
            print(f"DEDE_E2E: serial: fewer than {minimum} lines with {needle!r}", flush=True)
            return False
        time.sleep(2)
    return True


def after_film_change(timeout=180):
    """Kodi drops a key pressed while 05 changes films (the CI films last
    about half a minute, so that gap comes often): press 3 s after a film
    started near its beginning."""
    needle = "DEDE_VIRTUAL: Dede Film ->"
    deadline = time.monotonic() + timeout
    seen = serial_count(needle)
    while time.monotonic() < deadline:
        if wait_serial_count(needle, seen + 1, timeout=max(1, deadline - time.monotonic())):
            text = Path(SERIAL_LOG).read_bytes().decode("utf-8", "replace")
            last = [line for line in text.splitlines() if needle in line][-1]
            seen = serial_count(needle)
            match = re.search(r" @ ([0-9.]+)s", last)
            if match and float(match.group(1)) <= 10:
                break
    time.sleep(3)


def back_to_01(guest, step):
    """The viewer leaves 05 with "1". A key pressed in the second a film on
    05 ends loses against the guard opening the next film (seen under
    emulation, where a film can hang at its end); the viewer presses again."""
    after_film_change()
    guest.key("1", settle=0.5)
    if wait_for(guest, step, "trt1", timeout=90):
        return True
    print(f"DEDE_E2E: {guest.label}: pressing 1 again (film hand-over)", flush=True)
    time.sleep(10)
    guest.key("1", settle=0.5)
    return wait_for(guest, f"{step}-again", "trt1", timeout=90)


def virtual_positions_ok(minimum, timeout=60):
    """The CI guest compares Kodi's position with the core schedule on
    every local-channel start; require enough "ok" lines and no mismatch."""
    deadline = time.monotonic() + timeout
    while True:
        if serial_count("DEDE_CI_VIRTUAL: mismatch"):
            print("DEDE_E2E: serial: local channel position does not match its schedule", flush=True)
            serial_contains("DEDE_CI_VIRTUAL: mismatch", timeout=0)
            return False
        if serial_count("DEDE_CI_VIRTUAL: ok") >= minimum:
            serial_contains("DEDE_CI_VIRTUAL: ok", timeout=0)
            return True
        if time.monotonic() >= deadline:
            print(f"DEDE_E2E: serial: fewer than {minimum} local channel position checks", flush=True)
            return False
        time.sleep(2)


def wait_for_install():
    return serial_contains("DEDE_INSTALL: installed to /dev/sda", timeout=1500,
                           fail_on="DEDE_INSTALL: failed:")


def serial_contains(*needles, timeout=30, fail_on=None):
    """The guest's serial console (QEMU -serial) shows the guard's events."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            text = Path(SERIAL_LOG).read_bytes().decode("utf-8", "replace")
            for line in text.splitlines():
                if fail_on and fail_on in line:
                    print(f"DEDE_E2E: serial: {line.strip()[:300]}", flush=True)
                    return False
                if all(needle in line for needle in needles):
                    print(f"DEDE_E2E: serial: {line.strip()[:200]}", flush=True)
                    return True
        except OSError:
            pass
        if time.monotonic() >= deadline:
            print(f"DEDE_E2E: serial: missing {needles}", flush=True)
            return False
        time.sleep(2)


def wait_restart(guest, expected, timeout=None):
    timeout = RESTART_TIMEOUT if timeout is None else timeout
    started = time.monotonic()
    interrupted = False
    while time.monotonic() - started < timeout:
        ppm = guest.capture("restart")
        ok, result, stock = judge(ppm, expected, "fullscreen")
        # Blank/uniform captures are expected while Kodi is restarting.
        # They still count as interrupted playback and must recover before
        # the deadline; only an actual stock Kodi UI is an immediate failure.
        if stock is not None and not stock.startswith((
                "blank or black QEMU frame", "uniform QEMU frame")):
            print(f"DEDE_E2E: {guest.label}: FAIL restart exposed stock Kodi UI: {stock}",
                  flush=True)
            log_preview(guest, ppm, "restart-stock-kodi")
            return False
        # A different live channel is not a valid restart interruption:
        # accepting it would hide an unintended channel switch on recovery.
        if result["channel"] is not None and result["channel"] != expected:
            print(f"DEDE_E2E: {guest.label}: FAIL restart switched to "
                  f"{result['channel']} instead of {expected}", flush=True)
            log_preview(guest, ppm, "restart-wrong-channel")
            return False
        if not ok and not interrupted:
            interrupted = True
            print(f"DEDE_E2E: {guest.label}: picture interrupted (Kodi restarting) "
                  f"after={time.monotonic() - started:.1f}s", flush=True)
            log_preview(guest, ppm, "restart-interrupted")
        elif ok and interrupted:
            print(f"DEDE_E2E: {guest.label}: PASS restart expected={expected} "
                  f"after={time.monotonic() - started:.1f}s result={json.dumps(result, sort_keys=True)}",
                  flush=True)
            log_preview(guest, ppm, "restart-resumed")
            return True
        os.unlink(ppm)
        guest.shots -= 1
        time.sleep(3)
    ppm = guest.capture("restart-final")
    print(f"DEDE_E2E: {guest.label}: FAIL restart expected={expected} "
          f"interrupted={interrupted} after={timeout}s "
          f"result={json.dumps(channel_check.analyse(ppm), sort_keys=True)}", flush=True)
    log_preview(guest, ppm, "restart-final")
    return False


def main(argv):
    scenario = argv[3] if len(argv) == 4 else "tv"
    if len(argv) not in (3, 4) or scenario not in ("tv", "persistence", "stick"):
        print(__doc__, file=sys.stderr)
        return 2
    guest = Guest(*argv[:3])
    guest.out.mkdir(parents=True, exist_ok=True)
    total, scenario_run = {"tv": (TOTAL_STEPS, run), "persistence": (PERSISTENCE_STEPS, run_persistence),
                           "stick": (STICK_STEPS, run_stick)}[scenario]
    try:
        steps = scenario_run(guest)
    except (OSError, RuntimeError) as exc:
        print(f"DEDE_E2E: {guest.label}: ERROR {type(exc).__name__}: {exc}", flush=True)
        steps = guest.steps
        steps.append(("driver-error", False))
    passed = sum(ok for _, ok in steps)
    print(f"DEDE_E2E_SUMMARY: {guest.label}: {passed}/{total} passed: "
          + ", ".join(f"{name}={'ok' if ok else 'FAIL'}" for name, ok in steps), flush=True)
    return 0 if len(steps) == total and all(ok for _, ok in steps) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
