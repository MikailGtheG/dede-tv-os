"""Channel keys of live TV and Home (the keymap sends them here).

Kodi drops channel keys and digits while a channel is still opening, so a
slow or unreachable channel held the remote for its whole timeout. Here they
always switch at once (Player.Open also ends a hanging open); while offline
only between the own channels. Typed digits show in the banner
(dede.number)."""
import json
import time
from pathlib import Path

REQUEST = Path("/run/dede-tv/channel-request")

DIGIT_WAIT_S = 1.5
# A channel without picture and sound yet is stopped first: Kodi ends a new
# open that arrives while the previous one is still failing.
STOP_WAIT_S = 3.0


class Keys:
    def __init__(self, own, rpc, home, log):
        self.own, self.rpc, self.home, self.log = own, rpc, home, log
        self.current = None
        self.started = True
        self.digits = ""
        self.digits_due = None

    def call(self, method, params):
        reply = json.loads(self.rpc(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                "params": params})))
        return reply.get("result") if isinstance(reply, dict) else None

    def on_av_start(self):
        self.started = True

    def on_play(self, data):
        self.started = False
        try:
            item = json.loads(data).get("item") or {}
        except (TypeError, ValueError, AttributeError):
            return
        if item.get("type") == "channel" and type(item.get("id")) is int:
            self.current = item["id"]

    def channels(self, explicit=False):
        """[(channel id, number)] of every TV channel but dead ones (own ones only
        while offline), by number."""
        if self.own.offline and not explicit:
            return list(self.own.own)
        result = self.call("PVR.GetChannels", {"channelgroupid": "alltv",
                                               "properties": ["channelnumber"]}) or {}
        found = [(c["channelid"], c["channelnumber"]) for c in result.get("channels") or []
                 if isinstance(c, dict) and type(c.get("channelid")) is int
                 and type(c.get("channelnumber")) is int]
        return sorted((c for c in found if explicit or c[1] not in self.own.dead), key=lambda c: c[1])

    def handle(self, message, focused_number=""):
        if message == "select":
            self.own.handle("select", focused_number)
        elif message in ("channel-next", "channel-previous"):
            self.step(1 if message == "channel-next" else -1)
        elif message.startswith("digit-") and message[6:].isdigit() and len(message) == 7:
            self.type_digit(message[6])

    def step(self, direction):
        channels = self.channels()
        if not channels:
            return
        if self.current is None:
            item = (self.call("Player.GetItem", {"playerid": 1}) or {}).get("item") or {}
            if item.get("type") == "channel" and type(item.get("id")) is int:
                self.current = item["id"]
        ids = [channel for channel, _ in channels]
        index = (ids.index(self.current) + direction) % len(ids) if self.current in ids \
            else (0 if direction > 0 else len(ids) - 1)
        self.open(*channels[index])

    def type_digit(self, digit, now=None):
        self.digits = (self.digits + digit)[-4:]
        self.digits_due = (time.monotonic() if now is None else now) + DIGIT_WAIT_S
        self.home.setProperty("dede.number", self.digits)

    def tick(self, now):
        """Switches to the typed number once no digit came for DIGIT_WAIT_S."""
        if self.digits_due is None or now < self.digits_due:
            return
        digits, self.digits, self.digits_due = self.digits, "", None
        self.home.clearProperty("dede.number")
        number = int(digits) if digits else None
        channel = next((c for c in self.channels(explicit=True) if c[1] == number), None)
        if channel is None:
            self.log(f"DEDE_KEYS: no channel {number}")
            return
        self.open(*channel)

    def open(self, channel, number):
        self.log(f"DEDE_KEYS: channel {number}")
        self.current = channel
        players = [p.get("playerid") for p in self.call("Player.GetActivePlayers", {}) or []
                   if isinstance(p, dict)]
        if players and not self.started:
            self.call("Player.Stop", {"playerid": players[0]})
            deadline = time.monotonic() + STOP_WAIT_S
            while self.call("Player.GetActivePlayers", {}) and time.monotonic() < deadline:
                time.sleep(0.1)
        # OnPlay can lag behind Open. Tell the guard about this choice
        # first, so an EOF in that gap cannot restart the old channel.
        try:
            temp = REQUEST.with_suffix(".tmp")
            temp.write_text(f"{time.monotonic()} {channel}", encoding="ascii")
            temp.replace(REQUEST)
        except OSError as error:
            self.log(f"DEDE_KEYS: cannot notify guard ({type(error).__name__})")
        self.started = False
        self.call("Player.Open", {"item": {"channelid": channel}})
