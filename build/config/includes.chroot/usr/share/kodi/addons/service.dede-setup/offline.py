"""While the guard notes the IPTV source as unreachable: the internet
channels are grey in the channel list and cannot be chosen, and the channel
keys only move between the own channels.

An extra keymap (only while offline) sends those keys here; online, Kodi's
own channel switching is untouched."""
import json
import os

OWN_GROUP = "Eigene Sender"
# The skin compares each list row with this many dede.own.<n> properties.
SLOTS = 50
KEYS_NEXT = ("up", "pageup")
KEYS_PREVIOUS = ("down", "pagedown")
REMOTE_NEXT = ("up", "pageplus", "channelplus")
REMOTE_PREVIOUS = ("down", "pageminus", "channelminus")


def keymap():
    def keys(names, message):
        return "".join(f"<{name}>NotifyAll(dede,{message})</{name}>" for name in names)
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<keymap>\n"
            "  <FullscreenLiveTV>\n"
            f"    <keyboard>{keys(KEYS_NEXT, 'own-next')}{keys(KEYS_PREVIOUS, 'own-previous')}</keyboard>\n"
            f"    <remote>{keys(REMOTE_NEXT, 'own-next')}{keys(REMOTE_PREVIOUS, 'own-previous')}</remote>\n"
            "  </FullscreenLiveTV>\n"
            "  <PVROSDChannels>\n"
            f"    <keyboard>{keys(('return', 'enter'), 'select')}</keyboard>\n"
            f"    <remote>{keys(('select', 'enter'), 'select')}</remote>\n"
            "  </PVROSDChannels>\n"
            "</keymap>\n")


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
        self.own = []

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

    def update(self, offline):
        """Called every second; refreshes the own channels while offline."""
        if offline:
            own = self.own_channels()
            if own != self.own:
                self.own = own
                for slot in range(SLOTS):
                    value = str(own[slot][1]) if slot < len(own) else ""
                    self.home.setProperty(f"dede.own.{slot + 1}", value)
        if offline == self.active:
            return
        self.active = offline
        if offline:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as handle:
                handle.write(keymap())
            self.home.setProperty("dede.offline", "1")
        else:
            try:
                os.remove(self.path)
            except FileNotFoundError:
                pass
            self.home.clearProperty("dede.offline")
        self.builtin("Action(reloadkeymaps)")
        self.log(f"DEDE_OFFLINE: {'only own channels' if offline else 'all channels'}")

    def handle(self, message, focused_number=""):
        if not self.active:
            return
        if message == "select":
            if focused_number in {str(number) for _, number in self.own}:
                self.builtin("Action(Select)")
            else:
                self.log(f"DEDE_OFFLINE: channel {focused_number} not available")
        elif message in ("own-next", "own-previous") and self.own:
            self.step(1 if message == "own-next" else -1)

    def step(self, direction):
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
