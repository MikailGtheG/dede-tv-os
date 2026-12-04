#!/usr/bin/env python3
"""Generate the Dede TV interface sounds (resource.uisounds.dede).

Original, synthesized sounds: soft sine tones that glide in pitch, like
the quiet electronic chimes of an electric car. Deterministic, so the
WAV files in the add-on can be regenerated and compared:

    python3 build/make-ui-sounds.py <resources directory>
"""
import math
import struct
import sys
import wave
from pathlib import Path

RATE = 48000


def tone(seconds, start_hz, end_hz, glide_s, peak_db, decay_s, attack_s=0.012):
    """A gliding tone with a fifth and a sub-octave, softly low-passed."""
    frames = int(seconds * RATE)
    peak = 10 ** (peak_db / 20)
    phase = [0.0, 0.0, 0.0, 0.0]
    layers = ((1.0, 1.0), (1.5, 0.35), (0.5, 0.3), (1.0035, 0.5))  # ratio, gain
    norm = sum(gain for _, gain in layers)
    low = 0.0
    alpha = 1 - math.exp(-2 * math.pi * 4000 / RATE)
    out = []
    for n in range(frames):
        t = n / RATE
        ease = 1 - (1 - min(t / glide_s, 1.0)) ** 3
        freq = start_hz + (end_hz - start_hz) * ease
        value = 0.0
        for i, (ratio, gain) in enumerate(layers):
            phase[i] += 2 * math.pi * freq * ratio / RATE
            value += gain * math.sin(phase[i])
        envelope = min(t / attack_s, 1.0) * math.exp(-t / decay_s)
        envelope *= min((seconds - t) / 0.01, 1.0)  # no click at the end
        low += alpha * (value / norm * envelope - low)
        out.append(low * peak)
    return out


def tick():
    """Very short, quiet tick for moving between items."""
    frames = int(0.045 * RATE)
    peak = 10 ** (-22 / 20)
    out = []
    for n in range(frames):
        t = n / RATE
        envelope = min(t / 0.003, 1.0) * math.exp(-t / 0.012)
        value = math.sin(2 * math.pi * 1046.5 * t) + 0.25 * math.sin(2 * math.pi * 2093 * t)
        out.append(value / 1.25 * envelope * peak)
    return out


def chime():
    """Two rising notes for notifications and errors."""
    first = tone(0.30, 523.3, 523.3, 0.01, -12, 0.12)
    second = tone(0.42, 659.3, 659.3, 0.01, -12, 0.16)
    gap = int(0.14 * RATE)
    out = first + [0.0] * max(0, gap + len(second) - len(first))
    for n, value in enumerate(second):
        out[gap + n] += value
    return out


SOUNDS = {
    "cursor.wav": tick,
    "select.wav": lambda: tone(0.32, 392.0, 587.3, 0.09, -10, 0.11),
    "back.wav": lambda: tone(0.26, 587.3, 392.0, 0.08, -12, 0.09),
    "notify.wav": chime,
}


def write(path, samples):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(b"".join(
            struct.pack("<h", max(-32767, min(32767, round(s * 32767)))) for s in samples))


def main(target):
    for name, make in SOUNDS.items():
        write(Path(target) / name, make())


if __name__ == "__main__":
    main(sys.argv[1])
