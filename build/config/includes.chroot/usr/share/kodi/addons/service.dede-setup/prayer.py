"""Clock line and Ezan for the skin: the time, weekday and date, the current
prayer time (vakit), and at a prayer the console switched on, the Ezan file: the channel stops, the Ezan plays under a full-screen
notice, then the same channel comes back. Without stored times only a
general part of the day is shown and no Ezan is played."""
import datetime as dt
import json
import os
import time

TIMES_FILE = os.environ.get("DEDE_PRAYER_TIMES", "/srv/dede-tv/prayer/times.json")
CONFIG_FILE = os.environ.get("DEDE_PRAYER_CONFIG", "/etc/dede-tv/prayer.json")
EZAN_FILE = os.environ.get("DEDE_EZAN_FILE", "/srv/dede-tv/prayer/ezan.mp3")
TEST_FILE = os.environ.get("DEDE_EZAN_TEST", "/run/dede-tv-admin/ezan-test")
TEST_S = 10
# An Ezan starts within this long after its time (e.g. after a restart).
LATE_S = 90
LONGEST_S = 15 * 60

ORDER = ("imsak", "gunes", "ogle", "ikindi", "aksam", "yatsi")
NAMES = {"imsak": "İmsak", "gunes": "Güneş", "ogle": "Öğle", "ikindi": "İkindi",
         "aksam": "Akşam", "yatsi": "Yatsı"}
VAKIT = {"tr": "{} vakti", "de": "{}-Zeit", "en": "{} time"}
DAYS = {"tr": ("Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"),
        "de": ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"),
        "en": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")}
MONTHS = {"tr": ("Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül",
                 "Ekim", "Kasım", "Aralık"),
          "de": ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September",
                 "Oktober", "November", "Dezember"),
          "en": ("January", "February", "March", "April", "May", "June", "July", "August", "September",
                 "October", "November", "December")}
# Without prayer times: (from hour, name).
PARTS = {"tr": ((0, "Gece"), (5, "Sabah"), (11, "Öğle"), (14, "Öğleden sonra"), (18, "Akşam"), (22, "Gece")),
         "de": ((0, "Nacht"), (5, "Morgen"), (11, "Mittag"), (14, "Nachmittag"), (18, "Abend"), (22, "Nacht")),
         "en": ((0, "Night"), (5, "Morning"), (11, "Noon"), (14, "Afternoon"), (18, "Evening"), (22, "Night"))}


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def load(times_path=TIMES_FILE, config_path=CONFIG_FILE):
    """(days, switched-on prayers); days only for the configured place."""
    config = read_json(config_path) or {}
    stored = read_json(times_path) or {}
    if not isinstance(config, dict) or not isinstance(stored, dict) \
            or not config.get("place_id") or stored.get("place_id") != config.get("place_id"):
        return {}, set()
    days = stored.get("days") if isinstance(stored.get("days"), dict) else {}
    ezan = config.get("ezan") if isinstance(config.get("ezan"), dict) else {}
    return days, {key for key, on in ezan.items() if on is True and key in ORDER}


def moments(days, date):
    """[(datetime, key)] of that day's prayer times, in order."""
    day = days.get(date.isoformat())
    if not isinstance(day, dict):
        return []
    out = []
    for key in ORDER:
        try:
            hour, minute = (int(part) for part in str(day.get(key, "")).split(":"))
            out.append((dt.datetime.combine(date, dt.time(hour, minute)), key))
        except (TypeError, ValueError):
            return []
    return out


def current(now, days):
    """(time, key) of the prayer time now is in, or None without times."""
    today = moments(days, now.date())
    times = moments(days, now.date() - dt.timedelta(days=1))[-1:] + today
    if len(today) != len(ORDER) or len(times) != len(ORDER) + 1:
        return None
    return max((t for t in times if t[0] <= now), default=times[0])


def clock_line(now, days, lang):
    """(time, weekday and date, vakit line) for the skin."""
    lang = lang if lang in DAYS else "en"
    date = (f"{DAYS[lang][now.weekday()]}, {now.day}. {MONTHS[lang][now.month - 1]}" if lang == "de"
            else f"{DAYS[lang][now.weekday()]}, {now.day} {MONTHS[lang][now.month - 1]}")
    vakit = current(now, days)
    if vakit:
        line = VAKIT[lang].format(NAMES[vakit[1]])
    else:
        line = [name for hour, name in PARTS[lang] if now.hour >= hour][-1]
    return f"{now:%H:%M}", date, line


