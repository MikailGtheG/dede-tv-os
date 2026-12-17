"""Ad breaks on own channels: plugin.video.dede-virtual publishes where the
current film part ends (dede.virtual.cut, Unix ms, for dede.virtual.file);
there the channel is opened again and the core's schedule plays the spot,
after it the film continues where it stopped."""
import json
import time


# Kodi ignores opening the channel that already plays: stop it first and
# wait this long for the player to go.
STOP_WAIT_S = 3.0


class Breaks:
    def __init__(self, rpc, home, playing_file, log, now_ms=None, sleep=time.sleep):
        self.rpc, self.home, self.playing_file, self.log = rpc, home, playing_file, log
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.sleep = sleep

    def call(self, method, params):
        reply = json.loads(self.rpc(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                "params": params})))
        return reply.get("result") if isinstance(reply, dict) else None

    def clear(self):
        self.home.clearProperty("dede.virtual.cut")
        self.home.clearProperty("dede.virtual.file")

    def tick(self):
        cut = self.home.getProperty("dede.virtual.cut")
        if not cut:
            return
        try:
            due = self.now_ms() >= int(cut)
        except ValueError:
            self.clear()
            return
        if not due:
            return
        expected = self.home.getProperty("dede.virtual.file")
        self.clear()
        if not expected or self.playing_file() != expected:
            return  # another channel, the Ezan or nothing plays now
        item = (self.call("Player.GetItem", {"playerid": 1, "properties": []}) or {}).get("item") or {}
        if item.get("type") != "channel" or type(item.get("id")) is not int:
            return
        self.log("DEDE_ADS: break")
        self.call("Player.Stop", {"playerid": 1})
        waited = 0.0
        while self.call("Player.GetActivePlayers", {}) and waited < STOP_WAIT_S:
            self.sleep(0.1)
            waited += 0.1
        self.call("Player.Open", {"item": {"channelid": item["id"]}})
