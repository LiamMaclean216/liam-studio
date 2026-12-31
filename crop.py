"""Trim a studio take at shared PCM and MIDI boundaries."""
from io import BytesIO
import math
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import uuid
import wave

from capture import midi_file


def read_events(data):
    """Read the fixed 500 PPQ, one-track format produced by capture.midi_file."""
    if data[:18] != b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x01\xf4MTrk" or data[18:22] != struct.pack(">I", len(data) - 22):
        raise ValueError("This MIDI file uses a different recording format.")
    stream = BytesIO(data[22:])

    def number():
        value = 0
        for _ in range(4):
            b = stream.read(1)
            if not b:
                break
            value = (value << 7) | (b[0] & 127)
            if b[0] < 128:
                return value
        raise ValueError("Incomplete MIDI timing data.")

    tick = 0
    while True:
        tick += number()
        status = int.from_bytes(stream.read(1), "big")
        if status == 255 and stream.read(2) == b"\x2f\x00":
            return
        if status == 240:
            length = number()
        elif 128 <= status < 240:
            length = 1 if status >> 4 in (12, 13) else 2
        else:
            raise ValueError("Unsupported MIDI event in this take.")
        payload = stream.read(length)
        if len(payload) != length:
            raise ValueError("Incomplete MIDI event.")
        yield tick / 1000, status, payload


def crop_midi(data, start, end):
    events = []
    held = {}
    sustained = {}
    pedals = {}
    started = False
    for t, status, payload in read_events(data):
        if t > end:
            break
        if t >= start and not started:
            # Recreate notes held across the left edge, including the sustain pedal.
            for (channel, note), velocity in sustained.items():
                events.append((0, 144 + channel, bytes([note, velocity])))
                events.append((0, 128 + channel, bytes([note, 64])))
            for (channel, note), velocity in held.items():
                events.append((0, 144 + channel, bytes([note, velocity])))
            started = True
        kind, channel = status >> 4, status & 15
        if kind in (8, 9):
            key = (channel, payload[0])
            if kind == 9 and payload[1]:
                held[key] = payload[1]
                sustained.pop(key, None)
            else:
                velocity = held.pop(key, None)
                if pedals.get(channel) and velocity:
                    sustained[key] = velocity
        elif kind == 11 and payload[0] == 64:
            pedals[channel] = payload[1] >= 64
            if not pedals[channel]:
                sustained = {key: value for key, value in sustained.items() if key[0] != channel}
        if t >= start or kind not in (8, 9, 10):
            events.append((max(0, t - start), status, payload))
    duration = end - start
    if not started:
        for (channel, note), velocity in {**sustained, **held}.items():
            events.append((0, 144 + channel, bytes([note, velocity])))
            held[channel, note] = velocity
    for channel, note in held:
        events.append((duration, 128 + channel, bytes([note, 64])))
    for channel, down in pedals.items():
        if down:
            events.append((duration, 176 + channel, bytes([64, 0])))
    return midi_file(events, origin=0, duration=duration)


def crop_take(folder, audio, midi, start, end):
    if not all(isinstance(t, (int, float)) and math.isfinite(t) for t in (start, end)):
        raise ValueError("Choose two valid crop points.")
    with wave.open(str(audio)) as source, TemporaryDirectory(dir=folder) as temp:
        rate = source.getframerate()
        first, last = round(start * rate), round(end * rate)
        if not 0 <= first < last <= source.getnframes() or last - first < rate // 20:
            raise ValueError("Keep at least 50 milliseconds of the recording.")
        segment = Path(temp) / "segment"
        segment.mkdir()
        source.setpos(first)
        with wave.open(str(segment / "performance.wav"), "wb") as output:
            output.setparams(source.getparams())
            for offset in range(first, last, rate):
                output.writeframesraw(source.readframes(min(rate, last - offset)))
        result = crop_midi(midi.read_bytes(), first / rate, last / rate)
        (segment / "performance.midi").write_bytes(result)
        # Publish the pair together. Previous versions stay local and recoverable.
        revision = uuid.uuid4().hex
        segment.rename(folder / (".crop-" + revision))
        marker = Path(temp) / "revision"
        marker.write_text(revision)
        marker.replace(folder / ".revision")
