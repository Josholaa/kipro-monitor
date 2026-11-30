# Ki Pro Monitor

One status page for every AJA Ki Pro on the show network: recording state, timecode, media left, and alarms.
It is watch-only. It reads status from the decks and never sends them a command.

## Use it

Download the app for your computer from the latest release, unzip it, and double-click it.

- **Mac:** `Ki Pro Monitor.app`
- **Windows:** `KiProMonitor.exe`

A small window shows the address to open on phones and tablets on the same network. Tap **Decks** on the page and
list each Ki Pro as `name, IP address`. Only one computer runs the app; everyone else just uses a browser.

On each Ki Pro: a static IP on the same subnet, and User Authentication disabled.

## Build

Every push to `main` builds and self-tests the Mac and Windows apps, then publishes them as the release for the
version number set in `kipro_monitor.py`. `python3 kipro_monitor.py` still runs it as a plain script.

## Test

`bash tests/run_all.sh` runs the monitor against simulated decks. It takes about eight minutes and does not touch your settings.
