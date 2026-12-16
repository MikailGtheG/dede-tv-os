#!/usr/bin/env python3
"""Self-test for qemu_tv_e2e.py against a simulated QEMU monitor + TV."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.machinery
import importlib.util
import json
import os
import secrets
import urllib.parse
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
loader = importlib.machinery.SourceFileLoader("qemu_tv_e2e", str(HERE / "qemu_tv_e2e.py"))
spec = importlib.util.spec_from_loader(loader.name, loader)
e2e = importlib.util.module_from_spec(spec)
loader.exec_module(e2e)

ORDER = ["trt1", "atv", "kanald", "showtv", "dedefilm", "teskilat"]
NAMES = {"trt1": "TRT 1", "atv": "ATV", "kanald": "Kanal D", "showtv": "Show TV",
         "dedefilm": "Dede Film", "teskilat": "Teşkilat TV", "offline": "Test Offline"}
W, H = 640, 400


class FakeAdmin(BaseHTTPRequestHandler):
    """The administration console's HTTP contract (dede-tv-web/admin)."""
    code = "24681357"

    def log_message(self, *args):
        pass

    def reply(self, status, text="", location=None, cookies=()):
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        for name, value in cookies:
            self.send_header("Set-Cookie", f"{name}={value}; Path=/; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(text.encode())

    def cookies(self):
        pairs = (p.strip().split("=", 1) for p in (self.headers.get("Cookie") or "").split(";") if "=" in p)
        return dict(pairs)

    def do_GET(self):
        state = self.server.state
        session = self.cookies().get("dede_session")
        if self.path == "/setup" and state["password"] is None:
            return self.reply(200, "Einrichtungscode vom Fernseher", cookies=[("dede_form", "f" * 64)])
        if self.path == "/login":
            return self.reply(200, "Anmelden", cookies=[("dede_form", "f" * 64)])
        if session in state["sessions"]:
            if self.path == "/":
                title = "Yönetim" if state.get("language") == "tr" else "Verwaltung"
                return self.reply(200, f'{title} <input type="hidden" name="csrf" value="{"c" * 64}">')
            if self.path == "/iptv":
                return self.reply(200, state.get("iptv", ""))
            if self.path == "/system/measure.txt" and state.get("measured"):
                return self.reply(200, "Dede TV 1.0.4\n8 Sender in der Liste\n\n== TRT 1  (Server 10.0.2.2)"
                                       "\n  HLS mit 1 Qualitaeten\n\nFertig 12:00:00.\n")
            if self.path == "/system/backup":
                import io
                import tarfile
                manifest = json.dumps({"channels": [{"name": n, "number": 7} for n in state["channels"]]}).encode()
                data = io.BytesIO()
                with tarfile.open(fileobj=data, mode="w", format=tarfile.PAX_FORMAT) as tar:
                    info = tarfile.TarInfo("dede-backup.json")
                    info.size = len(manifest)
                    tar.addfile(info, io.BytesIO(manifest))
                self.send_response(200)
                self.end_headers()
                return self.wfile.write(data.getvalue())
            if self.path == "/system/restore/" + "e" * 64:
                return self.reply(200, "".join(f"07 {n}" for n in state["channels"]))
            if self.path == "/tv/frame.jpg" and state["broken"] != "no-live-picture":
                state["frames"] = state.get("frames", 0) + (0 if state["broken"] == "frozen-live-picture" else 1)
                import io
                from PIL import Image, ImageDraw
                image = Image.new("RGB", (640, 360), (164, 144, 33))
                tv = state["tv"]
                if tv.list_open and state["broken"] != "live-without-overlays":
                    ImageDraw.Draw(image).rectangle((0, 0, 275, 360), fill=(30, 31, 34))
                ImageDraw.Draw(image).text((300, 300), str(state["frames"]), fill=(255, 255, 255))
                out = io.BytesIO()
                image.save(out, "JPEG")
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.end_headers()
                return self.wfile.write(out.getvalue())
            if self.path == "/remote":
                devices = state["devices"]
                name = state.get("ipv6_name")
                endpoint = f'<input name="endpoint" value="{name}:51820">' if name else ""
                return self.reply(200, endpoint + "".join(f'{n} <input type="hidden" name="address" value="{a}">'
                                                          for a, n in devices.items()))
            if self.path == "/remote/ipv6":
                return self.reply(200, "2001:db8:1::5054:ff:fe12:3456 " + state.get("dyndns", ""))
            if self.path == "/apply/" + "7" * 32 + "?back=/system":
                rows = "".join(f'<div class="row film"><span>{k}</span><span class="size">läuft</span></div>'
                               for k in ("Fernsehbild", "Senderwächter", "Verwaltung", "Tailscale",
                                         "WireGuard", "Läuft seit", "Dienste mit Fehlern"))
                return self.reply(200, '<p role="status">Stand</p>' + rows)
            if self.path == "/apply/" + "5" * 32 + "?back=/remote" and state.get("peer"):
                return self.reply(200, '<p role="status">Fertig</p><svg class="qr"></svg>'
                                       f'<pre class="config">{state["peer"]}</pre>')
            if self.path == "/lineup":
                return self.reply(200, lineup_page(state["tv"], *state["tv"].lineup_draft()))
            if self.path == "/stats" and state["broken"] != "no-stats":
                return self.reply(200, "<tr><td>TRT 1</td><td>0:12</td></tr>")
            if self.path == "/stats/viewing.csv" and state["broken"] != "no-stats":
                return self.reply(200, "start,start_utc,seconds,number,key,name\n1,x,300,1,iptv:trt1.dede.test,TRT 1\n")
            if self.path == "/cameras":
                saved = state.get("camera_password")
                if not saved or state["broken"] == "camera-silent":
                    return self.reply(200, "<p>Noch kein Bericht</p>")
                leak = saved if state["broken"] == "camera-leak" else ""
                return self.reply(200, f'<strong class="warn">Kamera nicht erreichbar</strong>{leak}')
            if self.path == "/channels":
                ready = '<p class="msg ok" role="status">2 / 2 film hazır</p>' if state.get("optimized") else ""
                return self.reply(200, " ".join(state["channels"]) + ready)
            if self.path == "/channels/7":
                page = " ".join(state["films"])
                if state.get("optimizing"):
                    # Converted in the background: shown as .mkv from the next look on.
                    state["films"] = [f.replace("Kurz Film.webm", "Kurz Film.mkv") for f in state["films"]]
                    state["optimized"] = True
                return self.reply(200, page)
            if self.path == "/ads":
                spot = '<input type="hidden" name="spot_0" value="Spot.mp4">' if state.get("spot") else ""
                return self.reply(200, f'<input id="interval" name="interval" value="15">{spot}')
            if self.path == "/controls":
                return self.reply(200, '<input type="radio" name="output" value="auto" checked>'
                                       '<input type="radio" name="output" value="internal">')
            if self.path == "/system":
                if state.get("devmode"):
                    return self.reply(200, '<p class="devmode">An</p> ssh -i dede-tv-dev.key root@127.0.0.1')
                return self.reply(200, '<form method="post" action="/system/devmode/on">')
            if self.path == "/apply/" + "e" * 31 + "1" + "?back=/system" and state.get("devmode"):
                return self.reply(200, '<p class="devmode">An</p><p class="msg ok" role="status">An.</p>'
                                       f'<form method="post" action="/system/devmode/key/{"e" * 31 + "1"}">')
            if self.path == "/apply/" + "a" * 32 + "?back=/controls":
                if not state.get("learned"):
                    return self.reply(200, "<p>Bitte warten</p>")
                return self.reply(200, f'<p class="msg ok" role="status">Erkannt: {state["learned"]}</p>')
            if self.path.startswith("/apply/"):
                return self.reply(200, '<p class="msg ok" role="status">Fertig.</p>')
        return self.reply(303, location="/login" if state["password"] else "/setup")

    def do_POST(self):
        state = self.server.state
        if self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_port}":
            return self.reply(403)
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        form = dict(urllib.parse.parse_qsl(raw.decode("utf-8", "replace")))
        session = self.cookies().get("dede_session")
        if session in state["sessions"] and self.path not in ("/setup", "/login"):
            return self.signed_in_post(state, raw)
        if form.get("form") != self.cookies().get("dede_form"):
            return self.reply(403)
        if self.path == "/setup":
            if form.get("code") != self.code or state["broken"] == "admin-setup-fails":
                return self.reply(200, "Der Code stimmt nicht.")
            state["password"] = form["password"]
            state["on_password"]()
            session = secrets.token_hex(32)
            state["sessions"].add(session)
            return self.reply(200, "Das Passwort ist gespeichert.", cookies=[("dede_session", session)])
        if self.path == "/login":
            if form.get("password") != state["password"]:
                return self.reply(200, "Das Passwort stimmt nicht.")
            session = secrets.token_hex(32)
            state["sessions"].add(session)
            return self.reply(303, location="/", cookies=[("dede_session", session)])
        return self.reply(404)


