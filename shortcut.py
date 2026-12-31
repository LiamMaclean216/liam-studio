"""Listen for the piano's recording shortcut and relay MIDI to active takes."""

import http.client
import os
from pathlib import Path
import select
import socket
import time

from capture import midi_events, yamaha_port

EXTREMES = {21, 108}
WINDOW = .14


class Shortcut:
    def __init__(self):
        self.down = {}

    def update(self, t, status, payload):
        if status >> 4 not in (8, 9) or payload[0] not in EXTREMES:
            return None
        note = payload[0]
        if status >> 4 == 8 or not payload[1]:
            self.down.pop(note, None)
            return None
        self.down[note] = t
        first = min(self.down.values())
        if len(self.down) == 2 and t - first <= WINDOW:
            return first
        return None


def start_recording():
    key = (Path.home() / ".local/state/liam-studio/owner").read_text().strip()
    connection = http.client.HTTPConnection("127.0.0.1", 8765, timeout=5)
    try:
        connection.request("POST", "/api/start", headers={
            "Cookie": f"liam_studio={key}", "Origin": "http://127.0.0.1:8765",
            "X-Piano-Shortcut": "1",
        })
        response = connection.getresponse()
        response.read()
        if response.status != 200:
            print(f"Recording request returned HTTP {response.status}", flush=True)
    finally:
        connection.close()


def listen(server, fd):
    client = None
    shortcut = Shortcut()
    pending = False

    def chunks():
        nonlocal client, pending, shortcut
        while True:
            inputs = [server, fd]
            if client:
                inputs.append(client)
            ready, _, _ = select.select(inputs, [], [])
            if client and client in ready:
                client.close()
                client = None
                shortcut = Shortcut()
            if server in ready:
                peer, _ = server.accept()
                if client:
                    peer.close()
                else:
                    client = peer
                    pending = False
                    shortcut = Shortcut()
            if fd in ready:
                raw = os.read(fd, 4096)
                if not raw:
                    raise OSError("Piano disconnected.")
                if client:
                    try:
                        client.sendall(raw)
                    except ConnectionError:
                        client.close()
                        client = None
                else:
                    yield time.monotonic(), raw

    try:
        for t, status, payload in midi_events(chunks()):
            if shortcut.update(t, status, payload) is not None:
                pending = True
            if pending and not shortcut.down:
                pending = False
                start_recording()
    finally:
        if client:
            client.close()


def main():
    path = Path(os.environ["LIAM_MIDI_SOCKET"])
    path.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        server.listen(1)
        while True:
            try:
                fd = os.open(yamaha_port(), os.O_RDONLY | os.O_NONBLOCK)
                try:
                    listen(server, fd)
                finally:
                    os.close(fd)
            except OSError:
                time.sleep(2)


if __name__ == "__main__":
    main()
