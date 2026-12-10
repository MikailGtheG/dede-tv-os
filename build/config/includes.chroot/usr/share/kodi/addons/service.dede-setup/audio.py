"""Sound output as chosen in the console (/etc/dede-tv/audio.conf).

A TV on HDMI or DisplayPort disappears from ALSA while it is off or
restarts; Kodi then falls back to the built-in speaker and stays there.
This watcher puts Kodi back on the chosen output once it is present again.
"""
import json
import math
import os
import re
import struct
import time
import wave

ASOUND = os.environ.get("DEDE_ASOUND", "/proc/asound")
CONFIG = os.environ.get("DEDE_AUDIO_CONFIG", "/etc/dede-tv/audio.conf")
TEST_FILE = os.environ.get("DEDE_AUDIO_TEST", "/run/dede-tv-admin/audio-test")
INTERNAL = "ALSA:@"
TEST_S = 10


def outputs(root=None):
    """[{key, device, present, name}] of every HDMI/DisplayPort output."""
    root = root or ASOUND
    found = []
    try:
        cards = sorted(n for n in os.listdir(root) if re.fullmatch(r"card[0-9]+", n))
    except OSError:
        return found
    for card in cards:
        try:
            with open(os.path.join(root, card, "id"), encoding="ascii") as handle:
                card_id = handle.read(32).strip()
            elds = sorted(n for n in os.listdir(os.path.join(root, card))
                          if re.fullmatch(r"eld#[0-9]+\.[0-9]+", n))
        except (OSError, UnicodeDecodeError):
            continue
        if not re.fullmatch(r"[A-Za-z0-9_]{1,16}", card_id):
            continue
        for eld in elds:
            pin = eld.rsplit(".", 1)[1]
            fields = {}
            try:
                with open(os.path.join(root, card, eld), encoding="utf-8", errors="replace") as handle:
                    for line in handle.read(4096).splitlines():
                        key, _, value = line.partition("\t")
                        fields[key.strip()] = value.strip()
            except OSError:
                continue
            present = fields.get("monitor_present") == "1" and fields.get("eld_valid") == "1"
            name = re.sub(r"[^\w .+-]", "", fields.get("monitor_name", ""))[:32] if present else ""
            found.append({"key": f"hdmi:{card_id}:{pin}", "present": present, "name": name,
                          "device": f"ALSA:hdmi:CARD={card_id},DEV={pin}"})
    return found


def choice(path=None):
    """'auto' (default), 'internal' or 'hdmi:<card>:<pin>'."""
    path = path or CONFIG
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                value = line.strip().partition("AUDIO_OUTPUT=")[2]
                if line.strip().startswith("AUDIO_OUTPUT=") and (
                        value in ("auto", "internal")
                        or re.fullmatch(r"hdmi:[A-Za-z0-9_]{1,16}:[0-9]{1,2}", value)):
                    return value
    except OSError:
        pass
    return "auto"


def wanted_device(chosen, found):
    """Kodi device for the choice, or None while its TV is not there."""
    if chosen == "internal":
        return INTERNAL
    present = [o for o in found if o["present"]]
    if chosen == "auto":
        return present[0]["device"] if present else None
    return next((o["device"] for o in present if o["key"] == chosen), None)


def rpc(execute, method, params):
    reply = json.loads(execute(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                           "params": params})))
    return reply.get("result")


def apply(execute, log):
    """Set Kodi's output if it differs from the wanted one; True if set."""
    device = wanted_device(choice(), outputs())
    if device is None:
        return False
    current = (rpc(execute, "Settings.GetSettingValue",
                   {"setting": "audiooutput.audiodevice"}) or {}).get("value")
    if current == device:
        return False
    rpc(execute, "Settings.SetSettingValue",
        {"setting": "audiooutput.audiodevice", "value": device})
    log(f"DEDE_AUDIO: sound output {device} (was {current})")
    return True


def test_requested(seen, path=None, now=None):
    """The console's test request time if it is new and recent, else None."""
    path = path or TEST_FILE
    try:
        stamp = os.stat(path).st_mtime
    except OSError:
        return None
    if stamp == seen or not 0 <= (time.time() if now is None else now) - stamp < TEST_S:
        return None
    return stamp


def write_tone(path):
    """Two short rising tones (16-bit, 48 kHz, stereo), about 1.2 s."""
    rate, frames = 48000, []
    for frequency, seconds in ((660, 0.45), (0, 0.15), (880, 0.6)):
        count = int(rate * seconds)
        for i in range(count):
            fade = min(1.0, i / 960, (count - i) / 960)
            value = int(9000 * fade * math.sin(2 * math.pi * frequency * i / rate)) if frequency else 0
            frames.append(struct.pack("<hh", value, value))
    with wave.open(path, "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(b"".join(frames))
