"""Channel keys of live TV (the keymap sends them here).

While a channel plays, they go on to Kodi unchanged. While a channel is
still opening (or a film change on an own channel), Kodi drops them, so
they switch from here; while offline only between the own channels."""
import json
import threading

DIGIT_WAIT_S = 1.5


class Keys:
    def __init__(self, own, rpc, builtin, playing, log):
        self.own, self.rpc, self.builtin, self.playing, self.log = own, rpc, builtin, playing, log
        self.current = None
        self.digits = ""
        self.timer = None
        self.lock = threading.Lock()

    def call(self, method, params):
        reply = json.loads(self.rpc(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                "params": params})))
        return reply.get("result") if isinstance(reply, dict) else None

    def on_play(self, data):
        try:
            item = json.loads(data).get("item") or {}
        except (TypeError, ValueError, AttributeError):
            return
        if item.get("type") == "channel" and type(item.get("id")) is int:
            self.current = item["id"]

    def channels(self):
        """[(channel id, number)] of every TV channel (own ones only while offline), by number."""
        if self.own.active:
            return list(self.own.own)
        result = self.call("PVR.GetChannels", {"channelgroupid": "alltv",
                                               "properties": ["channelnumber"]}) or {}
        found = [(c["channelid"], c["channelnumber"]) for c in result.get("channels") or []
                 if isinstance(c, dict) and type(c.get("channelid")) is int
                 and type(c.get("channelnumber")) is int]
        return sorted(found, key=lambda c: c[1])

    def handle(self, message, focused_number=""):
        if message == "select":
            self.own.handle("select", focused_number)
        elif message in ("channel-next", "channel-previous"):
            direction = 1 if message == "channel-next" else -1
            playing = self.playing()
            if not playing:
                self.log(f"DEDE_KEYS: {message} while nothing plays")
            if self.own.active:
                self.own.step(direction)
            elif playing:
                self.builtin("Action(ChannelUp)" if direction > 0 else "Action(ChannelDown)")
            else:
                self.step(direction)
        elif message.startswith("digit-") and message[6:].isdigit() and len(message) == 7:
            playing = self.playing()
            if not playing:
                self.log(f"DEDE_KEYS: {message} while nothing plays")
            if playing and not self.own.active:
                self.builtin(f"Action(Number{message[6]})")
            else:
                self.type_digit(message[6])

    def step(self, direction):
        channels = self.channels()
        if not channels:
            return
        ids = [channel for channel, _ in channels]
        index = (ids.index(self.current) + direction) % len(ids) if self.current in ids \
            else (0 if direction > 0 else len(ids) - 1)
        self.open(*channels[index])

    def type_digit(self, digit):
        with self.lock:
            if self.timer is not None:
                self.timer.cancel()
            self.digits = (self.digits + digit)[-3:]
            self.timer = threading.Timer(DIGIT_WAIT_S, self.number_done)
            self.timer.daemon = True
            self.timer.start()

    def number_done(self):
        with self.lock:
            digits, self.digits, self.timer = self.digits, "", None
        number = int(digits) if digits else None
        channel = next((c for c in self.channels() if c[1] == number), None)
        if channel is None:
            self.log(f"DEDE_KEYS: no channel {number}")
            return
        self.open(*channel)

    def open(self, channel, number):
        self.log(f"DEDE_KEYS: channel {number}")
        self.current = channel
        self.call("Player.Open", {"item": {"channelid": channel}})
