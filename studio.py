#!/usr/bin/env python3
"""Serve the P-525 recording studio on the local loopback interface."""

import argparse
from array import array
from contextlib import ExitStack
from datetime import datetime
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import re
import shutil
import select
import secrets
import socket
import struct
import subprocess
import sys
import time
from tempfile import SpooledTemporaryFile
from threading import Lock, Thread
from urllib.parse import quote, urlsplit
import wave
from zipfile import ZIP_DEFLATED, ZipFile
from publish import publish, unpublished
from crop import crop_take
from listening import listen


HERE = Path(__file__).resolve().parent
STAMP = r"\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d_\d{6}"
BATCH = re.compile(rf"batch-({STAMP})")
TAKE = re.compile(STAMP)
TRASH_ITEM = re.compile(rf"(?P<deleted>{STAMP})-(?P<batch>default|batch-{STAMP})(?:-(?P<take>{STAMP}))?")
WAVE_BARS = 288


class Studio:
    def __init__(self, root):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = Lock()
        self.clients = 0
        self.ready = False
        self.listener = None
        self.order_file = root / ".order.json"
        self.published_file = root / ".published.json"
        self.published = json.loads(self.published_file.read_text()) if self.published_file.exists() else []
        self.order = json.loads(self.order_file.read_text()) if self.order_file.exists() else {}
        self.prepare_batches()
        for batch in self.batches():
            self.name_takes(batch)
        self.default_created = None
        if "default" in self.batches():
            # The legacy folder predates timestamped batches. Its mtime changes on every take.
            birth = subprocess.check_output(["stat", "-c", "%W", self.root / "default"], text=True)
            if int(birth) > 0:
                self.default_created = datetime.fromtimestamp(int(birth)).date().isoformat()
        self.active = self.batches()[0]
        self.recording = None
        self.stopping = False
        self.error = None
        self.publishing = False

    def ordered(self, key, items):
        # Items recorded since the last manual reorder appear first.
        ranks = {name: index for index, name in enumerate(self.order.get(key, []))}
        return sorted(items, key=lambda name: ranks.get(name, -1))

    def batches(self):
        names = sorted(
            (path.name for path in self.root.iterdir()
             if (BATCH.fullmatch(path.name) or path.name == "default")
             and path.is_dir() and not path.is_symlink()),
            reverse=True,
            key=lambda name: (name != "default", name),
        )
        return self.ordered("batches", names)

    def prepare_batches(self):
        legacy = [path for path in self.root.iterdir()
                  if TAKE.fullmatch(path.name) and path.is_dir() and not path.is_symlink()]
        if legacy or not self.batches():
            default = self.root / "default"
            default.mkdir(exist_ok=True)
            for take in legacy:
                destination = default / take.name
                if destination.exists():
                    raise OSError(f"Cannot relocate existing take {take.name}: the destination exists.")
                take.rename(destination)

    @staticmethod
    def label(folder):
        try:
            return (folder / ".name").read_text().strip() or None
        except FileNotFoundError:
            return None

    def takes(self, batch, folder=None):
        folder = folder or self.root / batch
        names = sorted(
            (take.name for take in folder.iterdir()
             if TAKE.fullmatch(take.name) and take.is_dir() and not take.is_symlink()
             and all(self.take_file(take, ext) is not None for ext in ("midi", "wav"))),
            reverse=True,
        )
        return [folder / name for name in self.ordered(batch, names)]

    def name_takes(self, batch):
        takes = sorted(self.takes(batch))
        names = {take: self.label(take) for take in takes}
        numbers = [int(match[1]) for name in names.values()
                   if name and (match := re.fullmatch(r"idea (\d+)", name, re.IGNORECASE))]
        number = max(numbers, default=0)
        for take, name in names.items():
            if not name:
                number += 1
                self.set_label(take, f"idea {number}")

    @staticmethod
    def set_label(folder, name):
        temporary = folder / ".name.tmp"
        temporary.write_text(name)
        temporary.replace(folder / ".name")

    @staticmethod
    def revision(folder):
        try:
            value = (folder / ".revision").read_text().strip()
            return value if re.fullmatch(r"[a-f0-9]{32}", value) else ""
        except FileNotFoundError:
            return ""

    @staticmethod
    def take_file(folder, ext):
        revision = Studio.revision(folder)
        if revision:
            folder = folder / (".crop-" + revision)
            if folder.is_symlink():
                return None
        extensions = ("midi", "mid") if ext == "midi" else (ext,)
        for extension in extensions:
            path = folder / f"performance.{extension}"
            if path.is_file() and not path.is_symlink():
                return path
        return None

    def new_batch(self):
        batch = "batch-" + datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        (self.root / batch).mkdir()
        return batch

    def batch_date(self, batch):
        created = self.default_created if batch == "default" else batch[6:16]
        return datetime.fromisoformat(created).strftime("%b %-d, %Y") if created else "Recordings"

    def trash_groups(self):
        trash = self.root / ".trash"
        if not trash.is_dir() or trash.is_symlink():
            return []
        singles = []
        groups = []
        for folder in sorted(trash.iterdir(), reverse=True):
            item = TRASH_ITEM.fullmatch(folder.name)
            if not item or folder.is_symlink() or not folder.is_dir():
                continue
            if item["take"]:
                singles.append({"id": folder.name, "name": self.label(folder) or item["take"],
                                "revision": self.revision(folder)})
            else:
                takes = [{"id": take.name, "name": self.label(take), "revision": self.revision(take)}
                         for take in self.takes(item["batch"], folder)]
                if not takes:
                    continue
                groups.append({"id": "deleted-" + folder.name, "name": self.label(folder),
                               "created": self.batch_date(item["batch"]), "takes": takes})
        if singles:
            groups.insert(0, {"id": "deleted", "name": "Deleted tracks", "takes": singles})
        return groups

    def media_folder(self, batch, take):
        if batch in self.batches() and TAKE.fullmatch(take):
            return self.root / batch / take
        trash = self.root / ".trash"
        if trash.is_symlink():
            return None
        if batch == "deleted":
            item = TRASH_ITEM.fullmatch(take)
            if item and item["take"]:
                return trash / take
        elif batch.startswith("deleted-") and TAKE.fullmatch(take):
            key = batch.removeprefix("deleted-")
            item = TRASH_ITEM.fullmatch(key)
            if item and not item["take"] and not (trash / key).is_symlink():
                return trash / key / take
        return None

    def restore(self, key):
        if self.recording:
            raise ValueError("Finish recording before restoring items.")
        item = TRASH_ITEM.fullmatch(key) if isinstance(key, str) else None
        trash = self.root / ".trash"
        if not item or trash.is_symlink():
            raise ValueError("Invalid trash item.")
        source = trash / key
        if not source.is_dir() or source.is_symlink():
            raise ValueError("This item is no longer in the trash.")
        batch = item["batch"]
        if item["take"]:
            target = self.root / (batch if batch in self.batches() else self.active) / item["take"]
        else:
            target = self.root / batch
        if target.exists() or target.is_symlink():
            raise ValueError("A recording or batch with that ID already exists.")
        source.rename(target)
        self.active = self.batches()[0]

    def state(self):
        with self.lock:
            batches = []
            for batch in self.batches():
                takes = [{"id": take.name, "name": self.label(take), "revision": self.revision(take)}
                         for take in self.takes(batch)]
                batches.append({"id": batch, "name": self.label(self.root / batch),
                                "created": self.batch_date(batch), "takes": takes})
            return {
                "active": self.active, "batches": batches, "error": self.error,
                "unpublished": unpublished(batches, self.published),
                "trash": self.trash_groups(), "ready": self.ready,
                "status": "saving" if self.stopping else "recording" if self.recording else "idle",
            }

    def action(self, action):
        with self.lock:
            if action == "stop":
                if self.recording and not self.stopping:
                    self.stopping = True
                return
            if self.recording:
                raise ValueError("Stop the current take first.")
            if self.publishing:
                raise ValueError("Wait for the current publish to finish.")
            self.error = None
            if action == "batch":
                self.active = self.new_batch()
                return

    def monitor_piano(self):
        while True:
            listen(self)
            with self.lock:
                if not self.clients:
                    self.listener = None
                    return

    def connect_editor(self):
        with self.lock:
            self.clients += 1
            if not self.listener or not self.listener.is_alive():
                self.listener = Thread(target=self.monitor_piano, daemon=True)
                self.listener.start()

    def disconnect_editor(self):
        with self.lock:
            self.clients -= 1
            if not self.clients and self.recording:
                self.stopping = True

    def move(self, batch, take, destination, before):
        order = self.order.copy()
        source = None
        if take is None:
            if self.recording:
                raise ValueError("Finish recording before reordering batches.")
            key, item, names = "batches", batch, self.batches()
        else:
            if destination not in self.batches():
                raise ValueError("The destination batch no longer exists.")
            key, item = destination, take
            names = [path.name for path in self.takes(destination)]
            if batch != destination:
                source = self.root / batch / take
                target = self.root / destination / take
                if target.exists():
                    raise ValueError("A take with that timestamp already exists in the destination.")
                order[batch] = [path.name for path in self.takes(batch) if path != source]
        if item in names:
            if before == item:
                return
            names.remove(item)
        if before is not None and before not in names:
            raise ValueError("The list changed. Try moving the item again.")
        names.insert(names.index(before) if before is not None else len(names), item)
        order[key] = names
        temporary = self.order_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(order))
        if source:
            source.rename(target)
        try:
            temporary.replace(self.order_file)
        except OSError:
            if source:
                target.rename(source)
            raise
        self.order = order
        self.active = self.batches()[0]

    def edit(self, action, data):
        batch, take = data.get("batch"), data.get("take")
        with self.lock:
            if self.publishing:
                raise ValueError("Wait for the current publish to finish.")
            if action == "restore":
                self.restore(data.get("id"))
                return
            if batch not in self.batches():
                raise ValueError("That batch no longer exists.")
            folder = self.root / batch
            if take is not None:
                if not isinstance(take, str) or not TAKE.fullmatch(take):
                    raise ValueError("That take no longer exists.")
                folder /= take
                if folder not in self.takes(batch):
                    raise ValueError("That take no longer exists.")
            if action == "move":
                self.move(batch, take, data.get("destination"), data.get("before"))
                return
            if action == "crop":
                if not take or self.revision(folder) != data.get("revision"):
                    raise ValueError("This take changed. Open it again to crop.")
                crop_take(folder, self.take_file(folder, "wav"), self.take_file(folder, "midi"),
                          data.get("start"), data.get("end"))
                return
            if action == "rename":
                name = data.get("name")
                if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
                    raise ValueError("Enter a name between 1 and 100 characters.")
                if any(ord(char) < 32 or ord(char) == 127 for char in name.strip()):
                    raise ValueError("Enter a name without control characters.")
                self.set_label(folder, name.strip())
                return
            if take is None and batch == self.active and self.recording:
                raise ValueError("Stop recording before deleting the current batch.")
            trash = self.root / ".trash"
            trash.mkdir(exist_ok=True)
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
            destination = trash / f"{stamp}-{batch}" if take is None else trash / f"{stamp}-{batch}-{take}"
            folder.rename(destination)
            if take is None and batch == self.active:
                remaining = self.batches()
                self.active = remaining[0] if remaining else self.new_batch()

    def publish(self):
        with self.lock:
            if self.recording or self.publishing:
                raise ValueError("The studio is busy. Try publishing again once it’s idle.")
            self.publishing = True
        try:
            batches = publish(self)
            with self.lock:
                temporary = self.published_file.with_suffix(".tmp")
                temporary.write_text(json.dumps(batches))
                temporary.replace(self.published_file)
                self.published = batches
        finally:
            with self.lock:
                self.publishing = False

    def archive(self, batch, output, *, included=None):
        with ExitStack() as files:
            with self.lock:
                if batch not in self.batches():
                    raise ValueError("That batch no longer exists.")
                name = portable_name(self.label(self.root / batch), self.batch_date(batch))
                entries = []
                used_names = set()
                takes = self.takes(batch)
                if included is not None:
                    takes = [take for take in takes if take.name in included]
                    if len(takes) != len(included):
                        raise ValueError("The batch changed during publishing. Please publish again.")
                for take in takes:
                    base = portable_name(self.label(take), take.name)
                    filename = base
                    counter = 2
                    while filename.casefold() in used_names:
                        filename = f"{base} ({counter})"
                        counter += 1
                    used_names.add(filename.casefold())
                    for ext in ("midi", "wav"):
                        file = files.enter_context(self.take_file(take, ext).open("rb"))
                        entries.append((f"{filename}.{ext}", file))
            with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=3) as archive:
                for filename, file in entries:
                    with archive.open(filename, "w", force_zip64=True) as member:
                        shutil.copyfileobj(file, member)
        return name + ".zip"

    def meter(self):
        with self.lock:
            path = self.recording
            if not path or self.stopping:
                return {"peaks": [], "seconds": 0}
        try:
            return live_waveform(path)
        except (OSError, EOFError, struct.error):
            return {"peaks": [], "seconds": 0}


