"""Build a read-only snapshot of the visible takes and publish it to GitHub Pages."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ACCOUNT = "LiamMaclean216"
REMOTE = f"https://github.com/{ACCOUNT}/liam-studio.git"
CHUNK = 90 * 1024 * 1024


def reordered(current, previous):
    """Compare only shared IDs so adding a new first take doesn't flag the rest."""
    old = [key for key in previous if key in current]
    new = [key for key in current if key in previous]
    return {key for key, prior in zip(new, old) if key != prior}


def unpublished(batches, published):
    previous = {batch["id"]: batch for batch in published}
    current = {batch["id"]: batch for batch in batches}
    moved = reordered(current, previous)
    changed = {}
    for key, batch in current.items():
        prior = previous.get(key, {})
        before = {take["id"]: take for take in prior.get("takes", [])}
        now = {take["id"]: take for take in batch["takes"]}
        moved_takes = reordered(now, before)
        takes = [tid for tid, take in now.items() if tid in moved_takes or take != before.get(tid)]
        if (takes or before.keys() != now.keys() or key in moved
                or any(batch[field] != prior.get(field) for field in ("id", "name", "created"))):
            changed[key] = takes
    return {"batches": changed, "pending": bool(changed or previous.keys() != current.keys())}


def snapshot(studio, site, batches=None):
    from studio import waveform

    site.mkdir()
    # Publishing takes must not also release an in-progress local player.
    shutil.copyfile(Path(__file__).with_name("docs") / "index.html", site / "index.html")
    (site / ".nojekyll").touch()
    catalogue = {"batches": [], "active": None}
    if studio:
        catalogue["batches"] = studio.state()["batches"] if batches is None else batches
        for batch in catalogue["batches"]:
            folder = site / "take" / batch["id"]
            for take in batch["takes"]:
                original = studio.root / batch["id"] / take["id"]
                target = folder / take["id"]
                target.mkdir(parents=True)
                for ext in ("midi", "wav"):
                    source = studio.take_file(original, ext)
                    shutil.copyfile(source, target / f"performance.{ext}")
                audio = target / "performance.wav"
                peaks = waveform(audio, audio.stat().st_mtime_ns)
                (target / "waveform.json").write_text(json.dumps(peaks))
            archive = site / "batch" / batch["id"] / "download.zip"
            archive.parent.mkdir(parents=True)
            with archive.open("wb") as output:
                batch["download"] = studio.archive(
                    batch["id"], output, included={take["id"] for take in batch["takes"]})
    catalogue["parts"] = {}
    total = 0
    for path in list(site.rglob("*")):
        if not path.is_file():
            continue
        size = path.stat().st_size
        total += size
        if total > 990_000_000:
            raise ValueError("The library exceeds GitHub Pages storage capacity.")
        if size > CHUNK:
            count = 0
            with path.open("rb") as source:
                while chunk := source.read(CHUNK):
                    path.with_name(f"{path.name}.{count}").write_bytes(chunk)
                    count += 1
            catalogue["parts"][path.relative_to(site).as_posix()] = count
            path.unlink()
    (site / "library.json").write_text(json.dumps(catalogue))
    return catalogue["batches"]


def publish(studio):
    # Capture Recordings before contacting GitHub. Trash and later takes stay local.
    batches = studio.state()["batches"] if studio is not None else None
    with tempfile.TemporaryDirectory(prefix="liam-publish-") as work:
        env = os.environ.copy()
        env.update(GH_TOKEN=subprocess.check_output(
            ["gh", "auth", "token", "--hostname", "github.com", "--user", ACCOUNT],
            text=True, stderr=subprocess.DEVNULL, timeout=15).strip(), GIT_TERMINAL_PROMPT="0")
        owner = subprocess.check_output(["gh", "api", "user", "--jq", ".login"],
                                        env=env, text=True, timeout=20).strip()
        if owner.lower() != ACCOUNT.lower():
            raise ValueError("Sign in to GitHub CLI as LiamMaclean216 to publish.")

        def git(*args):
            return subprocess.run(
                ["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
                 "-c", "user.name=" + ACCOUNT, "-c", f"user.email={ACCOUNT}@users.noreply.github.com", *args],
                cwd=work, env=env, capture_output=True, check=True, timeout=240,
            ).stdout.strip()

        git("init", "-q", "-b", "main")
        git("remote", "add", "origin", REMOTE)
        git("fetch", "--depth=1", "--filter=blob:none", "origin", "main")
        git("reset", "--mixed", "FETCH_HEAD")
        docs = Path(work) / "docs"
        if studio is None:
            # A player update must leave the published library untouched.
            docs.mkdir()
            shutil.copyfile(Path(__file__).with_name("studio.html"), docs / "index.html")
            git("add", "-f", "--", "docs/index.html")
            message = "Update Liam Studio player and mobile layout"
        else:
            snapshot(studio, docs, batches)
            git("add", "-f", "-A", "--", "docs")
            message = "Publish Liam Studio library"
        if git("diff", "--cached", "--name-only"):
            git("commit", "-q", "-m", message)
            git("push", "origin", "HEAD:main")
        if studio is not None:
            # Record exactly what was sent, even if a new take arrived during the push.
            return batches


if __name__ == "__main__":
    # Audio is published only from the local editor.
    publish(None)