def _signed_in_post(self, state, body):
    if self.path == "/system/restore":
        ok = f'name="csrf"\r\n\r\n{"c" * 64}'.encode() in body and b"dede-backup.json" in body
        return self.reply(303, location="/system/restore/" + "e" * 64 if ok else "/system?n=restore-bad")
    if self.path == "/system/restore/" + "e" * 64:
        if state["broken"] != "restore-ignored":
            state["on_apply"]()
        return self.reply(303, location="/apply/" + "f" * 32 + "?back=/system")
    if self.path == "/prayer/ezan":
        mp3 = 'name="ezan"; filename="ezan.mp3"'.encode() in body and (b"ID3" in body or b"\xff\xfb" in body)
        state["ezan"] = mp3
        return self.reply(303, location="/prayer?n=ezan-saved" if mp3 else "/prayer?n=ezan-bad")
    if self.path == "/prayer/test":
        if state.get("ezan") and state["broken"] != "ezan-stuck":
            state["tv"].serial_line("DEDE_CI_KODI: log| info <general>: DEDE_PRAYER: Ezan for Ezan")
            state["tv"].serial_line("DEDE_CI_KODI: log| info <general>: DEDE_PRAYER: Ezan over, channel back")
        return self.reply(303, location="/prayer?n=ezan-test")
    # Built here, so the default upload (this very file) does not contain it.
    vp9 = 'name="film"; filename="{}.webm"'.format("Kurz Film").encode()
    if self.path == "/channels/7/upload" and vp9 in body:
        state["films"].append("Kurz Film.webm")
        state["optimizing"] = state["broken"] != "not-optimized"
        state["on_apply"]()
        return self.reply(303, location="/apply/" + "9" * 31 + "8" + "?back=/channels/7")
    if self.path == "/channels/7/upload" and 'filename="{}.mp4"'.format("Lang").encode() in body:
        state["films"].append("Lang.mp4")
        state["on_apply"]()
        return self.reply(303, location="/apply/" + "6" * 32 + "?back=/channels/7")
    if self.path == "/ads/upload":
        state["spot"] = f'name="csrf"\r\n\r\n{"c" * 64}'.encode() in body and 'filename="{}.mp4"'.format("Spot").encode() in body
        if not state["spot"]:
            return self.reply(303, location="/ads?n=failed")
        state["on_apply"]()
        return self.reply(303, location="/apply/" + "3" * 32 + "?back=/ads")
    if self.path == "/channels/7/upload":
        ok = f'name="csrf"\r\n\r\n{"c" * 64}'.encode() in body and 'filename="Ders Üçgen.mkv"'.encode() in body
        if not ok or state["broken"] == "admin-upload-fails":
            return self.reply(303, location="/channels/7?n=failed")
        state["films"].append("Ders Üçgen.mkv")
        state["on_apply"]()
        return self.reply(303, location="/apply/" + "9" * 32 + "?back=/channels/7")
    form = dict(urllib.parse.parse_qsl(body.decode()))
    if form.get("csrf") != "c" * 64:
        return self.reply(403)
    if self.path == "/ads" and form.get("interval") == "1" and form.get("channel") == "Dede Neu":
        state["tv"].ads = state["broken"] != "ad-break-missing"
        state["on_apply"]()
        return self.reply(303, location="/apply/" + "4" * 32 + "?back=/ads")
    if self.path == "/channels/new" and form.get("number") == "7":
        state["channels"].append(form["name"])
        return self.reply(303, location="/apply/" + "1" * 32 + "?back=/channels/7")
    if self.path == "/language" and form.get("language") == "tr":
        if state["broken"] != "language-ignored":
            state["language"] = "tr"
            state["on_apply"]("Turkish")
        return self.reply(303, location="/apply/" + "3" * 32 + "?back=/language")
    if self.path == "/iptv" and form.get("m3u_url", "").startswith("http://10.0.2.2:8089/"):
        if state["broken"] != "iptv-ignored":
            state["iptv"] = "10.0.2.2:8089"
            state["on_apply"]()
        return self.reply(303, location="/apply/" + "4" * 32 + "?back=/iptv")
    if self.path == "/remote/add":
        state["devices"]["10.77.0.2"] = form["name"]
        state["peer"] = ("[Interface]\nPrivateKey = cHJpdmF0ZQ==\nAddress = 10.77.0.2/32\n\n[Peer]\n"
                         f"PublicKey = c2VydmVy\nEndpoint = {form['endpoint']}\nAllowedIPs = 10.77.0.1/32\n"
                         )
        return self.reply(303, location="/apply/" + "5" * 32 + "?back=/remote")
    if self.path == "/apply/" + "5" * 32 + "/forget":
        state["peer"] = None
        return self.reply(303, location="/remote")
    if self.path == "/remote/remove" and form.get("address") in state["devices"]:
        if state["broken"] != "wg-not-removed":
            del state["devices"][form["address"]]
        return self.reply(303, location="/apply/" + "6" * 32 + "?back=/remote")
    if self.path == "/remote/ipv6" and form.get("router") == "fritzbox":
        state["ipv6_name"] = form.get("name")
        return self.reply(303, location="/apply/" + "c" * 32 + "?back=/remote/ipv6")
    if self.path == "/remote/ipv6/dyndns" and state["broken"] != "dyndns-silent":
        state["dyndns"] = "update failed (URLError)"
        return self.reply(303, location="/apply/" + "d" * 32 + "?back=/remote/ipv6")
    if self.path == "/controls/learn" and form.get("action") in ("volume-up", "channel-up"):
        state["learning"], state["learned"] = form["action"], None
        return self.reply(303, location="/apply/" + "a" * 32 + "?back=/controls")
    if self.path == "/tv/key" and form.get("js") == "1":
        state["on_key"](form.get("action"))
        return self.reply(204)
    if self.path == "/controls/volume" and form.get("max", "").isdigit():
        state["on_volume"](int(form["max"]))
        return self.reply(303, location="/apply/" + "b" * 32 + "?back=/controls")
    if self.path == "/lineup":
        tv = state["tv"]
        listed = tv.lineup_keys()
        order = [listed[int(i)] for i in form.get("order", "").split(",") if i]
        blocked = {listed[int(i)] for i in form.get("blocked", "").split(",") if i}
        if form.get("release"):
            if state["broken"] != "release-ignored":
                tv.dead.discard(form["release"])
                tv.released = True
            return self.reply(303, location="/apply/" + "e" * 31 + "4" + "?back=/lineup")
        act, _, row = form.get("act", "").partition(":")
        if act == "save":
            if state["broken"] != "lineup-ignored":
                tv.save_lineup(order, blocked)
                state["on_apply"]()
            return self.reply(303, location="/apply/" + "e" * 31 + "5" + "?back=/lineup")
        row = int(row)
        if act == "up" and row > 0:
            order[row - 1], order[row] = order[row], order[row - 1]
        elif act == "toggle":
            blocked ^= {order[row]}
        return self.reply(200, lineup_page(tv, order, blocked))
    if self.path == "/cameras" and form.get("enabled") == "1":
        state["camera_password"] = form.get("cam_password_0")
        return self.reply(303, location="/apply/" + "e" * 31 + "6" + "?back=/cameras")
    if self.path == "/system/measure":
        state["measured"] = state["broken"] != "no-measurement"
        return self.reply(303, location="/apply/" + "6" * 32 + "?back=/system")
    if self.path == "/system/diagnostics" and state["broken"] != "no-diagnostics":
        return self.reply(303, location="/apply/" + "7" * 32 + "?back=/system")
    if self.path == "/system/restart-tv":
        if state["broken"] != "restart-ignored":
            state["on_apply"]()
        return self.reply(303, location="/apply/" + "8" * 32 + "?back=/system")
    if self.path == "/controls/audio" and form.get("output") in ("auto", "internal"):
        if state["broken"] != "audio-ignored":
            state["on_audio"]({"internal": "ALSA:@", "auto": None}[form["output"]])
        return self.reply(303, location="/apply/" + "e" * 31 + "3" + "?back=/controls")
    if self.path == "/controls/audio/test":
        if state["broken"] != "no-test-tone":
            state["on_audio_test"]()
        return self.reply(303, location="/controls?n=audio-test")
    if self.path == "/system/devmode/on":
        if form.get("password") != state["password"]:
            return self.reply(200, '<p class="msg" role="alert">Şifre yanlış.</p>'
                                   '<form method="post" action="/system/devmode/on">')
        state["devmode"], state["dev_key"] = True, "-----BEGIN OPENSSH PRIVATE KEY-----\nx\n"
        return self.reply(303, location="/apply/" + "e" * 31 + "1" + "?back=/system")
    if self.path == "/system/devmode/key/" + "e" * 31 + "1":
        if not state.get("dev_key"):
            return self.reply(303, location="/system?n=dev-key-gone")
        key = state["dev_key"]
        if state["broken"] != "dev-key-twice":
            state["dev_key"] = None
        return self.reply(200, key)
    if self.path == "/system/devmode/off":
        if state["broken"] != "devmode-stays-on":
            state["devmode"] = False
        return self.reply(303, location="/apply/" + "e" * 31 + "2" + "?back=/system")
    if self.path == "/apply":
        state["on_apply"]()
        return self.reply(303, location="/apply/" + "2" * 32 + "?back=/channels/7")
    return self.reply(404)


