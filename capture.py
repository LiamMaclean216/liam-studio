#!/usr/bin/env python3
"""Record a P-525's USB MIDI output to a Standard MIDI File on Linux."""

import argparse
import os
from pathlib import Path
import select
import struct
import time


def yamaha_port():
    for entry in sorted(Path("/sys/class/sound").glob("midiC*D*")):
        for parent in entry.resolve().parents:
            vendor = parent / "idVendor"
            if vendor.is_file():
                if (vendor.read_text().strip() == "0499"
                        and (parent / "idProduct").read_text().strip() == "171b"):
                    return Path("/dev/snd") / entry.name
                break
    raise OSError("The Yamaha P-Series USB MIDI port was not found.")


def midi_events(chunks):
    status = None
    data = bytearray()
    system_lengths = {0xF1: 1, 0xF2: 2, 0xF3: 1}
    for elapsed, chunk in chunks:
        for byte in chunk:
            if byte >= 0xF8:
                continue
            if status == 0xF0 and byte == 0xF7:
                yield elapsed, status, bytes(data) + b"\xf7"
                status = None
                data.clear()
                continue
            if byte >= 0x80:
                status = byte
                data.clear()
                continue
            if status is None:
                continue
            if status == 0xF0:
                data.append(byte)
                continue
            if status < 0xF0:
                data.append(byte)
                length = 1 if status >> 4 in (0xC, 0xD) else 2
                if len(data) == length:
                    yield elapsed, status, bytes(data)
                    data.clear()
            elif status in system_lengths:
                data.append(byte)
                if len(data) == system_lengths[status]:
                    status = None
                    data.clear()


def variable_length(value):
    encoded = [value & 0x7F]
    value >>= 7
    while value:
        encoded.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(reversed(encoded))


def midi_file(events, origin=None, duration=None):
    track = bytearray()
    if origin is None:
        origin = events[0][0]
    previous = 0
    for elapsed, status, data in events:
        # At 500 PPQ and the default 120 BPM, one tick is one millisecond.
        tick = round((elapsed - origin) * 1000)
        track.extend(variable_length(tick - previous))
        track.append(status)
        if status == 0xF0:
            track.extend(variable_length(len(data)))
        track.extend(data)
        previous = tick

    end = round(duration * 1000) if duration is not None else previous
    track.extend(variable_length(max(0, end - previous)))
    track.extend(b"\xff\x2f\x00")
    return struct.pack(">4sIHHH4sI", b"MThd", 6, 0, 1, 500, b"MTrk", len(track)) + track


def capture(device, seconds):
    chunks = []
    fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    try:
        print(f"Listening on {device}. Start the saved song on the piano. "
              "Press Ctrl+C after playback finishes.", flush=True)
        start = time.monotonic()
        deadline = start + seconds if seconds else None
        while True:
            timeout = None if deadline is None else max(0, deadline - time.monotonic())
            if timeout == 0 or not select.select([fd], [], [], timeout)[0]:
                break
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                continue
            if not chunk:
                break
            chunks.append((time.monotonic() - start, chunk))
    except KeyboardInterrupt:
        pass
    finally:
        os.close(fd)
    return list(midi_events(chunks))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new .mid file to write")
    parser.add_argument("--device", type=Path, help="override the ALSA raw MIDI input path")
    parser.add_argument("--seconds", type=int, help="stop automatically after this many seconds")
    args = parser.parse_args()
    if args.seconds is not None and args.seconds <= 0:
        parser.error("--seconds must be positive")
    if args.output.exists():
        parser.exit(1, f"Output already exists: {args.output}\n")
    try:
        events = capture(args.device or yamaha_port(), args.seconds)
        if not any(status >> 4 == 0x9 and data[1] for _, status, data in events):
            parser.exit(1, "No MIDI notes received. No file was written.\n")
        with args.output.open("xb") as output:
            output.write(midi_file(events))
    except OSError as exc:
        parser.exit(1, f"{exc}\n")
    print(f"Saved {len(events)} MIDI events to {args.output}.")


if __name__ == "__main__":
    main()
