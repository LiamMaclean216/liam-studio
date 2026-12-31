"""Exercise the editor with temporary takes and no hardware or GitHub access."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave
from zipfile import ZipFile

from crop import read_events
from listening import FRAME, RATE, Session
from publish import snapshot
from studio import Studio


class StudioTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "takes"
        self.studio = Studio(self.root)
        self.studio.clients = 1
        self.session = Session(self.studio)

    def note(self, t, key, velocity=64):
        self.session.midi(t, 144, bytes([key, velocity]))

    def sound(self, t, amplitude=0, seconds=.2):
        self.session.pcm(t, amplitude.to_bytes(4, "little") * (2 * round(RATE * seconds)))

    def take(self, key=60):
        self.sound(1)
        self.note(1, key)
        self.sound(1.2, 1_000_000)
        self.note(1.2, key, 0)
        self.studio.action("stop")
        self.session.tick(1.2)
        return self.studio.takes(self.studio.active)[0]

    def publish_locally(self):
        with patch("studio.publish", side_effect=lambda studio: studio.state()["batches"]):
            self.studio.publish()

    def test_recording_and_silence(self):
        self.sound(0)
        self.session.midi(.2, 176, bytes([64, 127]))
        self.assertFalse(self.studio.recording)
        self.note(1, 60)
        self.sound(1.2, 1_000_000)
        self.note(1.2, 60, 0)
        self.sound(1.4, 500_000)
        self.session.tick(31.3)
        self.assertTrue(self.studio.recording)
        self.session.pcm(31.4, bytes(30 * FRAME * RATE))
        self.session.tick(31.41)
        self.assertFalse(self.studio.recording)
        take, = self.studio.takes("default")
        with wave.open(str(take / "performance.wav")) as audio:
            self.assertAlmostEqual(audio.getnframes() / RATE, .95, places=2)
        events = read_events((take / "performance.midi").read_bytes())
        self.assertEqual([data[0] for _, _, data in events], [64, 60, 60])

    def test_shortcut_excluded(self):
        self.note(.1, 21)
        self.note(.2, 108)
        self.session.tick(.4)
        self.assertFalse(self.studio.recording)
        self.note(.5, 21, 0)
        self.note(.5, 108, 0)
        self.sound(1)
        self.note(1, 60)
        self.sound(1.2, 1_000_000)
        self.note(1.2, 60, 0)
        self.sound(1.4)
        self.note(1.4, 108)
        self.sound(1.46, 9_000_000, .06)
        self.note(1.46, 21)
        take, = self.studio.takes("default")
        events = read_events((take / "performance.midi").read_bytes())
        self.assertEqual([data[0] for _, _, data in events], [60, 60])
        with wave.open(str(take / "performance.wav")) as audio:
            self.assertNotIn((9_000_000).to_bytes(4, "little"), audio.readframes(audio.getnframes()))

    def test_public_snapshot_excludes_trash_and_status(self):
        self.studio.action("batch")
        self.studio.edit("delete", {"batch": self.studio.active})
        self.assertFalse(self.studio.trash_groups())
        old = self.take()
        self.studio.edit("delete", {"batch": "default", "take": old.name})
        self.take()
        site = self.root.parent / "output"
        snapshot(self.studio, site)
        library = (site / "library.json").read_text()
        self.assertNotIn(old.name, library)
        self.assertNotIn("trash", json.loads(library))
        self.assertNotIn("unpublished", json.loads(library))
        with ZipFile(site / "batch/default/download.zip") as archive:
            self.assertEqual(set(archive.namelist()), {"idea 1.wav", "idea 1.midi"})

    def test_unpublished_changes_survive_restart_and_failed_push(self):
        old = self.take()
        self.publish_locally()
        new = self.take(62)
        self.assertEqual(self.studio.state()["unpublished"]["batches"], {"default": [new.name]})
        with patch("studio.publish", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                self.studio.publish()
        self.studio = Studio(self.root)
        self.assertEqual(self.studio.state()["unpublished"]["batches"], {"default": [new.name]})
        self.publish_locally()
        self.assertFalse(self.studio.state()["unpublished"]["pending"])
        self.studio.edit("rename", {"batch": "default", "take": old.name, "name": "New name"})
        self.assertEqual(self.studio.state()["unpublished"]["batches"], {"default": [old.name]})
        self.studio.edit("delete", {"batch": "default", "take": old.name})
        self.assertTrue(self.studio.state()["unpublished"]["pending"])
        self.assertEqual(self.studio.state()["unpublished"]["batches"], {"default": []})

    def test_order_and_crop(self):
        first = self.take()
        second = self.take(62)
        self.publish_locally()
        self.studio.edit("move", {"batch": "default", "take": first.name,
                                  "destination": "default", "before": second.name})
        changed = self.studio.state()["unpublished"]["batches"]["default"]
        self.assertEqual(changed, [first.name, second.name])
        self.publish_locally()
        self.studio.edit("crop", {"batch": "default", "take": first.name,
                                  "start": .02, "end": .28, "revision": ""})
        self.assertEqual(self.studio.state()["unpublished"]["batches"], {"default": [first.name]})
