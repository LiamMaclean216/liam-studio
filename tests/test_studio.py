"""Exercise the editor with temporary takes and no hardware or GitHub access."""

import json
from io import BytesIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave
from zipfile import ZipFile

from crop import read_events
from listening import FRAME, RATE, Session
from publish import ACCOUNT, snapshot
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

    def test_snapshot_zip_excludes_takes_added_during_publish(self):
        first = self.take()
        batches = self.studio.state()["batches"]
        later = self.take(62)
        site = self.root.parent / "output"
        snapshot(self.studio, site, batches)
        self.assertNotIn(later.name, (site / "library.json").read_text())
        self.assertFalse((site / "take/default" / later.name).exists())
        with ZipFile(site / "batch/default/download.zip") as archive:
            self.assertEqual(set(archive.namelist()), {"idea 1.wav", "idea 1.midi"})
            self.assertEqual(archive.read("idea 1.midi"), (first / "performance.midi").read_bytes())

    def test_republish_removes_deleted_tracks_batches_and_archives(self):
        # Exercise the production Git staging path against a disposable local remote.
        remote = self.root.parent / "remote.git"
        def git(*args):
            return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                   *args], cwd=self.root.parent, check=True, capture_output=True).stdout

        git("init", "-b", "main", "seed")
        git("-C", "seed", "commit", "--allow-empty", "-m", "Initial commit")
        git("clone", "--bare", "seed", str(remote))
        keep = self.take()
        discard = self.take(62)
        self.studio.action("batch")
        batch = self.studio.active
        self.take(67)
        with patch("publish.REMOTE", remote.as_uri()), patch(
                "publish.subprocess.check_output", side_effect=["test", ACCOUNT] * 2):
            self.studio.publish()
            self.studio.edit("delete", {"batch": "default", "take": discard.name})
            self.studio.edit("delete", {"batch": batch})
            self.studio.publish()

        tree = git("-C", str(remote), "ls-tree", "-r", "--name-only", "main").decode()
        self.assertIn(keep.name, tree)
        self.assertNotIn(discard.name, tree)
        self.assertNotIn(batch, tree)
        library = git("-C", str(remote), "show", "main:docs/library.json").decode()
        self.assertNotIn(discard.name, library)
        self.assertNotIn(batch, library)
        data = git("-C", str(remote), "show", "main:docs/batch/default/download.zip")
        with ZipFile(BytesIO(data)) as archive:
            self.assertEqual(set(archive.namelist()), {"idea 1.wav", "idea 1.midi"})
        self.assertEqual(len(self.studio.trash_groups()), 2)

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
