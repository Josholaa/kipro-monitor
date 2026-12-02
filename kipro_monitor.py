#!/usr/bin/env python3
"""
Ki Pro Monitor - one status wall for every AJA Ki Pro on the network.

RUN IT
    As an app:    double-click "Ki Pro Monitor" (Mac) or KiProMonitor.exe (Windows).
                  Nothing else to install. Settings are kept in your user profile.
    As a script:  python3 kipro_monitor.py   (Mac / Linux)     py kipro_monitor.py   (Windows)
                  Needs Python 3.8 or newer. Settings are saved next to this file.
Then open the address it shows (http://<this-computer>:8080) on any
phone, tablet or laptop on the same network and tap "Decks" to add units.

WHAT IT DOES
    Reads each deck over AJA's HTTP control API (the same one the deck's own
    web page uses). It only ever READS status. It never sends record, stop
    or any other command to a deck.

ON EACH KI PRO
    - Static IP on the same subnet as this computer
    - User Authentication disabled (a web login blocks status reads)
"""
import argparse
import collections
import csv
import io
import concurrent.futures
import subprocess
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import base64
import html
import urllib.error
import urllib.parse
import urllib.request
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
FROZEN = bool(getattr(sys, "frozen", False))        # True when running as the packaged app


def data_dir():
    """Where settings live: next to the script, or in the user's profile for the packaged app."""
    if not FROZEN:
        return HERE
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    elif os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    d = os.path.join(base, "KiProMonitor")
    os.makedirs(d, exist_ok=True)
    return d


# KIPRO_CONFIG lets the tests use a throwaway settings file instead of the real one
CONFIG_PATH = os.environ.get("KIPRO_CONFIG") or os.path.join(data_dir(), "kipro_monitor_config.json")

P_TRANSPORT = "eParamID_TransportState"
P_MEDIA = "eParamID_CurrentMediaAvailable"
P_CLIP = "eParamID_CurrentClip"
P_NAME = "eParamID_SysName"
P_TC = "eParamID_DisplayTimecode"
P_TTC = "eParamID_TransportTimecode"
P_TCIN = "eParamID_InputTimecode"       # the timecode arriving at the deck, on the event stream only
CORE = [P_TRANSPORT, P_MEDIA, P_CLIP, P_NAME]

# Extra read-only parameters picked out of each deck's own parameter list.
MEDIA_RE = re.compile(r"MediaAvailable|PercentRemain|MediaRemain|PercentFree", re.I)
ALARM_RE = re.compile(r"Alarm|Warning|DroppedFrame")
INPUT_RE = re.compile(r"Detect\w*Input\w*Format|Input\w*Detect|Input\w*Status", re.I)
MAX_EXTRAS = 40
MAX_AUDIO = 12                  # other audio settings shown per deck, on top of the known ones. Shown only, never alerted on

# Status readouts confirmed on a real Ki Pro Ultra. Each is tried on every deck; ones a
# deck does not have are dropped after three misses. Values are matched by their text.
#   param: (label, {bad text: (level, message)}, texts that are fine)   None = any other text is bad
P_INPUT = "eParamID_DetectInputFormat"
RULES = {
    P_INPUT: ("Video input", {"no input": ("video", "No video input"), "error": ("video", "Video input error")}, None),
    "eParamID_TransportRecordAlarm": ("Record alarm", None, {"none", "uninitialized"}),
    "eParamID_StorageAlarm": ("Storage alarm", None, {"none"}),
    "eParamID_SelectedSlot": ("Media slot", {"no media": ("crit", "No media in the selected slot")}, None),
    "eParamID_RecordFormat": ("Record format", {"config error": ("warn", "Record format: config error"),
                                                "record inhibited": ("warn", "Record inhibited")}, None),
    "eParamID_MediaState": ("Media state", {"data - lan": ("warn", "In Data-LAN mode, cannot record")}, None),
}
# The deck's own alarm flags. Each value is a small coded message: the first field is
# 1 while the alarm is raised, and it carries the deck's own wording (decoded from a real Ultra).
#   param: (label, level)   "video" = red while armed, amber otherwise
FLAGS = {
    "eParamID_Input_Format_Changed_Alarm": ("Input format changed", "video"),
    "eParamID_No_Video_Input_Alarm": ("No video input", "video"),
    "eParamID_Input_Error_Alarm": ("Input error", "video"),
    "eParamID_Dropped_Frames_Alarm": ("Dropped frames", "video"),
    "eParamID_Frame_Skipped_Alarm": ("Frame skipped", "video"),
    "eParamID_Storage_Removed_Alarm": ("Storage removed", "crit"),
    "eParamID_Fan_Stopped_Alarm": ("Fan stopped", "warn"),
    "eParamID_Near_Over_Temp_Alarm": ("Near over temperature", "warn"),
    "eParamID_PS_1_OFF_Alarm": ("Power supply 1 off", "warn"),
    "eParamID_PS_2_OFF_Alarm": ("Power supply 2 off", "warn"),
}
for _n in range(1, 5):          # Ki Pro GO, per channel
    FLAGS["eParamID_Channel_%d_Format_Changed_Alarm" % _n] = ("Channel %d format changed" % _n, "video")
    FLAGS["eParamID_Channel_%d_Recording_Failed_Alarm" % _n] = ("Channel %d recording failed" % _n, "crit")
for _n in range(1, 6):          # Ki Pro GO, per USB port
    FLAGS["eParamID_Media_Slot_%d_Too_Slow_Alarm" % _n] = ("USB %d too slow" % _n, "video")
    FLAGS["eParamID_Media_Slot_%d_Unformatted_Alarm" % _n] = ("USB %d unformatted" % _n, "crit")
    FLAGS["eParamID_Media_Slot_%d_Unsupported_Alarm" % _n] = ("USB %d unsupported" % _n, "crit")
    FLAGS["eParamID_Media_Slot_%d_Full_Alarm" % _n] = ("USB %d full" % _n, "crit")
    FLAGS["eParamID_Media_Slot_%d_Removed_Alarm" % _n] = ("USB %d removed" % _n, "crit")
for _id, _label, _lvl in (          # names taken from a real Ultra's and a real GO's parameter lists
    ("Media_Unformatted", "Media unformatted", "crit"),
    ("Media_Damaged", "Media damaged, back up and reformat", "crit"),
    ("Unsupported_Media", "Unsupported media", "crit"),
    ("Unsupported_Media_4KP60HQ", "Media unsupported for this format", "crit"),
    ("Media_Full", "Media full", "crit"),
    ("Format_Error", "Format error", "crit"),
    ("No_Media_Installed", "No media installed", "crit"),
    ("HW_Error", "Hardware error", "crit"),
    ("SW_Error", "Software error", "crit"),
    ("Rollover_Media_Unformatted", "Rollover media unformatted", "warn"),
    ("Rollover_Media_Full", "Rollover media full", "warn"),
    ("Rollover_Unsupported_Media_4KP60HQ", "Rollover media unsupported", "warn"),
    ("Record_Format", "Record format", "warn"),
    ("Record_Inhibited", "Record inhibited", "warn"),
    ("ProRes_MultiChnl_Record_Format", "Invalid multi-channel record format", "warn"),
    ("Genlock_Missing", "Genlock missing", "warn"),
    ("Genlock_Mismatch", "Genlock mismatch", "warn"),
    ("AV_Mismatch", "A/V mismatch", "warn"),
    ("2_Channel_Format", "Audio input and audio channels conflict", "warn"),     # wording from a real Ultra
    ("Output_Error", "Output error", "warn"),
    ("Near_Under_Volt", "Near under voltage", "warn"),
    ("Near_Over_Volt", "Near over voltage", "warn"),
    ("Safe_Boot_Mode", "Safe boot mode", "warn"),
    ("Invalid_Selection", "Invalid selection", "warn"),
    ("Too_Many_Recordings_To_Port", "Too many recordings on one port", "warn"),
    ("Recording_Will_End", "Recording will end", "warn"),
    ("Recording_Minutes_Max_Reached", "Recording time limit reached", "warn"),
):
    FLAGS["eParamID_%s_Alarm" % _id] = (_label, _lvl)
# an alarm that only repeats something another readout already reports
SAME_AS = {"p:eParamID_No_Media_Installed_Alarm": "p:eParamID_SelectedSlot",
           "p:eParamID_Record_Inhibited_Alarm": "p:eParamID_RecordFormat",
           "p:eParamID_Record_Format_Alarm": "p:eParamID_RecordFormat"}
INFO = {}


LAMPS = ("video", "audio", "media", "power", "tc", "alarm")
LAMP_RES = (("audio", re.compile(r"^p:.*(Audio|2_Channel)")),
            ("media", re.compile(r"^(media-|eta-|fit$|nousb$|sloterr-)|^p:.*(Media|Storage|Slot|Rollover|USB)")),
            ("power", re.compile(r"^p:.*(Volt|PS_\d|Fan|Temp|Power)")),
            ("tc", re.compile(r"^tcstuck$|^tcin$|^p:.*Timecode")),
            ("video", re.compile(r"^mis-|^p:.*(Input|Video|Format|Genlock|AV_Mismatch|Dropped|Frame|Output)")))


def lamps_for(alerts, good=None):
    """Each tile lamp: "crit" or "warn" when an alert belongs to it, "ok" when there is a reading that says that
    part is fine, and "" (dark) when the monitor cannot tell. Anything that fits no lamp lights the last one."""
    out = {name: ("ok" if (good or {}).get(name) else "") for name in LAMPS}
    for a in alerts:
        lamp = next((name for name, rx in LAMP_RES if rx.search(a["key"])), "alarm")
        if out[lamp] != "crit":
            out[lamp] = a["level"]
    return out


SHORT = {"offline": "No response", "badreply": "Bad reply", "notrec": "Not recording", "tcstuck": "Timecode stopped", "tcin": "No timecode in",
         "nousb": "No USB media", "fit": "Short on space", "mis-format": "Format differs", "mis-codec": "Codec differs",
         "mis-file": "File type differs"}


def short_alert(a):
    """A few words for the tile. The full sentence stays in the tile detail view and the events list."""
    key, msg = a["key"], a["msg"]
    if key in SHORT:
        return SHORT[key]
    if key.startswith("p:") and key[2:] in FLAGS:
        return FLAGS[key[2:]][0]
    if key.startswith("media-"):
        return msg.replace(":", "").replace(" left", "")            # "USB 1 low 3%"
    if key.startswith("sloterr-"):
        return msg.replace(": media", "")                           # "USB 3 error"
    if key.startswith("eta-"):
        return msg.replace(": about", "")                           # "USB 1 12 min left"
    words = re.split(r"[:,.]", msg)[0].strip()
    return words if len(words) <= 30 else words[:29].rstrip() + "…"


def decode_alarm(b64):
    """Returns (raised, deck's wording) for a coded alarm value, or None if it can't be read."""
    if not b64.strip():
        return (False, "")
    try:
        raw = base64.b64decode(b64 + "=" * (-len(b64) % 4))
    except Exception:
        return None

    def fields(buf):
        i, out = 0, []
        while i < len(buf):
            tag = shift = 0
            while True:
                c = buf[i]; i += 1
                tag |= (c & 0x7F) << shift; shift += 7
                if c < 0x80:
                    break
            num, wt = tag >> 3, tag & 7
            if wt == 0:
                val = shift = 0
                while True:
                    c = buf[i]; i += 1
                    val |= (c & 0x7F) << shift; shift += 7
                    if c < 0x80:
                        break
                out.append((num, val))
            elif wt == 2:
                ln = shift = 0
                while True:
                    c = buf[i]; i += 1
                    ln |= (c & 0x7F) << shift; shift += 7
                    if c < 0x80:
                        break
                out.append((num, buf[i:i + ln])); i += ln
            else:
                raise ValueError("unexpected field type")
        return out

    try:
        top = fields(raw)
        state = next((v for n, v in top if n == 1 and isinstance(v, int)), None)
        if state is None:
            return None
        texts = []
        for n, v in top:
            if n == 3 and isinstance(v, bytes):
                texts += [v2.decode("utf-8", "replace") for n2, v2 in fields(v) if n2 == 1 and isinstance(v2, bytes)]
        text = max(texts, key=len) if texts else ""
        return (state != 0, text)
    except Exception:
        return None


def known_extras():
    out = {p: {"label": r[0], "kind": "status"} for p, r in RULES.items()}
    # Ki Pro GO: four channels, five USB ports (names confirmed on a real GO)
    for n in range(1, 5):
        out["eParamID_Channel_%d_InputFormat" % n] = {"label": "Channel %d input" % n, "kind": "input", "n": n}
        out["eParamID_Ch%dEnable" % n] = {"label": "Channel %d enabled" % n, "kind": "cfg", "n": n}
        for part, what in (("Encode_Profile", "encode quality"), ("Encode_BitDepth", "bit depth"), ("Chroma_Subsampling", "sampling")):
            out["eParamID_Channel_%d_%s" % (n, part)] = {"label": "Channel %d %s" % (n, what), "kind": "cfg", "n": n}
        # Ki Pro Ultra in multi-channel mode keeps an Encode Type per channel
        out["eParamID_EncodeType_MultiChnl_Ch%d" % n] = {"label": "Channel %d Encode Type" % n, "kind": "cfg"}
        out["eParamID_EncodeType_High_FR_MultiChnl_Ch%d" % n] = {"label": "Channel %d Encode Type, high frame rates" % n, "kind": "cfg"}
        out["eParamID_EncodeType_Low_FR_MultiChnl_Ch%d" % n] = {"label": "Channel %d Encode Type, low frame rates" % n, "kind": "cfg"}
        # Audio input per channel. Names read from real decks on 30 Nov 2026: InSelectChN on the Ultra, Input_N on the GO
        # Ki Pro GO: which USB port each channel records to. Names read from real decks on 30 Nov 2026
        out["eParamID_Channel_%d_Main_Record_Destination" % n] = {"label": "Channel %d records to" % n, "kind": "cfg", "n": n}
        out["eParamID_Channel_%d_Backup_Record_Destination" % n] = {"label": "Channel %d backup records to" % n, "kind": "cfg", "n": n}
        out["eParamID_AudioInSelectCh%d" % n] = {"label": "Channel %d audio input" % n, "kind": "audio"}
        out["eParamID_AudioInput_%d" % n] = {"label": "Channel %d audio input" % n, "kind": "audio"}
    out["eParamID_AudioChannels"] = {"label": "Audio channels", "kind": "audio"}      # Ultra only: 2, 8 or 16
    out["eParamID_AudioInSelect"] = {"label": "Audio input", "kind": "audio"}         # Ultra only
    for pid, label in (("eParamID_EncodeChannels", "Encode channels"), ("eParamID_ChannelsToRecord", "Channels to record"),
                       ("eParamID_EncodeType", "Encode Type, main setting"),
                       ("eParamID_EncodeType_High_FR", "Encode Type, high frame rates"),
                       ("eParamID_EncodeType_Low_FR", "Encode Type, low frame rates"),
                       ("eParamID_FileFormat", "File format"), ("eParamID_FileFormat_Multi", "File format, multi-channel"),
                       ("eParamID_FileType", "File type"),
                       ("eParamID_TimecodeIn", "Timecode source")):       # "LTC", "Timecode Value" and so on, from real decks
        out[pid] = {"label": label, "kind": "cfg"}
    for n in range(1, 6):
        out["eParamID_Media_Slot_%d_Remaining_Percent" % n] = {"label": "USB %d percent free" % n, "kind": "media", "n": n}
        out["eParamID_Media_Slot_%d_State" % n] = {"label": "USB %d" % n, "kind": "slot", "n": n}
        out["eParamID_Media_Slot_%d_Remaining_Capacity" % n] = {"label": "USB %d space free" % n, "kind": "cfg", "n": n}
    out.update({p: {"label": f[0], "kind": "flag"} for p, f in FLAGS.items()})
    return out
BENIGN = {"", "0", "ok", "uninitialized", "off", "none", "no", "normal", "clear", "false", "good",
          "no alarm", "no alarms", "inactive", "disabled", "n/a", "no warning"}
HOST_RE = re.compile(r"^[A-Za-z0-9.\-]+(:\d{1,5})?$")

VERSION = "23"
NOTREC_HOLD = 6.0       # with auto-arm on, a stopped deck alerts after this many seconds (lets a stop-all disarm first)
PARTIAL_ROLL = 15.0     # auto-arm when most decks have been recording this long, so a deck that never started alerts
TC_STUCK = 8.0          # recording but timecode frozen this long = alert
TCIN_LOST = 5.0         # incoming timecode frozen this long = the feed is gone
TCIN_SETTLE = 10.0      # a real Ultra freezes its incoming timecode for about 4 seconds as a record starts

DEFAULT_CONFIG = {"record": False, "poll_seconds": 2, "media_warn_pct": 15, "media_warn_min": 20, "auto_arm": True,
                  "armed": False, "look": "rack", "show_minutes": 0, "devices": [],
                  "mark_buttons": ["In", "Out", "Mark"], "gentle": False}
AUTO = {"suppress": False, "partial_since": None, "rolling": False}
LOOKS = ("rack", "table")          # an older setting for a look that is gone falls back to the first
SCAN_PORT = int(os.environ.get("KIPRO_SCAN_PORT", "80"))

config_lock = threading.Lock()
CONFIG = dict(DEFAULT_CONFIG)
DECKS = {}                     # id -> Deck
LOG = collections.deque(maxlen=300)
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def log(deck, level, msg):
    LOG.appendleft({"t": time.time(), "deck": deck, "level": level, "msg": msg})
    history({"kind": "event", "deck": deck, "level": level, "msg": msg})


# ---- show report ------------------------------------------------------------------
# Every event, and every record start and stop, is also kept in a file next to the settings, so a
# report of the show survives closing the monitor.
HISTORY_PATH = CONFIG_PATH + ".history.jsonl"
HISTORY_MAX = 5 * 1024 * 1024
HISTORY_ON = False              # turned on in main(), so the build's self-test writes nothing
history_lock = threading.Lock()
MARKS = []                      # marks made on the page, read back from the history file at start
mark_lock = threading.Lock()


def history(row):
    if not HISTORY_ON:
        return
    row = dict(row, t=round(time.time(), 1))
    try:
        with history_lock, open(HISTORY_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
    except OSError:
        pass


def history_open():
    """Once at start: drop the oldest half of an over-long file, and note that the monitor started."""
    global HISTORY_ON
    try:
        if os.path.getsize(HISTORY_PATH) > HISTORY_MAX:
            with open(HISTORY_PATH, "rb") as f:
                f.seek(-HISTORY_MAX // 2, 2)
                f.readline()
                tail = f.read()
            with open(HISTORY_PATH + ".tmp", "wb") as f:
                f.write(tail)
            os.replace(HISTORY_PATH + ".tmp", HISTORY_PATH)
    except OSError:
        pass
    HISTORY_ON = True
    MARKS[:] = marks_from(read_history())
    history({"kind": "boot"})


def read_history():
    rows = []
    try:
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return rows


def day_of(t):
    return time.strftime("%Y-%m-%d", time.localtime(t))


def build_report(rows, day=None, order=()):
    """Turn the history into one day's report: each deck's records, and the alerts in order."""
    takes, rolling, alerts = [], {}, []
    for r in rows:
        kind, t, deck = r.get("kind"), r.get("t", 0), r.get("deck", "")
        if kind == "boot":
            for tk in rolling.values():
                tk["note"] = "The monitor was closed during this record, so its end was not seen"
            rolling = {}
        elif kind == "roll":
            tk = {"deck": deck, "start": t, "end": None, "clip": "", "tc_in": r.get("tc", ""), "tc_out": "",
                  "alerts": [], "note": "Already recording when the monitor first saw it" if r.get("late") else ""}
            takes.append(tk)
            rolling[deck] = tk
        elif kind == "cut":
            tk = rolling.pop(deck, None)
            if tk:
                tk.update(end=t, tc_out=r.get("tc", ""), clip=r.get("clip", ""))
        elif kind == "event" and r.get("level") in ("crit", "warn", "ok") and deck != "Monitor":
            alerts.append({"t": t, "deck": deck, "level": r["level"], "msg": r.get("msg", "")})
            if deck in rolling and r["level"] != "ok":
                rolling[deck]["alerts"].append({"t": t, "msg": r.get("msg", "")})
    for tk in rolling.values():
        tk["note"] = (tk["note"] + ". " if tk["note"] else "") + "Still recording"
    days = sorted({day_of(x["start"]) for x in takes} | {day_of(x["t"]) for x in alerts}, reverse=True)
    if day not in days:
        day = days[0] if days else day_of(time.time())
    mine = [tk for tk in takes if day_of(tk["start"]) == day]
    for tk in mine:
        tk["secs"] = (tk["end"] - tk["start"]) if tk["end"] else None
    names = [n for n in order if any(tk["deck"] == n for tk in mine)]
    names += sorted({tk["deck"] for tk in mine} - set(names))
    return {"day": day, "days": days,
            "decks": [{"name": n, "takes": [tk for tk in mine if tk["deck"] == n]} for n in names],
            "alerts": [a for a in alerts if day_of(a["t"]) == day]}


def report_csv(rep):
    def clock(t):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else ""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Deck", "Clip", "Started", "Stopped", "Length", "Timecode in", "Timecode out", "Alerts during the record", "Note"])
    for d in rep["decks"]:
        for tk in d["takes"]:
            secs = int(tk["secs"]) if tk["secs"] is not None else None
            w.writerow([d["name"], tk["clip"], clock(tk["start"]), clock(tk["end"]),
                        "%d:%02d:%02d" % (secs // 3600, secs % 3600 // 60, secs % 60) if secs is not None else "",
                        tk["tc_in"], tk["tc_out"],
                        "; ".join("%s %s" % (time.strftime("%H:%M:%S", time.localtime(a["t"])), a["msg"]) for a in tk["alerts"]),
                        tk["note"]])
    return out.getvalue()


# ---- marks and the show log ---------------------------------------------------------
# A mark is a note of the timecode at the moment somebody pressed a button on the page: a speaker walking
# on, a video rolling. Marks live in the same history file as the records. Nothing is sent to a deck.
def tc_seconds(tc):
    m = re.match(r"^(\d\d)\D(\d\d)\D(\d\d)", tc or "")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else None


def add_mark(label):
    """Note every deck's timecode now. The show timecode is the first deck in the list whose timecode comes
    from outside the deck (LTC and the like); failing that, the first deck with any timecode."""
    tcs, src, fallback, rec = {}, "", "", []
    for d in CONFIG["devices"]:
        deck = DECKS.get(d["id"])
        tc = deck.live_tc() if deck else ""
        if not tc:
            continue
        tcs[d["name"]] = tc
        fallback = fallback or d["name"]
        with deck.lock:
            feed = (deck.values.get("eParamID_TimecodeIn") or {}).get("text", "")
            if is_recording(deck.values):
                rec.append(d["name"])
        if not src and feed and not feed.lower().startswith(("timecode value", "tc value")):
            src = d["name"]
    src = src or fallback
    row = {"kind": "mark", "id": "%x" % int(time.time() * 1000), "label": str(label)[:60].strip() or "Mark", "note": "",
           "tc": tcs.get(src, ""), "src": src, "tcs": tcs, "rec": rec}
    history(row)
    return row


def marks_from(rows):
    """Marks in order, with later edits applied and removed ones dropped."""
    marks = {}
    for r in rows:
        k, i = r.get("kind"), r.get("id")
        if k == "mark" and i:
            marks[i] = dict(r)
        elif k == "mark_edit" and i in marks:
            marks[i].update({f: str(r[f])[:200] for f in ("label", "note") if f in r})
        elif k == "mark_del":
            marks.pop(i, None)
    return sorted(marks.values(), key=lambda m: m.get("t", 0))


def build_log(rows, day=None, order=()):
    """One day's log for the editor: every mark, in time order. Record starts and stops are left out on the
    owner's word; they are in the show report."""
    out = []
    for m in marks_from(rows):
        base = tc_seconds(m.get("tc"))
        others = [{"deck": n, "tc": tc} for n, tc in (m.get("tcs") or {}).items()
                  if n in (m.get("rec") or []) and tc_seconds(tc) is not None and base is not None
                  and abs(tc_seconds(tc) - base) > 1]      # a recording deck on its own timecode, such as a GO
        out.append({"t": m.get("t", 0), "kind": "mark", "id": m["id"], "label": m.get("label", ""), "note": m.get("note", ""),
                    "tc": m.get("tc", ""), "src": m.get("src", ""), "others": others,
                    "tcs": m.get("tcs") or {}, "rec": m.get("rec") or []})
    out.sort(key=lambda x: x["t"])
    days = sorted({day_of(x["t"]) for x in out}, reverse=True)
    if day not in days:
        day = days[0] if days else day_of(time.time())
    return {"day": day, "days": days, "rows": [x for x in out if day_of(x["t"]) == day]}


def log_csv(lg, order=()):
    names = [n for n in order if any(n in (x.get("tcs") or {}) for x in lg["rows"])]
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Time", "Timecode", "What", "Note", "Timecode read from"] + ["%s timecode" % n for n in names])
    for x in lg["rows"]:
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(x["t"])), x["tc"], x["label"], x.get("note", ""), x.get("src", "")]
                   + [(x.get("tcs") or {}).get(n, "") for n in names])
    return out.getvalue()


