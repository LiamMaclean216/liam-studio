"""An editor-scoped P-525 audio buffer. Only a note-on creates a take."""
from array import array
from datetime import datetime
import os
import select
import subprocess
import time
import wave

from capture import midi_events, yamaha_port
from record_take import AUDIO_SOURCE, save_performance
from shortcut import EXTREMES, Shortcut, WINDOW

RATE = 44100
FRAME = 8
SILENCE = 30
# Below quiet playing, above the USB noise floor. MIDI notes also reset the timer.
QUIET = (1 << 31) * 10 ** (-76 / 20)
BUFFER = int(RATE * .40) * FRAME


class Session:
    def __init__(self, studio):
        self.studio = studio
        self.recent = bytearray()
        self.pedals = {}
        self.shortcut = Shortcut()
        self.events = []
        self.audio = None
        self.pending = []
        self.ignore_until = 0

    def begin(self, now):
        with self.studio.lock:
            if not self.studio.clients:
                return False
            folder = self.studio.root / self.studio.active
            self.take = folder / datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
            self.staging = folder / (".recording-" + self.take.name)
            self.staging.mkdir()
            path = self.staging / "performance.wav"
            self.audio = wave.open(str(path), "wb")
            self.audio.setparams((2, 4, RATE, 0, "NONE", "not compressed"))
            self.audio.writeframesraw(self.recent)
            self.origin = now - len(self.recent) / (RATE * FRAME)
            self.last_sound = now
            self.events = [(0, status, data) for status, data in self.pedals.values()]
            self.studio.recording = path
            self.studio.error = None
        self.recent.clear()
        return True

    def finish(self, cutoff=None):
        if not self.audio:
            return
        with self.studio.lock:
            self.studio.stopping = True
        try:
            self.audio.close()
            midi = save_performance(self.staging / "performance.wav", self.events,
                                    stop_at=cutoff)
            (self.staging / "performance.midi").write_bytes(midi)
            with self.studio.lock:
                self.staging.rename(self.take)
                self.studio.name_takes(self.studio.active)
        except (OSError, wave.Error, ValueError) as exc:
            with self.studio.lock:
                self.studio.error = f"Could not finish this recording. Check the take folder. {exc}"
        finally:
            self.audio = None
            self.events = []
            with self.studio.lock:
                self.studio.recording = None
                self.studio.stopping = False

    def midi(self, now, status, data):
        kind = status >> 4
        if kind == 11 and data[0] in (64, 66, 67):
            self.pedals[status, data[0]] = (status, data)
        first = self.shortcut.update(now, status, data)
        if first is not None:
            self.pending.clear()
            if self.audio:
                self.events = [event for event in self.events if event[0] < first - self.origin]
                if any(s >> 4 == 9 and d[1] for _, s, d in self.events):
                    self.finish(max(0, first - self.origin - .12))
            self.recent.clear()
            self.ignore_until = now + .25
            return
        if not self.audio:
            if self.pending:
                self.pending.append((now, status, data))
                return
            if kind != 9 or not data[1] or now < self.ignore_until:
                return
            if data[0] in EXTREMES:
                # Wait to distinguish a real outer key from the two-key shortcut.
                self.pending.append((now, status, data))
                return
            if not self.begin(now):
                return
        self.events.append((max(0, now - self.origin), status, data))
        if kind in (8, 9):
            self.last_sound = now

    def pcm(self, now, raw):
        if self.audio:
            self.audio.writeframesraw(raw)
            if max(map(abs, array("i", raw)), default=0) > QUIET:
                self.last_sound = now
        elif now >= self.ignore_until:
            self.recent.extend(raw)
            if len(self.recent) > BUFFER:
                del self.recent[:-BUFFER]
        if not self.studio.ready:
            self.studio.ready = True

    def tick(self, now):
        if self.pending and now - self.pending[0][0] > WINDOW:
            if self.begin(now):
                self.events.extend((max(0, t - self.origin), s, d) for t, s, d in self.pending)
            self.pending.clear()
        if self.audio and (self.studio.stopping or now - self.last_sound >= SILENCE):
            self.finish()

    def run(self, midi_fd, pcm_fd):
        def chunks():
            last_audio = time.monotonic()
            remainder = b""
            while self.studio.clients:
                ready, _, _ = select.select([pcm_fd, midi_fd], [], [], .05)
                now = time.monotonic()
                if pcm_fd in ready:
                    data = os.read(pcm_fd, 65536)
                    if not data:
                        raise OSError("Piano audio disconnected")
                    last_audio = now
                    block = remainder + data
                    end = len(block) // FRAME * FRAME
                    self.pcm(now, block[:end])
                    remainder = block[end:]
                if now - last_audio > 3:
                    raise OSError("Piano audio unavailable")
                if midi_fd in ready:
                    data = os.read(midi_fd, 4096)
                    if not data:
                        raise OSError("Piano disconnected")
                    yield now, data
                self.tick(now)
        try:
            for event in midi_events(chunks()):
                self.midi(*event)
        finally:
            self.studio.ready = False
            self.finish()


def listen(studio):
    """Use only Yamaha USB audio. Never fall back to the computer microphone."""
    while studio.clients:
        try:
            with open(yamaha_port(), "rb", buffering=0) as midi:
                with subprocess.Popen([
                    "pw-record", "--target", AUDIO_SOURCE, "--properties", "node.dont-fallback=true",
                    "--raw", "--rate", str(RATE), "--channels", "2", "--channel-map", "stereo",
                    "--format", "s32", "-",
                ], stdout=subprocess.PIPE) as recorder:
                    try:
                        Session(studio).run(midi.fileno(), recorder.stdout.fileno())
                    finally:
                        recorder.terminate()
        except (OSError, wave.Error) as exc:
            if studio.clients:
                print(f"P-525 listener: {exc}", flush=True)
                time.sleep(1)