def due(now, days, switched_on, done):
    """The prayer whose Ezan is due now (key, date) or None."""
    for moment, key in moments(days, now.date()):
        if key in switched_on and (now.date(), key) not in done \
                and 0 <= (now - moment).total_seconds() < LATE_S:
            return key
    return None


def test_requested(seen, path=TEST_FILE, now=None):
    try:
        stamp = os.stat(path).st_mtime
    except OSError:
        return None
    if stamp == seen or not 0 <= (time.time() if now is None else now) - stamp < TEST_S:
        return None
    return stamp


class Ezan:
    """Stops what plays, plays the Ezan, then brings the channel back.

    rpc(method, params) -> result; home: the skin's window (properties)."""

    def __init__(self, rpc, home, log, clock=time.monotonic):
        self.rpc, self.home, self.log, self.clock = rpc, home, log, clock
        self.playing_since = None
        self.resume = None

    def active(self):
        return self.playing_since is not None

    def players(self):
        result = self.rpc("Player.GetActivePlayers", {})
        return {p.get("type"): p.get("playerid") for p in result if isinstance(p, dict)} \
            if isinstance(result, list) else {}

    def start(self, label, key="", at="", path=EZAN_FILE):
        """label: the prayer's name; key and at ("HH:MM"): its sun-position
        picture and time on the Ezan screen."""
        if self.active() or not os.path.isfile(path) or os.path.getsize(path) == 0:
            return False
        self.resume = None
        video = self.players().get("video")
        if video is not None:
            item = (self.rpc("Player.GetItem", {"playerid": video, "properties": ["file"]}) or {}).get("item") or {}
            if item.get("type") == "channel" and isinstance(item.get("id"), int):
                self.resume = {"channelid": item["id"]}
            elif item.get("file"):
                self.resume = {"file": item["file"]}
            self.rpc("Player.Stop", {"playerid": video})
        self.home.setProperty("dede.ezan.key", key)
        self.home.setProperty("dede.ezan.time", at)
        self.home.setProperty("dede.ezan", label)
        self.rpc("Player.Open", {"item": {"file": path}})
        self.playing_since = self.clock()
        self.log(f"DEDE_PRAYER: Ezan for {label}")
        return True

    def tick(self):
        if not self.active():
            return
        players = self.players()
        if "video" in players:
            # The viewer chose a channel during the Ezan.
            self.finish(resume=False)
        elif ("audio" not in players and self.clock() - self.playing_since > 3) \
                or self.clock() - self.playing_since > LONGEST_S:
            self.finish(resume=True)

    def finish(self, resume):
        audio = self.players().get("audio")
        if audio is not None:
            self.rpc("Player.Stop", {"playerid": audio})
        self.home.clearProperty("dede.ezan")
        self.home.clearProperty("dede.ezan.key")
        self.home.clearProperty("dede.ezan.time")
        self.playing_since = None
        if resume and self.resume:
            self.rpc("Player.Open", {"item": self.resume})
        self.log("DEDE_PRAYER: Ezan over" + (", channel back" if resume and self.resume else ""))
        self.resume = None


class Prayer:
    """Once a second from the service: the clock line, and the Ezan."""

    def __init__(self, rpc, home, log, language, now=dt.datetime.now):
        self.home, self.log, self.language, self.now = home, log, language, now
        self.ezan = Ezan(rpc, home, log)
        self.done, self.tested, self.shown = set(), None, None
        self.days, self.switched_on, self.loaded_at = {}, set(), -1e9

    def tick(self, mono=None):
        mono = time.monotonic() if mono is None else mono
        if mono - self.loaded_at >= 60:
            self.days, self.switched_on = load()
            self.loaded_at = mono
        now = self.now()
        lines = clock_line(now, self.days, self.language())
        if lines != self.shown:
            for name, value in zip(("time", "date", "vakit"), lines):
                self.home.setProperty(f"dede.clock.{name}", value)
            self.shown = lines
        self.ezan.tick()
        key = due(now, self.days, self.switched_on, self.done)
        if key:
            self.done.add((now.date(), key))
            moment = dict((k, t) for t, k in moments(self.days, now.date()))[key]
            self.ezan.start(NAMES[key], key, f"{moment:%H:%M}")
        requested = test_requested(self.tested)
        if requested is not None:
            self.tested = requested
            vakit = current(now, self.days)
            self.ezan.start(NAMES[vakit[1]] if vakit else "Ezan", vakit[1] if vakit else "",
                            f"{vakit[0]:%H:%M}" if vakit else f"{now:%H:%M}")

    def stop(self):
        if self.ezan.active():
            self.ezan.finish(resume=True)
        for name in ("time", "date", "vakit"):
            self.home.clearProperty(f"dede.clock.{name}")
