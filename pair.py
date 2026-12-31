"""Pair the default browser with the local Liam Studio service."""

import json
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.parse import quote


def main():
    state = Path.home() / ".local/state/liam-studio"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    owner = state / "owner"
    if not owner.exists():
        owner.touch(mode=0o600, exist_ok=False)
        owner.write_text(secrets.token_hex(24))
    key = owner.read_text().strip()
    if not key:
        raise SystemExit("The local owner file is empty. Check the studio setup.")

    project = Path(__file__).resolve().parent
    library = project / "takes"
    library.mkdir(mode=0o700, exist_ok=True)
    published = library / ".published.json"
    if not published.exists():
        catalogue = json.loads((project / "docs/library.json").read_text())
        published.write_text(json.dumps(catalogue["batches"]))

    subprocess.run(["systemctl", "--user", "enable", "--now", "liam-studio.socket"], check=True)
    # Keep the pairing secret out of the command line, logs and Git.
    with TemporaryDirectory(dir=state) as private:
        link = Path(private) / "pair.html"
        link.write_text('<meta name="referrer" content="no-referrer">'
                        '<script>location.replace("http://127.0.0.1:8765/#pair='
                        + quote(key, safe="") + '")</script>')
        subprocess.run(["xdg-open", link.as_uri()], check=True)
        time.sleep(10)


if __name__ == "__main__":
    main()
