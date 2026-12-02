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
- **Demo mode** (v22, `demo_start`, `DemoDeck`): for someone with no Ki Pro. A quiet line at the bottom of the
  Decks window (and on the empty first screen) starts six pretend decks inside the program, with a striped
  demo bar and buttons to roll them and make things go wrong. The real deck list is set aside in memory, the
  settings file is not written, and events and marks go to a throwaway history file, so a pretend show never
  reaches a real report. It will not start while a real deck is recording or readings are being saved. The
  owner asked that it stay out of the way during a show. `demo.py` is the older stand-alone version of the
  same idea and still drives the tests' pretend decks.
- **Show report** (`/report`, `build_report`): record starts and stops and every event are kept in a history
  file next to the settings, and turned into a per-day report with a spreadsheet download.
- **Marks and the show log** (v21, `add_mark`, `build_log`, `/log`): buttons under the top bar (In, Out,
  Mark, kept general on the owner's word because not every mark is a speaker; the wording is set on the log page) note the timecode of every deck at that moment in the
  history file, with a note that can be typed after. The show timecode is the first deck in the list whose
  timecode comes from outside it (LTC). `/log` is one list per day for the editor: marks only (the owner did not want
  record starts and stops in it), with print, PDF and a spreadsheet. The monitor page shows the newest four
  marks so it never grows; the log keeps them all. The sheet carries no small print or caveats: the owner
  had the disclaimer removed because the sheet goes to other people. Say the limits to him, not on the sheet.
  The same goes for the show report and any other page: on 2 Dec 2026 he asked for all disclaimers to go
  ("no warnings to freak people out"). Do not add caveat text to the app. Keep telling him the limits in replies. A mark is only a note on the monitor computer. Nothing goes to
  a deck. A colleague asked for this to hand speaker entrance and exit times to playback. **Not confirmed on
  real decks:** how close a mark's timecode is to the recording.
- **Audio** (`kind: "audio"`, `audio_line`): the tile shows channel count and audio input, such as
  "Audio 16 ch, SDI/Fiber". Every audio setting a deck lists is in the tile detail view. Shown only. Nothing
  about audio may alert.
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
- Two looks, chosen by `data-look` on `<html>`: Rack (the default, designed with the owner on 1 Dec 2026)
  and Table. The page must work on a phone and with no internet.
- Rack look: a tally bar across the top of each tile is red only while recording, the timecode sits in an
  amber window, the name is board tape, and lamps (`lamps_for`: video, audio, media, power, timecode, other)
  show each part of the deck. Green means there is a reading that says that part is fine, amber or red means
  an alert belongs to it, dark means the monitor cannot tell. A real problem also turns the whole faceplate red.
  The audio lamp only knows about audio settings: no Ki Pro model seen so far reports audio level or presence.
- The IP on a tile opens the deck's own web page in a new tab. That page can control the deck. The monitor
  itself still only reads.
  The owner rejected flat, stock-looking tiles: keep it looking like real gear and a little handmade (torn
  marker tape per deck from `tape()`, seven segment timecode from `segs()`, round LED lamps, screws on the
  rack ears and panels, a printed paper log, pop ups as panels). The Rec and Idle tab on a deck is a small
  tab in the top left corner with no screws, by the owner's choice; its size is set by hand because Safari
  and Chrome otherwise draw it differently.
- Tiles stay short on words, by the owner's choice: one short line for format, codec and audio (`spec`, the
  part that differs from most decks is amber), a warning as a few words (`short_alert`), no clip name. The
  full wording is in the view opened by choosing a tile, where long lists are folded away.
- Clear button (v20): a tile with an alarm the deck is still holding (alarms latch on the deck) has a Clear
  button. It only hides that alarm on the monitor (`/api/deck` with `dismiss`), the tile then says
  "1 cleared here", and it comes back if the deck raises it again. Nothing is sent to the deck. The owner
  asked for this because the monitor showed a held alarm the deck's own screen did not.
- Timecode on the tiles (v20) comes from the event stream (`live_tc`), not the two second read, which is only
  the fallback. The page asks `/api/tc` many times a second and changes only the timecode, and the full
  refresh must never put an older timecode back. The owner asked for every frame, like the deck's front
  panel, so between two readings the page counts frames itself (`tcRead`, `tcShow`) and each reading corrects
  it. It only counts on a deck with a fast feed, never backwards, and stops within half a second of the
  readings standing still, showing the last real one. `run_timecode` asks again 0.08 seconds after a reply that held events, so up
  to about 12 requests a second per deck. The **gentle setting** (v23, `gentle`, in the Decks window) drops that
  back to about 2 a second, as before v20; the owner asked for it as a margin because the fast rate has never
  run on real decks. The page then counts frames for up to 1.2 seconds between readings. **Not confirmed on real decks:** how smooth this looks there, and
  that the decks are happy with that rate.