def portable_name(name, fallback):
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "").strip(" .")
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", safe):
        safe = "_" + safe
    return safe or fallback


@lru_cache(maxsize=128)
def waveform(path, revision):
    with wave.open(str(path)) as audio:
        frames = audio.getnframes()
        width = audio.getsampwidth()
        bars = []
        for index in range(WAVE_BARS):
            start = frames * index // WAVE_BARS
            end = frames * (index + 1) // WAVE_BARS
            step = max(1, (end - start) // 4)
            peak = 0
            for offset in range(start, end, step):
                audio.setpos(offset)
                raw = audio.readframes(min(192, end - offset))
                if width == 1:
                    samples = (byte - 128 for byte in raw)
                elif width == 3:
                    samples = (int.from_bytes(raw[i:i + 3], "little", signed=True)
                               for i in range(0, len(raw), 3))
                else:
                    samples = array("h" if width == 2 else "i", raw)
                    if sys.byteorder != "little":
                        samples.byteswap()
                peak = max(peak, max(map(abs, samples), default=0))
            bars.append(peak)
        scale = max(max(bars), 1)
        return {"duration": frames / audio.getframerate(),
                "peaks": [round((peak / scale) ** 0.6, 3) for peak in bars]}


def live_waveform(path):
    rate, channels, width = 44100, 2, 4
    frame_bytes = channels * width
    bucket = rate // 135
    with path.open("rb") as audio:
        if audio.read(12)[0:4] != b"RIFF":
            return {"peaks": [], "seconds": 0}
        # The data chunk length is finalized when PipeWire closes the file.
        for _ in range(16):
            tag, size = struct.unpack("<4sI", audio.read(8))
            if tag == b"data":
                first = audio.tell()
                break
            audio.seek(size + size % 2, 1)
        else:
            return {"peaks": [], "seconds": 0}
        frames = (audio.seek(0, 2) - first) // frame_bytes
        complete = frames // bucket
        start = max(0, complete - WAVE_BARS)
        audio.seek(first + start * bucket * frame_bytes)
        peaks = [0] * (WAVE_BARS - (complete - start))
        for _ in range(start, complete):
            samples = array("i", audio.read(bucket * frame_bytes))
            if sys.byteorder != "little":
                samples.byteswap()
            level = max(map(abs, samples), default=0) / (1 << 31)
            peaks.append(round(min(1, (level * 2) ** 0.55), 3))
    return {"peaks": peaks, "seconds": frames / rate}


class Handler(BaseHTTPRequestHandler):
    def end_headers(self):
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def owner(self):
        secret = getattr(self.server, "secret", None)
        if not secret:
            return True
        cookie = SimpleCookie(self.headers.get("Cookie", "")).get("liam_studio")
        return cookie is not None and secrets.compare_digest(cookie.value.encode(), secret.encode())

    def same_host(self):
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def json_response(self, data, code=200, cookie=None):
        payload = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        if cookie:
            self.send_header("Set-Cookie", f"liam_studio={cookie}; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        if not self.same_host() or self.headers.get("Origin") != f"http://{self.headers.get('Host')}":
            self.send_error(403)
            return
        action = self.path.removeprefix("/api/")
        if action == "pair" and getattr(self.server, "secret", None):
            secret = self.server.secret
            if (self.headers.get("Content-Length") == str(len(secret))
                    and secrets.compare_digest(self.rfile.read(len(secret)), secret.encode())):
                self.json_response({"paired": True}, cookie=secret)
            else:
                self.json_response({"error": "Invalid pairing link."}, 403)
            return
        if not self.owner():
            self.json_response({"error": "Open the studio from your paired browser."}, 403)
            return
        if action == "listen":
            self.listen_to_piano()
            return
        if action == "publish":
            try:
                self.server.studio.publish()
                self.json_response({**self.server.studio.state(), "published": True})
            except ValueError as exc:
                self.json_response({"error": str(exc)}, 409)
            except (OSError, subprocess.SubprocessError):
                self.json_response({"error": "Publish failed. Check GitHub CLI access and the network."}, 502)
            return
        edits = {"rename", "delete", "move", "crop", "restore"}
        if self.path != f"/api/{action}" or action not in {"stop", "batch"} | edits:
            self.send_error(404)
            return
        try:
            if action in edits:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 4096:
                    raise ValueError("Invalid edit request.")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("Invalid edit request.")
                self.server.studio.edit(action, data)
            else:
                self.server.studio.action(action)
        except (OSError, ValueError) as exc:
            self.json_response({"error": str(exc)}, 409)
            return
        self.json_response(self.server.studio.state())

    def listen_to_piano(self):
        # Only a paired, same-origin editor can hold the hardware open.
        if (not getattr(self.server, "secret", None)
                or self.headers.get("Origin") != f"http://{self.headers.get('Host')}"
                or self.headers.get("Accept") != "text/event-stream"):
            self.send_error(403)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        studio = self.server.studio
        studio.connect_editor()
        try:
            previous = None
            heartbeat = 0
            while True:
                state = (studio.ready, studio.recording, studio.stopping)
                now = time.monotonic()
                if state != previous or now >= heartbeat:
                    self.wfile.write(b"data: refresh\n\n" if state != previous else b": ready\n\n")
                    previous = state
                    heartbeat = now + 5
                if select.select([self.connection], [], [], .07)[0]:
                    break
        except OSError:
            pass
        finally:
            studio.disconnect_editor()

    def do_GET(self):
        if not self.same_host():
            self.send_error(403)
            return
        path = urlsplit(self.path).path
        if path not in ("/", "/favicon.ico") and not self.owner():
            self.json_response({"error": "This browser is not paired."}, 403)
            return
        if path == "/api/state":
            self.json_response(self.server.studio.state())
        elif path == "/api/meter":
            self.json_response(self.server.studio.meter())
        elif path == "/":
            self.send_file(HERE / "studio.html", "text/html; charset=utf-8")
        elif path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        elif path.startswith("/batch/") and path.endswith("/download.zip"):
            self.send_archive(path.removeprefix("/batch/").removesuffix("/download.zip"))
        else:
            parts = path.strip("/").split("/")
            if len(parts) != 4 or parts[0] != "take":
                self.send_error(404)
                return
            _, batch, take, name = parts
            types = {"wav": "audio/wav", "mid": "audio/midi", "midi": "audio/midi"}
            ext = name.removeprefix("performance.")
            folder = self.server.studio.media_folder(batch, take)
            if (folder is None or folder.is_symlink()
                    or (name != "waveform.json" and (ext not in types or name != f"performance.{ext}"))):
                self.send_error(404)
                return
            extension = "wav" if name == "waveform.json" else "midi" if ext == "mid" else ext
            file = self.server.studio.take_file(folder, extension)
            if folder.is_symlink() or file is None:
                self.send_error(404)
                return
            if name == "waveform.json":
                try:
                    self.json_response(waveform(file, file.stat().st_mtime_ns))
                except (OSError, EOFError, wave.Error):
                    self.send_error(422)
            else:
                self.send_file(file, types[ext])

    def send_archive(self, batch):
        with SpooledTemporaryFile(max_size=8 * 1024 * 1024) as output:
            try:
                name = self.server.studio.archive(batch, output)
            except (OSError, ValueError):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name)}")
            self.send_header("Content-Length", str(output.tell()))
            self.end_headers()
            output.seek(0)
            try:
                shutil.copyfileobj(output, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def send_file(self, path, content_type):
        try:
            file = path.open("rb")
        except OSError:
            self.send_error(404)
            return
        with file:
            size = path.stat().st_size
            start, end = 0, size - 1
            requested = self.headers.get("Range")
            if requested:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", requested)
                if match:
                    first, last = match.groups()
                    if first:
                        start = int(first)
                        end = min(end, int(last)) if last else end
                    elif last:
                        start = max(0, size - int(last))
                    if start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.end_headers()
                        return
                else:
                    requested = None
            self.send_response(206 if requested else 200)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            if requested:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            try:
                if not requested:
                    shutil.copyfileobj(file, self.wfile)
                    return
                file.seek(start)
                remaining = end - start + 1
                while remaining:
                    chunk = file.read(min(remaining, 65536))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def log_message(self, format, *args):
        if args[1] not in ("200", "206"):
            super().log_message(format, *args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--output-dir", type=Path, default=HERE / "takes")
    parser.add_argument("--socket-activated", action="store_true")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler,
                             bind_and_activate=not args.socket_activated) as server:
        if args.socket_activated:
            if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
                parser.error("Expected a single systemd listener")
            server.socket.close()
            server.socket = socket.socket(fileno=3)
            server.server_name, server.server_port = server.socket.getsockname()
            server.secret = (Path.home() / ".local/state/liam-studio/owner").read_text().strip()
            server.daemon_threads = False
        server.studio = Studio(args.output_dir)
        print(f"Liam Studio is running at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            if args.socket_activated:
                server.timeout = 60
                while True:
                    start = time.monotonic()
                    server.handle_request()
                    if time.monotonic() - start >= 60 and not server.studio.clients and not server.studio.recording and not server.studio.publishing:
                        break
            else:
                server.serve_forever()
        except KeyboardInterrupt:
            server.studio.action("stop")
            if server.studio.listener:
                server.studio.listener.join(timeout=1)


if __name__ == "__main__":
    main()
