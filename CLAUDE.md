# Ki Pro Monitor

One status page for every AJA Ki Pro on a live-event show network. The owner is a video engineer who runs
records on shows; this is used during real shows with a dozen or more decks.

## The rule that does not bend

**Watch-only. Never send a command to a deck.** No record, stop, format, or settings changes, and do not
suggest adding them. Recording is a manual step the owner does himself on purpose. The only requests the
monitor makes to a deck are reads: `GET /config?action=get&paramid=…`, `GET /descriptors`, and the
`connect` / `wait_for_config_events` event stream.

## Layout

- `kipro_monitor.py` is the whole program: polling, the HTTP API, and the page (the `PAGE` string).
  Python 3.8+, standard library only. Keep it that way; people run it with nothing installed.
- `kipro.spec` packages it with PyInstaller. `.github/workflows/build.yml` builds and self-tests Mac
  (Apple chip and Intel) and Windows apps on every push to `main`, then publishes them as the release for
  the number in `VERSION`.
- **Mac signing:** the build signs the Mac apps with the owner's Developer ID certificate and has Apple check
  them (notarization), using five repository secrets (`MAC_CERT_P12`, `MAC_CERT_PASSWORD`, `APPLE_ID`,
  `APPLE_TEAM_ID`, `APPLE_APP_PASSWORD`). Without the secrets the build still works, unsigned. The certificate
  and its key are kept on the owner's Mac in `~/.kipro-signing` and expire on 30 December 2027. To try a build
  change without publishing, push a branch and run `gh workflow run build.yml --ref <branch>`. The Windows app
  is not signed.
- **Bump `VERSION` for every change a user would notice.** Pushing without a bump replaces the files on
  the existing release.
- `tests/` holds simulated decks and the checks that run against them.
- `python3 demo.py` runs the real monitor against six pretend decks, with buttons that make them roll, stop,
  lose video and so on. The owner has no Ki Pro at home, so show him each new feature working there.
- **Show report** (`/report`, `build_report`): record starts and stops and every event are kept in a history
  file next to the settings, and turned into a per-day report with a spreadsheet download.
- **Audio settings** (`kind: "audio"`): whatever a deck's own list calls audio is shown in the tile detail
  view. Shown only. Nothing about audio may alert until a readings file from a real deck shows what it means.
- **Saving deck readings** (`Recorder`, under Decks on the page): writes what the decks answer to a
  `kipro-readings-….jsonl` file, one line of JSON per reading, only when a reading changes. It also makes one
  slow, complete read of every parameter a deck lists, and holds that off while the deck is recording.
  `python3 tests/replay_decks.py <file>` plays a file back as pretend decks. This is how real deck behaviour
  gets home from a show site, so ask the owner for a file whenever he has had decks in front of him.

## How it works

- One `Deck` thread per deck polls every two seconds: `poll` reads, `track` notes changes (record
  start/stop, timecode, drive space), `build_snapshot` turns readings into a tile and its alerts.
- `supervise` runs once a second for things that span decks: auto-arm (`auto_step`) and the mismatch
  comparison (`compare_step`).
- `Handler` serves the page and a small JSON API. Settings live in a JSON file next to the script, or in
  the user's profile for the packaged app.
- Alert levels: `crit` is red, flashes and beeps until acknowledged; `warn` is amber and silent.
- Four looks, chosen by `data-look` on `<html>`. The page must work on a phone and with no internet.

## What the decks really do

Learned on real hardware. Do not re-guess these.

- A read returns `{"paramid", "name", "value", "value_name"}`. `/descriptors` on a deck lists every
  parameter it has, with enum values and defaults. Read it before trusting a parameter name.
- **Alarms** (`eParamID_…_Alarm`) are base64 protobuf. Field 1 is non-zero while raised; the deck's own
  wording is in field 3. They latch until cleared on the deck. See `decode_alarm`.
- **Ultra, loss of video:** `eParamID_DetectInputFormat` does not change on a brief loss. The
  `Input_Format_Changed` alarm is what catches it.
- **Ultra, media:** free space is only a percentage (`eParamID_CurrentMediaAvailable`). There is no drive
  size, so time left can only come from watching it fall.
- **Ultra, Encode Type:** there are many copies. `eParamID_EncodeType` is the live one in single-channel
  mode. In multi-channel mode it is ignored and can sit at its factory default (ProRes 444); the live ones
  are `eParamID_EncodeType_MultiChnl_Ch1`–`4`. The `High_FR` / `Low_FR` copies can hold stale defaults.
  Getting this wrong once put false warnings on five decks during a show.
- **GO, idle:** it rests in Data-LAN with its USB drives mounted read-only. That is normal, not a fault.
- **GO, media:** `eParamID_CurrentMediaAvailable` reads zero. Use `eParamID_Media_Slot_N_State`,
  `…_Remaining_Percent` and `…_Remaining_Capacity` (kilobytes) per USB port.
- **GO, video:** per channel, `eParamID_Channel_N_InputFormat`, skipping channels where
  `eParamID_ChNEnable` is off.

Not yet seen on real decks, so treat as unproven: the show report's clip names and timecode, every audio
setting, saving deck readings (how long a complete read takes on a
real deck, and how busy the event stream is), the unformatted-media and other media alarms, the GO's
per-channel and per-port alarms, the stuck-timecode check, the network search, and the time-left and
space-for-the-show estimates.

## Testing

`bash tests/run_all.sh` starts simulated decks, runs the monitor against them with a throwaway settings
file, and checks the behaviour. It takes about ten minutes. On a Mac the show round needs extra
loopback addresses first; the script says how if they are missing. Run it before pushing.

The simulators only prove the logic. Whether a reading is the right one can only be checked against real
decks, which are reachable only from a session running on a computer on the show network. When a change
depends on a deck value nobody has confirmed:

- say plainly that it is unconfirmed,
- never let an unconfirmed reading raise a warning,
- show where each value comes from (the tile detail view lists every setting read).

## Working with the owner

- Plain language. He is an expert in live video, not in code. No jargon in the app or in replies.
- Do exactly what was asked, and check the result does it before saying so.
- Say what was tested and how, and what was not.
- App text: sentence case, plain verbs, name the deck and the problem.
