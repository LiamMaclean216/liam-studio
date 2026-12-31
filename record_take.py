#!/usr/bin/env python3
"""Save live MIDI and USB audio from a Yamaha P-525 into a dated take folder."""

import argparse
from array import array
from datetime import datetime
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import tempfile
import time
import wave

from capture import midi_events, midi_file, yamaha_port
from shortcut import Shortcut


AUDIO_SOURCE = "alsa_input.usb-Yamaha_Corporation_P-Series-00.analog-stereo"


def sound_edge(audio, backwards=False, limit=None):
    """Find the outermost audible 10 ms block of PipeWire's signed 32-bit PCM."""
    frames = audio.getnframes() if limit is None else limit
    block = audio.getframerate() // 100
    threshold = (1 << 31) * 10 ** (-84 / 20)
    for offset in range(0, frames, block):
        length = min(block, frames - offset)
        start = frames - offset - length if backwards else offset
        audio.setpos(start)
        samples = array("i", audio.readframes(length))
        if max(map(abs, samples), default=0) >= threshold:
            return start + length if backwards else start
    return None


def save_performance(audio_path, events, shortcut_start=False, stop_at=None):
    """Apply one cut to the recording and MIDI timeline before publishing the pair."""
    notes = [t for t, status, _ in events if status >> 4 in (8, 9)]
    with wave.open(str(audio_path)) as audio:
        rate = audio.getframerate()
        frames = audio.getnframes()
        if stop_at is not None:
            frames = min(frames, int(max(0, stop_at) * rate))
        onset = sound_edge(audio) if audio.getsampwidth() == 4 else None
        if not notes:
            return midi_file(events, origin=0.0)

        # Use both sources so a quiet attack or a long pedal tail survives.
        start = max(0, min(onset or 0, int(notes[0] * rate)) - round(.15 * rate))
        if shortcut_start:
            start = max(0, int((notes[0] - .09) * rate))
        last = sound_edge(audio, backwards=True, limit=frames) if onset is not None else None
        end = min(frames, max(last or frames, round(notes[-1] * rate)) + round(.4 * rate))
        if end <= start:
            raise OSError("No performance before the shortcut.")
        trimmed = audio_path.with_suffix(".trim.wav")
        if start or end < audio.getnframes():
            audio.setpos(start)
            with wave.open(str(trimmed), "wb") as output:
                output.setparams(audio.getparams())
                remaining = end - start
                while remaining:
                    count = min(rate, remaining)
                    output.writeframesraw(audio.readframes(count))
                    remaining -= count
            trimmed.replace(audio_path)

    # Keep any earlier controller setup, including a pedal already held down.
    duration = (end - start) / rate
    shifted = [(max(0, min(t - start / rate, duration)), status, data)
               for t, status, data in events]
    return midi_file(shifted, origin=0.0, duration=duration)


def record(audio_path, seconds):
    events = []
    port = yamaha_port()
    if os.environ.get("LIAM_MIDI_SOCKET"):
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(os.environ["LIAM_MIDI_SOCKET"])
            fd = client.detach()
    else:
        fd = os.open(port, os.O_RDONLY | os.O_NONBLOCK)
    recorder = None
    stop_at = None
    shortcut = Shortcut()

    def chunks():
        while recorder.poll() is None:
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                return
            timeout = 0.25 if deadline is None else min(0.25, deadline - now)
            if not select.select([fd], [], [], timeout)[0]:
                continue
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                continue
            if not chunk:
                raise OSError("The Yamaha MIDI connection closed.")
            yield time.monotonic() - start, chunk
    try:
        recorder = subprocess.Popen(
            [
                "pw-record", "--target", AUDIO_SOURCE,
                "--properties", "node.dont-fallback=true",
                "--rate", "44100", "--channels", "2", "--channel-map", "stereo",
                "--format", "s32", str(audio_path),
            ],
            start_new_session=True,
        )
        start = time.monotonic()
        deadline = start + seconds if seconds is not None else None
        print("Recording the P-525. Play your take, then press Ctrl+C to save.", flush=True)

        for event in midi_events(chunks()):
            first = shortcut.update(*event)
            if first is not None:
                # USB audio can precede the corresponding MIDI timestamp.
                stop_at = first - .12
                events = [item for item in events if item[0] < first]
                break
            events.append(event)
        if recorder.poll() is not None:
            raise OSError(f"The Yamaha audio recorder stopped early (exit {recorder.returncode}).")
    except KeyboardInterrupt:
        pass
    finally:
        os.close(fd)
        if recorder is not None and recorder.poll() is None:
            recorder.send_signal(signal.SIGINT)
            try:
                recorder.wait(timeout=5)
            except subprocess.TimeoutExpired:
                recorder.kill()
                recorder.wait()
                raise OSError("The Yamaha audio recorder did not finalize the WAV.")

    return events, stop_at


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir", type=Path, default=Path(__file__).resolve().parent / "takes",
        help="parent folder for saved takes",
    )
    parser.add_argument("--seconds", type=int, help="stop automatically after this many seconds")
    parser.add_argument("--monitor-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--shortcut-start", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.seconds is not None and args.seconds <= 0:
        parser.error("--seconds must be positive")

    try:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        take = args.output_dir / datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        with tempfile.TemporaryDirectory(dir=args.output_dir, prefix=".recording-") as tmp:
            staging = Path(tmp) / "take"
            staging.mkdir()
            audio_path = staging / "performance.wav"
            if args.monitor_file:
                args.monitor_file.write_text(str(audio_path.resolve()))
            events, stop_at = record(audio_path, args.seconds)
            if not any(status >> 4 == 0x9 and data[1] for _, status, data in events):
                raise OSError("No MIDI notes were received. Check the piano’s MIDI transmit settings.")
            if not audio_path.is_file() or audio_path.stat().st_size < 1024:
                raise OSError("No USB audio was received from the Yamaha.")
            midi = save_performance(audio_path, events, args.shortcut_start, stop_at)
            (staging / "performance.midi").write_bytes(midi)
            staging.rename(take)
        print(f"Saved MIDI and WAV in {take}")
    except OSError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
