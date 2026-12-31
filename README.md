# Liam Studio

[Public library](https://liammaclean216.github.io/liam-studio/) · [Local editor](http://127.0.0.1:8765/)

Liam Studio records stereo USB audio and MIDI from a Yamaha P-525 on Linux. The public library plays published takes and offers MIDI, WAV and ZIP downloads. Editing and recording require a paired browser on the piano computer.

## Record and edit

Open the local editor, or choose **Open studio** from the public page in a paired browser. Wait for **Listening for piano** and start playing. The first note starts a take in the top batch. Stop using the button, play the two outermost keys together, or wait for 30 seconds of silence. Closing the last editor tab also finishes the take and releases the piano.

- **Space** toggles playback. **R** restarts from zero.
- The piano roll follows the playing track. Pause to inspect the keys, then seek along the waveform to see the notes at another point.
- Drag across a waveform to play a loop. Drag the edges to adjust it. Click outside the loop to clear it and seek.
- Download the selected range, or use **Crop selection** to trim both files after confirmation.
- Click a name to edit it. Drag batches and tracks to reorder them. Deleted recordings can be played and restored in **Trash**.

## Publish

Amber dots indicate changes since the last successful GitHub push. The dot on **Publish** includes pending deletions. **Publish** replaces the public library with the current contents of Recordings. Check those contents before publishing, especially on a fresh installation. Pages can take a little longer to deploy after a push. Reload an open public tab after deployment.

The player and batch ZIPs use the same list of tracks, captured when publishing starts. Trash and takes recorded during the upload stay local. To remove a previously published track from the live site, move it to Trash and publish again.

GitHub Pages serves `docs/` from `main`. Public files can remain in Git history after deletion. The local library in `takes/`, its Trash, previous crops, and the machine pairing key are excluded from the code backup. Keep a separate local copy of `takes/` when moving computers.

## Restore on the piano PC

The supplied systemd user units use the NixOS paths on the original computer. Install Python 3.11+, PipeWire with `pw-record`, Git, GitHub CLI and `xdg-open`. The account needs access to the raw USB MIDI device and Yamaha stereo input. The device IDs are in `capture.py` and the PipeWire source name is in `record_take.py`.

```sh
git clone https://github.com/LiamMaclean216/liam-studio.git ~/yamaha-midi
cd ~/yamaha-midi
mkdir -p ~/.config/systemd/user
cp systemd/liam-studio.service systemd/liam-studio.socket ~/.config/systemd/user/
systemctl --user daemon-reload
python -B pair.py
```

Check that `~/.nix-profile/bin/python` exists or adjust `ExecStart` in the installed unit. The helper creates a local owner key if needed, enables the loopback socket, and pairs the default browser. Only run it in a browser profile you trust. To publish, sign into GitHub CLI as `LiamMaclean216` on this PC. The recorder can run without GitHub credentials.

## Project layout

| Path | Purpose |
| --- | --- |
| `studio.html` | Shared editor and public player source |
| `studio.py` | Loopback HTTP server, library, Trash, downloads and owner checks |
| `listening.py`, `shortcut.py` | Automatic recording, audio buffer and two-key stop gesture |
| `capture.py`, `record_take.py`, `crop.py` | MIDI, WAV and trimming utilities |
| `publish.py` | Publication snapshot and comparison against the last push |
| `systemd/`, `pair.py` | On-demand local service and browser pairing |
| `docs/` | Deployed site and explicitly published recordings |
| `tests/` | Temporary-library tests that require no piano or network |

Run `python -B -m unittest discover -s tests -v` from the checkout. For a player-only update, copy `studio.html` to `docs/index.html` and commit both. The editor publishes through a temporary Git checkout, so use `git pull --ff-only` after a library publish to bring the local code checkout up to date before pushing code.
