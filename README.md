# Ki Pro Monitor

One status page for every AJA Ki Pro on the show network: recording state, timecode, media left, format, audio
channels and input, and alarms.
It is watch-only. It reads status from the decks and never sends them a command.

## Use it

Download the app for your computer from the latest release, unzip it, and double-click it.

- **Mac:** `Ki Pro Monitor.app`
- **Windows:** `KiProMonitor.exe`

A small window shows the address to open on phones and tablets on the same network. Tap **Decks** on the page and
give each Ki Pro a name and its IP address, or let it search the network. Only one computer runs the app; everyone
else just uses a browser.

Each deck is a small faceplate: a red bar across the top while it records, timecode, one short line for format,
codec and audio, media left, and lamps for video, media, power and timecode. Click a deck for the full detail.
Click the tape with its name to rename it.

On each Ki Pro: a static IP on the same subnet, and User Authentication disabled.

## Show report

At the bottom of the page, **Show report** lists every record on every deck for a day: clip, start, stop, length and
timecode, plus every alert. Print it, save it as a PDF, or download it as a spreadsheet.

## Try it without decks

`python3 demo.py` opens the monitor watching six pretend decks, with buttons to make them roll, stop, lose video,
run low on space or stop answering. It uses its own throwaway settings.

## Save deck readings

Under **Decks**, press **Start saving**. The app keeps a file of everything the decks report, so it can be tested
later without them. It only reads. Each deck also gets one slow, complete read of all its settings, which waits
while that deck is recording. Press **Stop saving**, then download the file from the same place.

`python3 tests/replay_decks.py <file>` plays a saved file back as pretend decks.

## Build

Every push to `main` builds and self-tests the Mac and Windows apps, then publishes them as the release for the
version number set in `kipro_monitor.py`. `python3 kipro_monitor.py` still runs it as a plain script.

## Test

`bash tests/run_all.sh` runs the monitor against simulated decks. It takes about ten minutes and does not touch your settings.