def load_config():
    global CONFIG
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            print("Could not read config, starting empty:", e)
    cfg["devices"] = [d for d in cfg.get("devices", []) if d.get("host")]
    CONFIG = cfg


def save_config():
    if DEMO["on"]:                 # nothing from the demo is kept
        return
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(CONFIG, f, indent=2)
    os.replace(tmp, CONFIG_PATH)


def http_get(host, path, timeout):
    req = urllib.request.Request("http://%s%s" % (host, path), headers={"Accept": "application/json"})
    with OPENER.open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def is_mounted(v):
    st = v["text"].lower()
    return st.startswith("mounted") or (not st and v["value"] in ("2", "3"))


def is_recording(values):
    tr = values.get(P_TRANSPORT, {})
    st = (tr.get("text") or "").lower()
    return "record" in st and "paus" not in st


def hm(secs):
    m = int(max(0, secs) // 60)
    return "%dh %02dm" % (m // 60, m % 60) if m >= 60 else "%d min" % m


def norm_format(text):
    """'1920x1080p 59.94' and '1080p59.94' both become '1080p59.94', so different models can be compared."""
    found = re.findall(r"(\d{3,4})\s*(psf|p|i)\s*(\d+(?:\.\d+)?)?", text, re.I)
    if not found:
        return text.strip().lower()
    return "+".join(sorted({"%s%s%s" % (h, sc.lower(), r) for h, sc, r in found}))


def parse_json(text):
    try:
        return json.loads(text)
    except Exception:
        return None


def descriptor_items(text):
    """The parameters in a deck's own list: [{"id", "name", "type", "ro"}]. ro is None when the list does not say."""
    items = []
    data = parse_json(text)
    if data is not None:                     # JSON list of descriptors
        stack = [data]
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                if "param_id" in x:
                    items.append({"id": str(x["param_id"]), "name": str(x.get("param_name") or ""),
                                  "type": str(x.get("param_type") or ""), "ro": None})
                else:
                    stack.extend(x.values())
            elif isinstance(x, list):
                stack.extend(x)
    else:                                    # the text page a Ki Pro serves: "Paramid: ... Name: ... Access: ..."
        plain = html.unescape(re.sub(r"<[^>]+>", "\n", text))
        for block in re.split(r"(?=Paramid:?\s*eParamID_)", plain):
            m = re.match(r"Paramid:?\s*(eParamID_\w+)", block)
            if not m:
                continue

            def field(k):
                f = re.search(r"\b%s:?[ \t]*\n?[ \t]*([^\n]+)" % k, block)
                return f.group(1).strip() if f else ""
            items.append({"id": m.group(1), "name": field("Name"), "type": field("Type"),
                          "ro": field("Access").lower().startswith("read only")})
    return items


# ---- saving deck readings -----------------------------------------------------
# Keeps a file of what the decks answer, so the monitor can be tested later without them.
# It saves the reads the monitor already makes, plus one slow pass over every parameter a
# deck lists. Reads only, like everything else here. One line of JSON per reading.
REC_DIR = os.environ.get("KIPRO_RECORDINGS") or os.path.join(data_dir(), "recordings")
REC_NAME_RE = re.compile(r"^kipro-readings-\d{8}-\d{6}\.jsonl$")
REC_MAX_BYTES = 300 * 1024 * 1024       # a file stops growing here, so a forgotten one cannot fill the disk
FULL_GAP = 0.1                          # seconds between reads in the complete read of a deck


def why(e):
    return "HTTP %d" % e.code if isinstance(e, urllib.error.HTTPError) else type(e).__name__


class Recorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.f = None
        self.name = ""
        self.since = 0.0
        self.lines = 0
        self.size = 0
        self.note = ""
        self.last = {}          # (deck id, reading) -> last line saved, so only changes are written
        self.full = {}          # deck id -> waiting | reading | done | failed
        self.run_id = 0

    @property
    def on(self):
        return self.f is not None

    def write(self, deck, kind, once=None, **fields):
        """Save one line. With once, the line is skipped when it repeats the last one under that name."""
        if self.f is None:
            return
        did = deck.cfg["id"] if deck is not None else ""
        row = {"t": round(time.time(), 3), "kind": kind}
        if deck is not None:
            row["deck"] = did
        row.update(fields)
        with self.lock:
            if self.f is None:
                return
            if once is not None:
                sig = json.dumps([kind, fields], sort_keys=True)
                if self.last.get((did, once)) == sig:
                    return
                self.last[(did, once)] = sig
            line = json.dumps(row, separators=(",", ":")) + "\n"
            try:
                self.f.write(line)
                self.f.flush()
            except OSError as e:
                self._close("Stopped saving deck readings: could not write the file (%s)." % e)
                return
            self.lines += 1
            self.size += len(line.encode("utf-8"))
            if self.size >= REC_MAX_BYTES:
                self._close("Stopped saving deck readings: the file reached %d MB." % (REC_MAX_BYTES // 1048576))

    def _close(self, note=""):
        f, self.f = self.f, None
        self.note = note
        self.run_id += 1
        if note:
            log("Monitor", "info", note)
        try:
            f.close()
        except Exception:
            pass

    def start(self):
        with self.lock:
            if self.f is not None:
                return
            os.makedirs(REC_DIR, exist_ok=True)
            self.name = time.strftime("kipro-readings-%Y%m%d-%H%M%S.jsonl")
            self.f = open(os.path.join(REC_DIR, self.name), "a", encoding="utf-8")
            self.since, self.lines, self.size, self.note = time.time(), 0, 0, ""
            self.last, self.full = {}, {}
            self.run_id += 1
        self.write(None, "start", version=VERSION, poll_seconds=CONFIG.get("poll_seconds", 2))
        log("Monitor", "info", "Saving deck readings to a file")
        self.cover()

    def stop(self):
        if self.f is None:
            return
        self.write(None, "stop")
        with self.lock:
            if self.f is not None:
                self._close()
        log("Monitor", "info", "Stopped saving deck readings")

    def forget(self, did):
        with self.lock:
            self.full.pop(did, None)
            for k in [k for k in self.last if k[0] == did]:
                del self.last[k]

    def cover(self):
        """Note the deck list, and start a complete read of any deck that has not had one."""
        if self.f is None:
            return
        self.write(None, "decks", once="decks",
                   decks=[{"id": d["id"], "name": d["name"], "host": d["host"]} for d in CONFIG["devices"]])
        for did, deck in list(DECKS.items()):
            if did not in self.full:
                self.full[did] = "waiting"
                threading.Thread(target=self.full_read, args=(deck, self.run_id), daemon=True).start()

    def full_read(self, deck, run_id):
        """One slow pass over every parameter the deck lists. It holds off while the deck is recording."""
        did, host = deck.cfg["id"], deck.cfg["host"]

        def live():
            return self.run_id == run_id and self.f is not None and not deck.stop.is_set()

        def clear():                         # answering, and not recording
            with deck.lock:
                return deck.online is True and not is_recording(deck.values)

        def hold():
            while live() and not clear():
                self.full[did] = "waiting"
                deck.stop.wait(2)
            if live():
                self.full[did] = "reading"
            return live()

        if not hold():
            return
        try:
            text = http_get(host, "/descriptors", 10)
        except Exception as e:
            self.write(deck, "descriptors", error=why(e))
            self.full[did] = "failed"
            return
        self.write(deck, "descriptors", text=text)
        ids = []
        for it in descriptor_items(text):
            if re.fullmatch(r"\w+", it["id"]) and it["id"] not in ids:
                ids.append(it["id"])
        missed = 0
        for pid in ids:
            if not hold():
                return
            try:
                self.write(deck, "full", param=pid, text=http_get(host, "/config?action=get&paramid=" + pid, 2.5))
            except Exception as e:
                missed += 1
                self.write(deck, "full", param=pid, error=why(e))
            deck.stop.wait(FULL_GAP)
        self.write(deck, "full_done", count=len(ids), missed=missed)
        self.full[did] = "done" if ids else "failed"

    def status(self):
        full = [self.full.get(did, "waiting") for did in DECKS] if self.on else []
        return {"on": self.on, "name": self.name, "since": self.since, "lines": self.lines, "bytes": self.size,
                "note": self.note, "decks": len(full), "full_done": full.count("done"),
                "full_reading": full.count("reading"), "full_waiting": full.count("waiting"),
                "full_failed": full.count("failed")}

    def files(self):
        out = []
        try:
            for n in os.listdir(REC_DIR):
                if REC_NAME_RE.match(n):
                    st = os.stat(os.path.join(REC_DIR, n))
                    out.append({"name": n, "bytes": st.st_size, "t": st.st_mtime})
        except OSError:
            pass
        return sorted(out, key=lambda x: x["name"], reverse=True)[:30]


REC = Recorder()


class NotAKiPro(Exception):
    pass


class Deck:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.values = {}        # param id -> {"value","text"}
        self.extras = known_extras()   # param id -> {"label","kind"}
        self.misses = {}        # param id -> consecutive failures while deck is up
        self.online = None      # None = not checked yet
        self.fails = 0
        self.error = ""
        self.tc = ""
        self.tc_ev_at = 0.0     # when the event stream last sent a timecode
        self.scanned = False
        self.scan_note = ""
        self.rescan = False
        self.stop = threading.Event()
        self.prev_keys = set()
        self.prev_state = None
        self.rec_since = None       # when this recording was first seen
        self.notrec_since = 0.0     # when the deck was last seen to stop
        self.tc_last = ""
        self.tc_changed_at = 0.0
        self.tc_live = False        # timecode has been seen to move on this deck
        self.tc_first = 0.0         # when a timecode was first read from this deck
        self.tcin = ""              # incoming timecode, as last reported on the event stream
        self.tcin_at = 0.0          # when the deck last reported it
        self.tcin_changed_at = 0.0  # when its value last changed
        self.state_changed_at = 0.0 # when the deck last started or stopped recording
        self.media_last = {}        # (drive, unit) -> last reading
        self.media_hist = {}        # (drive, unit) -> times the reading dropped during this recording
        self.cmp = None             # what this deck records, for comparing with the other decks
        self.mismatch = []          # warnings from that comparison
        self.audio_notes = []       # quiet notes from it about audio. Never alerts
        self.audio_odd = False      # this deck's audio differs from most
        self.ev_saved = {}          # param id -> when one of its events was last saved to the readings file
        self.tracked = False        # False until this deck has been looked at once
        self.rec_clip = ""          # clip name read while the current record runs, for the show report
        self.snapshot = self.build_snapshot()

    # ---- reading the deck -------------------------------------------------
    def get_param(self, pid):
        try:
            text = http_get(self.cfg["host"], "/config?action=get&paramid=" + pid, 2.5)
        except Exception as e:
            REC.write(self, "read", once=pid, param=pid, error=why(e))
            raise
        REC.write(self, "read", once=pid, param=pid, text=text)
        data = parse_json(text)
        if isinstance(data, dict) and "value" in data:
            return {"value": str(data.get("value", "")), "text": str(data.get("value_name", "") or "")}
        m = re.search(r'"?value"?\s*:\s*"([^"]*)"', text)      # older firmware: loose JSON
        if m:
            n = re.search(r'"?value_name"?\s*:\s*"([^"]*)"', text)
            return {"value": m.group(1), "text": n.group(1) if n else ""}
        if pid == P_TRANSPORT:
            raise NotAKiPro()
        raise KeyError(pid)

    def read(self, pid):
        """Read one optional parameter; stop asking after repeated misses."""
        if self.misses.get(pid, 0) >= 3:
            return
        try:
            v = self.get_param(pid)
            with self.lock:
                self.values[pid] = v
            self.misses[pid] = 0
        except (KeyError, urllib.error.HTTPError):
            self.misses[pid] = self.misses.get(pid, 0) + 1
            if self.misses[pid] >= 3:
                with self.lock:
                    self.values.pop(pid, None)
        except Exception:
            pass                # network hiccup: the heartbeat decides online/offline

    def scan(self):
        """Ask the deck for its parameter list and pick out media and alarm readouts."""
        try:
            text = http_get(self.cfg["host"], "/descriptors", 10)
        except Exception as e:
            self.scan_note = "Could not read this deck's parameter list (%s)." % type(e).__name__
            return
        items = descriptor_items(text)
        found = known_extras()
        audio = 0
        for it in items:
            pid = it["id"]
            if pid in CORE or pid == P_TC or pid in found or "protobuf" in it["type"].lower():
                continue
            if "audio" in pid.lower() and not ALARM_RE.search(pid):
                if audio < MAX_AUDIO:        # a setting or a readout: reading either is still only a read
                    audio += 1
                    found[pid] = {"label": it["name"] or pid.replace("eParamID_", ""), "kind": "audio"}
                continue
            if it["ro"] is False:                # a setting, not a readout
                continue
            kind = None
            if MEDIA_RE.search(pid):
                kind = "media"
            elif ALARM_RE.search(pid) and "Play" not in pid and "Suppress" not in pid:
                kind = "alarm"
            if kind:
                found[pid] = {"label": it["name"] or pid.replace("eParamID_", ""), "kind": kind}
            if len(found) >= MAX_EXTRAS + audio + len(known_extras()):
                break
        with self.lock:
            self.extras = found
        self.misses = {}
        self.scanned = True
        self.scan_note = "" if items else "This deck returned no parameter list."

    def poll(self, cycle):
        try:
            v = self.get_param(P_TRANSPORT)
            with self.lock:
                self.values[P_TRANSPORT] = v
            self.fails, self.online, self.error = 0, True, ""
        except NotAKiPro:
            self.fails += 1
            self.error = "Answers, but not like a Ki Pro. Is web login (User Authentication) turned on?"
        except Exception as e:
            self.fails += 1
            self.error = "No response from deck"
        if self.fails >= 2:
            self.online = False
        if self.fails:
            return
        for pid in CORE[1:]:
            self.read(pid)
        fast = [p for p, x in self.extras.items() if x["kind"] == "input" or p == P_INPUT]
        for pid in fast + [P_TTC]:                     # loss of video should show within one cycle
            self.read(pid)
        if (not self.scanned and cycle % 30 == 0) or self.rescan:
            self.rescan = False
            self.scan()
        slow = [p for p in self.extras if p not in fast]
        for i, pid in enumerate(slow):      # the rest in four slices, so each is read every fourth cycle
            if cycle == 0 or i % 4 == cycle % 4:
                self.read(pid)

    def note_media(self, key, v, rec, now):
        if v is None:
            return
        last = self.media_last.get(key)
        self.media_last[key] = v
        if last is None:
            return
        if v > last:                         # drive swapped or cleared
            self.media_hist.pop(key, None)
        elif v < last and rec:
            self.media_hist.setdefault(key, collections.deque(maxlen=30)).append((now, v))

    def learn_rates(self):
        """Remember how fast each drive filled, so space can be judged before the next record starts."""
        sig = (self.cmp or {}).get("sig")
        learned = {}
        for (drive, unit), hist in self.media_hist.items():
            span = hist[-1][0] - hist[0][0] if len(hist) >= 2 else 0
            if span >= 60 and hist[0][1] > hist[-1][1] and (unit == "kb" or drive not in learned):
                learned[drive] = {"unit": unit, "rate": (hist[0][1] - hist[-1][1]) / span, "sig": sig}
        if learned and sig:
            with config_lock:
                self.cfg.setdefault("rates", {}).update(learned)
                save_config()

    def track(self):
        """Remember what changed since the last look: record start/stop, timecode, drive space."""
        now = time.time()
        with self.lock:
            values = dict(self.values)
            extras = dict(self.extras)
        rec = is_recording(values)
        tc = values.get(P_TTC, {}).get("value") or self.tc
        if rec and self.rec_since is None:
            self.rec_since, self.media_hist, self.tc_changed_at = now, {}, now
            self.state_changed_at = now
            self.rec_clip = ""
            history({"kind": "roll", "deck": self.cfg["name"], "tc": tc, "late": not self.tracked})
        if rec:
            self.rec_clip = values.get(P_CLIP, {}).get("value", "") or self.rec_clip
        if not rec and self.rec_since is not None:
            self.learn_rates()
            self.rec_since, self.notrec_since = None, now
            self.state_changed_at = now
            history({"kind": "cut", "deck": self.cfg["name"], "tc": tc, "clip": self.rec_clip})
        self.tracked = True
        if tc != self.tc_last:
            if self.tc_last:
                self.tc_live = True
            elif tc:
                self.tc_first = now
            self.tc_last, self.tc_changed_at = tc, now

        def num(pid):
            m = re.search(r"-?\d+(\.\d+)?", values[pid]["value"]) if pid in values else None
            return float(m.group(0)) if m else None

        slots = {x["n"]: values[p] for p, x in extras.items() if x["kind"] == "slot" and p in values}
        if slots:
            for n, sv in slots.items():
                for unit, pid in (("kb", "eParamID_Media_Slot_%d_Remaining_Capacity" % n),
                                  ("pct", "eParamID_Media_Slot_%d_Remaining_Percent" % n)):
                    key = ("USB %d" % n, unit)
                    if is_mounted(sv):
                        self.note_media(key, num(pid), rec, now)
                    else:
                        self.media_last.pop(key, None)
                        self.media_hist.pop(key, None)
        else:
            self.note_media(("Media", "pct"), num(P_MEDIA), rec, now)

        # a hidden alarm comes back as soon as the deck changes or clears it
        hidden = self.cfg.get("dismissed")
        if hidden:
            gone = [p for p in hidden if p in values and values[p]["value"] != hidden[p]]
            if gone:
                with config_lock:
                    for p in gone:
                        hidden.pop(p, None)
                    save_config()

    def run(self):
        cycle = 0
        while not self.stop.is_set():
            t0 = time.time()
            try:
                self.poll(cycle)
                if not self.fails:
                    self.track()
                self.evaluate()
                REC.write(self, "online", once="online", online=self.online, error=self.error)
            except Exception as e:           # never let one deck's thread die
                self.error = "Monitor error: %s" % e
            cycle += 1
            self.stop.wait(max(0.3, float(CONFIG.get("poll_seconds", 2)) - (time.time() - t0)))

    def run_timecode(self):
        """Timecode arrives on the deck's event stream. Best effort; nothing else depends on it."""
        host = self.cfg["host"]
        while not self.stop.is_set():
            try:
                r = parse_json(http_get(host, "/config?action=connect&configid=0", 3))
                cid = r.get("connectionid") if isinstance(r, dict) else None
                if cid is None:
                    raise ValueError("no connection id")
                while not self.stop.is_set():
                    t0 = time.time()
                    ev = parse_json(http_get(host, "/config?action=wait_for_config_events&configid=0&connectionid=%s" % cid, 40))
                    if not isinstance(ev, list):
                        raise ValueError("unexpected event reply")
                    for e in ev:
                        if isinstance(e, dict) and e.get("param_id") == P_TC and e.get("str_value"):
                            self.tc, self.tc_ev_at = str(e["str_value"]), time.time()
                        if isinstance(e, dict) and e.get("param_id") == P_TCIN and e.get("str_value"):
                            if str(e["str_value"]) != self.tcin:
                                self.tcin, self.tcin_changed_at = str(e["str_value"]), t0
                            self.tcin_at = time.time()
                    if REC.on and ev:        # at most one saved event per parameter per second
                        keep = {}
                        for e in ev:
                            keep[str(e.get("param_id")) if isinstance(e, dict) else ""] = e
                        keep = [e for k, e in keep.items() if t0 - self.ev_saved.get(k, 0) >= 1]
                        for e in keep:
                            self.ev_saved[str(e.get("param_id")) if isinstance(e, dict) else ""] = t0
                        if keep:
                            REC.write(self, "event", events=keep)
                    # An instant, empty reply means the deck is not holding the request open: back off.
                    # A reply with events in it is the timecode arriving, so ask again soon (about 12 a second,
                    # the rate the deck sends at, and what the deck's own web page does).
                    # With the gentle setting on it asks about twice a second instead, as versions before 20 did.
                    self.stop.wait(0.5 if (CONFIG.get("gentle") or (time.time() - t0 < 0.05 and not ev)) else 0.08)
            except Exception:
                self.stop.wait(10)

    def live_tc(self):
        """The timecode to show. The event stream sends it many times a second; the two second read is the
        fallback for a deck that sends none (the GO) or has gone quiet."""
        if not self.online:
            return ""
        if self.tc and time.time() - self.tc_ev_at < 3:
            return self.tc
        with self.lock:
            return self.values.get(P_TTC, {}).get("value") or self.tc

    # ---- turning readings into status -------------------------------------
    def build_snapshot(self):
        cfg = self.cfg
        with self.lock:
            values = dict(self.values)
            extras = dict(self.extras)
        ignore = set(cfg.get("ignore", []))
        tr = values.get(P_TRANSPORT, {})
        state = tr.get("text") or (("State " + tr["value"]) if tr.get("value") else "")
        recording = is_recording(values)
        now = time.time()
        alerts = []
        hidden_n = can_hide = 0

        def pct(v):
            m = re.search(r"-?\d+(\.\d+)?", v.get("value", "") or v.get("text", ""))
            return float(m.group(0)) if m else None

        warn = float(CONFIG.get("media_warn_pct", 15))
        media_alerts = []

        def low_alert(key, what, m):
            if m is not None and m <= warn:
                lvl = "crit" if m <= warn / 3.0 else "warn"
                media_alerts.append({"key": "media-%s-%s" % (key, lvl), "level": lvl, "msg": "%s low: %d%% left" % (what, round(m))})

        slots = {x["n"]: (p, values[p]) for p, x in extras.items() if x["kind"] == "slot" and p in values}
        if slots:               # Ki Pro GO: one reading per USB port, only mounted ports count
            media, mounted = None, 0
            # A real GO reports "Error" on a USB port that no enabled channel records to (seen on two decks
            # for a whole show). So a port error only counts when an enabled channel points at that port.
            # If the deck does not say where its channels record, every port counts, as before.
            used, told = set(), False
            for ch in range(1, 5):
                en = values.get("eParamID_Ch%dEnable" % ch) or {}
                off = en.get("value", "").strip() == "0" or en.get("text", "").lower() == "disable"
                for part in ("Main", "Backup"):
                    dv = values.get("eParamID_Channel_%d_%s_Record_Destination" % (ch, part))
                    if dv:
                        told = True
                        port = re.search(r"\d", dv["text"] or "")
                        if port and not off:
                            used.add(int(port.group(0)))
            for n in sorted(slots):
                sp, sv = slots[n]
                if not is_mounted(sv):
                    if ((sv["text"].lower() == "error" or (not sv["text"] and sv["value"] == "9")) and sp not in ignore
                            and (n in used or not told)):
                        media_alerts.append({"key": "sloterr-%d" % n, "level": "crit", "msg": "USB %d: media error" % n})
                    continue
                mounted += 1
                pp = "eParamID_Media_Slot_%d_Remaining_Percent" % n
                if pp in values and pp not in ignore:
                    c = pct(values[pp])
                    if c is not None:
                        media = c if media is None else min(media, c)
                        low_alert("usb%d" % n, "USB %d" % n, c)
            if not mounted:
                media_alerts.append({"key": "nousb", "level": "crit", "msg": "No USB media mounted"})
        else:                   # Ki Pro Ultra: one reading for the active slot
            media = pct(values[P_MEDIA]) if P_MEDIA in values else None
            # With no media in the selected slot a real Ultra keeps reporting the last percentage it had
            # (seen in a saved show file and reported by the owner on site). So there is no bar to show.
            slot_now = values.get("eParamID_SelectedSlot") or {}
            if (slot_now.get("text") or "").strip().lower() == "no media":
                media = None
            low_alert("slot", "Media", media)

        # time left on each drive, from how fast it has been filling during this recording
        eta = None
        warn_min = float(CONFIG.get("media_warn_min", 20) or 0)
        if recording:
            left_by_drive = {}
            for (drive, unit), hist in self.media_hist.items():
                if len(hist) < 2 or hist[-1][0] - hist[0][0] < 20:
                    continue
                rate = (hist[0][1] - hist[-1][1]) / (hist[-1][0] - hist[0][0])
                if rate > 0:
                    left = max(0.0, hist[-1][1] / rate - (now - hist[-1][0]))
                    left_by_drive[drive] = min(left, left_by_drive.get(drive, left))
            for drive, left in left_by_drive.items():
                eta = left if eta is None else min(eta, left)
                if warn_min and left <= warn_min * 60:
                    lvl = "crit" if left <= warn_min * 20 else "warn"
                    media_alerts.append({"key": "eta-%s-%s" % (drive, lvl), "level": lvl,
                                         "msg": "%s: about %d min left" % (drive, int(left // 60))})

        if self.online is False:
            alerts.append({"key": "offline", "level": "crit", "msg": self.error or "No response"})
        elif self.online is None:
            pass
        else:
            if self.fails and self.error.startswith("Answers"):
                alerts.append({"key": "badreply", "level": "crit", "msg": self.error})
            hold = NOTREC_HOLD if CONFIG.get("auto_arm", True) else 0
            if CONFIG.get("armed") and cfg.get("expect", True) and not recording and now - self.notrec_since >= hold:
                alerts.append({"key": "notrec", "level": "crit", "msg": "Not recording"})
            if (recording and self.tc_live and cfg.get("tc_check", True) and self.rec_since
                    and now - max(self.tc_changed_at, self.rec_since) >= TC_STUCK):
                alerts.append({"key": "tcstuck", "level": "crit", "msg": "Timecode stopped while recording"})
            alerts.extend(media_alerts)
            # Video alarms (format changed, dropped frames) are red while armed on a deck that should be
            # recording, amber otherwise. No video at all right now is red on any deck that should be
            # recording, armed or not: the owner needs to know before he rolls, not after.
            video_level = "crit" if CONFIG.get("armed") and cfg.get("expect", True) else "warn"
            novideo_level = "crit" if cfg.get("expect", True) else "warn"
            # Incoming timecode. Seen on a real Ultra Plus (1 Dec 2026): with LTC pulled the deck keeps
            # counting by itself, so its own timecode never stops, but eParamID_InputTimecode holds still.
            tc_from = (values.get("eParamID_TimecodeIn") or {}).get("text", "")
            if (self.tcin and tc_from and not tc_from.lower().startswith(("timecode value", "tc value"))
                    and cfg.get("tc_check", True) and now - self.tcin_at < 4
                    and now - self.tcin_changed_at >= TCIN_LOST and now - self.state_changed_at >= TCIN_SETTLE):
                alerts.append({"key": "tcin", "level": "warn",
                               "msg": "Timecode input stopped (%s). The deck is counting by itself" % tc_from})
            # coded alarm flags: if most of them read "raised" at once the decode is wrong for
            # this firmware, so stay quiet rather than cry wolf
            flags = {p: decode_alarm(values[p]["value"]) for p, x in extras.items() if x["kind"] == "flag" and p in values}
            raised = [p for p, d in flags.items() if d and d[0]]
            flags_ok = not (len(raised) >= 6 and len(raised) * 2 > len(flags))
            dismissed = cfg.get("dismissed") or {}
            for p in raised:
                if flags_ok and p not in ignore:
                    if dismissed.get(p) == values[p]["value"]:
                        hidden_n += 1
                        continue
                    can_hide += 1
                    label, lvl = FLAGS[p]
                    alerts.append({"key": "p:" + p, "level": video_level if lvl == "video" else lvl,
                                   "msg": flags[p][1] if all(w in flags[p][1].lower() for w in label.lower().split())
                                   else (label + (": " + flags[p][1] if flags[p][1] else ""))})
            for p, x in extras.items():
                if p in ignore or p not in values or x["kind"] in ("media", "info", "cfg", "slot", "flag", "audio"):
                    continue
                v = values[p]
                shown = (v["text"] or v["value"]).strip()
                low = shown.lower()
                if p == "eParamID_MediaState" and slots:
                    continue        # a Ki Pro GO rests in Data-LAN with drives read-only whenever it is idle
                if p == P_INPUT and not v["text"]:
                    low = {"0": "no input", "1": "error"}.get(v["value"].strip(), low)
                if p in RULES:
                    label, bad, fine = RULES[p]
                    if bad is not None:
                        if low not in bad:
                            continue
                        lvl, msg = bad[low]
                    else:
                        if low in fine or not low:
                            continue
                        lvl, msg = "crit", "%s: %s" % (label, shown)
                    if lvl == "video":
                        lvl = novideo_level if p == P_INPUT and low == "no input" else video_level
                elif x["kind"] == "input":      # a Ki Pro GO channel
                    en = values.get("eParamID_Ch%dEnable" % x["n"])
                    if en and (en["value"].strip() == "0" or en["text"].lower() == "disable"):
                        continue
                    if not (v["value"].strip() == "0" or low in ("unknown", "no input", "error")):
                        continue
                    lvl, msg = novideo_level, "No video on channel %d" % x["n"]
                else:
                    if v["value"].strip() in ("0", "") or low in BENIGN:
                        continue
                    lvl, msg = "warn", "%s: %s" % (x["label"], shown)
                alerts.append({"key": "p:" + p, "level": lvl, "msg": msg})
            have = {a["key"] for a in alerts}
            alerts = [a for a in alerts if SAME_AS.get(a["key"]) not in have]

        def show(p):
            if extras[p]["kind"] != "flag":
                return values[p]["text"] or values[p]["value"]
            d = decode_alarm(values[p]["value"])
            if d is None:
                return "unreadable (%s)" % values[p]["value"][:24]
            return ("RAISED" + (": " + d[1] if d[1] else "")) if d[0] else "clear"

        # what the deck is recording: resolution and frame rate, then codec and file type
        def txt(pid):
            v = values.get(pid)
            return (v["text"] or v["value"]).strip() if v else ""

        not_a_format = ("", "unknown", "no input", "error", "config error", "record inhibited")
        fmt, fmt_in = txt("eParamID_RecordFormat"), ""
        if fmt.lower() in not_a_format:
            fmt = ""
        if slots:                                   # Ki Pro GO: each channel has its own input
            on = [n for n in range(1, 5) if not ((values.get("eParamID_Ch%dEnable" % n) or {}).get("value", "").strip() == "0"
                                                 or (values.get("eParamID_Ch%dEnable" % n) or {}).get("text", "").lower() == "disable")]
            chans = [(n, txt("eParamID_Channel_%d_InputFormat" % n)) for n in on]
            chans = [(n, f) for n, f in chans if f.lower() not in not_a_format]
            kinds = {f for _, f in chans}
            if len(kinds) > 1:
                fmt = ", ".join("Ch%d %s" % c for c in chans)
            elif kinds and not fmt:
                fmt = kinds.pop()
            ftype, parts = txt("eParamID_FileType"), []
            for part in ("Encode_Profile", "Encode_BitDepth", "Chroma_Subsampling"):
                seen = {txt("eParamID_Channel_%d_%s" % (n, part)) for n in on} - {""}
                parts.append(seen.pop() if len(seen) == 1 else ("mixed" if seen else ""))
            if parts[1] and parts[2] and "mixed" not in parts[1:]:
                parts[1:] = [parts[1] + " " + parts[2]]
            enc = ", ".join(x for x in parts if x)
            codec = ", ".join(x for x in (ftype, enc) if x)
            codec_sure = True
            # The GO has no channel count setting, only where each channel takes its audio from
            ins = [(n, txt("eParamID_AudioInput_%d" % n)) for n in on]
            ins = [(n, a) for n, a in ins if a]
            audio_line = ins[0][1] if len({a for _, a in ins}) == 1 else ", ".join("Ch%d %s" % c for c in ins)
            ach, ain = "", audio_line
        else:                                       # Ki Pro Ultra
            detected = txt(P_INPUT)
            if detected.lower() not in not_a_format and detected != fmt:
                fmt_in = detected
            # The Ultra keeps several Encode Type settings: a main one, one per frame-rate class, and in
            # multi-channel mode one per channel. The main one is ignored in multi-channel mode (it can sit
            # at its factory default, ProRes 444).
            rate = re.search(r"(\d+(?:\.\d+)?)\s*$", fmt)
            twin = "High_FR" if rate and float(rate.group(1)) > 30 else "Low_FR"
            if txt("eParamID_EncodeChannels").lower().startswith("multi"):
                digit = re.search(r"\d", txt("eParamID_ChannelsToRecord"))
                count = int(digit.group(0)) if digit else 4
                pairs = [(txt("eParamID_EncodeType_MultiChnl_Ch%d" % n), txt("eParamID_EncodeType_%s_MultiChnl_Ch%d" % (twin, n)))
                         for n in range(1, count + 1)]
                ftype = txt("eParamID_FileFormat_Multi") or txt("eParamID_FileFormat")
                if fmt:
                    fmt += ", %d channels" % count
            else:
                pairs = [(txt("eParamID_EncodeType"), txt("eParamID_EncodeType_" + twin))]
                ftype = txt("eParamID_FileFormat")
            # Confirmed on real decks: the main / per-channel setting is the one in use. The frame-rate
            # twin can sit at its factory default, so it is only a fallback when the main one is blank.
            shown = [a or b for a, b in pairs]
            codec_sure = all(shown)
            enc = shown[0] if len(set(shown)) == 1 else ", ".join("Ch%d %s" % (n + 1, x) for n, x in enumerate(shown) if x)
            codec = ", ".join(x for x in (enc, ftype) if x)
            # Audio: channel count and input, in the deck's own words. In multi-channel mode each video
            # channel has its own audio input setting. Which one the deck obeys there is not confirmed,
            # so this is shown only and never alerts.
            digit = re.search(r"\d+", txt("eParamID_AudioChannels"))
            src = txt("eParamID_AudioInSelect")
            if txt("eParamID_EncodeChannels").lower().startswith("multi"):
                per = [txt("eParamID_AudioInSelectCh%d" % n) for n in range(1, count + 1)]
                if all(per):
                    src = per[0] if len(set(per)) == 1 else ", ".join("Ch%d %s" % (n + 1, x) for n, x in enumerate(per))
            ach, ain = (digit.group(0) + " ch" if digit else ""), src
            audio_line = ", ".join(x for x in (ach, ain) if x)

        model = "GO" if slots else "Ultra"
        sig = "%s|%s|%s" % (model, norm_format(fmt) if fmt else "", codec)
        self.cmp = None
        if self.online and cfg.get("compare", True):
            self.cmp = {"model": model, "sig": sig, "format": norm_format(fmt) if fmt else "",
                        "codec": enc if codec_sure else "", "file": ftype,
                        # audio can be left out of the comparison on its own, for decks meant to differ
                        "ach": ach if cfg.get("compare_audio", True) else "", "ain": ain if cfg.get("compare_audio", True) else "",
                        "mode": "" if slots else txt("eParamID_EncodeChannels")}
            alerts.extend(self.mismatch)
        audio_note = "; ".join(self.audio_notes) if self.cmp else ""
        # The short line on the tile: format, codec and audio in a few words each. A part is marked odd when
        # this deck differs from most. The full wording stays in the tile detail view.
        odd = {a["key"] for a in self.mismatch} if self.cmp else set()
        short_fmt = norm_format(fmt) if fmt else ""
        if not slots and fmt and txt("eParamID_EncodeChannels").lower().startswith("multi"):
            short_fmt = "%s x%d" % (norm_format(fmt.rsplit(",", 1)[0]), count)
        if slots:
            short_codec = " ".join(x for x in (ftype, parts[0]) if x)
            short_audio = ("Audio " + audio_line) if audio_line else ""
        else:
            short_codec = re.sub(r"ProRes 422 \((\w+)\)", r"ProRes \1", enc)
            short_audio = " ".join(x for x in (ach.replace(" ", ""), re.sub(r"\s*\(.*?\)", "", ain)) if x)
        spec = [{"text": t, "odd": o, "what": w} for t, o, w in (
            (short_fmt, "mis-format" in odd, "Format"),
            (short_codec, bool(odd & {"mis-codec", "mis-file"}), "Codec"),
            (short_audio, bool(self.cmp and self.audio_odd), "Audio")) if t]

        # will the free space last the planned record length?
        fit, fit_ok = "", None
        plan = float(CONFIG.get("show_minutes", 0) or 0) * 60
        if plan and self.online:
            if recording:
                to_go = max(0.0, plan - (now - self.rec_since)) if self.rec_since else plan
                if eta is None:
                    fit = "Space for the plan is judged after a few minutes of recording"
                elif eta >= to_go:
                    fit, fit_ok = ("Enough space for the plan, %s to go" % hm(to_go)) if to_go else "Past the planned length", True
                else:
                    fit_ok = False
                    alerts.append({"key": "fit", "level": "warn",
                                   "msg": "Space runs out about %s before the planned end" % hm(to_go - eta)})
            else:                                   # not rolling yet: use this deck's last measured fill rate
                pre, assumed = None, False
                for drive, r in (cfg.get("rates") or {}).items():
                    free = self.media_last.get((drive, r.get("unit")))
                    if r.get("rate") and r.get("sig") == sig and free:
                        if pre is None or free / r["rate"] < pre:
                            pre, assumed = free / r["rate"], r["unit"] == "pct"
                tail = ", if the media is the same size as last time" if assumed else ""
                if pre is None:
                    fit = "Space for the plan is judged once this deck records"
                elif pre >= plan:
                    fit, fit_ok = "Space for about %s at the last measured rate%s" % (hm(pre), tail), True
                else:
                    fit_ok = False
                    alerts.append({"key": "fit", "level": "warn",
                                   "msg": "Space for about %s, the plan is %s%s" % (hm(pre), hm(plan), tail)})

        params = [{"id": p, "label": extras[p]["label"], "kind": extras[p]["kind"],
                   "value": show(p) if p in values else None,
                   "ignored": p in ignore} for p in extras
                  if extras[p]["kind"] not in ("cfg", "audio") and p in values]
        level = "crit" if any(a["level"] == "crit" for a in alerts) else ("warn" if alerts else "ok")
        alerts = [dict(a, short=short_alert(a)) for a in alerts]
        # Green means the monitor has a reading that says so: a format is detected, audio settings were read,
        # media has space, the deck answers with no power alarm, timecode is moving. No reading, no light.
        # Timecode: the deck says where its timecode comes from. A preset ("Timecode Value") only runs while
        # recording, so standing still when idle is right. Any other source should be moving all the time.
        t_now = time.time()
        tc_src = txt("eParamID_TimecodeIn")
        tc_moving = t_now - self.tc_changed_at < 6
        tc_preset = tc_src.lower().startswith(("timecode value", "tc value"))
        tc_fine = tc_moving or (tc_preset and not recording)
        lamps = lamps_for(alerts, {"video": bool(fmt), "audio": bool(audio_line), "media": media is not None, "power": True,
                                   "tc": tc_fine} if self.online else None)
        tc_note = ""
        if (self.online and tc_src and not tc_preset and not tc_moving and not lamps["tc"]
                and self.tc_first and t_now - self.tc_first > 8):
            # Not proven on a real deck: nobody has yet seen what a Ki Pro reports when its timecode feed
            # dies. So this is an amber lamp and a note, and never counts as a warning.
            lamps["tc"], tc_note = "warn", "No timecode, source %s" % tc_src
        if self.online and self.cmp and self.audio_odd and lamps["audio"] == "ok":
            lamps["audio"] = "warn"             # differs from most decks: amber on the lamp, but not a warning
        return {
            "id": cfg["id"], "name": cfg["name"], "host": cfg["host"], "expect": cfg.get("expect", True),
            "online": self.online, "state": state if self.online else "", "recording": bool(recording and self.online),
            "media": media if self.online else None,
            "clip": values.get(P_CLIP, {}).get("value", "") if self.online else "",
            "sysname": values.get(P_NAME, {}).get("value", ""),
            "tc": self.live_tc(), "alerts": alerts, "level": level,
            "params": params, "scan_note": self.scan_note, "scanned": self.scanned,
            "eta": eta if self.online else None, "hidden": hidden_n, "can_hide": can_hide,
            "tc_check": cfg.get("tc_check", True),
            "format": fmt if self.online else "", "format_in": fmt_in if self.online else "",
            "codec": codec if self.online else "",
            "audio_line": audio_line if self.online else "",
            "audio_note": audio_note, "tc_note": tc_note,
            "spec": spec if self.online else [],
            "lamps": lamps,
            "fit": fit, "fit_ok": fit_ok, "compare": cfg.get("compare", True), "compare_audio": cfg.get("compare_audio", True),
            "sources": [{"id": q, "label": extras[q]["label"], "value": txt(q)} for q in extras
                        if extras[q]["kind"] == "cfg" and q in values] if self.online else [],
            "audio": [{"id": q, "label": extras[q]["label"], "value": txt(q)} for q in extras
                      if extras[q]["kind"] == "audio" and q in values] if self.online else [],
        }

    def evaluate(self):
        snap = self.build_snapshot()
        name = self.cfg["name"]
        keys = {a["key"]: a for a in snap["alerts"]}
        for k in keys.keys() - self.prev_keys:
            log(name, keys[k]["level"], keys[k]["msg"])
        for k in self.prev_keys - keys.keys():
            if k == "offline":
                log(name, "ok", "Back online")
            elif k == "notrec":
                log(name, "ok", "Recording" if snap["recording"] else "Not-recording alert cleared")
            elif k == "tcstuck":
                log(name, "ok", "Timecode moving again" if snap["recording"] else "Timecode alert cleared")
            elif k.startswith("eta-"):
                log(name, "ok", "Cleared: time-left warning")
            elif k.startswith("mis-"):
                log(name, "ok", "Matches the other decks again")
            elif k == "fit":
                log(name, "ok", "Space is enough for the plan again")
            else:
                log(name, "ok", "Cleared: " + k.replace("p:eParamID_", "").replace("_", " ").replace("media-", "media low "))
        if snap["online"] and self.prev_state and snap["state"] and snap["state"] != self.prev_state:
            log(name, "info", "%s -> %s" % (self.prev_state, snap["state"]))
        if snap["online"] and snap["state"]:
            self.prev_state = snap["state"]
        self.prev_keys = set(keys)
        self.snapshot = snap


# ---- demo: pretend decks inside the app ----------------------------------------------
# For someone with no Ki Pro in front of them. Six pretend decks run inside this program and the monitor
# watches them like real ones. While the demo is on the real deck list is set aside in memory, nothing is
# written to the settings file, and events and marks go to a throwaway history file, so a pretend show never
# ends up in a real report. The pretend decks behave the way the notes in CLAUDE.md say a Ki Pro behaves.
DEMO = {"on": False, "decks": [], "servers": [], "real": None}
demo_lock = threading.Lock()
DEMO_DECKS = [("Ultra 1 Main", "u"), ("Ultra 2 Backup", "u"), ("Ultra 3 ISO", "u"), ("GO 1", "g"), ("GO 2", "g"), ("Ultra 4 Spare", "u")]
# what each demo button does to a pretend deck, and which kinds of deck have it (u Ultra, g GO)
DEMO_ACTIONS = [("rec", "Recording", "ug"), ("freeze", "Timecode frozen", "ug"), ("novid", "No video", "ug"),
                ("video", "Video hit", "u"), ("noltc", "Timecode feed pulled", "u"), ("low", "Drive nearly full", "ug"),
                ("unformatted", "Media unformatted", "u"), ("odd", "Different format or codec", "ug"),
                ("audio", "Different audio", "u"), ("off", "Not answering", "ug")]
DEMO_ALARM = "CAEQABosChRJbnB1dCBGb3JtYXQgQ2hhbmdlZBIUSW5wdXQgRm9ybWF0IENoYW5nZWQaOQo3SW5wdXQgZm9ybWF0IGNoYW5nZWQgZHVyaW5nIHJlY29yZCwgcmVjb3JkaW5nIGNvbnRpbnVlZA=="


class DemoDeck:
    def __init__(self, name, kind):
        self.name, self.kind, self.on = name, kind, set()
        self.pct, self.kb, self.run, self.last = 60.0, [2000000.0, 9000000.0], 0.0, time.time()
        self.frozen_at = self.ltc_at = None

    def step(self):
        """Move the pretend deck on: a GO counts timecode only while recording, and recording uses up space."""
        now = time.time()
        dt, self.last = now - self.last, now
        if "rec" in self.on:
            self.pct = max(0.0, self.pct - dt / 12.0)
            self.kb = [max(0.0, self.kb[0] - 2000 * dt), max(0.0, self.kb[1] - 1500 * dt)]
            if "freeze" not in self.on:
                self.run += dt

    def set(self, what, on):
        (self.on.add if on else self.on.discard)(what)
        if what == "freeze":
            self.frozen_at = time.time() if on else None
        elif what == "noltc":
            self.ltc_at = time.time() if on else None
        elif what == "low":
            self.pct, self.kb = (6.0, [300000.0, 9000000.0]) if on else (60.0, [2000000.0, 9000000.0])

    @staticmethod
    def stamp(t):
        return "%02d:%02d:%02d:%02d" % (t // 3600 % 24, t % 3600 // 60, t % 60, (t * 30) % 30)

    def tc(self, at=None):
        if self.kind == "g":                       # a preset that only runs while recording
            return self.stamp(3600 + self.run)
        lt = time.localtime(at or self.frozen_at or time.time())      # an Ultra on LTC: time of day
        return self.stamp(lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec + ((at or self.frozen_at or time.time()) % 1))

    def values(self):
        on, u = self.on, self.kind == "u"
        v = {"eParamID_TransportState": ("2", "Recording") if "rec" in on else ("1", "Idle"),
             "eParamID_CurrentClip": ("Clip_001", ""), "eParamID_SysName": (self.name, ""),
             "eParamID_TransportTimecode": (self.tc(), ""), "eParamID_FileType": ("0", "mp4"),
             "eParamID_TimecodeIn": ("3", "LTC") if u else ("0", "Timecode Value")}
        if u:
            v.update({
                "eParamID_RecordFormat": ("16", "1920x1080i 59.94" if "odd" in on else "1920x1080p 59.94"),
                "eParamID_CurrentMediaAvailable": (str(int(self.pct)), ""),
                "eParamID_DetectInputFormat": ("0", "No Input") if "novid" in on else ("3", "1920x1080i 59.94") if "video" in on else ("16", "1920x1080p 59.94"),
                "eParamID_MediaState": ("0", "Record-Play"), "eParamID_SelectedSlot": ("1", "S1"),
                "eParamID_AudioChannels": ("1", "2 Channels" if "audio" in on else "8 Channels"),
                "eParamID_AudioInSelect": ("0", "SDI/Fiber"), "eParamID_EncodeType": ("1", "ProRes 422 (HQ)"),
                "eParamID_FileFormat": ("0", "MOV"),
                "eParamID_Media_Unformatted_Alarm": (DEMO_ALARM if "unformatted" in on else "CAAQAA==", ""),
                "eParamID_Input_Format_Changed_Alarm": (DEMO_ALARM if "video" in on else "CAAQAA==", ""),
                "eParamID_Dropped_Frames_Alarm": ("CAAQAA==", "")})
        else:
            v.update({"eParamID_RecordFormat": ("0", "Unknown"), "eParamID_CurrentMediaAvailable": ("0", ""),
                      "eParamID_MediaState": ("0", "Record-Play") if "rec" in on else ("1", "Data - LAN")})
            for n in range(1, 5):
                v["eParamID_Channel_%d_InputFormat" % n] = ("0", "Unknown") if n == 1 and "novid" in on else ("20", "1080p59.94")
                v["eParamID_Ch%dEnable" % n] = ("1", "Enable")
                v["eParamID_Channel_%d_Main_Record_Destination" % n] = (str(n + 4), "USB Port %d" % n)
                v["eParamID_Channel_%d_Backup_Record_Destination" % n] = ("0", "None")
                v["eParamID_AudioInput_%d" % n] = ("0", "Follows Video")
                v["eParamID_Channel_%d_Encode_Profile" % n] = ("2", "High" if "odd" in on else "Medium")
                v["eParamID_Channel_%d_Encode_BitDepth" % n] = ("0", "8-bit")
                v["eParamID_Channel_%d_Chroma_Subsampling" % n] = ("0", "4:2:0")
            for n in range(1, 6):
                used = n < 3
                v["eParamID_Media_Slot_%d_State" % n] = (("3", "MountedRW") if "rec" in on else ("2", "MountedRO")) if used else ("5", "UnMounted")
                v["eParamID_Media_Slot_%d_Remaining_Capacity" % n] = (str(int(self.kb[n - 1])) if used else "0", "")
                v["eParamID_Media_Slot_%d_Remaining_Percent" % n] = (str(int(self.kb[n - 1] / 100000)) if used else "0", "")
        return v


def demo_handler(st):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def out(self, raw, code=200):
            b = raw.encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if "off" in st.on:                     # says nothing, like a deck with its cable pulled
                self.close_connection = True
                return
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            st.step()
            if u.path == "/descriptors":
                return self.out("[]")
            a, p = q.get("action", [""])[0], q.get("paramid", [""])[0]
            if a == "connect":
                return self.out('{"connectionid":3}')
            if a == "wait_for_config_events":
                if st.kind != "u":                 # the GO sends no timecode on this feed
                    time.sleep(1)
                    return self.out("[]")
                time.sleep(0.03)
                return self.out(json.dumps([{"param_id": P_TCIN, "str_value": st.tc(st.ltc_at or st.frozen_at)},
                                            {"param_id": P_TC, "str_value": st.tc()}]))
            v = st.values()
            if a == "get" and p in v:
                return self.out(json.dumps({"paramid": "1", "name": p, "value": v[p][0], "value_name": v[p][1]}))
            self.out("{}", 404)
    return H


def demo_start():
    """Returns an error to show, or None once the pretend decks are up."""
    global HISTORY_PATH, MARKS
    with demo_lock:
        if DEMO["on"]:
            return None
        if rolling_decks()[1]:
            return "A deck is recording. The demo can not start during a record."
        if REC.f is not None:
            return "Stop saving deck readings first. The demo would fill the file with pretend decks."
        decks, servers, devices = [], [], []
        try:
            for n, (name, kind) in enumerate(DEMO_DECKS):
                st = DemoDeck(name, kind)
                srv = ThreadingHTTPServer(("127.0.0.1", 0), demo_handler(st))
                srv.daemon_threads = True
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                decks.append(st)
                servers.append(srv)
                devices.append({"id": str(9001 + n), "name": name, "host": "127.0.0.1:%d" % srv.server_address[1], "expect": True, "ignore": []})
            fd, tmp = tempfile.mkstemp(prefix="kipro-demo-", suffix=".jsonl")
            os.close(fd)
        except OSError as e:
            for srv in servers:
                srv.shutdown()
                srv.server_close()
            return "Could not start the pretend decks: %s" % e
        with config_lock:
            DEMO["real"] = {"config": dict(CONFIG), "history": HISTORY_PATH, "marks": MARKS, "log": list(LOG), "auto": dict(AUTO)}
            HISTORY_PATH, MARKS = tmp, []
            LOG.clear()
            CONFIG["devices"], CONFIG["armed"] = devices, False
            AUTO.update(suppress=False, partial_since=None, rolling=False)
            DEMO.update(on=True, decks=decks, servers=servers)
            sync_decks()
        return None


def demo_stop():
    global HISTORY_PATH, MARKS
    with demo_lock:
        if not DEMO["on"]:
            return
        real, tmp = DEMO["real"], HISTORY_PATH
        with config_lock:
            keep = {k: CONFIG[k] for k in ("look", "mark_buttons", "gentle") if k in CONFIG}     # choices worth keeping
            CONFIG.clear()
            CONFIG.update(real["config"], **keep)
            HISTORY_PATH, MARKS = real["history"], real["marks"]
            LOG.clear()
            LOG.extend(real["log"])
            AUTO.update(real["auto"])
            DEMO.update(on=False, real=None)
            sync_decks()
            save_config()
        for srv in DEMO["servers"]:
            srv.shutdown()
            srv.server_close()
        DEMO.update(decks=[], servers=[])
        try:
            os.remove(tmp)
        except OSError:
            pass


def demo_do(deck, what, on):
    with demo_lock:
        which = DEMO["decks"] if deck == "all" else [d for i, d in enumerate(DEMO["decks"]) if str(i) == str(deck)]
        for st in which:
            if what == "reset":
                for w in list(st.on):
                    st.set(w, False)
            elif any(what == a[0] and st.kind in a[2] for a in DEMO_ACTIONS):
                st.set(what, bool(on))


def demo_status():
    if not DEMO["on"]:
        return {"on": False}
    return {"on": True, "actions": DEMO_ACTIONS,
            "decks": [{"name": d.name, "kind": d.kind, "on": sorted(d.on)} for d in DEMO["decks"]]}


def sync_decks():
    """Start a watcher for every configured deck and stop watchers for removed ones."""
    wanted = {d["id"]: d for d in CONFIG["devices"]}
    for did in list(DECKS):
        if did not in wanted or DECKS[did].cfg["host"] != wanted[did]["host"]:
            DECKS[did].stop.set()
            del DECKS[did]
            REC.forget(did)
    for did, d in wanted.items():
        if did in DECKS:
            DECKS[did].cfg = d
        else:
            deck = Deck(d)
            DECKS[did] = deck
            threading.Thread(target=deck.run, daemon=True).start()
            threading.Thread(target=deck.run_timecode, daemon=True).start()
    REC.cover()


def rolling_decks():
    decks = [d for d in DECKS.values() if d.cfg.get("expect", True) and d.online is True]
    return decks, [d for d in decks if d.rec_since is not None]


def auto_step():
    """Arm when the decks roll, disarm when they all stop. Never touches a deck."""
    now = time.time()
    if not CONFIG.get("auto_arm", True):
        AUTO.update(suppress=False, partial_since=None, rolling=False)
        return
    decks, rec = rolling_decks()
    if not decks:
        return
    if not rec:
        AUTO["partial_since"], AUTO["suppress"] = None, False
        if CONFIG.get("armed") and AUTO["rolling"]:
            CONFIG["armed"] = False
            save_config()
            log("Monitor", "warn", "All decks stopped: disarmed")
        AUTO["rolling"] = False
        return
    if CONFIG.get("armed"):
        AUTO["rolling"], AUTO["partial_since"] = True, None
        return
    if AUTO["suppress"]:
        return
    why = None
    if len(rec) == len(decks):
        why = "all %d decks recording" % len(decks) if len(decks) > 1 else "deck recording"
    elif len(rec) * 2 > len(decks):
        if AUTO["partial_since"] is None:
            AUTO["partial_since"] = now
        elif now - AUTO["partial_since"] >= PARTIAL_ROLL:
            why = "%d of %d decks recording" % (len(rec), len(decks))
    else:
        AUTO["partial_since"] = None
    if why:
        CONFIG["armed"], AUTO["rolling"], AUTO["partial_since"] = True, True, None
        save_config()
        log("Monitor", "info", "Armed automatically: " + why)


def compare_step():
    """Warn on any deck whose format, codec or file type differs from the others."""
    decks = [d for d in DECKS.values() if d.online is True and d.cmp]
    out = {id(d): [] for d in DECKS.values()}

    def check(group, field, label):
        vals = [(d, d.cmp[field]) for d in group if d.cmp.get(field)]
        counts = collections.Counter(v for _, v in vals).most_common()
        if len(counts) < 2:
            return
        usual = counts[0][0] if counts[0][1] > counts[1][1] else None
        for d, v in vals:
            if v != usual:
                msg = ("%s differs: %s here, %s on the other decks" % (label, v, usual) if usual
                       else "Decks disagree on %s: %s here" % (label.lower(), v))
                out[id(d)].append({"key": "mis-" + field, "level": "warn", "msg": msg})

    check(decks, "format", "Format")                 # resolution and frame rate: across every deck
    for model in ("Ultra", "GO"):                    # codec and file type: only like with like
        same = [d for d in decks if d.cmp["model"] == model]
        check(same, "codec", "Codec")
        check(same, "file", "File type")
    # Audio: a quiet note on the tile, never a warning. A show can mean to record 16 channels on the
    # program decks and 2 on the cameras, so a note is only made when most decks of that model agree.
    notes = {id(d): [] for d in DECKS.values()}
    for model in ("Ultra", "GO"):
        same = [d for d in decks if d.cmp["model"] == model]
        for field, label in (("ach", "Audio channels differ"), ("ain", "Audio input differs")):
            # the input is worded differently in single and multi-channel mode, so compare like with like
            for mode in ({d.cmp["mode"] for d in same} if field == "ain" else {None}):
                vals = [(d, d.cmp[field]) for d in same if d.cmp.get(field) and mode in (None, d.cmp["mode"])]
                counts = collections.Counter(v for _, v in vals).most_common()
                if len(counts) > 1 and counts[0][1] > len(vals) / 2:
                    for d, v in vals:
                        if v != counts[0][0]:
                            notes[id(d)].append("%s: %s here, %s on most decks" % (label, v, counts[0][0]))
    for d in DECKS.values():
        d.mismatch = out[id(d)]
        d.audio_notes = notes[id(d)]
        d.audio_odd = bool(notes[id(d)])


def preflight():
    """The pre-show checklist: everything wrong on each deck right now, plus things worth a look."""
    now = time.time()
    plan = float(CONFIG.get("show_minutes", 0) or 0)
    out = []
    for dcfg in CONFIG["devices"]:
        d = DECKS.get(dcfg["id"])
        if not d:
            continue
        sn, fails, notes = d.snapshot, [], []
        if sn["online"] is not True:
            fails.append(sn["alerts"][0]["msg"] if sn["alerts"] else "Not checked yet")
        else:
            fails += [a["msg"] for a in sn["alerts"] if a["key"] not in ("notrec", "tcstuck")]
            if sn["recording"]:
                notes.append("Already recording")
            elif dcfg.get("tc_check", True) and now - d.tc_changed_at > 6:
                notes.append("Timecode is not running. That is expected only with record-run timecode.")
            if plan and sn["fit_ok"] is None and sn["fit"]:
                notes.append(sn["fit"])
            if sn["hidden"]:
                notes.append("%d alarm%s hidden on this tile" % (sn["hidden"], "" if sn["hidden"] == 1 else "s"))
            if sn.get("tc_note"):
                notes.append(sn["tc_note"])
            if not sn["compare"]:
                notes.append("Not compared with the other decks")
            if sn.get("audio_note"):
                notes.append(sn["audio_note"])
        out.append({"name": sn["name"], "fails": fails, "notes": notes})
    return {"decks": out, "plan": hm(plan * 60) if plan else ""}


def supervise():
    while True:
        time.sleep(1)
        try:
            with config_lock:
                auto_step()
            compare_step()
        except Exception:
            pass


def set_devices_from_text(text):
    old = {d["host"]: d for d in CONFIG["devices"]}
    out, errors, seen = [], [], set()
    next_id = max([int(d["id"]) for d in CONFIG["devices"]] + [0]) + 1
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"[,\t]", line) if p.strip()]
        host = parts[-1]
        name = ", ".join(parts[:-1]) if len(parts) > 1 else ""
        if not HOST_RE.match(host):
            errors.append("Line %d: \"%s\" is not an IP address or hostname." % (n, host))
            continue
        if host in seen:
            errors.append("Line %d: %s is listed twice." % (n, host))
            continue
        seen.add(host)
        d = dict(old.get(host) or {"id": str(next_id), "host": host, "expect": True, "ignore": []})
        if host not in old:
            next_id += 1
        d["name"] = (name or d.get("name") or "Deck %d" % (len(out) + 1))[:40]
        out.append(d)
    if errors:
        return errors
    CONFIG["devices"] = out
    return []


def local_prefixes():
    """First three numbers of every network this computer is on, e.g. ['192.168.1']."""
    ips = []

    def add(ip):
        if re.match(r"^\d+\.\d+\.\d+\.\d+$", ip) and not ip.startswith(("127.", "169.254.")) and ip not in ips:
            ips.append(ip)
    add(lan_ip())
    try:
        if os.name == "nt":
            out = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=5, creationflags=0x08000000).stdout
            for m in re.finditer(r"IPv4[^:\n]*:\s*(\d+\.\d+\.\d+\.\d+)", out):
                add(m.group(1))
        else:
            try:
                out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=5).stdout
            except OSError:
                out = subprocess.run(["ip", "-4", "-o", "addr"], capture_output=True, text=True, timeout=5).stdout
            for m in re.finditer(r"inet (?:addr:)?(\d+\.\d+\.\d+\.\d+)", out):
                add(m.group(1))
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except Exception:
        pass
    out = []
    for ip in ips:
        pre = ip.rsplit(".", 1)[0]
        if pre not in out:
            out.append(pre)
    return out


def probe(ip):
    """Ask one address for its transport state. Only a Ki Pro answers in this form."""
    host = ip if SCAN_PORT == 80 else "%s:%d" % (ip, SCAN_PORT)

    def ask(pid, timeout):
        d = parse_json(http_get(host, "/config?action=get&paramid=" + pid, timeout))
        return d if isinstance(d, dict) and "value" in d else None
    try:
        d = ask(P_TRANSPORT, 0.8)
        if not d or not ("TransportState" in str(d.get("name", "")) or "value_name" in d):
            return None
    except Exception:
        return None
    name, go = "", False
    try:
        name = str((ask(P_NAME, 2) or {}).get("value", "")).strip()
    except Exception:
        pass
    try:
        go = ask("eParamID_Media_Slot_1_State", 2) is not None
    except Exception:
        pass
    return {"host": host, "name": name[:40], "model": "Ki Pro GO" if go else "Ki Pro"}


def scan(prefixes):
    ips = ["%s.%d" % (pre, i) for pre in prefixes for i in range(1, 255)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        found = [r for r in ex.map(probe, ips) if r]
    known = {d["host"] for d in CONFIG["devices"]}
    for f in found:
        f["known"] = f["host"] in known
    return found


class Handler(BaseHTTPRequestHandler):
    server_version = "KiProMonitor/" + VERSION

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/favicon.ico":
            self.send(204, b"", "image/x-icon")
        elif path == "/":
            self.send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/tc":                         # timecode only, small, asked for many times a second
            self.send(200, {d.cfg["id"]: d.live_tc() for d in list(DECKS.values())})
        elif path == "/api/status":
            order = [d["id"] for d in CONFIG["devices"]]
            self.send(200, {
                "now": time.time(), "armed": bool(CONFIG.get("armed")), "version": VERSION,
                "auto_arm": bool(CONFIG.get("auto_arm", True)), "auto_held": AUTO["suppress"],
                "media_warn_pct": CONFIG.get("media_warn_pct", 15),
                "media_warn_min": CONFIG.get("media_warn_min", 20),
                "show_minutes": int(CONFIG.get("show_minutes", 0) or 0),
                "look": CONFIG.get("look") if CONFIG.get("look") in LOOKS else LOOKS[0],
                "decks": [DECKS[i].snapshot for i in order if i in DECKS],
                "log": list(LOG)[:80],
                "rec": REC.status(),
                "mark_buttons": CONFIG.get("mark_buttons") or [],
                "demo": demo_status(),
                "gentle": bool(CONFIG.get("gentle")),
                "marks": [{f: m.get(f, "") for f in ("id", "t", "label", "note", "tc")}
                          for m in MARKS if day_of(m.get("t", 0)) == day_of(time.time())][-4:],   # the page shows the newest four
                "marks_today": sum(1 for m in MARKS if day_of(m.get("t", 0)) == day_of(time.time())),
            })
        elif path == "/api/preflight":
            self.send(200, preflight())
        elif path == "/api/nets":
            self.send(200, {"prefixes": local_prefixes()})
        elif path in ("/api/report", "/api/report.csv"):
            day = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("day", [""])[0]
            rep = build_report(read_history(), day, [d["name"] for d in CONFIG["devices"]])
            if path.endswith(".csv"):
                data = ("\ufeff" + report_csv(rep)).encode("utf-8")       # the mark lets Excel read the accents
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="kipro-show-report-%s.csv"' % rep["day"])
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            else:
                rep["poll_seconds"] = CONFIG.get("poll_seconds", 2)
                self.send(200, rep)
        elif path == "/report":
            self.send(200, REPORT_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path in ("/api/log", "/api/log.csv"):
            day = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("day", [""])[0]
            names = [d["name"] for d in CONFIG["devices"]]
            lg = build_log(read_history(), day, names)
            if path.endswith(".csv"):
                data = ("\ufeff" + log_csv(lg, names)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="kipro-show-log-%s.csv"' % lg["day"])
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send(200, lg)
        elif path == "/log":
            self.send(200, LOG_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/recordings":
            self.send(200, {"files": REC.files(), "folder": REC_DIR})
        elif path == "/api/recording":
            name = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("name", [""])[0]
            if not REC_NAME_RE.match(name):
                return self.send(404, {"error": "not found"})
            try:
                with open(os.path.join(REC_DIR, name), "rb") as f:
                    left = os.fstat(f.fileno()).st_size      # the file may still be growing: send what is there now
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
                    self.send_header("Content-Length", str(left))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    while left > 0:
                        chunk = f.read(min(65536, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
            except OSError:
                self.send(404, {"error": "not found"})
        else:
            self.send(404, {"error": "not found"})

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 200000)) or b"{}")
        except Exception:
            return self.send(400, {"error": "bad request"})
        path = self.path.split("?")[0]
        if path == "/api/scan":             # slow, and changes nothing, so it runs outside the settings lock
            pres = [str(x).strip().rstrip(".") for x in (body.get("prefixes") or [])][:4]
            bad = [x for x in pres if not re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}$", x) or any(int(n) > 255 for n in x.split("."))]
            if bad or not pres:
                return self.send(400, {"error": "Give the first three numbers of the decks' addresses, such as 192.168.1"})
            return self.send(200, {"found": scan(pres)})
        if path == "/api/demo":             # pretend decks inside this program; no real deck is involved
            if "on" in body and "what" not in body:
                err = demo_start() if body["on"] else demo_stop()
                return self.send(400, {"error": err}) if err else self.send(200, {"ok": True})
            if not DEMO["on"]:
                return self.send(400, {"error": "The demo is not on"})
            demo_do(body.get("deck"), str(body.get("what", "")), body.get("on", True))
            return self.send(200, {"ok": True})
        if DEMO["on"] and path in ("/api/devices", "/api/scan", "/api/record"):
            return self.send(400, {"error": "Leave the demo first. Nothing in the demo is kept."})
        if path == "/api/mark":             # a note in the history file; nothing goes to a deck
            global MARKS
            with mark_lock:
                if body.get("id"):
                    if not any(m["id"] == body["id"] for m in MARKS):
                        return self.send(404, {"error": "That mark is no longer there"})
                    if body.get("delete"):
                        history({"kind": "mark_del", "id": body["id"]})
                    else:
                        history(dict({f: str(body[f])[:200].strip() for f in ("label", "note") if f in body}, kind="mark_edit", id=body["id"]))
                    MARKS = marks_from(MARKS + [dict(body, kind="mark_del" if body.get("delete") else "mark_edit")])
                    return self.send(200, {"ok": True})
                if not HISTORY_ON:
                    return self.send(400, {"error": "Marks can not be saved on this computer"})
                row = add_mark(body.get("label", ""))
                MARKS.append(dict(row, t=round(time.time(), 1)))
                return self.send(200, {"ok": True, "mark": {f: row[f] for f in ("id", "label", "tc", "src")}})
        with config_lock:
            if path == "/api/devices":
                errors = set_devices_from_text(str(body.get("text", "")))
                if errors:
                    return self.send(400, {"error": " ".join(errors)})
            elif path == "/api/settings":
                if "auto_arm" in body:
                    CONFIG["auto_arm"] = bool(body["auto_arm"])
                if "gentle" in body:
                    CONFIG["gentle"] = bool(body["gentle"])
                if body.get("look") in LOOKS:
                    CONFIG["look"] = body["look"]
                if isinstance(body.get("mark_buttons"), list):
                    CONFIG["mark_buttons"] = [str(x)[:30].strip() for x in body["mark_buttons"] if str(x).strip()][:8]
                if "armed" in body:
                    CONFIG["armed"] = bool(body["armed"])
                    rolling = bool(rolling_decks()[1])
                    auto = CONFIG.get("auto_arm", True)
                    AUTO["rolling"] = CONFIG["armed"] and rolling
                    AUTO["suppress"] = bool(auto and rolling and not CONFIG["armed"])
                    log("Monitor", "info", "Armed by hand: alert on any deck that is not recording" if CONFIG["armed"]
                        else ("Disarmed by hand. Auto-arm resumes after all decks stop" if AUTO["suppress"] else "Disarmed"))
                if "show_length" in body:
                    raw = str(body["show_length"]).strip()
                    try:
                        if not raw:
                            mins = 0
                        elif ":" in raw:
                            h, m = raw.split(":", 1)
                            mins = int(h or 0) * 60 + int(m or 0)
                        else:
                            mins = int(round(float(raw) * 60))
                        if not 0 <= mins <= 48 * 60:
                            raise ValueError
                    except ValueError:
                        return self.send(400, {"error": "Planned record length should be hours:minutes, such as 3:00, or blank."})
                    CONFIG["show_minutes"] = mins
                if "media_warn_min" in body:
                    try:
                        CONFIG["media_warn_min"] = max(0, min(600, int(body["media_warn_min"])))
                    except (TypeError, ValueError):
                        return self.send(400, {"error": "Minutes-left warning must be a number from 0 to 600."})
                if "media_warn_pct" in body:
                    try:
                        CONFIG["media_warn_pct"] = max(1, min(90, int(body["media_warn_pct"])))
                    except (TypeError, ValueError):
                        return self.send(400, {"error": "Media warning must be a number from 1 to 90."})
            elif path == "/api/record":
                want = bool(body.get("on"))
                try:
                    REC.start() if want else REC.stop()
                except OSError as e:
                    return self.send(400, {"error": "Could not create the file for deck readings: %s" % e})
                CONFIG["record"] = want
            elif path == "/api/deck":
                d = next((x for x in CONFIG["devices"] if x["id"] == str(body.get("id"))), None)
                if not d:
                    return self.send(404, {"error": "That deck is no longer in the list."})
                if "expect" in body:
                    d["expect"] = bool(body["expect"])
                if "ignore" in body and isinstance(body["ignore"], list):
                    d["ignore"] = [str(p) for p in body["ignore"]][:100]
                if "tc_check" in body:
                    d["tc_check"] = bool(body["tc_check"])
                if "compare" in body:
                    d["compare"] = bool(body["compare"])
                if "compare_audio" in body:
                    d["compare_audio"] = bool(body["compare_audio"])
                new_name = " ".join(str(body.get("name", "")).split())[:60]
                if new_name and new_name != d["name"]:
                    log(new_name, "info", "Renamed from %s" % d["name"])
                    d["name"] = new_name
                deck = DECKS.get(d["id"])
                if body.get("dismiss") and deck:
                    with deck.lock:
                        vals = dict(deck.values)
                    now_raised = {p: vals[p]["value"] for p in FLAGS
                                  if p in vals and (decode_alarm(vals[p]["value"]) or (False,))[0]}
                    d["dismissed"] = now_raised
                    log(d["name"], "info", "%d alarm%s cleared on the monitor, still held on the deck" % (len(now_raised), "" if len(now_raised) == 1 else "s"))
                if body.get("undismiss"):
                    d["dismissed"] = {}
                    log(d["name"], "info", "Hidden alarms shown again")
                if body.get("rescan") and deck:
                    deck.rescan = True
            else:
                return self.send(404, {"error": "not found"})
            save_config()
            sync_decks()
        self.send(200, {"ok": True})


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#fbfaf8" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0e0c0b" media="(prefers-color-scheme: dark)">
<title>Ki Pro Monitor</title>
<style>
:root{
  color-scheme:light dark;
  --bg:#fbfaf8; --text:#1c1a17; --dim:#6d6559; --box:#f2efe9; --box2:#e9e5dc; --line:#e3ded4; --field:#ffffff;
  --red:#c2311d; --red-text:#b02a17; --red-bg:#fbe7e2; --red-flash:#f4c9bf;
  --amber:#f0b429; --amber-ink:#3b2a00; --amber-text:#8a5a00; --green:#2f8a4a;
  --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
  --mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace;
}
@media (prefers-color-scheme:dark){:root{
  --bg:#0e0c0b; --text:#f8f5ef; --dim:#a59c8f; --box:#1d1a17; --box2:#26221e; --line:#302b25; --field:#141210;
  --red:#d8432f; --red-text:#f0806e; --red-bg:#2b1410; --red-flash:#4a1c15;
  --amber:#e8ad32; --amber-ink:#2a1c00; --amber-text:#e8ad32; --green:#62b874;
}}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--text);font:16px/1.4 var(--sans);-webkit-text-size-adjust:100%}
button{font:inherit;color:inherit;background:var(--box);border:1px solid var(--line);border-radius:6px;padding:9px 14px;cursor:pointer;min-height:42px}
button:focus-visible,textarea:focus-visible,input:focus-visible{outline:2px solid var(--text);outline-offset:2px}
button.on{background:var(--red);border-color:var(--red);color:#fff;font-weight:700}
button.quiet{background:none}
input[type=checkbox]{accent-color:var(--text)}
header{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--line);padding:12px;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
#counts{flex:1 1 180px;font-size:1.2rem;font-weight:700;letter-spacing:-.02em;min-width:0}
#mlamp,.ear{display:none}
#counts small{display:block;color:var(--dim);font-weight:400;font-size:.875rem;letter-spacing:0}
#banner{display:none;margin:12px 12px 0;padding:12px 14px;border-radius:6px;background:var(--red);color:#fff;font-weight:700;font-size:1.05rem;align-items:center;gap:12px;justify-content:space-between}
#banner.show{display:flex}
#banner button{background:#fff;color:#8f2212;border:0;font-weight:700}
#link{display:none;margin:12px 12px 0;padding:12px 14px;border-radius:6px;background:var(--amber);color:var(--amber-ink);font-weight:700}
#wall{display:grid;grid-template-columns:repeat(auto-fill,minmax(158px,1fr));gap:10px;padding:12px}
.deck{background:var(--box);border:2px solid var(--line);border-radius:6px;display:flex;flex-direction:column;min-height:132px;cursor:pointer;text-align:left;padding:0;overflow:hidden}
.deck .body{padding:10px 11px 7px;flex:1;display:flex;flex-direction:column;gap:5px;min-width:0}
.state{display:flex;align-items:center;gap:7px;font-weight:700;padding:9px 11px 0}
.lamps,.screw,.tcseg,.spec,.whys{display:none}
.dot{width:10px;height:10px;border-radius:50%;background:var(--dim);flex:none}
.rec .dot{background:var(--red)}
.tc{font-size:1.25rem;font-weight:600;letter-spacing:-.01em;font-variant-numeric:tabular-nums}
.clip{color:var(--dim);font-size:.85rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.media{display:flex;align-items:center;gap:7px;font-size:.85rem;color:var(--dim);font-variant-numeric:tabular-nums}
.bar{flex:1;height:6px;background:var(--line);border-radius:3px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--green)}
.bar.low i{background:var(--amber)} .bar.out i{background:var(--red)}
.note{font-size:.8rem;color:var(--dim)}
.fmt{font-size:.88rem;font-weight:600;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.codec{font-size:.8rem;color:var(--dim);overflow-wrap:anywhere}
.why{font-size:.9rem;font-weight:700;line-height:1.25;overflow-wrap:anywhere}
/* the name strip carries the deck's alert colour */
.umd{background:var(--box2);border-top:1px solid var(--line);padding:7px 11px;font-weight:700;display:flex;justify-content:space-between;align-items:flex-end;gap:8px}
.umd span:first-child{overflow-wrap:anywhere;line-height:1.2}
.umd :is(b,i){font:inherit}
.umd span:last-child{color:var(--dim);font-weight:400;font-size:.8rem;font-variant-numeric:tabular-nums;white-space:nowrap}
.deck.warn{border-color:var(--amber)} .deck.warn .umd{background:var(--amber);border-color:var(--amber);color:var(--amber-ink)} .deck.warn .umd span:last-child{color:var(--amber-ink)}
.deck.crit{border-color:var(--red);background:var(--red-bg)} .deck.crit .umd{background:var(--red);border-color:var(--red);color:#fff} .deck.crit .umd span:last-child{color:#fff}
.deck.crit.fresh{animation:flash 1s steps(2,jump-none) infinite}
.deck.wait{opacity:.6}
@keyframes flash{50%{background:var(--red-flash)}}
@media (prefers-reduced-motion:reduce){.deck.crit.fresh{animation:none}}
#empty{padding:40px 16px;text-align:center;color:var(--dim);font-size:1.05rem}
section{padding:0 12px 24px}
h2{font-size:1.05rem;margin:18px 0 6px;letter-spacing:-.01em}
#log{font-size:.9rem;line-height:1.5}
#demo{border-bottom:1px solid var(--line)}
#demo[hidden],#dpanel[hidden]{display:none}
#dbar{display:flex;flex-wrap:wrap;gap:6px 8px;align-items:center;padding:8px 12px;color:#1d1a17;
  background:repeating-linear-gradient(-45deg,#f0b429 0 14px,#e2a51c 14px 28px)}
#dbar b{font-weight:800;letter-spacing:.14em;text-transform:uppercase;background:#1d1a17;color:#f0b429;padding:3px 9px;border-radius:3px}
#dbar span{font-weight:600;margin-right:auto;background:rgba(240,180,41,.85);padding:2px 6px;border-radius:3px}
#dbar button{min-height:0;padding:6px 11px;background:#1d1a17;color:#f2efe9;border:1px solid #000;box-shadow:none}
#dpanel{padding:8px 12px 10px;background:var(--box)}
#dpanel div{display:flex;flex-wrap:wrap;gap:5px;align-items:center;margin:4px 0}
#dpanel span{width:8.5rem;font-weight:600;font-size:.9rem}
#dpanel button{min-height:0;padding:4px 9px;font-size:.8rem}
#dpanel button.on{background:var(--amber);border-color:var(--amber);color:var(--amber-ink);font-weight:700}
[data-look=rack] #dpanel{background:#232527}
[data-look=rack] #dpanel button.on{background:#f0b429;color:#1d1a17}
#marks{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:flex-start;padding:10px 12px;border-bottom:1px solid var(--line)}
#marks[hidden]{display:none}
#mbtns{display:flex;flex-wrap:wrap;gap:6px}
#mlist{flex:1 1 320px;min-width:0;font-size:.9rem}
#mlist div{display:flex;gap:10px;align-items:center;padding:2px 0}
#mlist time,#mlist .mtc{color:var(--dim);font-variant-numeric:tabular-nums;flex:none}
#mlist .mtc{color:var(--text);font-weight:600}
#mlist b{flex:none}
#mlist input{flex:1 1 140px;min-width:90px;font:inherit;color:inherit;background:none;border:0;border-bottom:1px dashed var(--line);padding:2px 0}
#mlist .mx{flex:none;min-height:0;padding:0 7px;background:none;border:0;color:var(--dim);box-shadow:none}
#marks>a{color:var(--dim);font-size:.85rem;align-self:center}
[data-look=rack] #marks{background:linear-gradient(#2b2d30,#232527);border-bottom:1px solid #000;box-shadow:inset 0 1px 0 rgba(255,255,255,.06)}
[data-look=rack] #mlist{font-family:var(--mono,ui-monospace,Menlo,monospace);font-size:.82rem;color:#d8d4ca}
[data-look=rack] #mlist .mtc{color:#f0b24a}
[data-look=rack] #marks>a{font-family:var(--cond);text-transform:uppercase;letter-spacing:.16em;font-size:.72rem}
#log div{display:flex;gap:10px;border-top:1px solid var(--line);padding:4px 0}
#log time{color:var(--dim);flex:none;font-variant-numeric:tabular-nums}
#log .crit{color:var(--red-text)} #log .warn{color:var(--amber-text)} #log .ok{color:var(--green)}
#ver{color:var(--dim);font-size:.8rem;padding:0 12px 24px}
dialog{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:6px;width:min(500px,94vw);max-height:88vh;padding:14px 16px;font-size:.92rem}
dialog button{min-height:36px;padding:6px 12px}
dialog h2{font-size:.95rem;margin:14px 0 4px}
dialog details{border-top:1px solid var(--line);margin-top:10px;padding-top:2px}
dialog summary{cursor:pointer;font-weight:700;padding:7px 0}
.lbl{display:block;color:var(--dim);font-size:.85rem;margin:10px 0 3px}
.hint{font-size:.82rem !important;margin:4px 0 6px !important}
.kv{padding:5px 0;border-top:1px solid var(--line)} .kv small{display:block;color:var(--dim)}
.readout{margin:0 0 8px} .readout div{font-weight:700;padding:2px 0} .readout .crit{color:var(--red-text)} .readout .warn{color:var(--amber-text)}
.full b{color:var(--text)}
dialog input[type=text],#range{background:var(--field);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:8px 10px;font-size:16px;width:100%}
dialog::backdrop{background:rgba(14,12,11,.6)}
dialog h3{margin:0 0 8px;font-size:1.1rem;letter-spacing:-.02em}
dialog p{color:var(--dim);margin:6px 0 8px;font-size:.9rem}
.drow{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,10.5rem) auto;gap:6px;margin-bottom:6px}
.drow button{padding:9px 12px}
textarea,input[type=number],.drow input,#nm{width:100%;background:var(--field);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:10px;font-family:var(--mono);font-size:16px}
textarea{min-height:170px}
dialog input[type=number],dialog textarea{padding:8px 10px}
.row{display:flex;gap:8px;justify-content:flex-end;margin-top:12px;flex-wrap:wrap}
.err{color:var(--red-text);font-weight:600;margin-top:8px}
label.chk{display:flex;gap:10px;align-items:flex-start;padding:7px 0;border-top:1px solid var(--line);line-height:1.3}
label.chk small{font-size:.8rem}
label.chk input{width:20px;height:20px;flex:none;margin-top:1px}
label.chk small{display:block;color:var(--dim)}
#cols{display:none}
#found{margin-top:8px;color:var(--dim);font-size:.95rem}
small.pid{font-family:var(--mono);font-size:.72rem;overflow-wrap:anywhere}
select{font:inherit;color:inherit;background:var(--field);border:1px solid var(--line);border-radius:6px;padding:9px;width:100%}

/* ---------- look: Rack. Faceplates: a tally bar on top, an amber timecode window, alarm lamps, and board tape for the name ---------- */
html[data-look=rack]{color-scheme:dark;
  --bg:#1b1c1e; --text:#e9e6df; --dim:#aaa79e; --box:#35383b; --box2:#f3f0e6; --line:#101112; --field:#17181a;
  --red:#e5351f; --red-text:#ff9d8d; --red-bg:#4a2320; --red-flash:#7a2f28;
  --amber:#ffb000; --amber-ink:#1d1400; --amber-text:#ffc040; --green:#46d160;
  --cond:"Avenir Next Condensed","Roboto Condensed","Arial Narrow","Helvetica Neue",Arial,sans-serif}
[data-look=rack] :is(button,.deck,dialog,#banner,#link,textarea,input,select){border-radius:3px}
[data-look=rack] button{background:linear-gradient(#474a4e,#34373a);box-shadow:inset 0 1px 0 rgba(255,255,255,.1);font-family:var(--cond);text-transform:uppercase;letter-spacing:.06em;font-size:.82rem}
[data-look=rack] button.on{background:var(--red)}
/* the alert banner is an annunciator: a flashing lamp, a red readout, and a lit button to acknowledge */
[data-look=rack] #banner{margin:10px 12px 0;padding:8px 10px;gap:10px;border-radius:2px;border:1px solid #0c0d0e;color:inherit;font-weight:400;
  background:repeating-linear-gradient(0deg,rgba(255,255,255,.022) 0 1px,transparent 1px 3px),linear-gradient(#3d4044,#2b2d30);box-shadow:inset 0 1px 0 rgba(255,255,255,.13),0 2px 0 #0a0a0b}
[data-look=rack] #banner::before{content:"";flex:none;width:18px;height:18px;border-radius:50%;border:2px solid #000;background:var(--red);box-shadow:0 0 12px var(--red);animation:lamp 1s steps(2,jump-none) infinite}
[data-look=rack] #bmsg{flex:1;min-width:0;font-family:var(--mono);font-size:1rem;letter-spacing:.06em;text-transform:uppercase;color:#ff6a52;text-shadow:0 0 7px rgba(255,70,40,.6);
  background:#0b0807;border:1px solid #000;border-radius:2px;padding:8px 12px;box-shadow:inset 0 0 8px #000}
[data-look=rack] #banner button{background:linear-gradient(#ff5d47,#c22a17);color:#fff;border:1px solid #000;font-weight:700;box-shadow:inset 0 1px 0 rgba(255,255,255,.4),0 0 10px rgba(255,70,40,.45)}
[data-look=rack] #link{margin:10px 12px 0;border:1px solid #000;border-radius:2px;background:#0b0807;color:var(--amber);font-family:var(--mono);font-weight:400;letter-spacing:.05em;text-transform:uppercase;text-shadow:0 0 7px rgba(255,170,0,.5);box-shadow:inset 0 0 8px #000}
/* pop up windows are panels: a plate across the top held by two screws, recessed fields, toggle switches */
[data-look=rack] dialog{border:1px solid #000;border-radius:3px;padding:0 16px 14px;
  background:repeating-linear-gradient(0deg,rgba(255,255,255,.02) 0 1px,transparent 1px 3px),linear-gradient(#3a3d41,#2a2c2f);box-shadow:inset 0 1px 0 rgba(255,255,255,.13),0 24px 70px rgba(0,0,0,.75)}
[data-look=rack] dialog::backdrop{background:rgba(8,8,9,.72)}
[data-look=rack] dialog h3{position:sticky;top:0;z-index:2;margin:0 -16px 12px;padding:9px 34px;background:#1f2123;border-bottom:1px solid #000;font-family:var(--cond);font-size:.84rem;font-weight:600;letter-spacing:.18em;text-transform:uppercase;color:#c3c5c8;
  background-image:radial-gradient(circle at 14px 50%,#b9bcc0 0 1.5px,#5c5f63 2px 4px,transparent 4.6px),radial-gradient(circle at calc(100% - 14px) 50%,#b9bcc0 0 1.5px,#5c5f63 2px 4px,transparent 4.6px)}
[data-look=rack] dialog h2,[data-look=rack] dialog summary,[data-look=rack] .lbl{font-family:var(--cond);text-transform:uppercase;letter-spacing:.13em;font-size:.74rem;font-weight:600;color:#9a9c9f}
[data-look=rack] dialog summary{color:#c3c5c8;padding:8px 10px;margin:0 -2px;background:#232527;border:1px solid #000;border-radius:2px;box-shadow:inset 0 1px 0 rgba(255,255,255,.07)}
[data-look=rack] dialog summary::marker{color:var(--amber)}
[data-look=rack] dialog details{border-top:0;margin-top:8px;padding-top:0}
[data-look=rack] dialog details[open]{padding-bottom:6px}
[data-look=rack] dialog :is(input[type=text],input[type=number],textarea,select){background:#0b0b0a;border:1px solid #000;border-radius:2px;color:var(--text);box-shadow:inset 0 2px 5px #000,0 1px 0 rgba(255,255,255,.06)}
[data-look=rack] dialog :is(input,textarea,select):focus-visible{outline:2px solid var(--amber);outline-offset:1px}
[data-look=rack] dialog :is(label.chk,.kv){border-top-color:rgba(0,0,0,.45)}
[data-look=rack] #nm{font-family:"Marker Felt","Segoe Print","Bradley Hand","Comic Sans MS",casual,cursive;font-weight:700;font-size:1.05rem;color:#17161a;background:linear-gradient(175deg,#f6f2e6,#e6e1d2);border:0;box-shadow:0 1px 2px rgba(0,0,0,.6);transform:rotate(-.6deg);max-width:22rem}
[data-look=rack] .stat{font-family:var(--cond);text-transform:uppercase;letter-spacing:.1em;font-size:.8rem;margin:10px 0 8px}
[data-look=rack] .readout{background:#0b0807;border:1px solid #000;border-radius:2px;padding:7px 10px;box-shadow:inset 0 0 8px #000;font-family:var(--mono);font-size:.84rem}
[data-look=rack] .readout div{font-weight:400}
[data-look=rack] .readout .crit{color:#ff6a52;text-shadow:0 0 7px rgba(255,70,40,.55)}
[data-look=rack] .readout .warn{color:var(--amber);text-shadow:0 0 7px rgba(255,170,0,.45)}
/* a tick box is a small toggle switch that lights amber when on */
[data-look=rack] label.chk input{appearance:none;-webkit-appearance:none;flex:none;width:34px;height:18px;margin-top:1px;border-radius:9px;background:#0b0b0a;border:1px solid #000;box-shadow:inset 0 1px 3px #000;position:relative;cursor:pointer}
[data-look=rack] label.chk input::after{content:"";position:absolute;top:1px;left:1px;width:14px;height:14px;border-radius:50%;background:radial-gradient(circle at 35% 30%,#c9ccd0,#6a6d71 65%,#3a3c3f);transition:left .12s}
[data-look=rack] label.chk input:checked{background:#5a3d00;box-shadow:inset 0 0 6px rgba(255,176,0,.9)}
[data-look=rack] label.chk input:checked::after{left:17px}
[data-look=rack] label.chk input:disabled{opacity:.45;cursor:default}
@media (prefers-reduced-motion:reduce){[data-look=rack] label.chk input::after{transition:none}}
/* recent events come out of a log printer: paper with a torn edge, and a highlighter over what matters */
[data-look=rack] section h2,[data-look=rack] section a,[data-look=rack] #ver{font-family:var(--cond);text-transform:uppercase;letter-spacing:.16em;font-size:.76rem;font-weight:600;color:#85878a}
[data-look=rack] section h2{margin:20px 0 0;padding:5px 10px;max-width:760px;background:#101112;border:1px solid #000;border-radius:2px 2px 0 0;box-shadow:inset 0 2px 5px #000,0 1px 0 rgba(255,255,255,.07)}
[data-look=rack] #log{max-width:748px;margin:0 6px;padding:8px 14px 16px;background:repeating-linear-gradient(90deg,rgba(0,0,0,.025) 0 1px,transparent 1px 5px),linear-gradient(#f6f2e7,#ece7d8);
  color:#1c1b1e;font-family:var(--mono);font-size:.8rem;line-height:1.45;filter:drop-shadow(0 2px 2px rgba(0,0,0,.5));
  -webkit-mask:conic-gradient(from -45deg at bottom,#0000,#000 1deg 89deg,#0000 90deg) 50%/9px 100%;mask:conic-gradient(from -45deg at bottom,#0000,#000 1deg 89deg,#0000 90deg) 50%/9px 100%}
[data-look=rack] #log div{border-top:1px dashed rgba(0,0,0,.13);padding:3px 0}
[data-look=rack] #log div:first-child{border-top:0}
[data-look=rack] #log time{color:#6d685c}
[data-look=rack] #log :is(.crit,.warn,.ok){color:inherit}
[data-look=rack] #log :is(.crit,.warn) span{padding:0 4px;margin-left:-4px;border-radius:2px 5px 3px 6px}
[data-look=rack] #log .warn span{background:linear-gradient(transparent 12%,rgba(255,214,0,.55) 12% 90%,transparent 90%)}
[data-look=rack] #log .crit span{background:linear-gradient(transparent 12%,rgba(255,92,70,.5) 12% 90%,transparent 90%)}
[data-look=rack] #log .ok b{color:#1c6a30}
[data-look=rack] section p{margin:14px 0 0 !important}
/* the master panel across the top */
/* It is one rack unit: black ears with two rack screws each, and a dark face between them */
[data-look=rack] header{background:repeating-linear-gradient(0deg,rgba(255,255,255,.02) 0 1px,transparent 1px 3px),linear-gradient(#34373a,#232527);border-bottom:2px solid #000;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.1);padding:12px 52px;gap:12px;min-height:76px}
[data-look=rack] .ear{display:flex;flex-direction:column;justify-content:space-between;align-items:center;position:absolute;top:0;bottom:0;left:0;width:40px;padding:8px 0;
  background:linear-gradient(90deg,#1c1d1f,#0e0f10);border-right:1px solid #000;box-shadow:inset 0 1px 0 rgba(255,255,255,.1),inset -1px 0 0 rgba(255,255,255,.05)}
[data-look=rack] .ear.r{left:auto;right:0;border-right:0;border-left:1px solid #000;background:linear-gradient(270deg,#1c1d1f,#0e0f10);box-shadow:inset 0 1px 0 rgba(255,255,255,.1),inset 1px 0 0 rgba(255,255,255,.05)}
/* rack screws as on a road case: a black ear with two round truss-head screws, each with a clear cross cut in it */
[data-look=rack] .ear b{position:relative;width:23px;height:23px;border-radius:50%;background:radial-gradient(circle at 40% 32%,#e3e5e7,#b3b6ba 50%,#85888c 100%);
  box-shadow:inset 0 0 0 1px rgba(255,255,255,.3),inset 0 -2px 3px rgba(0,0,0,.28),0 1px 3px rgba(0,0,0,.95),0 0 0 1.5px #000;transform:rotate(18deg)}
[data-look=rack] .ear b::before,[data-look=rack] .ear b::after{content:"";position:absolute;left:50%;top:50%;width:13px;height:3.4px;margin:-1.7px 0 0 -6.5px;border-radius:1.7px;
  background:#1a1b1d;box-shadow:inset 0 1px 1.5px #000,0 .6px 0 rgba(255,255,255,.55)}
[data-look=rack] .ear b::after{transform:rotate(90deg)}
[data-look=rack] .ear b:last-child{transform:rotate(-31deg)}
[data-look=rack] .ear.r b{transform:rotate(52deg)}
[data-look=rack] .ear.r b:last-child{transform:rotate(-8deg)}
/* the switches are dark keycaps with a real edge to them. Arm and Sound carry a small lamp that lights when on */
[data-look=rack] header button{min-height:42px;padding:6px 13px;border:1px solid #000;border-radius:3px;color:#d9d7d0;font-family:var(--cond);font-weight:700;font-size:.78rem;letter-spacing:.1em;
  background:linear-gradient(#4b4e52,#35383b 55%,#2b2d30);box-shadow:inset 0 1px 0 rgba(255,255,255,.2),inset 0 -3px 0 rgba(0,0,0,.35),0 2px 0 #0b0b0c,0 3px 5px rgba(0,0,0,.45)}
[data-look=rack] header button:active{transform:translateY(1px);box-shadow:inset 0 1px 0 rgba(255,255,255,.2),inset 0 -1px 0 rgba(0,0,0,.35),0 1px 0 #0b0b0c}
[data-look=rack] header :is(#arm,#snd)::before{content:"";display:inline-block;width:7px;height:7px;margin-right:8px;border-radius:50%;vertical-align:1px;background:#17130f;box-shadow:0 0 0 1.5px #0a0a0a,0 1px 0 2px rgba(255,255,255,.08)}
[data-look=rack] header #arm[aria-pressed=true]{color:#fff;background:linear-gradient(#e2412c,#b92815 55%,#971e0f)}
[data-look=rack] header #arm[aria-pressed=true]::before{background:#ffd9d2;box-shadow:0 0 0 1.5px #0a0a0a,0 0 8px 2px #ffb4a8}
[data-look=rack] header #snd[aria-pressed=true]::before{background:radial-gradient(circle at 35% 30%,#fff3c4,#ffb000 60%);box-shadow:0 0 0 1.5px #0a0a0a,0 0 8px 1px var(--amber)}
@media (max-width:560px){[data-look=rack] header{padding:10px 34px} [data-look=rack] .ear{width:26px} [data-look=rack] .ear b{width:17px;height:17px} [data-look=rack] .ear b::before,[data-look=rack] .ear b::after{width:9px;height:2.6px;margin:-1.3px 0 0 -4.5px}}
[data-look=rack] #mlamp{display:block;flex:none;width:24px;height:24px;border-radius:50%;border:3px solid #0a0a0b;background:#2a2c2f;outline:2px solid #6c6f73;outline-offset:0}
[data-look=rack][data-master=ok] #mlamp{background:var(--green);box-shadow:0 0 10px var(--green)}
[data-look=rack][data-master=warn] #mlamp{background:var(--amber);box-shadow:0 0 10px var(--amber)}
[data-look=rack][data-master=crit] #mlamp{background:var(--red);box-shadow:0 0 12px var(--red);animation:lamp 1s steps(2,jump-none) infinite}
@keyframes lamp{50%{background:#5a1712;box-shadow:none}}
[data-look=rack] #counts{font-family:var(--mono);font-weight:500;font-size:1.15rem;letter-spacing:.06em;text-transform:uppercase;color:var(--amber);background:#0b0b0a;border:1px solid #000;border-radius:2px;padding:6px 12px;box-shadow:inset 0 0 6px #000}
[data-look=rack] #counts small{font-family:var(--sans);text-transform:none;letter-spacing:0;font-size:.8rem;color:var(--dim)}
/* a faceplate: brushed metal, a strip across the top held by two screws */
[data-look=rack] #wall{grid-template-columns:repeat(auto-fill,minmax(168px,1fr));gap:9px}
[data-look=rack] .deck{border:1px solid #0c0d0e;border-radius:2px;font-family:var(--sans);text-transform:none;letter-spacing:0;font-size:1rem;overflow:hidden;
  background:repeating-linear-gradient(0deg,rgba(255,255,255,.022) 0 1px,transparent 1px 3px),linear-gradient(#3d4044,#2b2d30);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.13),inset 0 -1px 0 rgba(0,0,0,.5),0 2px 0 #0a0a0b}
[data-look=rack] .deck .body{padding:8px 9px 5px;gap:4px}
[data-look=rack] .state{justify-content:space-between;font-family:var(--cond);text-transform:uppercase;font-size:.8rem;font-weight:600;letter-spacing:.2em;color:#8d8f93;
  background:#1f2123;border-bottom:1px solid #000;padding:3px 5px;border-radius:1px 1px 0 0}
[data-look=rack] .state.rec{background:var(--red);color:#fff;font-weight:800;box-shadow:inset 0 -6px 8px -6px rgba(0,0,0,.45)}
[data-look=rack] .dot{display:none}
[data-look=rack] .screw{display:block;flex:none;width:9px;height:9px;border-radius:50%;background:radial-gradient(circle at 35% 30%,#b9bcc0,#5c5f63 60%,#2c2e30);box-shadow:0 0 0 1px rgba(0,0,0,.6);position:relative;transform:rotate(var(--s1))}
[data-look=rack] .screw:last-child{transform:rotate(var(--s2))}
[data-look=rack] .screw::after{content:"";position:absolute;left:1px;right:1px;top:3.75px;height:1.5px;background:#17181a}
/* the timecode window: seven segment digits behind smoked glass */
[data-look=rack] .tc{order:1;background:#090807;border:1px solid #000;border-radius:2px;padding:6px 8px 5px;box-shadow:inset 0 2px 7px #000,0 1px 0 rgba(255,255,255,.07);line-height:0}
[data-look=rack] .tc span{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
[data-look=rack] .tcseg{display:block;width:100%;max-width:230px;margin:0 auto;height:auto;transform:skewX(-5deg);filter:drop-shadow(0 0 2.5px rgba(255,160,0,.55))}
[data-look=rack] .tcseg polygon{fill:#1d1404}
[data-look=rack] .tcseg .on{fill:#ffb21a}
/* a warning is a few words on the tile. The full sentence is in the view you get by choosing the tile */
[data-look=rack] .why{display:none}
[data-look=rack] .whys{order:2;display:flex;flex-direction:column;gap:1px;font-family:var(--cond);font-size:.86rem;font-weight:700;letter-spacing:.07em;text-transform:uppercase;line-height:1.2}
.clr{order:2;align-self:flex-start;margin-top:3px;padding:2px 9px;border:1px solid currentColor;border-radius:3px;font-size:.72rem;font-weight:700;letter-spacing:.08em;text-transform:uppercase;cursor:pointer;opacity:.8}
.clr:hover,.clr:focus-visible{opacity:1;background:rgba(255,255,255,.12)}
[data-look=rack] .whys .warn{color:var(--amber)} [data-look=rack] .whys .crit{color:#fff}
[data-look=rack] .deck:not(.crit) .whys .crit{color:var(--red-text)}
[data-look=rack] .whys .more{color:var(--dim);font-weight:400;text-transform:none;letter-spacing:0;font-family:var(--sans);font-size:.74rem}
/* one short line for format, codec and audio. A part that differs from most decks is amber */
[data-look=rack] .spec{order:3;display:flex;flex-wrap:wrap;gap:1px 9px;font-size:.82rem;font-weight:600;color:var(--text);font-variant-numeric:tabular-nums}
[data-look=rack] .spec span{white-space:nowrap}
[data-look=rack] .spec .odd{color:var(--amber)}
[data-look=rack] .fmtbox{order:3}
[data-look=rack] .fmtbox>:not(.fin),[data-look=rack] .note.aud,[data-look=rack] .clip{display:none}
[data-look=rack] .codec,[data-look=rack] .clip{font-size:.78rem;color:var(--dim)}
[data-look=rack] .clip{order:4}
[data-look=rack] .media{order:5;font-size:.78rem}
[data-look=rack] .note{order:6;font-size:.74rem;color:#8f8c84}
.note.amb{color:var(--amber-text)}
[data-look=rack] .note.amb{order:2;font-family:var(--cond);font-size:.84rem;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--amber)}
[data-look=rack] .bar{height:8px;border-radius:1px;background:#0b0b0a;border:1px solid #000}
[data-look=rack] .bar i{background-image:repeating-linear-gradient(90deg,transparent 0 6px,#0b0b0a 6px 8px)}
/* alarm lamps: round LEDs in a bezel, with the label printed on the metal underneath */
[data-look=rack] .lamps{order:9;display:flex;gap:6px;margin-top:auto;padding:6px 1px 0}
[data-look=rack] .lamps span{display:flex;flex-direction:column;align-items:center;gap:2px;font-family:var(--cond);font-size:.62rem;font-weight:600;letter-spacing:.1em;color:#8b8d90}
[data-look=rack] .lamps i{width:8px;height:8px;border-radius:50%;background:radial-gradient(circle at 35% 30%,#4a4034,#1c1814);box-shadow:0 0 0 1.5px #0a0a0a,0 1px 0 2px rgba(255,255,255,.08)}
[data-look=rack] .lamps .warn{color:var(--amber)} [data-look=rack] .lamps .crit{color:#fff}
[data-look=rack] .lamps .ok i{background:radial-gradient(circle at 35% 30%,#d6ffd9,#35c653 55%,#157a2b);box-shadow:0 0 0 1.5px #0a0a0a,0 0 5px rgba(60,220,90,.55)}
[data-look=rack] .lamps .warn i{background:radial-gradient(circle at 35% 30%,#fff3c4,#ffb000 55%,#a86a00);box-shadow:0 0 0 1.5px #0a0a0a,0 0 8px 1px var(--amber)}
[data-look=rack] .lamps .crit i{background:radial-gradient(circle at 35% 30%,#ffd9d2,#ff3a22 55%,#8f1608);box-shadow:0 0 0 1.5px #0a0a0a,0 0 9px 2px #ff3a22}
/* the name: a torn strip of white board tape, written on in marker, stuck on a little crooked */
[data-look=rack] .deck .umd{background:none;border:0;padding:5px 7px 6px;align-items:flex-end;gap:3px 6px;color:inherit;flex-wrap:wrap}
[data-look=rack] .deck .umd span:first-child{font-family:"Marker Felt","Segoe Print","Bradley Hand","Comic Sans MS",casual,cursive;font-weight:700;font-size:calc(1.04rem*var(--fs,1));line-height:1.16;text-transform:none;color:#17161a;flex:0 1 auto;min-width:0;
  background:repeating-linear-gradient(90deg,rgba(0,0,0,.03) 0 1px,transparent 1px 4px),linear-gradient(175deg,var(--tape,#f6f2e6),#e6e1d2);padding:4px var(--pad,13px) 5px 11px;max-width:100%;overflow-wrap:normal;
  margin-bottom:var(--lift,0);transform:rotate(var(--tilt,0deg));transform-origin:left center;filter:drop-shadow(0 1px 1px rgba(0,0,0,.55));clip-path:var(--tear)}
[data-look=rack] .deck .umd span:first-child{cursor:text}
#tapeEdit{position:absolute;z-index:4;font:700 1.04rem/1.16 "Marker Felt","Segoe Print","Bradley Hand","Comic Sans MS",casual,cursive;color:#17161a;background:#f6f2e6;
  border:0;border-radius:1px;padding:4px 10px;outline:2px solid var(--amber);outline-offset:1px;box-shadow:0 2px 6px rgba(0,0,0,.6)}
[data-look=rack] .umd b{display:inline-block;white-space:nowrap;font-weight:inherit}
[data-look=rack] .umd i{display:inline-block;font-style:normal;margin-right:var(--k);opacity:var(--o);transform:translateY(var(--y)) rotate(var(--r)) scale(var(--z))}
[data-look=rack] .deck .umd span:last-child{font-family:var(--mono);font-size:.62rem;color:#77797c;font-weight:400;padding-bottom:2px;flex:none;margin-left:auto}
.deck .umd span:last-child{cursor:pointer}
.deck .umd span:last-child:hover{text-decoration:underline;color:var(--text)}
[data-look=rack] .deck.warn{border-color:var(--amber);box-shadow:inset 0 0 0 1px var(--amber),0 2px 0 #0a0a0b}
[data-look=rack] .deck.crit{border-color:var(--red);box-shadow:inset 0 0 0 1px var(--red),0 2px 0 #0a0a0b;
  background:repeating-linear-gradient(0deg,rgba(255,255,255,.022) 0 1px,transparent 1px 3px),linear-gradient(#5a2520,#431b17)}
[data-look=rack] .deck.crit.fresh{animation:rackflash 1s steps(2,jump-none) infinite}
@keyframes rackflash{50%{background:linear-gradient(#8a3027,#6a241d)}}
@media (prefers-reduced-motion:reduce){[data-look=rack] .deck.crit.fresh,[data-look=rack][data-master=crit] #mlamp{animation:none}}

/* ---------- look: Table. One row per deck, no tiles ---------- */
html[data-look=table]{--bg:#fff; --text:#111; --dim:#666; --box:#f3f3f3; --line:#dcdcdc; --field:#fff;
  --red:#c62828; --red-text:#b71c1c; --red-bg:#fdecea; --red-flash:#f8c9c4;
  --amber:#f2a900; --amber-ink:#2b1d00; --amber-text:#8a5a00; --amber-bg:#fff6dc; --green:#2e7d32}
@media (prefers-color-scheme:dark){html[data-look=table]{--bg:#111; --text:#eee; --dim:#999; --box:#1e1e1e; --line:#2e2e2e; --field:#161616;
  --red:#e5503c; --red-text:#ff8a78; --red-bg:#2c1512; --red-flash:#4d1e19;
  --amber:#e8ad32; --amber-ink:#2a1c00; --amber-text:#e8ad32; --amber-bg:#2a2108; --green:#66bb6a}}
[data-look=table] #wall{display:block;padding:0 0 8px}
[data-look=table] #cols{display:grid;color:var(--dim);font-size:.78rem;padding:10px 12px 4px 16px;border-bottom:1px solid var(--line)}
[data-look=table] :is(#cols,.deck){grid-template-columns:minmax(8rem,1.3fr) 5rem 8rem minmax(9rem,1.2fr) minmax(5rem,.8fr) 8.5rem minmax(8rem,1.5fr);column-gap:14px;align-items:center}
[data-look=table] .deck{display:grid;width:100%;min-height:0;border:0;border-bottom:1px solid var(--line);border-left:4px solid transparent;border-radius:0;background:none;padding:7px 12px;overflow:visible}
[data-look=table] :is(.body,.umd){display:contents}
[data-look=table] .deck .umd{color:inherit}
[data-look=table] .umd span:first-child{grid-column:1;grid-row:1;font-weight:600}
[data-look=table] .deck .umd span:last-child{grid-column:1;grid-row:2;color:var(--dim)}
[data-look=table] .state{grid-column:2;grid-row:1;padding:0}
[data-look=table] .tc{grid-column:3;grid-row:1;font-size:1rem}
[data-look=table] .fmtbox{grid-column:4;grid-row:1/span 2}
[data-look=table] .clip{grid-column:5;grid-row:1}
[data-look=table] .media{grid-column:6;grid-row:1}
[data-look=table] .note{grid-column:6;grid-row:2}
[data-look=table] .why{grid-column:7;grid-row:1}
[data-look=table] .note.hid{grid-column:7;grid-row:2}
[data-look=table] .deck.warn{border-left-color:var(--amber);background:var(--amber-bg)}
[data-look=table] .deck.warn .why{color:var(--amber-text)}
[data-look=table] .deck.crit{border-left-color:var(--red);background:var(--red-bg)}
[data-look=table] .deck.crit .why{color:var(--red-text)}
@media (max-width:700px){
  [data-look=table] #cols,[data-look=table] .clip,[data-look=table] .deck .umd span:last-child{display:none}
  [data-look=table] .deck{grid-template-columns:1fr auto auto;row-gap:3px}
  [data-look=table] .fmtbox{grid-column:1/-1;grid-row:2}
  [data-look=table] .media{grid-column:1/-1;grid-row:3}
  [data-look=table] .note{grid-column:1/-1;grid-row:4}
  [data-look=table] .why{grid-column:1/-1;grid-row:5}
  [data-look=table] .note.hid{grid-column:1/-1;grid-row:6}
}
</style></head><body>
<header>
  <i class="ear" aria-hidden="true"><b></b><b></b></i><i class="ear r" aria-hidden="true"><b></b><b></b></i>
  <span id="mlamp" aria-hidden="true"></span>
  <div id="counts">Connecting…</div>
  <button id="arm" aria-pressed="false">Arm</button>
  <button id="snd" aria-pressed="false">Sound off</button>
  <button id="pre" class="quiet">Pre-show check</button>
  <button id="edit" class="quiet">Decks</button>
</header>
<div id="demo" hidden><div id="dbar"><b>Demo</b><span>Pretend decks. Nothing here is real.</span>
  <button data-demo="rec" data-v="1">Roll all</button><button data-demo="rec" data-v="0">Stop all</button><button data-demo="reset" data-v="1">Reset</button>
  <button id="dmore" aria-expanded="false">Make things go wrong</button><button id="dleave">Leave demo</button></div>
  <div id="dpanel" hidden></div></div>
<div id="link">Lost contact with the monitor computer. This screen is not live.</div>
<div id="banner"><span id="bmsg"></span><button id="ack">Acknowledge</button></div>
<div id="marks" hidden><div id="mbtns"></div><div id="mlist"></div><a href="/log" id="mlink">Show log</a></div>
<div id="cols"><span>Deck</span><span>State</span><span>Timecode</span><span>Format</span><span>Clip</span><span>Media</span><span>Alerts</span></div>
<main id="wall"></main>
<div id="empty" hidden><p>No decks yet.</p><button id="find0">Find Ki Pros on this network</button><button id="demo0" class="quiet">No Ki Pro here? Try it with pretend decks</button></div>
<section><h2>Recent events</h2><div id="log"></div>
<p style="margin:12px 0 0"><a href="/report" style="color:var(--text)">Show report: every record and alert, by day</a></p>
<p style="margin:12px 0 0"><a href="/log" style="color:var(--text)">Show log: marks with timecode, for the editor</a></p></section>
<div id="ver"></div>

<dialog id="dlgDecks"><h3>Decks</h3>
  <p id="rowsHelp" class="hint">Name and IP address. Tiles appear in this order.</p>
  <div id="rows"></div>
  <div class="row" id="rowsBtns" style="justify-content:flex-start;margin-top:4px"><button id="addRow" type="button">Add deck</button><button id="asText" type="button" class="quiet">Paste a list instead</button></div>
  <div id="txtBox" hidden><p>One deck per line: name, then a comma, then the IP address.</p>
  <textarea id="txt" spellcheck="false" placeholder="Ultra 1, 192.168.10.101&#10;Ultra 2, 192.168.10.102&#10;GO A, 192.168.10.121"></textarea>
  <div class="row" style="justify-content:flex-start"><button id="asRows" type="button" class="quiet">Back to the list</button></div></div>
  <div class="row" style="justify-content:flex-start;align-items:center;margin-top:8px">
    <button id="find">Find Ki Pros on this network</button>
    <input id="range" type="text" inputmode="decimal" placeholder="192.168.1" aria-label="Network to search, first three numbers" style="flex:1;min-width:8rem">
  </div>
  <div id="found"></div>
  <details><summary>Warnings and show length</summary>
  <label class="lbl" for="warn">Warn when media is down to this percent</label>
  <input id="warn" type="number" min="1" max="90" inputmode="numeric">
  <label class="lbl" for="warnmin">Warn when a drive has this many minutes left (0 is off)</label>
  <input id="warnmin" type="number" min="0" max="600" inputmode="numeric">
  <label class="lbl" for="plan">Planned record length, as hours:minutes. For example 3:00 is three hours</label>
  <input id="plan" type="text" placeholder="Off. Nothing set" autocomplete="off">
  <label class="chk"><input type="checkbox" id="auto"><span>Arm automatically<small>Arms when the decks roll, disarms when they all stop.</small></span></label>
  <label class="chk"><input type="checkbox" id="gentle"><span>Go gentle on the decks<small>Asks each deck for timecode about twice a second, not twelve. Timecode on the page is a little less exact.</small></span></label>
  </details>
  <details><summary>Look</summary>
  <label class="lbl" for="look">For everyone viewing</label>
  <select id="look"><option value="rack">Rack</option><option value="table">Table</option></select>
  </details>
  <details><summary>Save deck readings, for testing</summary>
  <p class="hint">Keeps a file of everything the decks report, so the monitor can be tested later without them. It only reads.</p>
  <div class="row" style="justify-content:flex-start;margin-top:0"><button id="rec" type="button">Start saving</button></div>
  <p id="recInfo" class="hint"></p>
  <div id="recFiles"></div>
  </details>
  <p class="hint" id="demoLine" style="margin-top:14px">No Ki Pro here? <button id="demoGo" type="button" class="quiet" style="min-height:0;padding:4px 10px">Try it with pretend decks</button></p>
  <div class="err" id="err"></div>
  <div class="row"><button class="quiet" id="cancel">Cancel</button><button id="save">Save</button></div>
</dialog>
<dialog id="dlgDeck"><h3 id="dName"></h3><div id="dBody"></div>
  <div class="row"><button class="quiet" id="rescan">Re-read deck parameters</button><button id="close">Close</button></div>
</dialog>

<dialog id="dlgPre"><h3>Pre-show check</h3>
  <label class="lbl" for="plan2">Planned record length, as hours:minutes. For example 3:00 is three hours</label>
  <div class="row" style="justify-content:flex-start;margin-top:0;flex-wrap:nowrap"><input id="plan2" type="text" placeholder="Off. Nothing set" autocomplete="off" style="max-width:11rem"><button id="planSet" type="button">Set</button></div>
  <p class="hint" id="planMsg">Each deck then says whether its drives will last.</p>
  <div id="preBody"></div>
  <div class="row"><button class="quiet" id="preAgain">Check again</button><button id="preClose">Close</button></div>
</dialog>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let S=null, acked=new Set(), soundOn=false, ctx=null, misses=0, openId=null;

async function post(path,body){
  const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const j=await r.json().catch(()=>({}));
  if(!r.ok) throw new Error(j.error||'Could not save.');
  return j;
}
function critKeys(){const k=[];for(const d of S.decks)for(const a of d.alerts)if(a.level==='crit')k.push(d.id+'|'+a.key);return k;}

// seven segment digits for the Rack look's timecode window, drawn so unlit segments still show faintly
const SEG={'0':'abcdef','1':'bc','2':'abged','3':'abgcd','4':'fgbc','5':'afgcd','6':'afgedc','7':'abc','8':'abcdefg','9':'abcdfg'};
const POLY={a:'2,1 8,1 7,2.2 3,2.2',b:'8.4,1.4 8.4,8.6 7.2,7.8 7.2,2.6',c:'8.4,9.4 8.4,16.6 7.2,15.4 7.2,10.2',d:'2,17 8,17 7,15.8 3,15.8',
  e:'1.6,9.4 1.6,16.6 2.8,15.4 2.8,10.2',f:'1.6,1.4 1.6,8.6 2.8,7.8 2.8,2.6',g:'2.6,9 3.4,8.4 6.6,8.4 7.4,9 6.6,9.6 3.4,9.6'};
function segs(tc){
  let x=0,o='';
  for(const ch of String(tc)){
    if(SEG[ch]!==undefined){ o+=`<g transform="translate(${x})">`; for(const k in POLY) o+=`<polygon${SEG[ch].includes(k)?' class="on"':''} points="${POLY[k]}"/>`; o+='</g>'; x+=10; }
    else { if(ch===':'||ch===';') o+=`<circle class="on" cx="${x+2}" cy="6" r=".9"/><circle class="on" cx="${x+2}" cy="12.2" r=".9"/>`; x+=4; }
  }
  return `<svg class="tcseg" viewBox="0 0 ${x} 18" aria-hidden="true">${o}</svg>`;
}
// each deck gets its own slightly different strip of tape and screws, the same every time for that deck
function quirk(id){let h=7;for(const c of String(id))h=(h*31+c.charCodeAt(0))%9973;return h;}
// A strip of tape written by hand: its own tear at each end, its own length, tilt and shade, and every letter
// sitting a little differently. Seeded by the deck, so a deck's tape looks the same each time it is drawn.
function tape(name,seed){
  let h=seed*2654435761>>>0; const r=()=>{h=(h*1664525+1013904223)>>>0; return h/4294967296;};
  const pts=[]; let y=0;
  pts.push(`${(r()*3).toFixed(1)}% ${(r()*7).toFixed(1)}%`);
  pts.push(`${(100-r()*3).toFixed(1)}% ${(r()*7).toFixed(1)}%`);
  for(y=12+r()*10;y<92;y+=11+r()*14) pts.push(`${(100-r()*4.5).toFixed(1)}% ${y.toFixed(0)}%`);
  pts.push(`${(100-r()*3).toFixed(1)}% ${(100-r()*6).toFixed(1)}%`);
  pts.push(`${(r()*3).toFixed(1)}% ${(100-r()*6).toFixed(1)}%`);
  for(y=88-r()*10;y>8;y-=11+r()*14) pts.push(`${(r()*4.5).toFixed(1)}% ${y.toFixed(0)}%`);
  const shade=['#f7f3e8','#f1efe8','#f4ecd6','#efeadf'][Math.floor(r()*4)];
  const style=`--tear:polygon(${pts.join(',')});--tilt:${(r()*3.4-1.7).toFixed(2)}deg;--fs:${Math.max(.66,Math.min(1,10/Math.max(1,...String(name).split(/[\s-]+/).map(w=>w.length)))).toFixed(2)};--tape:${shade};--pad:${(9+r()*16).toFixed(0)}px;--lift:${(r()*3).toFixed(1)}px`;
  let slant=r()*6-3;                                  // the whole word leans one way, each letter wanders around that
  const words=String(name).split(' ').map(w=>w.split('-').map((x,i,all)=>i<all.length-1?x+'-':x).filter(Boolean).map(part=>'<b>'+[...part].map(c=>`<i style="--y:${(r()*2.6-1.3).toFixed(2)}px;--r:${(slant+r()*7-3.5).toFixed(1)}deg;--z:${(.93+r()*.16).toFixed(2)};--k:${(r()*1.4-.5).toFixed(2)}px;--o:${(.84+r()*.16).toFixed(2)}">${esc(c)}</i>`).join('')+'</b>').join(''));
  return `<span style="${style}">${words.join(' ')}</span>`;
}
const LAMPS=[['video','VID','Video and format'],['audio','AUD','Audio settings'],['media','MED','Media and space'],['power','PWR','Power, fans and heat'],['tc','TC','Timecode'],['alarm','ALM','Other alarm']];
function tile(d,fresh){
  const waiting=d.online===null;
  const state=waiting?'Checking…':(d.online?(d.state||'Online'):'Offline');
  const m=d.media, warn=S.media_warn_pct;
  const mcls=m==null?'':(m<=warn/3?'out':(m<=warn?'low':''));
  const why=d.alerts.map(a=>esc(a.msg)).join('<br>');
  const fmt=(d.format||d.format_in||d.codec||d.audio_line)?`<div class="fmtbox">${d.format?`<div class="fmt">${esc(d.format)}</div>`:''}${d.format_in?`<div class="codec fin">Input now ${esc(d.format_in)}</div>`:''}${d.codec?`<div class="codec">${esc(d.codec)}</div>`:''}${d.audio_line?`<div class="codec">Audio ${esc(d.audio_line)}</div>`:''}</div>`:'';
  const left=d.eta==null?'':(d.eta>=3600?Math.floor(d.eta/3600)+'h '+String(Math.floor(d.eta%3600/60)).padStart(2,'0')+'m':Math.floor(d.eta/60)+' min')+' left';
  const q=quirk(d.id+d.name);
  return `<button class="deck ${d.level==='ok'?'':d.level} ${fresh?'fresh':''} ${waiting?'wait':''} ${d.recording?'rolling':''}" data-id="${esc(d.id)}" style="--s1:${q%180}deg;--s2:${(q*7)%180}deg">
    <div class="state ${d.recording?'rec':''}"><i class="screw"></i><span class="dot"></span><span>${esc(d.recording?'REC':state)}</span><i class="screw"></i></div>
    <div class="body">
      ${d.tc?`<div class="tc" data-tc="${esc(d.tc)}"><span>${esc(d.tc)}</span>${segs(d.tc)}</div>`:''}
      ${d.clip?`<div class="clip">${esc(d.clip)}</div>`:''}
      ${d.spec.length?`<div class="spec">${d.spec.map(x=>`<span class="${x.odd?'odd':''}" title="${esc(x.what)}${x.odd?', different from most decks':''}">${esc(x.text)}</span>`).join('')}</div>`:''}
      ${fmt}
      ${m!=null?`<div class="media"><div class="bar ${mcls}"><i style="width:${Math.max(0,Math.min(100,m))}%"></i></div>${Math.round(m)}%</div>`:''}
      ${left?`<div class="note">${esc(left)}</div>`:''}
      ${d.fit?`<div class="note">${esc(d.fit)}</div>`:''}
      ${d.audio_note?`<div class="note aud">${esc(d.audio_note)}</div>`:''}
      ${d.tc_note?`<div class="note amb">${esc(d.tc_note)}</div>`:''}
      ${why?`<div class="why">${why}</div>`:''}
      ${why?`<div class="whys">${d.alerts.slice(0,3).map(a=>`<span class="${a.level}">${esc(a.short||a.msg)}</span>`).join('')}${d.alerts.length>3?`<span class="more">and ${d.alerts.length-3} more</span>`:''}</div>`:''}
      ${d.can_hide?`<span class="clr" role="button" tabindex="0" title="The deck is still holding ${d.can_hide===1?'this alarm':'these alarms'}. Clear takes ${d.can_hide===1?'it':'them'} off this tile. If the deck raises ${d.can_hide===1?'it':'one'} again, it comes back.">Clear</span>`:''}
      ${d.hidden?`<div class="note hid">${d.hidden} cleared here</div>`:''}
      <div class="lamps">${LAMPS.map(([k,t,full])=>(k!=='alarm'||d.lamps[k])?`<span class="${d.lamps[k]||''}" title="${full}"><i></i>${t}</span>`:'').join('')}</div>
    </div>
    <div class="umd">${tape(d.name,q)}<span title="Open this deck's own web page">${esc(d.host.replace(/^\d+\.\d+\./,'.'))}</span></div>
  </button>`;
}

function render(){
  const n=S.decks.length, rec=S.decks.filter(d=>d.recording).length, off=S.decks.filter(d=>d.online===false).length;
  const crit=S.decks.filter(d=>d.level==='crit').length, warn=S.decks.filter(d=>d.level==='warn').length;
  document.documentElement.dataset.master=crit?'crit':((warn||off)?'warn':'ok');
  $('counts').innerHTML=`${rec} of ${n} recording<small>${off?off+' offline, ':''}${crit} alert${crit===1?'':'s'}, ${warn} warning${warn===1?'':'s'}${S.armed?'':(S.auto_held?' (disarmed by hand until all decks stop)':(S.auto_arm?' (will arm when the decks roll)':' (not armed)'))}</small>`;
  document.documentElement.dataset.look=S.look;
  $('ver').textContent='Ki Pro Monitor v'+S.version+'. Watch-only: it never sends a command to a deck.'+(S.rec.on?' Saving deck readings to a file.':'');
  recInfo(); renderMarks(); renderDemo();
  $('arm').textContent=S.armed?'Armed':'Arm'; $('arm').classList.toggle('on',S.armed); $('arm').setAttribute('aria-pressed',S.armed);
  const keys=critKeys(); for(const k of [...acked]) if(!keys.includes(k)) acked.delete(k);
  const fresh=keys.filter(k=>!acked.has(k)); const freshIds=new Set(fresh.map(k=>k.split('|')[0]));
  if(!renaming) $('wall').innerHTML=S.decks.map(d=>tile(d,freshIds.has(d.id))).join('');   // tiles hold still while a name is being written
  $('empty').hidden=n>0;
  $('banner').classList.toggle('show',fresh.length>0);
  if(fresh.length){const names=S.decks.filter(d=>freshIds.has(d.id)).map(d=>d.name);$('bmsg').textContent=(names.length===1?names[0]+' needs attention':names.length+' decks need attention: '+names.join(', '));}
  document.title=(crit?`(${crit}) ALERT `:'')+'Ki Pro Monitor';
  $('log').innerHTML=S.log.map(e=>`<div class="${esc(e.level)}"><time>${new Date(e.t*1000).toLocaleTimeString([], {hour12:false})}</time><span><b>${esc(e.deck)}</b> ${esc(e.msg)}</span></div>`).join('')||'<div>Nothing yet.</div>';
  if(openId) fillDeck();
  window._alarm=fresh.length>0;
}

const mb=b=>b<104858?(b/1024).toFixed(0)+' KB':(b/1048576).toFixed(1)+' MB';
function recInfo(){
  const r=S.rec; $('rec').textContent=r.on?'Stop saving':'Start saving';
  let t=r.note||'';
  if(r.on){ t='Saving since '+new Date(r.since*1000).toLocaleTimeString([], {hour12:false,hour:'2-digit',minute:'2-digit'})+'. '+r.lines.toLocaleString()+' readings, '+mb(r.bytes)+'.';
    if(r.decks){ t+=' Complete read done on '+r.full_done+' of '+r.decks+' decks.';
      if(r.full_reading) t+=' Reading '+r.full_reading+' now.';
      if(r.full_waiting) t+=' Waiting on '+r.full_waiting+': recording, or not answering.';
      if(r.full_failed) t+=' '+r.full_failed+' gave no list of settings.'; }
    else t+=' No decks in the list yet.'; }
  $('recInfo').textContent=t;
}
async function recFiles(){
  let r; try{ r=await (await fetch('/api/recordings',{cache:'no-store'})).json(); }catch(e){ return; }
  $('recFiles').innerHTML=r.files.length?'<p>Saved files, newest first. Choose one to download it.</p>'+r.files.map(f=>`<div style="padding:6px 0;border-top:1px solid var(--line)"><a style="color:var(--text)" href="/api/recording?name=${esc(f.name)}" download>${esc(f.name)}</a> <span class="note">${mb(f.bytes)}</span></div>`).join(''):'';
}
async function tick(){
  try{
    const r=await fetch('/api/status',{cache:'no-store'}); S=await r.json(); if(performance.now()-tcAt<500) for(const d of S.decks){ const c=CLK[d.id]; if(d.tc&&c&&c.shown) d.tc=c.shown; } misses=0; $('link').style.display='none'; render();
  }catch(e){ if(++misses>=3){$('link').style.display='block'; window._alarm=true; document.title='(!) NOT LIVE - Ki Pro Monitor';} }
}
setInterval(tick,1000); tick();
// Demo: pretend decks inside the monitor, started from the Decks window.
function renderDemo(){
  const d=S.demo; $('demo').hidden=!d.on;
  $('demoLine').firstChild.textContent=d.on?'The demo is on. ':'No Ki Pro here? ';
  $('demoGo').textContent=d.on?'Leave the demo':'Try it with pretend decks';
  for(const id of ['rows','rowsBtns','rowsHelp','find','range']) $(id).style.opacity=d.on?.4:'';
  if(!d.on||$('dpanel').hidden) return;
  $('dpanel').innerHTML=d.decks.map((x,i)=>`<div><span>${esc(x.name)}</span>${d.actions.filter(a=>a[2].includes(x.kind)).map(a=>`<button class="${x.on.includes(a[0])?'on':''}" aria-pressed="${x.on.includes(a[0])}" data-demo="${a[0]}" data-deck="${i}" data-v="${x.on.includes(a[0])?0:1}">${esc(a[1])}</button>`).join('')}</div>`).join('');
}
async function demoSet(on){
  if(on&&S.decks.length&&!confirm('Start the demo? Your deck list is set aside and comes back when you leave the demo.')) return;
  try{ await post('/api/demo',{on}); $('dlgDecks').close(); $('dpanel').hidden=true; $('dmore').setAttribute('aria-expanded','false'); await tick(); }
  catch(e){ if($('dlgDecks').open) $('err').textContent=e.message; else alert(e.message); }
}
$('demoGo').onclick=()=>demoSet(!S.demo.on);
$('dleave').onclick=()=>demoSet(false);
$('demo0').onclick=()=>demoSet(true);
$('dmore').onclick=()=>{ const p=$('dpanel'); p.hidden=!p.hidden; $('dmore').setAttribute('aria-expanded',String(!p.hidden)); renderDemo(); };
$('demo').addEventListener('click',e=>{ const b=e.target.closest('button[data-demo]'); if(b) post('/api/demo',{deck:b.dataset.deck||'all',what:b.dataset.demo,on:b.dataset.v==='1'}).then(()=>tick()).catch(x=>alert(x.message)); });

// Marks: a button notes the timecode at that moment, for the log that goes to the editor.
let marksKey='';
function renderMarks(){
  $('marks').hidden=!S.decks.length||!S.mark_buttons.length;
  const bk=JSON.stringify(S.mark_buttons);
  if($('mbtns').dataset.k!==bk){ $('mbtns').dataset.k=bk; $('mbtns').innerHTML=S.mark_buttons.map(b=>`<button data-mark="${esc(b)}">${esc(b)}</button>`).join(''); }
  $('mlink').textContent=S.marks_today>S.marks.length?'Show log, all '+S.marks_today+' marks':'Show log';
  const k=JSON.stringify(S.marks);
  if(k===marksKey||$('mlist').contains(document.activeElement)) return;      // hold still while a note is being typed
  marksKey=k;
  $('mlist').innerHTML=S.marks.slice().reverse().map(m=>`<div data-id="${esc(m.id)}"><time>${new Date(m.t*1000).toLocaleTimeString([], {hour12:false})}</time><span class="mtc">${esc(m.tc||'no timecode')}</span><b>${esc(m.label)}</b><input value="${esc(m.note)}" placeholder="Add a note, such as a name" aria-label="Note for ${esc(m.label)}"><button class="mx" title="Remove this mark" aria-label="Remove this mark">×</button></div>`).join('');
}
$('mbtns').addEventListener('click',async e=>{
  const b=e.target.closest('button[data-mark]'); if(!b) return;
  try{ await post('/api/mark',{label:b.dataset.mark}); }catch(x){ alert(x.message); return; }
  if($('mlist').contains(document.activeElement)) document.activeElement.blur();
  await tick(); const i=$('mlist').querySelector('input'); if(i) i.focus();
});
$('mlist').addEventListener('change',e=>{ const r=e.target.closest('div[data-id]'); if(r&&e.target.tagName==='INPUT') post('/api/mark',{id:r.dataset.id,note:e.target.value}).catch(x=>alert(x.message)); });
$('mlist').addEventListener('keydown',e=>{ if(e.key==='Enter'&&e.target.tagName==='INPUT') e.target.blur(); });
$('mlist').addEventListener('click',e=>{ const r=e.target.closest('div[data-id]'); if(r&&e.target.classList.contains('mx')&&confirm('Remove this mark from the log?')) post('/api/mark',{id:r.dataset.id,delete:true}).then(()=>tick()).catch(x=>alert(x.message)); });

// Timecode. A deck sends its timecode about 12 times a second, so the page asks for it on its own quick
// request. Between two readings the page counts the frames itself, so the display rolls through every frame
// like the deck's front panel, and each reading corrects the count. When readings stop changing, counting
// stops within half a second and the last real reading shows. A deck with no fast feed is never counted.
const CLK={}; let tcAt=-1e9;
const tcParts=v=>{ const m=/^(\d\d)(\D)(\d\d)(\D)(\d\d)(\D)(\d\d)$/.exec(v); return m?{h:+m[1],m:+m[3],s:+m[5],f:+m[7],sep:[m[2],m[4],m[6]]}:null; };
function tcRead(id,v,now){
  const p=tcParts(v), c=CLK[id];
  if(!c||!p){ CLK[id]={v,p,at:now,max:p?p.f:0,rolled:false,run:false,shown:v}; return; }
  if(v===c.v) return;
  const gap=now-c.at; c.at=now;
  if(c.p&&p.f<c.p.f) c.rolled=true;                      // the frames have wrapped once, so the top frame number is known
  if(p.f>c.max) c.max=p.f;
  c.v=v; c.p=p;
  c.base=[24,25,30,50,60].find(b=>b>c.max)||(c.max+1);
  c.rate=c.base*((c.base===25||c.base===50)?1:1000/1001);
  const total=((p.h*60+p.m)*60+p.s)*c.base+p.f;
  if(!c.rolled||gap>(S.gentle?1000:400)){ c.run=false; return; }       // gentle: readings come about twice a second
  if(c.run&&c.b0===c.base){
    const err=total-(c.f0+(now-c.t0)*c.rate/1000);
    if(Math.abs(err)>c.base/4){ c.f0=total; c.t0=now; c.floor=-1; }   // well off: take the deck's number as it is
    else c.f0+=err*(err>0?0.5:0.1);                                   // close: lean towards the deck's number
  } else { c.run=true; c.b0=c.base; c.f0=total; c.t0=now; c.floor=-1; }
}
function tcShow(c,now){
  if(!c.run) return c.v;
  if(now-c.at>(S.gentle?1200:500)){ c.run=false; return c.v; }
  let n=Math.floor(c.f0+(now-c.t0)*c.rate/1000);
  if(n<c.floor) n=c.floor; else c.floor=n;               // never count backwards
  const b=c.base, s=Math.floor(n/b), ss=s%60, mm=Math.floor(s/60)%60, hh=Math.floor(s/3600)%24, two=x=>String(x).padStart(2,'0');
  let f=n%b;
  if(c.p.sep[2]===';'&&ss===0&&mm%10!==0){ const d=b>30?4:2; if(f<d) f=d; }   // drop frame skips these numbers
  return two(hh)+c.p.sep[0]+two(mm)+c.p.sep[1]+two(ss)+c.p.sep[2]+two(f);
}
function setTc(el,v){
  const old=el.dataset.tc||'', gs=el.querySelectorAll('g'); el.dataset.tc=v;
  if(old.replace(/\d/g,'0')!==v.replace(/\d/g,'0')||gs.length!==v.replace(/\D/g,'').length){ el.innerHTML=`<span>${esc(v)}</span>${segs(v)}`; return; }
  el.firstElementChild.textContent=v;
  let g=0;
  for(let i=0;i<v.length;i++){
    if(SEG[v[i]]===undefined) continue;
    if(v[i]!==old[i]){ let k=0; for(const key in POLY) gs[g].children[k++].setAttribute('class',SEG[v[i]].includes(key)?'on':''); }
    g++;
  }
}
function tcFrame(){
  const now=performance.now();
  if(S&&!document.hidden) for(const b of $('wall').querySelectorAll('.deck')){
    const c=CLK[b.dataset.id], el=b.querySelector('.tc'); if(!c||!el) continue;
    const v=c.shown=tcShow(c,now);
    if(el.dataset.tc!==v) setTc(el,v);
  }
  requestAnimationFrame(tcFrame);
}
async function tcTick(){
  try{
    if(!document.hidden && S && !misses){
      const t=await (await fetch('/api/tc',{cache:'no-store'})).json(), now=performance.now();
      tcAt=now;
      for(const id in t){ if(t[id]) tcRead(id,t[id],now); else delete CLK[id]; }
    }
  }catch(e){}
  setTimeout(tcTick,30);
}
tcTick(); requestAnimationFrame(tcFrame);

function beep(){
  if(!soundOn||!ctx||!window._alarm) return;
  [0,0.22].forEach(t=>{const o=ctx.createOscillator(),g=ctx.createGain();o.type='square';o.frequency.value=880;
    g.gain.setValueAtTime(0.0001,ctx.currentTime+t);g.gain.exponentialRampToValueAtTime(0.3,ctx.currentTime+t+0.01);
    g.gain.exponentialRampToValueAtTime(0.0001,ctx.currentTime+t+0.16);o.connect(g).connect(ctx.destination);o.start(ctx.currentTime+t);o.stop(ctx.currentTime+t+0.18);});
}
setInterval(beep,2000);
$('snd').onclick=()=>{soundOn=!soundOn; if(soundOn){ctx=ctx||new (window.AudioContext||window.webkitAudioContext)(); ctx.resume(); window._alarm_test=true;
    const o=ctx.createOscillator(),g=ctx.createGain();g.gain.value=0.15;o.frequency.value=660;o.connect(g).connect(ctx.destination);o.start();o.stop(ctx.currentTime+0.12);}
  $('snd').textContent=soundOn?'Sound on':'Sound off'; $('snd').setAttribute('aria-pressed',soundOn);};
$('ack').onclick=()=>{critKeys().forEach(k=>acked.add(k)); render();};
$('arm').onclick=async()=>{ if(!S) return;
  if(S.armed && !confirm('Disarm? Decks that stop recording will no longer alert.')) return;
  await post('/api/settings',{armed:!S.armed}).catch(e=>alert(e.message)); tick(); };

// The deck list is kept as text, one "name, address" per line. The rows are a friendlier way to edit that text.
function drawRows(){
  const lines=$('txt').value.split('\n').map(l=>l.trim()).filter(Boolean);
  $('rows').innerHTML=lines.map(l=>{const i=l.lastIndexOf(','); const name=i<0?'':l.slice(0,i).trim(), host=(i<0?l:l.slice(i+1)).trim();
    return `<div class="drow"><input class="dn" type="text" value="${esc(name)}" placeholder="Name" aria-label="Deck name" autocomplete="off"><input class="dh" type="text" inputmode="decimal" value="${esc(host)}" placeholder="192.168.1.21" aria-label="IP address" autocomplete="off"><button type="button" class="quiet drm" aria-label="Remove ${esc(name||host)}">Remove</button></div>`;}).join('')
    ||'<p>No decks yet. Add one, or search the network below.</p>';
  document.querySelectorAll('.drm').forEach(b=>b.onclick=()=>{b.parentElement.remove(); syncTxt();});
}
function syncTxt(){
  if(!$('txtBox').hidden) return;
  $('txt').value=[...document.querySelectorAll('.drow')].map(r=>[r.querySelector('.dn').value.trim(),r.querySelector('.dh').value.trim()]).filter(([n,h])=>n||h).map(([n,h])=>(n||h)+', '+h).join('\n');
}
function showText(on){ if(on) syncTxt(); $('txtBox').hidden=!on; $('rows').hidden=$('rowsBtns').hidden=$('rowsHelp').hidden=on; if(!on) drawRows(); }
$('addRow').onclick=()=>{ syncTxt(); $('txt').value+=($('txt').value.trim()?'\n':'')+'New deck, '; drawRows(); const n=document.querySelectorAll('.dn'); n[n.length-1].select(); };
$('asText').onclick=()=>showText(true);
$('asRows').onclick=()=>showText(false);
$('edit').onclick=()=>{ $('txt').value=(S?S.decks:[]).map(d=>d.name+', '+d.host).join('\n'); showText(false); $('warn').value=S?S.media_warn_pct:15; $('warnmin').value=S?S.media_warn_min:20; $('plan').value=(S&&S.show_minutes)?Math.floor(S.show_minutes/60)+':'+String(S.show_minutes%60).padStart(2,'0'):''; $('gentle').checked=!!(S&&S.gentle); $('auto').checked=S?S.auto_arm:true; $('look').value=S?S.look:'rack'; $('found').textContent=''; $('err').textContent=''; recFiles(); $('dlgDecks').showModal(); };
$('rec').onclick=async()=>{ if(!S) return; $('err').textContent=''; try{ await post('/api/record',{on:!S.rec.on}); await tick(); recFiles(); }catch(e){ $('err').textContent=e.message; } };
$('cancel').onclick=()=>$('dlgDecks').close();
$('look').onchange=()=>{document.documentElement.dataset.look=$('look').value;};   // preview before saving
$('dlgDecks').addEventListener('close',()=>{if(S)document.documentElement.dataset.look=S.look;});
async function findDecks(){
  const box=$('found'); let pre=$('range').value.split(',').map(x=>x.trim()).filter(Boolean);
  if(!pre.length){ try{ pre=(await (await fetch('/api/nets')).json()).prefixes; $('range').value=pre.join(', '); }catch(e){} }
  if(!pre.length){ box.textContent="Could not tell which network this computer is on. Type the first three numbers of the decks' addresses in the box, such as 192.168.1, then search again."; return; }
  box.textContent='Searching '+pre.map(p=>p+'.1 to .254').join(' and ')+'…'; $('find').disabled=true;
  try{ showFound((await post('/api/scan',{prefixes:pre})).found,pre); }catch(e){ box.textContent=e.message; }
  $('find').disabled=false;
}
function showFound(list,pre){
  syncTxt();
  const box=$('found'), have=new Set($('txt').value.split('\n').map(l=>l.split(',').pop().trim()).filter(Boolean));
  const last=h=>+h.split(':')[0].split('.').pop();
  list.sort((a,b)=>a.host.localeCompare(b.host,undefined,{numeric:true}));
  if(!list.length){ box.textContent='No Ki Pros answered on '+pre.map(p=>p+'.x').join(' or ')+'. Check they are powered, on this network, and have web login turned off. If they use a different range, type its first three numbers in the box.'; return; }
  box.innerHTML=list.map((f,i)=>{const dup=have.has(f.host); return `<label class="chk"><input type="checkbox" class="fnd" data-i="${i}" ${dup?'disabled':'checked'}><span>${esc(f.name||f.model)}<small>${esc(f.host)}, ${esc(f.model)}${dup?', already in the list':''}</small></span></label>`;}).join('')
    +'<div class="row" style="justify-content:flex-start"><button id="addf">Add ticked decks to the list</button></div>';
  $('addf').onclick=()=>{ const lines=[...document.querySelectorAll('.fnd')].filter(c=>c.checked&&!c.disabled).map(c=>{const f=list[+c.dataset.i]; return (f.name||(f.model+' .'+last(f.host)))+', '+f.host;});
    syncTxt(); const t=$('txt'); t.value=(t.value.trim()?t.value.trim()+'\n':'')+lines.join('\n'); if($('txtBox').hidden) drawRows(); box.textContent=lines.length+' added to the list. Rename them if you like, then press Save.'; };
}
async function preCheck(){
  const box=$('preBody'); box.innerHTML='<p>Checking…</p>';
  let r; try{ r=await (await fetch('/api/preflight',{cache:'no-store'})).json(); }catch(e){ box.innerHTML='<p class="err">Could not reach the monitor computer.</p>'; return; }
  const bad=r.decks.filter(d=>d.fails.length), good=r.decks.filter(d=>!d.fails.length), n=r.decks.length;
  let h=n?`<p style="color:var(--text);font-size:1.1rem;font-weight:700">${good.length===n?`All ${n} decks are ready`:`${good.length} of ${n} decks are ready`}</p>`:'<p>No decks yet. Add them under Decks.</p>';
  for(const d of bad) h+=`<h2>${esc(d.name)}</h2><div class="why" style="color:var(--red-text)">${d.fails.map(esc).join('<br>')}</div>${d.notes.length?`<div class="note">${d.notes.map(esc).join('<br>')}</div>`:''}`;
  const noted=good.filter(d=>d.notes.length);
  if(noted.length){ h+='<h2>Ready, with something to look at</h2>'; for(const d of noted) h+=`<div class="note" style="margin-bottom:6px"><b style="color:var(--text)">${esc(d.name)}</b><br>${d.notes.map(esc).join('<br>')}</div>`; }
  const clean=good.filter(d=>!d.notes.length);
  if(clean.length&&(bad.length||noted.length)) h+=`<h2>Ready</h2><div class="note">${clean.map(d=>esc(d.name)).join(', ')}</div>`;
  if(n) h+=`<p style="margin-top:14px">Checked on each deck: it answers, media is in and formatted, video is present, format and codec match the other decks, timecode is running, and ${r.plan?`space for a ${esc(r.plan)} record`:'media is above the low warning. No planned record length is set, so space for the show was not checked. Set one under Decks'}.</p>`;
  box.innerHTML=h;
}
const planText=()=>(S&&S.show_minutes)?Math.floor(S.show_minutes/60)+':'+String(S.show_minutes%60).padStart(2,'0'):'';
async function setPlan(){
  const msg=$('planMsg'); msg.className='hint';
  try{ await post('/api/settings',{show_length:$('plan2').value}); }catch(e){ msg.className='err'; msg.textContent=e.message; return; }
  msg.textContent='Saved. Checking the decks against it…'; $('preBody').innerHTML='<p>Checking…</p>';
  await new Promise(r=>setTimeout(r,3000)); await tick();               // give every deck one read to judge its space
  $('plan2').value=planText(); msg.textContent=S.show_minutes?'Each deck now says whether its drives will last.':'Off. Decks are not judged against a length.'; preCheck();
}
$('planSet').onclick=setPlan; $('plan2').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();setPlan();}};
$('pre').onclick=()=>{ $('plan2').value=planText(); $('planMsg').className='hint'; $('planMsg').textContent='Each deck then says whether its drives will last.'; $('dlgPre').showModal(); preCheck(); };
$('preAgain').onclick=preCheck; $('preClose').onclick=()=>$('dlgPre').close();
$('find').onclick=findDecks;
$('find0').onclick=()=>{ $('edit').onclick(); findDecks(); };
$('save').onclick=async()=>{ try{ syncTxt(); if(!S.demo.on) await post('/api/devices',{text:$('txt').value}); await post('/api/settings',{media_warn_pct:$('warn').value,media_warn_min:$('warnmin').value,show_length:$('plan').value,auto_arm:$('auto').checked,gentle:$('gentle').checked,look:$('look').value}); $('dlgDecks').close(); tick(); }catch(e){ $('err').textContent=e.message; } };

// Choosing the tape renames the deck right there. Choosing anywhere else on a tile opens its full view.
let renaming=false; const openSecs=new Set();
function renameOnTape(id,strip){
  const d=S.decks.find(x=>x.id===id); if(!d||renaming) return;
  renaming=true;
  const r=strip.getBoundingClientRect(), box=document.createElement('input');
  box.id='tapeEdit'; box.type='text'; box.maxLength=60; box.value=d.name; box.autocomplete='off'; box.setAttribute('aria-label','Name for '+d.name);
  box.style.left=(r.left+scrollX-2)+'px'; box.style.top=(r.top+scrollY-2)+'px'; box.style.width=Math.max(r.width+26,150)+'px'; box.style.minHeight=(r.height+4)+'px';
  document.body.appendChild(box); strip.style.visibility='hidden'; box.focus(); box.select();
  let done=false;
  const finish=async save=>{ if(done) return; done=true; const v=box.value.trim(); box.remove(); renaming=false;
    if(save&&v&&v!==d.name){ try{ await post('/api/deck',{id:d.id,name:v}); }catch(x){ alert(x.message); } }
    tick(); };
  box.onkeydown=e=>{ if(e.key==='Enter'){e.preventDefault();finish(true);} else if(e.key==='Escape'){e.preventDefault();finish(false);} };
  box.onblur=()=>finish(true);
}
$('wall').onclick=e=>{const b=e.target.closest('.deck'); if(!b) return;
  if(e.target.closest('.clr')){ post('/api/deck',{id:b.dataset.id,dismiss:true}).then(()=>tick()).catch(x=>alert(x.message)); return; }
  if(e.target.closest('.umd>span:last-child')){ const d=S.decks.find(x=>x.id===b.dataset.id); if(d) window.open('http://'+d.host+'/','_blank','noopener'); return; }
  const strip=e.target.closest('.umd>span:first-child'); if(strip&&document.documentElement.dataset.look==='rack'){ renameOnTape(b.dataset.id,strip); return; }
  openId=b.dataset.id; fillDeck(true); $('dlgDeck').showModal();};
$('close').onclick=()=>$('dlgDeck').close(); $('dlgDeck').addEventListener('close',()=>openId=null);
$('rescan').onclick=()=>post('/api/deck',{id:openId,rescan:true}).catch(e=>alert(e.message));
function fillDeck(force){
  const d=S.decks.find(x=>x.id===openId); if(!d){$('dlgDeck').close();return;}
  if(!force && $('dBody').contains(document.activeElement)) return;
  $('dName').textContent=d.name+'  ('+d.host+')';
  const row=q=>`<div class="kv">${esc(q.label)}: <b>${esc(q.value||'blank')}</b><small class="pid">${esc(q.id)}</small></div>`;
  const fold=(k,title,body)=>`<details data-k="${k}" ${openSecs.has(k)?'open':''}><summary>${title}</summary>${body}</details>`;
  let h=`<label for="nm" class="lbl">Name on the tape</label><input id="nm" type="text" maxlength="60" value="${esc(d.name)}" autocomplete="off">`;
  h+=`<p class="stat">${esc(d.online===false?'Offline':(d.state||'Checking…'))}${d.sysname&&d.sysname!==d.name?' · the deck calls itself '+esc(d.sysname):''} · <a href="http://${esc(d.host)}/" target="_blank" rel="noopener" style="color:inherit">Open this deck's own page</a></p>`;
  if(d.alerts.length) h+=`<div class="readout">${d.alerts.map(a=>`<div class="${a.level}">${esc(a.msg)}</div>`).join('')}</div>`;
  const full=[d.format,d.codec,d.audio_line?'Audio '+d.audio_line:''].filter(Boolean);
  if(full.length) h+=`<p class="full"><b>${full.map(esc).join('<br>')}</b>${d.format_in?'<br>Input now '+esc(d.format_in):''}${d.clip?'<br>Clip '+esc(d.clip):''}${d.audio_note?'<br>'+esc(d.audio_note):''}${d.tc_note?'<br>'+esc(d.tc_note)+'. Timecode is not moving, and this source should always run.':''}</p>`;
  h+=`<label class="chk"><input type="checkbox" id="exp" ${d.expect?'checked':''}><span>Alert if not recording while armed<small>Off for a spare or playback deck.</small></span></label>`;
  h+=`<label class="chk"><input type="checkbox" id="tcc" ${d.tc_check?'checked':''}><span>Alert if timecode stops during a record<small>Off if its timecode does not run while recording.</small></span></label>`;
  h+=`<label class="chk"><input type="checkbox" id="cmpc" ${d.compare?'checked':''}><span>Compare format and codec with the other decks<small>Off if this deck is meant to record something different.</small></span></label>`;
  h+=`<label class="chk"><input type="checkbox" id="cmpa" ${d.compare_audio?'checked':''} ${d.compare?'':'disabled'}><span>Compare audio with the other decks<small>Off if this deck is meant to have different audio, such as 16 channels on a program deck.</small></span></label>`;
  if(d.can_hide||d.hidden){ h+='<div class="row" style="justify-content:flex-start;margin:10px 0 0">';
    if(d.can_hide) h+=`<button id="hide">Clear ${d.can_hide} held alarm${d.can_hide===1?'':'s'}</button>`;
    if(d.hidden) h+=`<button id="unhide" class="quiet">Show ${d.hidden} cleared</button>`;
    h+='</div><p class="hint">A hidden alarm comes back if the deck clears it and raises it again.</p>'; }
  if(d.params.length){
    const what={status:'Alerts on a fault',input:'Alerts on no video',alarm:'Warns when active',media:'Media level',info:'Shown only',slot:'Shown only',flag:'Alerts when raised'};
    h+=fold('alarms',`Alarms this deck reports (${d.params.length})`,'<p class="hint">Untick any that give false alerts, such as an input you are not using.</p>'
      +d.params.map(p=>`<label class="chk"><input type="checkbox" class="ign" value="${esc(p.id)}" ${p.ignored?'':'checked'} ${p.kind==='info'?'disabled':''}><span>${esc(p.label)}: <b>${esc(p.value==null?'no reading':p.value)}</b><small>${esc(what[p.kind]||'')}</small><small class="pid">${esc(p.id)}</small></span></label>`).join(''));
  } else h+=`<p class="hint">${esc(d.scan_note|| (d.scanned?'This deck lists no extra alarm or media readouts.':'Deck parameters have not been read yet.'))}</p>`;
  const read=[...d.sources,...d.audio];
  if(read.length) h+=fold('read',`Settings read from this deck (${read.length})`,'<p class="hint">Compare with the deck\'s front panel if the tile looks wrong. Audio settings never raise an alert.</p>'+read.map(row).join(''));
  $('dBody').innerHTML=h;
  document.querySelectorAll('#dBody details').forEach(x=>x.ontoggle=()=>{x.open?openSecs.add(x.dataset.k):openSecs.delete(x.dataset.k);});
  $('nm').onchange=e=>{const v=e.target.value.trim(); if(!v){e.target.value=d.name;return;} post('/api/deck',{id:d.id,name:v}).then(()=>{$('dName').textContent=v+'  ('+d.host+')'; tick();}).catch(x=>alert(x.message));};
  $('nm').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();e.target.blur();}};
  $('exp').onchange=e=>post('/api/deck',{id:d.id,expect:e.target.checked}).catch(x=>alert(x.message));
  $('cmpc').onchange=e=>post('/api/deck',{id:d.id,compare:e.target.checked}).then(()=>tick().then(()=>fillDeck(true))).catch(x=>alert(x.message));
  $('cmpa').onchange=e=>post('/api/deck',{id:d.id,compare_audio:e.target.checked}).catch(x=>alert(x.message));
  $('tcc').onchange=e=>post('/api/deck',{id:d.id,tc_check:e.target.checked}).catch(x=>alert(x.message));
  if($('hide')) $('hide').onclick=()=>post('/api/deck',{id:d.id,dismiss:true}).then(()=>{tick().then(()=>fillDeck(true));}).catch(x=>alert(x.message));
  if($('unhide')) $('unhide').onclick=()=>post('/api/deck',{id:d.id,undismiss:true}).then(()=>{tick().then(()=>fillDeck(true));}).catch(x=>alert(x.message));
  document.querySelectorAll('.ign').forEach(c=>c.onchange=()=>{const ig=[...document.querySelectorAll('.ign')].filter(x=>!x.checked&&!x.disabled).map(x=>x.value); post('/api/deck',{id:d.id,ignore:ig}).catch(x=>alert(x.message));});
}
</script></body></html>
"""


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"     # on Windows this would let two copies share a port


def already_running(port):
    try:
        with OPENER.open("http://127.0.0.1:%d/api/status" % port, timeout=1.5) as r:
            return "version" in json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return False


def run_window(url_local, url_lan, close_after_ms=None):
    """The small app window: shows the address to open and a Quit button."""
    import tkinter as tk
    from tkinter import messagebox
    root = tk.Tk()
    root.title("Ki Pro Monitor")
    root.resizable(False, False)

    def quit_():
        if close_after_ms or messagebox.askokcancel("Quit Ki Pro Monitor?", "Monitoring and alerts will stop."):
            root.destroy()

    tk.Label(root, text="Ki Pro Monitor is running", font=("", 16, "bold")).pack(anchor="w", padx=18, pady=(16, 2))
    tk.Label(root, text="Keep this window open during the show.\nClosing it stops monitoring.",
             justify="left").pack(anchor="w", padx=18)
    tk.Label(root, text="On phones and tablets on the same network, open:").pack(anchor="w", padx=18, pady=(14, 4))
    addr = tk.Entry(root, font=("Menlo" if sys.platform == "darwin" else "Consolas", 15), width=28, justify="center")
    addr.insert(0, url_lan)
    addr.configure(state="readonly")
    addr.pack(padx=18)
    row = tk.Frame(root)
    row.pack(fill="x", padx=18, pady=16)
    tk.Button(row, text="Open monitor", command=lambda: webbrowser.open(url_local)).pack(side="left")
    tk.Button(row, text="Quit", command=quit_).pack(side="right")
    tk.Label(root, text="v%s. Watch-only: it never sends a command to a deck." % VERSION).pack(anchor="w", padx=18, pady=(0, 14))
    root.protocol("WM_DELETE_WINDOW", quit_)
    if sys.platform == "darwin":
        root.createcommand("tk::mac::Quit", quit_)
    if close_after_ms:
        root.after(close_after_ms, root.destroy)
    root.mainloop()


def tell(msg, error=False):
    """Say something to the person whether or not there is a terminal."""
    print(msg)
    if FROZEN:
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk()
            r.withdraw()
            (messagebox.showerror if error else messagebox.showinfo)("Ki Pro Monitor", msg)
            r.destroy()
        except Exception:
            pass

REPORT_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Show report - Ki Pro Monitor</title>
<style>
:root{--bg:#141210;--text:#f2efe9;--dim:#a39c90;--line:#3a352f;--red:#ff8a7a;--amber:#f0b24a}
*{box-sizing:border-box}
body{margin:0;padding:16px;background:var(--bg);color:var(--text);font:16px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif}
h1{font-size:1.5rem;margin:0 0 4px} h2{font-size:1.1rem;margin:26px 0 2px}
p{color:var(--dim);margin:4px 0 10px} a{color:var(--text)}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:12px 0}
button,select{font:inherit;background:transparent;color:var(--text);border:1px solid var(--line);border-radius:6px;padding:9px 12px}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;min-width:640px;font-size:.92rem}
table.takes{table-layout:fixed;min-width:760px} table.takes th:nth-child(1){width:19%} table.takes th:nth-child(n+2):nth-child(-n+4){width:9%} table.takes th:nth-child(5),table.takes th:nth-child(6){width:12%}
table.takes td{overflow-wrap:anywhere}
th,td{text-align:left;padding:7px 10px 7px 0;border-top:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:600;border-top:0}
td.n{font-variant-numeric:tabular-nums;white-space:nowrap}
.crit{color:var(--red)} .warn{color:var(--amber)} .ok{color:var(--dim)}
@media print{ :root{--bg:#fff;--text:#000;--dim:#444;--line:#bbb;--red:#a00;--amber:#850} .bar{display:none} body{padding:0} table{min-width:0} }
</style></head><body>
<h1>Show report</h1>
<p id="sub"></p>
<div class="bar"><select id="day" aria-label="Day"></select><button id="print">Print or save as PDF</button><a id="csv" href="#">Download as a spreadsheet</a><a href="/">Back to the monitor</a></div>
<div id="out"></div>
<p id="foot"></p>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const clock=t=>t?new Date(t*1000).toLocaleTimeString([], {hour12:false}):'';
const len=s=>{ if(s==null) return ''; s=Math.round(s); return Math.floor(s/3600)+':'+String(Math.floor(s%3600/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0'); };
async function load(day){
  let r; try{ r=await (await fetch('/api/report?day='+encodeURIComponent(day||''),{cache:'no-store'})).json(); }catch(e){ $('out').innerHTML='<p>Could not reach the monitor computer.</p>'; return; }
  $('day').innerHTML=(r.days.length?r.days:[r.day]).map(d=>`<option ${d===r.day?'selected':''}>${d}</option>`).join('');
  $('csv').href='/api/report.csv?day='+r.day;
  const n=r.decks.reduce((a,d)=>a+d.takes.length,0);
  $('sub').textContent=new Date(r.day+'T12:00:00').toLocaleDateString([], {weekday:'long',year:'numeric',month:'long',day:'numeric'})+'. '+(n?n+' record'+(n===1?'':'s')+' on '+r.decks.length+' deck'+(r.decks.length===1?'':'s')+'.':'Nothing was recorded on this day.');
  let h='';
  for(const d of r.decks){
    const total=d.takes.reduce((a,t)=>a+(t.secs||0),0);
    h+=`<h2>${esc(d.name)}</h2><p>${d.takes.length} record${d.takes.length===1?'':'s'}, ${len(total)} in total</p><div class="scroll"><table class="takes"><tr><th>Clip</th><th>Started</th><th>Stopped</th><th>Length</th><th>Timecode in</th><th>Timecode out</th><th>Alerts during the record</th></tr>`;
    for(const t of d.takes) h+=`<tr><td>${esc(t.clip||'')}</td><td class="n">${clock(t.start)}</td><td class="n">${clock(t.end)}</td><td class="n">${len(t.secs)}</td><td class="n">${esc(t.tc_in)}</td><td class="n">${esc(t.tc_out)}</td><td>${t.alerts.map(a=>clock(a.t)+' '+esc(a.msg)).join('<br>')||'None'}${t.note?'<br><span class="ok">'+esc(t.note)+'</span>':''}</td></tr>`;
    h+='</table></div>';
  }
  h+='<h2>Alerts and warnings</h2>';
  h+=r.alerts.length?'<div class="scroll"><table><tr><th>Time</th><th>Deck</th><th>What happened</th></tr>'+r.alerts.map(a=>`<tr><td class="n">${clock(a.t)}</td><td>${esc(a.deck)}</td><td class="${esc(a.level)}">${esc(a.msg)}</td></tr>`).join('')+'</table></div>':'<p>None on this day.</p>';
  $('out').innerHTML=h;
  $('foot').textContent='Times are from the monitor computer. Each deck is read every '+r.poll_seconds+' seconds, so starts, stops and timecode can be up to '+r.poll_seconds+' seconds late. This report is new and has not yet been checked against real decks: compare a few clips with the decks before relying on it.';
}
$('day').onchange=()=>load($('day').value);
$('print').onclick=()=>window.print();
load('');
</script></body></html>
"""


LOG_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Show log - Ki Pro Monitor</title>
<style>
:root{--bench:#1b1c1e;--paper:#f4f0e4;--ink:#1d1b17;--soft:#6d685c;--rule:rgba(0,0,0,.16);--red:#b8321f;
  --cond:"Avenir Next Condensed","Roboto Condensed","Arial Narrow","Helvetica Neue",Arial,sans-serif;
  --mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace}
*{box-sizing:border-box}
body{margin:0;padding:14px 12px 40px;background:var(--bench);color:#d8d4ca;font:16px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif}
.bar{max-width:820px;margin:0 auto 12px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.bar button,.bar select,.bar a.btn,details input{font:600 .8rem var(--cond);letter-spacing:.08em;text-transform:uppercase;color:#e9e6de;background:linear-gradient(#474a4e,#34373a);border:1px solid #000;border-radius:4px;padding:9px 13px;min-height:40px;text-decoration:none;cursor:pointer;box-shadow:inset 0 1px 0 rgba(255,255,255,.1)}
.bar a.btn{display:inline-flex;align-items:center}
.bar a.back{margin-left:auto;color:#9a9c9f;font:600 .76rem var(--cond);letter-spacing:.14em;text-transform:uppercase}
:is(button,select,a,input,summary):focus-visible{outline:2px solid #f0b24a;outline-offset:2px}
details{max-width:820px;margin:0 auto 14px;color:#9a9c9f;font-size:.88rem}
summary{cursor:pointer;width:fit-content}
details div{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
details input{flex:1 1 240px;text-transform:none;letter-spacing:0;font:inherit;background:#101112;cursor:text}
.sheet{max-width:820px;margin:0 auto;padding:26px 30px 22px;color:var(--ink);border-radius:2px;
  background:repeating-linear-gradient(90deg,rgba(0,0,0,.022) 0 1px,transparent 1px 5px),linear-gradient(#f7f3e8,#ece7d8);
  box-shadow:0 1px 0 rgba(255,255,255,.5) inset,0 10px 26px rgba(0,0,0,.5)}
.head{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;flex-wrap:wrap;padding-bottom:10px;border-bottom:3px double var(--ink)}
h1{margin:0;font:700 2rem/1 var(--cond);letter-spacing:.14em;text-transform:uppercase}
#sub{margin:0;text-align:right;font:.86rem/1.35 var(--mono);color:var(--soft)}
#sub b{display:block;color:var(--ink);font-size:.95rem}
.grid{display:grid;grid-template-columns:auto auto auto 1fr auto}     /* one grid, so headings sit over their columns */
.cols,.row{display:contents}
.cols>span{padding:10px 18px 5px 0;font:600 .68rem var(--cond);letter-spacing:.18em;text-transform:uppercase;color:var(--soft)}
.row>*{padding:8px 18px 8px 0;border-top:1px dashed var(--rule);line-height:1.75rem}
.row>.x{padding-right:0;display:flex;align-items:flex-start}
.t{font:.82rem var(--mono);color:var(--soft)}
.tc{font:700 1.08rem var(--mono);letter-spacing:.02em;white-space:nowrap}
.tc small{display:block;font:.72rem/1.3 var(--mono);color:var(--soft);letter-spacing:0}
.what input{min-width:3.5em;max-width:11em;line-height:1.2;font:700 .8rem var(--cond);letter-spacing:.12em;text-transform:uppercase;color:var(--ink);background:none;border:1.5px solid var(--ink);border-radius:3px 6px 4px 7px;padding:2px 7px;field-sizing:content}
.note input{width:100%;font:inherit;line-height:1.3;color:var(--ink);background:none;border:0;border-bottom:1px solid transparent;padding:1px 0}
.note input:hover,.note input:focus{border-bottom:1px dashed var(--soft)}
.note input::placeholder{color:rgba(0,0,0,.3)}
.x{border:0;background:none;color:var(--soft);font-size:1rem;cursor:pointer}
.none{padding:22px 0 8px;color:var(--soft)}
#foot{margin:18px 0 0;padding-top:10px;border-top:1px solid var(--ink);font-size:.72rem;line-height:1.45;color:var(--soft)}
@media (max-width:600px){ .sheet{padding:18px 14px} h1{font-size:1.5rem}
  .grid{display:block} .cols{display:none} .row{display:grid;grid-template-columns:auto 1fr auto;gap:0 10px;padding:8px 0;border-top:1px dashed var(--rule)}
  .row>*{padding:0;border:0} .t{grid-column:1/-1;line-height:1.3} .tc,.what,.row>.x{grid-row:2} .row>.x{grid-column:3} .note{grid-column:1/-1;grid-row:3} }
@media print{ body{background:#fff;padding:0} .bar,details,.x{display:none} .sheet{max-width:none;padding:0;background:none;box-shadow:none}
  .row{break-inside:avoid} .note input:placeholder-shown{visibility:hidden} }
</style></head><body>
<div class="bar"><select id="day" aria-label="Day"></select><button id="print">Print or save as PDF</button><a class="btn" id="csv" href="#">Download spreadsheet</a><a class="back" href="/">Back to the monitor</a></div>
<details><summary>Change the mark buttons</summary><div><input id="btns" aria-label="Mark buttons on the monitor, with commas between"><button class="x" id="saveBtns" style="color:#e9e6de;font:600 .8rem var(--cond);letter-spacing:.08em;text-transform:uppercase">Save</button></div><p style="margin:6px 0 0">Names with commas between, such as In, Out, Mark. They show on the monitor page.</p></details>
<div class="sheet">
  <div class="head"><h1>Show log</h1><p id="sub"></p></div>
  <div id="out"></div>
  <p id="foot"></p>
</div>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const clock=t=>t?new Date(t*1000).toLocaleTimeString([], {hour12:false}):'';
async function post(path,body){ const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}); const j=await r.json().catch(()=>({})); if(!r.ok) throw new Error(j.error||'Could not save'); return j; }
async function load(day){
  let r; try{ r=await (await fetch('/api/log?day='+encodeURIComponent(day||''),{cache:'no-store'})).json(); }catch(e){ $('out').innerHTML='<p class="none">Could not reach the monitor computer.</p>'; return; }
  $('day').innerHTML=(r.days.length?r.days:[r.day]).map(d=>`<option ${d===r.day?'selected':''}>${d}</option>`).join('');
  $('csv').href='/api/log.csv?day='+r.day;
  const n=r.rows.length;
  $('sub').innerHTML='<b>'+esc(new Date(r.day+'T12:00:00').toLocaleDateString([], {weekday:'long',year:'numeric',month:'long',day:'numeric'}))+'</b>'+n+' mark'+(n===1?'':'s');
  let h='<div class="grid"><div class="cols"><span>Time</span><span>Timecode</span><span>What</span><span>Note</span><span></span></div>';
  for(const x of r.rows){
    h+=`<div class="row" data-id="${esc(x.id)}"><span class="t">${clock(x.t)}</span><span class="tc">${esc(x.tc||'no timecode')}${x.others.map(o=>`<small>${esc(o.deck)} ${esc(o.tc)}</small>`).join('')}</span><span class="what"><input data-f="label" value="${esc(x.label)}" size="${Math.max(3,x.label.length)}" aria-label="What"></span><span class="note"><input data-f="note" value="${esc(x.note)}" placeholder="Add a note" aria-label="Note"></span><button class="x" title="Remove this mark" aria-label="Remove this mark">×</button></div>`;
  }
  h+='</div>';
  $('out').innerHTML=r.rows.length?h:'<p class="none">Nothing on this day yet. Press a mark button on the monitor page to note the timecode.</p>';
  $('foot').textContent='Times are from the monitor computer. A mark is the timecode the monitor had when the button was pressed, so allow for the time it took to press it. This log is new and has not yet been checked against real decks: compare a mark or two with the recording before relying on it.';
}
$('out').addEventListener('change',e=>{ const r=e.target.closest('[data-id]'); if(r&&e.target.dataset.f) post('/api/mark',{id:r.dataset.id,[e.target.dataset.f]:e.target.value}).catch(x=>alert(x.message)); });
$('out').addEventListener('keydown',e=>{ if(e.key==='Enter'&&e.target.tagName==='INPUT') e.target.blur(); });
$('out').addEventListener('click',e=>{ const r=e.target.closest('[data-id]'); if(r&&e.target.classList.contains('x')&&confirm('Remove this mark from the log?')) post('/api/mark',{id:r.dataset.id,delete:true}).then(()=>load($('day').value)).catch(x=>alert(x.message)); });
$('day').onchange=()=>load($('day').value);
$('print').onclick=()=>window.print();
fetch('/api/status',{cache:'no-store'}).then(r=>r.json()).then(s=>{ $('btns').value=s.mark_buttons.join(', '); });
$('saveBtns').onclick=()=>post('/api/settings',{mark_buttons:$('btns').value.split(',')}).then(()=>{ $('saveBtns').textContent='Saved'; setTimeout(()=>$('saveBtns').textContent='Save',1500); }).catch(x=>alert(x.message));
load('');
</script></body></html>
"""


def selftest(gui):
    """Used by the automated build to prove a packaged copy really starts. Touches no settings."""
    srv = Server(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    page = http_get("127.0.0.1:%d" % port, "/", 5)
    status = json.loads(http_get("127.0.0.1:%d" % port, "/api/status", 5))
    assert "Ki Pro Monitor" in page, "page did not load"
    assert status["version"] == VERSION and status["decks"] == [], "status did not load"
    assert decode_alarm("CAEQAA==") == (True, "") and decode_alarm("CAAQAA==") == (False, ""), "alarm decode"
    assert "Show report" in http_get("127.0.0.1:%d" % port, "/report", 5), "report page did not load"
    assert json.loads(http_get("127.0.0.1:%d" % port, "/api/report", 5))["decks"] == [], "report did not load"
    assert "Show log" in http_get("127.0.0.1:%d" % port, "/log", 5), "log page did not load"
    if gui:
        run_window("http://localhost:%d" % port, "http://192.168.1.32:%d" % port, close_after_ms=1500)
    srv.shutdown()


def main():
    ap = argparse.ArgumentParser(description="Status wall for AJA Ki Pro recorders. Watch-only.")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--window", action="store_true", help="show the small app window (default in the packaged app)")
    ap.add_argument("--no-window", action="store_true", help="run in the terminal only")
    ap.add_argument("--no-browser", action="store_true", help="do not open the monitor page at start")
    ap.add_argument("--selftest", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--gui", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_known_args()[0]

    if args.selftest:
        try:
            selftest(args.gui)
        except BaseException:
            out = os.environ.get("KIPRO_SELFTEST_LOG")
            if out:
                with open(out, "w", encoding="utf-8") as f:
                    f.write(traceback.format_exc())
            traceback.print_exc()
            os._exit(1)
        print("selftest ok")
        os._exit(0)

    window = (FROZEN or args.window) and not args.no_window
    srv = None
    for port in range(args.port, args.port + 10):
        if already_running(port):
            if not args.no_browser:
                webbrowser.open("http://localhost:%d" % port)
            tell("Ki Pro Monitor is already running on this computer. Opening it in your browser.")
            return
        try:
            srv = Server(("0.0.0.0", port), Handler)
            break
        except OSError:
            continue
    if srv is None:
        tell("Could not start: ports %d to %d are all in use on this computer." % (args.port, args.port + 9), error=True)
        sys.exit(1)

    load_config()
    history_open()
    if CONFIG.get("auto_arm", True):
        CONFIG["armed"] = False          # auto-arm decides once it sees what the decks are doing
    sync_decks()
    if CONFIG.get("record"):                 # it was saving deck readings when it last closed: carry on in a new file
        try:
            REC.start()
        except OSError as e:
            log("Monitor", "info", "Could not carry on saving deck readings: %s" % e)
    threading.Thread(target=supervise, daemon=True).start()
    url_local = "http://localhost:%d" % port
    url_lan = "http://%s:%d" % (lan_ip(), port)
    print("Ki Pro Monitor v%s is running. Leave this window open." % VERSION)
    print("  On this computer:   " + url_local)
    print("  Phones and tablets: " + url_lan)
    if FROZEN and not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url_local)).start()
    if window:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            run_window(url_local, url_lan)
            return
        except Exception:
            traceback.print_exc()        # no window toolkit: keep monitoring without one
            while True:
                time.sleep(3600)
    print("Press Ctrl+C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