FakeAdmin.signed_in_post = _signed_in_post


def lineup_page(tv, order, blocked):
    """The console's channel list: rows in draft order, positions as values."""
    listed = tv.lineup_keys()
    rows = "".join(f'<div class="row film"><span class="title">{NAMES[k]}<span class="size">x</span>'
                   + (f'<button name="release" value="{k}" data-index="{listed.index(k)}">' if k in tv.dead else "")
                   + "</span></div>" for k in order)
    return (f'<input type="hidden" name="order" value="{",".join(str(listed.index(k)) for k in order)}">'
            f'<input type="hidden" name="blocked" value="{",".join(sorted(str(listed.index(k)) for k in blocked))}">'
            + rows)


class FakeTv:
    """Minimal model of the intended TV behaviour, optionally broken."""

    def __init__(self, broken=None, serial=None, pause_flag=None):
        self.colours = e2e.channel_check.channel_colours()
        self.index = 0
        self.list_open = False
        self.highlight = 0
        self.home = False
        self.broken = broken
        self.frames = 0
        self.crash_at = None
        self.down = False
        self.entry = ""
        self.serial = serial
        self.pause_flag = pause_flag
        self.outage = False
        self.offline = False
        self.back_at = None
        self.source_ticks = 0
        self.link = True
        self.recovered = False
        self.hang_done = False
        self.hang_at = None
        self.last_playing = None
        self.film_frames = 0
        self.admin = None
        self.admin_announced = False
        self.custom_ready = False
        self.custom = False
        self.ads = False
        self.apply_restart_at = None
        self.pending_language = None
        self.volume, self.volume_max = 40, 80
        self.remote_keys = {}
        self.splash_frames = 0
        self.list_idle = 0
        self.opening = False
        self.dead = set()
        self.released = False
        self.lineup = None
        self.numbers = {"1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5}

    def lineup_keys(self):
        """The TV's own list: by number, blocked ones in their place."""
        return list(self.lineup[0]) if self.lineup else ORDER + ["offline"]

    def lineup_draft(self):
        return self.lineup_keys(), set(self.lineup[1]) if self.lineup else set()

    def save_lineup(self, order, blocked):
        self.lineup = (order, blocked)
        shown = [k for k in order if k not in blocked and k in ORDER]
        self.numbers = {str(n): ORDER.index(k) for n, k in enumerate(shown, 1)}

    def serial_line(self, line):
        if self.serial:
            with open(self.serial, "a") as log:
                log.write(line + "\n")

    def tick(self):
        """Called per screendump: CI guest crash trigger and source outage."""
        if self.admin is not None:
            if not self.admin_announced:
                self.admin_announced = True
                if self.broken != "no-dns":
                    self.serial_line("DEDE_CI_DNS: ok /run/systemd/resolve/stub-resolv.conf")
                self.serial_line("DEDE_CI_LANGUAGE: German")
                self.serial_line(f"DEDE_CI_VOLUME: {self.volume}")
                self.serial_line("DEDE_CI_SOUNDS: resource.uisounds.dede enabled=True mode=2")
                self.serial_line(f"DEDE_CI_ADMIN_CODE: {FakeAdmin.code}")
                if self.broken != "admin-code-not-shown":
                    self.serial_line("DEDE_CI_ADMIN: tv shows code url=http://10.0.2.15:8080")
        if self.apply_restart_at is not None and self.frames == self.apply_restart_at:
            self.down = True
        if self.apply_restart_at is not None and self.frames == self.apply_restart_at + 2:
            self.down, self.apply_restart_at = False, None
            self.custom_ready = self.broken != "admin-channel-missing"
            if self.pending_language:
                self.serial_line(f"DEDE_CI_LANGUAGE: {self.pending_language}")
                self.pending_language = None
        playing = ORDER[self.index] if not (self.home or self.down or self.outage) else None
        if playing == "dedefilm" and self.last_playing != "dedefilm":
            verdict = "mismatch" if self.broken == "virtual-wrong-position" else "ok"
            self.serial_line(f"DEDE_CI_VIRTUAL: {verdict} file=film-01.mkv drift=+0.4s")
            if self.broken != "no-epg":
                self.serial_line("DEDE_CI_EPG: ok now=film-01 next=film-02")
            self.film_frames = 0
        if playing == "dedefilm":
            self.film_frames += 1
            if self.broken == "own-channel-live-clock":
                self.serial_line("DEDE_CI_KODI: log| warning <general>: ActiveAE - large audio sync error: -98073.6")
            # The E2E's waits are patched out, so the guard's "next film"
            # event is emitted at once; the broken variant drops to Home.
            if self.film_frames == 2 and self.broken != "virtual-stops-after-film":
                self.serial_line("DEDE_GUARD: channel id 9: programme item ended, continuing")
                self.serial_line("DEDE_CI_KODI: log| DEDE_VIRTUAL: Dede Film -> film-02.mkv @ 0.4s")
                verdict = "mismatch" if self.broken == "virtual-wrong-position" else "ok"
                self.serial_line(f"DEDE_CI_VIRTUAL: {verdict} file=film-02.mkv drift=-0.2s")
            if self.film_frames == 3 and self.broken == "virtual-stops-after-film" and not self.offline:
                self.home = True
        self.last_playing = playing
        if self.crash_at is None and ORDER[self.index] == "teskilat" and not self.list_open \
                and not self.home:
            self.crash_at = self.frames + 2
        if self.crash_at is not None and self.frames == self.crash_at:
            self.down = True
        if self.down and self.frames == self.crash_at + 3:
            self.down = False
            if self.broken == "restart-loses-channel":
                self.index = 0
        # The list closes when untouched (a frame with it open is seen first).
        if self.list_open and self.broken != "list-stays-open":
            self.list_idle += 1
            if self.list_idle >= 2:
                self.list_open = False
                self.serial_line("DEDE_CI_KODI: log| DEDE_LIST: closed after 20 s without a key")
        self.source_tick()
        # CI guest: freeze Kodi once the source is back and 01 plays.
        if self.recovered and not self.hang_done and ORDER[self.index] == "trt1" \
                and self.broken != "no-watchdog":
            self.hang_done, self.hang_at = True, self.frames + 4
        if self.hang_at is not None and self.frames == self.hang_at:
            self.down = True
        if self.hang_at is not None and self.frames == self.hang_at + 2:
            self.down, self.hang_at = False, None
        self.frames += 1

    def key(self, name):
        self.list_idle = 0
        own_only = self.offline and self.broken != "offline-keys-ignored"
        if self.opening and self.broken == "opening-drops-keys":
            return
        if name in ("pgup", "pgdn") or (self.list_open and name == "ret"):
            self.custom = False
        if self.list_open:
            if name == "down":
                self.highlight = min(self.highlight + 1, len(ORDER) - 1)
            elif name == "up":
                self.highlight = max(self.highlight - 1, 0)
            elif name == "ret" and own_only and ORDER[self.highlight] != "dedefilm":
                self.serial_line(f"DEDE_CI_KODI: log| DEDE_OFFLINE: channel {self.highlight + 1} "
                                 "selected")
                self.index, self.list_open = self.highlight, False
            elif name == "ret":
                self.index, self.list_open = self.highlight, False
            elif name == "esc":
                self.list_open = False
            return
        if self.home:
            if name == "ret" and self.broken != "home-list-empty":
                self.home, self.index = False, 0
            return
        if own_only and name in ("up", "down", "pgup", "pgdn"):
            return  # the only own channel is 05
        if name in ("pgup", "up"):
            self.index = min(self.index + 1, len(ORDER) - 1)
        elif name in ("pgdn", "down"):
            self.index = max(self.index - 1, 0)
        elif name == "ret":
            self.list_open, self.highlight = True, self.index
        elif name == "esc" and self.broken == "back-leaves-tv":
            self.home = True
        elif name.isdigit() and own_only:
            self.serial_line(f"DEDE_CI_KODI: log| DEDE_KEYS: channel {name}")
            self.index = int(name) - 1
        elif name.isdigit() and self.broken != "no-number-entry":
            self.entry += name
            if self.entry == "07":
                self.entry, self.custom = "", self.custom_ready
                if self.ads:
                    for line in ("DEDE_ADS: break", "DEDE_VIRTUAL: Dede Neu -> Spot.mp4 (ad) @ 0.3s",
                                 "DEDE_VIRTUAL: Dede Neu -> Lang.mp4 @ 60.4s"):
                        self.serial_line(f"DEDE_CI_KODI: log| info <general>: {line}")
                return
            numbers = self.numbers
            if self.entry.lstrip("0") in numbers:
                self.index, self.entry, self.custom = numbers[self.entry.lstrip("0")], "", False
                self.opening = False
            elif self.entry == "92":
                self.entry, self.opening = "", True
            elif self.entry == "90":
                self.entry = ""
                self.serial_line("DEDE_CI_KODI: log| DEDE_KEYS: channel 90")
                self.serial_line("DEDE_GUARD: channel id 7 not playing (external stream unavailable)")
                if self.broken == "dead-not-skipped":
                    self.home = True
                    return
                if self.released:
                    self.serial_line("DEDE_GUARD: channel 90 manually released, keeping selection")
                    return
                self.dead.add("offline")
                self.serial_line("DEDE_GUARD: channel 90 dead, skipped until it answers again")
                self.serial_line("DEDE_GUARD: switching to channel 91")

    def source_tick(self):
        """The guard's view of the IPTV source; also runs while the E2E
        waits for serial lines (time passes without screen captures)."""
        self.source_ticks += 1
        if ORDER[self.index] == "dedefilm" and not (self.home or self.down or self.outage):
            self.serial_line("DEDE_CI_KODI: log| DEDE_VIRTUAL: Dede Film -> film-03.mkv @ 0.3s")
        source_down = not self.link or (self.pause_flag and os.path.exists(self.pause_flag))
        if source_down and not self.offline and not (self.home or self.down):
            # The guard: source unreachable, an own channel (05) instead.
            self.offline, self.back_at = True, None
            self.serial_line("DEDE_GUARD: IPTV source unreachable")
            self.serial_line("DEDE_CI_KODI: log| DEDE_OFFLINE: only own channels")
            if self.broken != "no-notice":
                self.serial_line("DEDE_CI_NOTICE: offline visible=True")
            if self.broken == "no-fallback":
                self.outage = True
            else:
                self.fall_back()
        elif self.offline and source_down and ORDER[self.index] != "dedefilm" \
                and self.broken != "no-fallback":
            self.fall_back()  # a channel chosen during the outage
        elif self.offline and not source_down:
            if self.back_at is None:
                self.back_at = self.source_ticks + 2
            if self.source_ticks >= self.back_at and self.broken != "no-recovery":
                self.offline, self.outage = False, False
                self.serial_line("DEDE_GUARD: IPTV source reachable again")
                self.serial_line("DEDE_CI_NOTICE: online visible=True")
                if self.broken == "switches-back":
                    self.index = 0
                self.recovered = True

    def ssh(self, options, command="true"):
        """The guest's SSH server as the developer mode should run it."""
        if not self.admin.get("devmode"):
            return 255, "Connection closed by 127.0.0.1 port 18022"
        if "PubkeyAuthentication=no" in options:
            methods = "publickey,password" if self.broken == "ssh-password" else "publickey"
            return 255, f"root@127.0.0.1: Permission denied ({methods})."
        if "dhcpcd" in command:
            if self.broken == "two-dhcp-clients":
                return 0, "dhcpcd-running\nenabled\n0"
            return 0, "masked\n1"
        return 0, "dede-ssh-ok\nactive"

    def fall_back(self):
        self.index = ORDER.index("dedefilm")
        self.serial_line("DEDE_GUARD: playing own channel id 9 instead of channel id 1")

    def remote_key(self, qcode):
        """A key on the USB "remote": learned keys act, others do nothing."""
        learning = self.admin.get("learning")
        if learning:
            self.remote_keys = {k: a for k, a in self.remote_keys.items() if a != learning}
            self.remote_keys[qcode] = learning
            self.admin["learning"], self.admin["learned"] = None, f"KEY_{qcode.upper()}"
            return
        action = self.remote_keys.get(qcode)
        if action == "volume-up":
            limit = 100 if self.broken == "volume-unlimited" else self.volume_max
            self.volume = min(limit, self.volume + 5)
            self.serial_line(f"DEDE_CI_VOLUME: {self.volume}")
        elif action == "channel-up":
            self.key("pgup")
        elif qcode == "power" and self.broken == "usb-power-off":
            self.home, self.index = True, 0  # stand-in for the switched-off TV
        elif action is None and self.broken == "remote-not-taken-over":
            self.key(qcode)

    def restart_after_apply(self, language=None):
        self.apply_restart_at = self.frames + 1
        self.pending_language = language

    def admin_card(self):
        """The setup card shows until the password is set."""
        return (self.admin is not None and self.admin_announced and self.admin["password"] is None
                and self.broken not in ("admin-code-not-shown", "admin-card-hidden"))

    def frame(self):
        if self.splash_frames < 1:  # the start screen while the device starts
            self.splash_frames += 1
            if self.broken != "no-splash":
                dark, light = bytes((18, 18, 20)), bytes((237, 230, 220))
                rows = [dark * W if not H * 0.24 < y < H * 0.41
                        else dark * int(W * 0.39) + light * (W - 2 * int(W * 0.39)) + dark * int(W * 0.39)
                        for y in range(H)]
                return f"P6\n{W} {H}\n255\n".encode() + b"".join(rows)
        self.tick()
        bg = bytes((16, 17, 20))
        panel = bytes((30, 31, 34))
        white = bytes((240, 240, 240))
        on_home = self.home or self.down or self.outage
        shown = "dedeneu" if self.custom else ORDER[self.index]
        video = bg if on_home else bytes(self.colours[shown])
        panel_w = int(W * 0.43)
        cap_x0, cap_x1 = int(W * 0.55), int(W * 0.75)
        rows = []
        for y in range(H):
            in_band = H * 0.03 < y < H * 0.97
            if self.list_open and self.broken == "list-fullscreen":
                rows.append(panel * W)
                continue
            show_panel = (self.list_open or (self.home or self.outage)) and in_band
            left = panel_w if show_panel else 0
            row = panel * left + video * (W - left)
            if not self.down and H * 0.45 < y < H * 0.55:
                # Centred caption (channel name) or the home screen message.
                row = row[:cap_x0 * 3] + white * (cap_x1 - cap_x0) + row[cap_x1 * 3:]
            if self.admin_card() and H * 0.037 < y < H * 0.296:
                x0, x1 = int(W * 0.479), int(W * 0.771)
                row = row[:x0 * 3] + bytes((38, 30, 32)) * (x1 - x0) + row[x1 * 3:]
            if self.home and self.broken == "dialog-on-dead" and H * 0.31 < y < H * 0.69:
                x0, x1 = int(W * 0.26), int(W * 0.74)
                row = row[:x0 * 3] + bytes((32, 35, 40)) * (x1 - x0) + row[x1 * 3:]
            rows.append(row)
        return f"P6\n{W} {H}\n255\n".encode() + b"".join(rows)


def serve(sock_path, tv, stop, ready):
    server = socket.socket(socket.AF_UNIX)
    server.bind(sock_path)
    server.listen(4)
    ready.set()
    server.settimeout(0.2)
    while not stop.is_set():
        try:
            conn, _ = server.accept()
        except (TimeoutError, socket.timeout):
            continue
        with conn:
            line = conn.recv(4096).decode().strip()
            command, _, arg = line.partition(" ")
            if command == "sendkey":
                tv.key(arg)
            elif command == "screendump":
                Path(arg).write_bytes(tv.frame())
            elif command == "set_link":
                tv.link = arg.endswith(" on")
            elif command == "device_add" and "usb-kbd" in arg:
                tags = ":seat:power-switch:" if tv.broken == "usb-power-off" else ":seat:uaccess:"
                tv.serial_line(f"DEDE_CI_USB_INPUT: /dev/input/event9 tags={tags}")
            conn.sendall(b"(qemu) ")
    server.close()


def serve_qmp(sock_path, tv, stop, ready):
    server = socket.socket(socket.AF_UNIX)
    server.bind(sock_path)
    server.listen(4)
    ready.set()
    server.settimeout(0.2)
    while not stop.is_set():
        try:
            conn, _ = server.accept()
        except (TimeoutError, socket.timeout):
            continue
        with conn:
            conn.sendall(b'{"QMP": {}}\n')
            reader = conn.makefile("r")
            for line in reader:
                request = json.loads(line)
                if request["execute"] == "input-send-event":
                    args = request["arguments"]
                    data = args["events"][0]["data"]
                    if args["device"] == "video0" and data["down"]:
                        tv.remote_key(data["key"]["data"])
                conn.sendall(b'{"return": {}}\n')
                if request["execute"] != "qmp_capabilities":
                    break
    server.close()


def _fast_clock():
    """Each call advances 30 s, so any wait loop ends after one retry."""
    now = 0.0
    while True:
        now += 30.0
        yield now


class InstallWaitTest(unittest.TestCase):
    def test_explicit_error_stops_wait_immediately(self):
        with patch.object(Path, "read_bytes", return_value=b"DEDE_INSTALL: failed: blockdev exited 1"), \
                patch.object(e2e.time, "sleep", side_effect=AssertionError("waited after failure")):
            self.assertFalse(e2e.wait_for_install())

    def test_busy_is_not_terminal_and_success_is_required(self):
        with patch.object(Path, "read_bytes", side_effect=[b"DEDE_INSTALL: busy, retrying",
                                                          b"DEDE_INSTALL: installed to /dev/sda"]), \
                patch.object(e2e.time, "sleep") as sleep:
            self.assertTrue(e2e.wait_for_install())
        sleep.assert_called_once()


class MediaWaitTest(unittest.TestCase):
    def wait(self, pages, **limits):
        def response(page):
            return 200, "", page, {}

        with patch.object(e2e.time, "sleep"), patch.object(e2e.time, "monotonic", side_effect=_fast_clock()), \
                patch.object(e2e, "admin_request", side_effect=map(response, pages)):
            return e2e.wait_for_optimized_films(({}, ""), **limits)

    def test_requires_mkv_and_ready_count(self):
        ready = '<p role="status">2 / 2 film hazır</p>'
        self.assertFalse(self.wait(["Kurz Film.webm", ready], timeout=30))
        self.assertFalse(self.wait(["Kurz Film.mkv", ""], timeout=30))
        self.assertTrue(self.wait(["Kurz Film.mkv", ready]))

    def test_progress_extends_stall_window_but_not_deadline(self):
        pages = []
        for percent in (0, 30, 60):
            pages.extend(["Kurz Film.mkv", f'<progress max="100" value="{percent}"></progress>'])
        pages.extend(["Kurz Film.mkv", '<p role="status">2 / 2 film hazır</p>'])
        self.assertTrue(self.wait(pages, stall=45))
        self.assertFalse(self.wait(pages, stall=45, timeout=90))

    def test_stalled_optimizer_finishes_early(self):
        self.assertFalse(self.wait(["Kurz Film.mkv", ""] * 3, stall=60, timeout=900))

    def test_interrupted_driver_reports_completed_steps(self):
        def interrupted(guest):
            guest.check("first", True)
            raise ConnectionRefusedError()

        with tempfile.TemporaryDirectory() as tmp, patch.object(e2e, "run", interrupted), \
                patch("builtins.print") as output:
            self.assertEqual(e2e.main(["monitor", tmp, "bios"]), 1)
        lines = [call.args[0] for call in output.call_args_list]
        self.assertIn("DEDE_E2E_STEP: bios 1 first PASS", lines)
        self.assertIn(f"1/{e2e.TOTAL_STEPS} passed: first=ok, driver-error=FAIL", lines[-1])


class E2ESelfTest(unittest.TestCase):
    def run_against(self, tv):
        with tempfile.TemporaryDirectory() as tmp:
            sock = os.path.join(tmp, "mon.sock")
            tv.serial = os.path.join(tmp, "serial.log")
            tv.pause_flag = os.path.join(tmp, "outage")
            Path(tv.serial).write_text("")
            stop = threading.Event()
            ready = threading.Event()
            thread = threading.Thread(target=serve, args=(sock, tv, stop, ready), daemon=True)
            thread.start()
            self.assertTrue(ready.wait(5))
            qmp_sock, qmp_ready = os.path.join(tmp, "qmp.sock"), threading.Event()
            qmp_thread = threading.Thread(target=serve_qmp, args=(qmp_sock, tv, stop, qmp_ready), daemon=True)
            qmp_thread.start()
            self.assertTrue(qmp_ready.wait(5))
            admin = ThreadingHTTPServer(("127.0.0.1", 0), FakeAdmin)
            admin.state = tv.admin = {"password": None, "sessions": set(), "broken": tv.broken,
                                      "on_password": lambda: tv.serial_line("DEDE_CI_ADMIN: tv code cleared"),
                                      "channels": [], "films": [], "devices": {}, "peer": None,
                                      "on_apply": tv.restart_after_apply,
                                      "on_volume": lambda m: setattr(tv, "volume_max", m),
                                      "tv": tv,
                                      "on_audio": lambda d: d and tv.serial_line(f"DEDE_CI_AUDIO: {d}"),
                                      "on_audio_test": lambda: tv.serial_line(
                                          "DEDE_CI_KODI: log| info <general>: DEDE_AUDIO: test tone"),
                                      "on_key": lambda a: tv.key({"channel-up": "pgup", "ok": "ret", "back": "esc"}[a])
                                      if a in ("channel-up", "ok", "back") else None}
            threading.Thread(target=admin.serve_forever, daemon=True).start()
            try:
                with patch.object(e2e.time, "sleep", side_effect=lambda _: tv.source_tick()), \
                     patch.object(e2e, "FIRST_PICTURE_TIMEOUT", 0), \
                     patch.object(e2e, "SWITCH_TIMEOUT", 0), \
                     patch.object(e2e, "RESTART_TIMEOUT", 3000), \
                     patch.object(e2e, "HANG_TIMEOUT", 3000), \
                     patch.object(e2e, "SERIAL_LOG", tv.serial), \
                     patch.object(e2e, "QMP", qmp_sock), \
                     patch.object(e2e, "ADMIN_URL", f"http://127.0.0.1:{admin.server_port}"), \
                     patch.object(e2e, "UPLOAD_FILM", __file__), \
                     patch.object(e2e, "PAUSE_FLAG", tv.pause_flag), \
                     patch.object(e2e.time, "monotonic", side_effect=_fast_clock()), \
                     patch.object(e2e, "tunnel_up", lambda peer: "Endpoint = " in peer), \
                     patch.object(e2e, "tunnel_reaches_console",
                                  lambda timeout: bool(tv.admin["devices"]) and tv.broken != "wg-unreachable"), \
                     patch.object(e2e, "tunnel_down", lambda: None), \
                     patch.object(e2e, "ssh", lambda key, *options, command="true": tv.ssh(options, command)), \
                     patch("builtins.print"):
                    guest = e2e.Guest(sock, os.path.join(tmp, "shots"), "sim")
                    guest.out.mkdir()
                    return e2e.run(guest)
            finally:
                admin.shutdown()
                admin.server_close()
                stop.set()
                thread.join()
                qmp_thread.join()

    def test_correct_tv_passes_all_steps(self):
        steps = self.run_against(FakeTv())
        self.assertEqual(len(steps), e2e.TOTAL_STEPS)
        self.assertTrue(all(ok for _, ok in steps), steps)

    def test_ignored_restore_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="restore-ignored")))
        self.assertTrue(steps["backup-download"])
        self.assertFalse(steps["backup-restore"])

    def test_usb_power_key_switching_off_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="usb-power-off")))
        self.assertFalse(steps["usb-not-a-power-switch"])
        self.assertFalse(steps["usb-power-key-ignored"])

    def test_black_start_without_splash_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-splash")))
        self.assertFalse(steps["boot-splash-shown"])
        self.assertTrue(steps["autostart-channel-01"])

    def test_missing_dns_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-dns")))
        self.assertFalse(steps["dns-resolves"])

    def test_frozen_live_picture_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="frozen-live-picture")))
        self.assertFalse(steps["web-live-picture"])

    def test_live_picture_without_overlays_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="live-without-overlays")))
        self.assertFalse(steps["web-live-picture"])

    def test_own_channel_paced_by_the_live_clock_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="own-channel-live-clock")))
        self.assertFalse(steps["own-channel-sound-in-sync"])

    def test_sound_output_and_test_tone_are_checked(self):
        steps = dict(self.run_against(FakeTv(broken="audio-ignored")))
        self.assertFalse(steps["audio-output-chosen"])
        steps = dict(self.run_against(FakeTv(broken="no-test-tone")))
        self.assertTrue(steps["audio-output-chosen"])
        self.assertFalse(steps["audio-test-tone"])

    def test_missing_live_picture_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-live-picture")))
        self.assertFalse(steps["web-live-picture"])
        self.assertTrue(steps["web-remote-channel-up"])

    def test_dyndns_that_never_runs_is_caught(self):
        with patch.object(e2e.time, "sleep", lambda s: None):
            steps = dict(self.run_against(FakeTv(broken="dyndns-silent")))
        self.assertTrue(steps["ipv6-fritzbox-name"])
        self.assertFalse(steps["dyndns-runs"])

    def test_remote_without_limit_or_takeover_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="volume-unlimited")))
        self.assertTrue(steps["remote-learn-volume-up"])
        self.assertFalse(steps["remote-volume-stays-at-max"])
        self.assertTrue(steps["remote-channel-up"])
        steps = dict(self.run_against(FakeTv(broken="remote-not-taken-over")))
        self.assertTrue(steps["remote-volume-stays-at-max"])
        self.assertFalse(steps["remote-unassigned-key-ignored"])

    def test_wireguard_tunnel_not_reaching_the_console_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="wg-unreachable")))
        self.assertTrue(steps["remote-wireguard-device"])
        self.assertFalse(steps["remote-wireguard-tunnel"])
        self.assertFalse(steps["remote-wireguard-removed"])

    def test_wireguard_device_left_after_removal_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="wg-not-removed")))
        self.assertTrue(steps["remote-wireguard-tunnel"])
        self.assertFalse(steps["remote-wireguard-removed"])

    def test_missing_measurement_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-measurement")))
        self.assertTrue(steps["admin-diagnostics"])
        self.assertFalse(steps["admin-measurement"])

    def test_missing_diagnostics_and_ignored_restart_are_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-diagnostics")))
        self.assertFalse(steps["admin-diagnostics"])
        self.assertTrue(steps["admin-restart-tv"])
        steps = dict(self.run_against(FakeTv(broken="restart-ignored")))
        self.assertTrue(steps["admin-diagnostics"])
        self.assertFalse(steps["admin-restart-tv"])

    def test_failed_film_upload_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="admin-upload-fails")))
        self.assertTrue(steps["admin-create-channel-07"])
        self.assertFalse(steps["admin-upload-film-sent-to-tv"])

    def test_new_channel_missing_on_tv_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="admin-channel-missing")))
        self.assertTrue(steps["admin-upload-film-sent-to-tv"])
        self.assertTrue(steps["admin-tv-restarts-on-05"])
        self.assertFalse(steps["admin-channel-07-plays"])

    def test_ignored_iptv_change_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="iptv-ignored")))
        self.assertFalse(steps["admin-iptv-source"])
        self.assertFalse(steps["iptv-after-change-01-plays"])

    def test_language_not_reaching_the_tv_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="language-ignored")))
        self.assertTrue(steps["tv-language-german-by-default"])
        self.assertFalse(steps["admin-language-turkish"])
        self.assertFalse(steps["tv-language-turkish"])

    def test_setup_code_missing_on_tv_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="admin-code-not-shown")))
        self.assertTrue(steps["autostart-channel-01"])
        self.assertFalse(steps["admin-tv-shows-setup-code"])

    def test_setup_card_missing_on_screen_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="admin-card-hidden")))
        self.assertFalse(steps["admin-tv-shows-setup-code"])

    def test_failed_admin_setup_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="admin-setup-fails")))
        self.assertFalse(steps["admin-setup-via-web"])
        self.assertFalse(steps["admin-tv-hides-code"])
        self.assertFalse(steps["admin-sign-in"])

    def test_back_leaving_tv_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="back-leaves-tv")))
        self.assertFalse(steps["back-stays-on-tv"])

    def test_list_hiding_picture_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="list-fullscreen")))
        self.assertFalse(steps["ok-opens-list"])

    def test_missing_number_entry_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-number-entry")))
        self.assertFalse(steps["number-6-switches"])

    def test_restart_to_wrong_channel_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="restart-loses-channel")))
        self.assertTrue(steps["number-6-switches"])
        self.assertFalse(steps["crash-restart-resumes-06"])

    def test_dead_channel_kept_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="dead-not-skipped")))
        self.assertTrue(steps["guard-detects-unavailable"])
        self.assertFalse(steps["dead-channel-switches-to-next"])

    def test_release_that_does_nothing_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="release-ignored")))
        self.assertTrue(steps["dead-channel-number-retried"])
        self.assertFalse(steps["released-channel-chosen-again"])

    def test_films_left_as_uploaded_are_caught(self):
        steps = dict(self.run_against(FakeTv(broken="not-optimized")))
        self.assertTrue(steps["film-upload-webm"])
        self.assertFalse(steps["films-optimized"])

    def test_missing_statistics_are_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-stats")))
        self.assertFalse(steps["stats-records-viewing"])
        self.assertTrue(steps["lineup-saved"])

    def test_ezan_that_never_ends_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="ezan-stuck")))
        self.assertFalse(steps["ezan-plays-and-channel-returns"])
        self.assertTrue(steps["lineup-saved"])

    def test_silent_or_leaking_camera_module_is_caught(self):
        for broken in ("camera-silent", "camera-leak"):
            steps = dict(self.run_against(FakeTv(broken=broken)))
            self.assertFalse(steps["camera-module-reports"], broken)
            self.assertTrue(steps["lineup-saved"], broken)

    def test_ignored_lineup_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="lineup-ignored")))
        self.assertFalse(steps["lineup-saved"] and steps["lineup-new-numbers"])
        self.assertTrue(steps["lineup-3-kanald"])

    def test_list_that_never_closes_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="list-stays-open")))
        self.assertFalse(steps["list-closes-by-itself"])
        self.assertTrue(steps["back-closes-list"])

    def test_keys_dropped_while_a_channel_opens_are_caught(self):
        steps = dict(self.run_against(FakeTv(broken="opening-drops-keys")))
        self.assertFalse(steps["unreachable-channel-left-at-once"])

    def test_internet_channels_reachable_offline_are_caught(self):
        steps = dict(self.run_against(FakeTv(broken="offline-keys-ignored")))
        self.assertTrue(steps["outage-plays-own-channel"])
        self.assertFalse(steps["outage-up-stays-own"])
        self.assertFalse(steps["outage-grey-retried"])

    def test_missing_outage_recovery_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-recovery")))
        self.assertTrue(steps["outage-plays-own-channel"])
        self.assertFalse(steps["source-back-noted"])

    def test_outage_without_own_channel_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-fallback")))
        self.assertFalse(steps["outage-plays-own-channel"])

    def test_missing_outage_notice_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-notice")))
        self.assertTrue(steps["outage-plays-own-channel"])
        self.assertFalse(steps["outage-notice-shown"])

    def test_switching_back_by_itself_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="switches-back")))
        self.assertTrue(steps["source-back-noted"])
        self.assertFalse(steps["own-channel-stays"])

    def test_developer_key_offered_twice_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="dev-key-twice")))
        self.assertTrue(steps["devmode-on-with-password"])
        self.assertFalse(steps["devmode-key-once"])

    def test_ssh_with_password_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="ssh-password")))
        self.assertFalse(steps["devmode-ssh-key-only"])

    def test_second_dhcp_client_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="two-dhcp-clients")))
        self.assertTrue(steps["devmode-ssh-key-only"])
        self.assertFalse(steps["network-one-dhcp-client"])

    def test_developer_mode_that_stays_on_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="devmode-stays-on")))
        self.assertTrue(steps["devmode-ssh-key-only"])
        self.assertFalse(steps["devmode-off-closes-ssh"])

    def test_missing_hang_recovery_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-watchdog")))
        self.assertTrue(steps["outage-back-to-01"])
        self.assertFalse(steps["hang-watchdog-recovers-01"])

    def test_wait_for_rejects_transient_stock_kodi_before_valid_tv(self):
        # A later valid frame must not hide a momentary kiosk escape.
        with tempfile.TemporaryDirectory() as tmp:
            ppm = Path(tmp, "frame.ppm")
            ppm.write_bytes(FakeTv().frame())
            guest = type("StubGuest", (), {
                "label": "sim", "shots": 0,
                "capture": lambda self, step: ppm,
            })()
            stock = "stock Kodi home screen"
            with patch.object(e2e, "judge", side_effect=[
                    (False, {"channel": None}, stock),
                    (True, {"channel": "trt1"}, None)] ) as judge, \
                 patch.object(e2e, "log_preview"), \
                 patch("builtins.print"):
                self.assertFalse(e2e.wait_for(guest, "autostart", "trt1"))
                self.assertEqual(judge.call_count, 1)

    def test_wait_for_allows_transient_blank_then_tv(self):
        with tempfile.TemporaryDirectory() as tmp:
            ppm = Path(tmp, "frame.ppm")
            ppm.write_bytes(FakeTv().frame())
            guest = type("StubGuest", (), {
                "label": "sim", "shots": 1,
                "capture": lambda self, step: ppm,
            })()
            with patch.object(e2e, "judge", side_effect=[
                    (False, {"channel": None}, "blank or black QEMU frame"),
                    (True, {"channel": "trt1"}, None)]), \
                 patch.object(e2e, "log_preview"), \
                 patch.object(e2e.time, "sleep"), \
                 patch("builtins.print"):
                self.assertTrue(e2e.wait_for(guest, "autostart", "trt1"))

    def test_restart_rejects_transient_stock_kodi_before_recovery(self):
        # A subsequent valid channel must not hide a brief Kodi menu.
        with tempfile.TemporaryDirectory() as tmp:
            ppm = Path(tmp, "frame.ppm")
            ppm.write_bytes(FakeTv().frame())
            guest = type("StubGuest", (), {
                "label": "sim", "shots": 1,
                "capture": lambda self, step: ppm,
            })()
            with patch.object(e2e, "judge", side_effect=[
                    (False, {"channel": None}, "stock Kodi home screen"),
                    (True, {"channel": "trt1"}, None)]) as judge, \
                 patch.object(e2e, "log_preview"), \
                 patch("builtins.print"):
                self.assertFalse(e2e.wait_restart(guest, "trt1", timeout=10))
                self.assertEqual(judge.call_count, 1)

    def test_restart_rejects_wrong_live_channel_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            ppm = Path(tmp, "frame.ppm")
            ppm.write_bytes(FakeTv().frame())
            guest = type("StubGuest", (), {
                "label": "sim", "shots": 1,
                "capture": lambda self, step: ppm,
            })()
            with patch.object(e2e, "judge", side_effect=[
                    (False, {"channel": "atv"}, None),
                    (True, {"channel": "trt1"}, None)]) as judge, \
                 patch.object(e2e, "log_preview"), \
                 patch("builtins.print"):
                self.assertFalse(e2e.wait_restart(guest, "trt1", timeout=10))
                self.assertEqual(judge.call_count, 1)

    def test_outage_rejects_transient_wrong_live_channel(self):
        # A later blank frame must not hide a brief switch to another station.
        with tempfile.TemporaryDirectory() as tmp:
            ppm = Path(tmp, "frame.ppm")
            ppm.write_bytes(FakeTv().frame())
            guest = type("StubGuest", (), {
                "label": "sim", "shots": 1,
                "capture": lambda self, step: ppm,
            })()
            with patch.object(e2e, "judge", side_effect=[
                    (False, {"channel": "atv"}, None),
                    (True, {"channel": None}, None)]) as judge, \
                 patch.object(e2e, "log_preview"), \
                 patch("builtins.print"):
                self.assertFalse(e2e.wait_for(
                    guest, "outage", "trt1", mode="not", timeout=10))
                self.assertEqual(judge.call_count, 1)

    def test_virtual_position_mismatch_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="virtual-wrong-position")))
        self.assertTrue(steps["virtual-05-plays"])
        self.assertFalse(steps["virtual-position-matches-schedule"])

    def test_missing_programme_guide_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="no-epg")))
        self.assertTrue(steps["virtual-05-plays"])
        self.assertFalse(steps["virtual-epg-now-next"])

    def test_virtual_channel_stopping_after_a_film_is_caught(self):
        steps = dict(self.run_against(FakeTv(broken="virtual-stops-after-film")))
        self.assertTrue(steps["virtual-05-plays"])
        self.assertFalse(steps["virtual-continues-next-film"])

    def test_preview_png_is_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            ppm = Path(tmp, "f.ppm")
            ppm.write_bytes(FakeTv().frame())
            png = e2e.preview_png(ppm, width_out=160)
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertIn(b"IEND", png[-12:])


if __name__ == "__main__":
    unittest.main()
