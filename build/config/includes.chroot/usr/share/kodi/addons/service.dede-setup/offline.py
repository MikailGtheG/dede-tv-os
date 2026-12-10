"""While the guard notes the IPTV source as unreachable: the internet
channels are grey in the channel list and cannot be chosen, and the channel
keys only move between the own channels (keys.py). Channels the guard noted
as dead (dead.json) are grey and skipped the same way at any time.

An extra keymap (only while offline or with dead channels) sends OK in the
channel list here; otherwise Kodi's own channel list is untouched."""
import json
import os

OWN_GROUP = "Eigene Sender"
# The skin compares each list row with this many dede.own.<n> and
# dede.dead.<n> properties.
SLOTS = 50
DEAD_SLOTS = 20
LINEUP_DIR = "/srv/dede-tv/lineup"


def keymap():
    def keys(names, message):
        return "".join(f"<{name}>NotifyAll(dede,{message})</{name}>" for name in names)
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<keymap>\n"
            "  <PVROSDChannels>\n"
            f"    <keyboard>{keys(('return', 'enter'), 'select')}</keyboard>\n"
            f"    <remote>{keys(('select', 'enter'), 'select')}</remote>\n"
            "  </PVROSDChannels>\n"
            "</keymap>\n")


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.loads(handle.read(4 * 1024 * 1024))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def read_dead(directory=LINEUP_DIR):
    """Numbers of the channels the guard noted as dead."""
    dead = read_json(os.path.join(directory, "dead.json"))
    listed = read_json(os.path.join(directory, "channels.json")).get("channels") or []
    return sorted(c["number"] for c in listed if isinstance(c, dict) and c.get("key") in dead
                  and type(c.get("number")) is int)[:DEAD_SLOTS]


def read_offline(path):
    try:
        with open(path, encoding="ascii") as handle:
            return handle.read(64).split(" ", 1)[0] == "offline"
    except (OSError, UnicodeDecodeError):
        return False


class Offline:
    def __init__(self, rpc, builtin, home, keymap_path, log):
        self.rpc, self.builtin, self.home, self.path, self.log = rpc, builtin, home, keymap_path, log
        self.active = None
        self.offline = None
        self.own = []
        self.dead = []

    def call(self, method, params):
        reply = json.loads(self.rpc(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                "params": params})))
        return reply.get("result") if isinstance(reply, dict) else None

    def own_channels(self):
        """[(channel id, number)] of the own channels, by number."""
        groups = self.call("PVR.GetChannelGroups", {"channeltype": "tv"}) or {}
        group = next((g.get("channelgroupid") for g in groups.get("channelgroups") or []
                      if isinstance(g, dict) and g.get("label") == OWN_GROUP), None)
        if type(group) is not int:
            return []
        result = self.call("PVR.GetChannels", {"channelgroupid": group,
                                               "properties": ["channelnumber"]}) or {}
        found = [(c["channelid"], c["channelnumber"]) for c in result.get("channels") or []
                 if isinstance(c, dict) and type(c.get("channelid")) is int
                 and type(c.get("channelnumber")) is int]
        return sorted(found, key=lambda c: c[1])[:SLOTS]

    def update(self, offline, dead=()):
        """Called every second; refreshes the own channels while offline."""
        dead = list(dead)
        if dead != self.dead:
            self.dead = dead
            for slot in range(DEAD_SLOTS):
                value = str(dead[slot]) if slot < len(dead) else ""
                self.home.setProperty(f"dede.dead.{slot + 1}", value)
        if offline != self.offline:
            self.offline = offline
            if offline:
                self.home.setProperty("dede.offline", "1")
            else:
                self.home.clearProperty("dede.offline")
            self.log(f"DEDE_OFFLINE: {'only own channels' if offline else 'all channels'}")
        if offline:
            own = self.own_channels()
            if own != self.own:
                self.own = own
                for slot in range(SLOTS):
                    value = str(own[slot][1]) if slot < len(own) else ""
                    self.home.setProperty(f"dede.own.{slot + 1}", value)
        guarded = bool(offline or dead)
        if guarded == self.active:
            return
        self.active = guarded
        if guarded:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as handle:
                handle.write(keymap())
        else:
            try:
                os.remove(self.path)
            except FileNotFoundError:
                pass
        self.builtin("Action(reloadkeymaps)")

    def handle(self, message, focused_number=""):
        if not self.active:
            return
        if message == "select":
            allowed = focused_number in {str(number) for _, number in self.own} if self.offline \
                else focused_number not in {str(number) for number in self.dead}
            if allowed:
                self.builtin("Action(Select)")
            else:
                self.log(f"DEDE_OFFLINE: channel {focused_number} not available")

    def step(self, direction):
        if not self.own:
            return
        item = (self.call("Player.GetItem", {"playerid": 1, "properties": ["channelnumber"]})
                or {}).get("item") or {}
        current = item.get("channelnumber") if item.get("type") == "channel" else None
        numbers = [number for _, number in self.own]
        if current in numbers:
            index = (numbers.index(current) + direction) % len(numbers)
        elif direction > 0:
            index = next((i for i, n in enumerate(numbers) if current is not None and n > current), 0)
        else:
            index = next((i for i in reversed(range(len(numbers)))
                          if current is not None and numbers[i] < current), len(numbers) - 1)
        channel, number = self.own[index]
        if number == current:
            return
        self.log(f"DEDE_OFFLINE: own channel {number}")
        self.call("Player.Open", {"item": {"channelid": channel}})