- Naming: choosing the tape renames a deck in place (`renameOnTape`, `/api/deck` with `name`). The Decks
  window is a row per deck; it still saves the old "name, address" text underneath.

## What the decks really do

Learned on real hardware. Do not re-guess these.

- A read returns `{"paramid", "name", "value", "value_name"}`. `/descriptors` on a deck lists every
  parameter it has, with enum values and defaults. Read it before trusting a parameter name.
- **Alarms** (`eParamID_…_Alarm`) are base64 protobuf. Field 1 is non-zero while raised; the deck's own
  wording is in field 3. They latch until cleared on the deck. See `decode_alarm`.
- **Ultra, loss of video:** `eParamID_DetectInputFormat` does not change on a brief loss. The
  `Input_Format_Changed` alarm is what catches it. On a 13 second pull while recording (1 Dec 2026, Ultra
  Plus) `DetectInputFormat` went to "No Input" at once and `eParamID_RecordFormat` to "Record Inhibited".
  `No_Video_Input_Alarm` never raised. `Input_Format_Changed` raised only when the video came back.
- **No video is red before the record too.** "No video input" (and a GO channel with no video) is `crit` on
  any deck that should be recording, armed or not. The owner asked for this: he needs to know before he
  rolls. The other video alarms stay amber until armed. **Not confirmed:** a pull on an idle deck. The owner
  said an idle deck showed nothing; the file he then sent only had a pull during a record.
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

Read from a 14 deck show on 30 Nov 2026 (Ultra Plus, Ultra 12G, GO), from the saved readings files:

- **Ultra, audio:** `eParamID_AudioChannels` is "2 Channels", "8 Channels" or "16 Channels".
  `eParamID_AudioInSelect` is SDI/Fiber, Analog, HDMI or AES. There is also `eParamID_AudioInSelectCh1`–`4`
  ("SDI/Fiber (1-16)", "AES (1/2)" and so on). The tile uses the per-channel ones in multi-channel mode.
  Which of the two the deck obeys there is **not confirmed**: every deck was on SDI/Fiber.
- **Ultra:** `eParamID_ChannelsToRecord` counts video channels, not audio.
- **GO, audio:** `eParamID_AudioInput_1`–`4`, "Follows Video" or "Analog". The GO has no channel count.
- **GO, clip name:** `eParamID_CurrentClip` is blank while recording and only fills in after stop.
- **Ultra, clip name:** `eParamID_CurrentClip` holds the file name while recording and "N/A" when idle.
- **Complete read:** 285 to 315 parameters, 32 to 35 seconds per deck, none missed.
- **Event stream:** timecode arrives about 12 times a second per deck. Eleven hours of 14 decks made a
  230 MB file, nearly all timecode. The GO sends no `DisplayTimecode` events.
- **GO, USB ports:** a port that no enabled channel records to reports `Media_Slot_N_State` "Error" with
  zero capacity. The owner confirmed ports 3 and 4 were unused that night. So a port error only alerts when
  an enabled channel's `eParamID_Channel_N_Main_Record_Destination` or `…_Backup_Record_Destination`
  ("USB Port 3", "None") points at that port.
- **Ultra, empty slot:** `eParamID_SelectedSlot` reads "No Media" and `eParamID_CurrentMediaAvailable` keeps
  its last percentage. The tile hides the space bar then.
- **Timecode source:** `eParamID_TimecodeIn` is "LTC" on the Ultras and, on the GO, one of "Timecode Value",
  "LTC on Analog In", "Time of Day", "Channel 1" to "Channel 4". No model has a timecode alarm. The TC lamp
  goes amber, with a note, when the source is not a preset and the timecode is not moving.
- **Ultra, LTC pulled** (seen 1 Dec 2026 on an Ultra Plus, a 6 second pull while recording): the deck keeps
  counting by itself, so `TransportTimecode` and `DisplayTimecode` never stop. `eParamID_InputTimecode`, which
  only comes on the event stream, holds still while events keep arriving. That is the `tcin` warning
  ("Timecode input stopped"), amber, after 5 seconds. The same value also holds still for about 4 seconds as
  a record starts, so the check waits 10 seconds after a start or stop. Run over 13 hours of 12 Ultras it
  never fired falsely. The GO sends no `InputTimecode`, so the GO is **not covered**.
- **Near Under Volt alarm:** does not latch. On that show it raised and cleared itself within 3 to 9 seconds,
  14 times in 13 hours (12 on the Ultra 12G, 2 on one Ultra Plus), always while idle. `eParamID_MainVoltage`
  read "0.0" on every Ultra, so the real voltage can not be read this way.
- **Audio notes:** a deck whose audio differs from most decks of its model gets a grey note on the tile
  (`audio_notes`), never an alert. On that show 4 Ultras were on 16 channels and 8 on 2. Whether that was on purpose is not known.

Not yet seen on real decks, so treat as unproven: the show report's timecode, any audio setting other than
the ones above, the unformatted-media and other media alarms, the GO's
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
