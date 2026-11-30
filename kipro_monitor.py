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
CORE = [P_TRANSPORT, P_MEDIA, P_CLIP, P_NAME]

# Extra read-only parameters picked out of each deck's own parameter list.
MEDIA_RE = re.compile(r"MediaAvailable|PercentRemain|MediaRemain|PercentFree", re.I)
ALARM_RE = re.compile(r"Alarm|Warning|DroppedFrame")
INPUT_RE = re.compile(r"Detect\w*Input\w*Format|Input\w*Detect|Input\w*Status", re.I)
MAX_EXTRAS = 40
MAX_AUDIO = 12                  # audio settings shown per deck. Shown only: none has been checked on a real deck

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
    for pid, label in (("eParamID_EncodeChannels", "Encode channels"), ("eParamID_ChannelsToRecord", "Channels to record"),
                       ("eParamID_EncodeType", "Encode Type, main setting"),
                       ("eParamID_EncodeType_High_FR", "Encode Type, high frame rates"),
                       ("eParamID_EncodeType_Low_FR", "Encode Type, low frame rates"),
                       ("eParamID_FileFormat", "File format"), ("eParamID_FileFormat_Multi", "File format, multi-channel"),
                       ("eParamID_FileType", "File type")):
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

VERSION = "15"
NOTREC_HOLD = 6.0       # with auto-arm on, a stopped deck alerts after this many seconds (lets a stop-all disarm first)
PARTIAL_ROLL = 15.0     # auto-arm when most decks have been recording this long, so a deck that never started alerts
TC_STUCK = 8.0          # recording but timecode frozen this long = alert

DEFAULT_CONFIG = {"record": False, "poll_seconds": 2, "media_warn_pct": 15, "media_warn_min": 20, "auto_arm": True,
                  "armed": False, "look": "showpocket", "show_minutes": 0, "devices": []}
AUTO = {"suppress": False, "partial_since": None, "rolling": False}
LOOKS = ("showpocket", "multiview", "rack", "table")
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
        self.media_last = {}        # (drive, unit) -> last reading
        self.media_hist = {}        # (drive, unit) -> times the reading dropped during this recording
        self.cmp = None             # what this deck records, for comparing with the other decks
        self.mismatch = []          # warnings from that comparison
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
            self.rec_clip = ""
            history({"kind": "roll", "deck": self.cfg["name"], "tc": tc, "late": not self.tracked})
        if rec:
            self.rec_clip = values.get(P_CLIP, {}).get("value", "") or self.rec_clip
        if not rec and self.rec_since is not None:
            self.learn_rates()
            self.rec_since, self.notrec_since = None, now
            history({"kind": "cut", "deck": self.cfg["name"], "tc": tc, "clip": self.rec_clip})
        self.tracked = True
        if tc != self.tc_last:
            if self.tc_last:
                self.tc_live = True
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
                            self.tc = str(e["str_value"])
                    if REC.on and ev:        # at most one saved event per parameter per second
                        keep = {}
                        for e in ev:
                            keep[str(e.get("param_id")) if isinstance(e, dict) else ""] = e
                        keep = [e for k, e in keep.items() if t0 - self.ev_saved.get(k, 0) >= 1]
                        for e in keep:
                            self.ev_saved[str(e.get("param_id")) if isinstance(e, dict) else ""] = t0
                        if keep:
                            REC.write(self, "event", events=keep)
                    self.stop.wait(0.5 if time.time() - t0 < 0.05 else 0.05)
            except Exception:
                self.stop.wait(10)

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
            for n in sorted(slots):
                sp, sv = slots[n]
                if not is_mounted(sv):
                    if (sv["text"].lower() == "error" or (not sv["text"] and sv["value"] == "9")) and sp not in ignore:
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
            # no video is red while armed on a deck that should be recording, amber otherwise
            video_level = "crit" if CONFIG.get("armed") and cfg.get("expect", True) else "warn"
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
                        lvl = video_level
                elif x["kind"] == "input":      # a Ki Pro GO channel
                    en = values.get("eParamID_Ch%dEnable" % x["n"])
                    if en and (en["value"].strip() == "0" or en["text"].lower() == "disable"):
                        continue
                    if not (v["value"].strip() == "0" or low in ("unknown", "no input", "error")):
                        continue
                    lvl, msg = video_level, "No video on channel %d" % x["n"]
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

        model = "GO" if slots else "Ultra"
        sig = "%s|%s|%s" % (model, norm_format(fmt) if fmt else "", codec)
        self.cmp = None
        if self.online and cfg.get("compare", True):
            self.cmp = {"model": model, "sig": sig, "format": norm_format(fmt) if fmt else "",
                        "codec": enc if codec_sure else "", "file": ftype}
            alerts.extend(self.mismatch)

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
        return {
            "id": cfg["id"], "name": cfg["name"], "host": cfg["host"], "expect": cfg.get("expect", True),
            "online": self.online, "state": state if self.online else "", "recording": bool(recording and self.online),
            "media": media if self.online else None,
            "clip": values.get(P_CLIP, {}).get("value", "") if self.online else "",
            "sysname": values.get(P_NAME, {}).get("value", ""),
            "tc": (values.get(P_TTC, {}).get("value") or self.tc) if self.online else "", "alerts": alerts, "level": level,
            "params": params, "scan_note": self.scan_note, "scanned": self.scanned,
            "eta": eta if self.online else None, "hidden": hidden_n, "can_hide": can_hide,
            "tc_check": cfg.get("tc_check", True),
            "format": fmt if self.online else "", "format_in": fmt_in if self.online else "",
            "codec": codec if self.online else "",
            "fit": fit, "fit_ok": fit_ok, "compare": cfg.get("compare", True),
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
    for d in DECKS.values():
        d.mismatch = out[id(d)]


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
            if not sn["compare"]:
                notes.append("Not compared with the other decks")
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
        with config_lock:
            if path == "/api/devices":
                errors = set_devices_from_text(str(body.get("text", "")))
                if errors:
                    return self.send(400, {"error": " ".join(errors)})
            elif path == "/api/settings":
                if "auto_arm" in body:
                    CONFIG["auto_arm"] = bool(body["auto_arm"])
                if body.get("look") in LOOKS:
                    CONFIG["look"] = body["look"]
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
                deck = DECKS.get(d["id"])
                if body.get("dismiss") and deck:
                    with deck.lock:
                        vals = dict(deck.values)
                    now_raised = {p: vals[p]["value"] for p in FLAGS
                                  if p in vals and (decode_alarm(vals[p]["value"]) or (False,))[0]}
                    d["dismissed"] = now_raised
                    log(d["name"], "info", "%d alarm%s hidden by hand" % (len(now_raised), "" if len(now_raised) == 1 else "s"))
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
#counts small{display:block;color:var(--dim);font-weight:400;font-size:.875rem;letter-spacing:0}
#banner{display:none;margin:12px 12px 0;padding:12px 14px;border-radius:6px;background:var(--red);color:#fff;font-weight:700;font-size:1.05rem;align-items:center;gap:12px;justify-content:space-between}
#banner.show{display:flex}
#banner button{background:#fff;color:#8f2212;border:0;font-weight:700}
#link{display:none;margin:12px 12px 0;padding:12px 14px;border-radius:6px;background:var(--amber);color:var(--amber-ink);font-weight:700}
#wall{display:grid;grid-template-columns:repeat(auto-fill,minmax(158px,1fr));gap:10px;padding:12px}
.deck{background:var(--box);border:2px solid var(--line);border-radius:6px;display:flex;flex-direction:column;min-height:132px;cursor:pointer;text-align:left;padding:0;overflow:hidden}
.deck .body{padding:10px 11px 7px;flex:1;display:flex;flex-direction:column;gap:5px;min-width:0}
.state{display:flex;align-items:center;gap:7px;font-weight:700}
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
#log div{display:flex;gap:10px;border-top:1px solid var(--line);padding:4px 0}
#log time{color:var(--dim);flex:none;font-variant-numeric:tabular-nums}
#log .crit{color:var(--red-text)} #log .warn{color:var(--amber-text)} #log .ok{color:var(--green)}
#ver{color:var(--dim);font-size:.8rem;padding:0 12px 24px}
dialog{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:6px;width:min(560px,94vw);max-height:88vh;padding:18px}
dialog::backdrop{background:rgba(14,12,11,.6)}
dialog h3{margin:0 0 8px;font-size:1.25rem;letter-spacing:-.02em}
dialog p{color:var(--dim);margin:6px 0 10px;font-size:.95rem}
textarea,input[type=number]{width:100%;background:var(--field);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:10px;font-family:var(--mono);font-size:16px}
textarea{min-height:240px}
.row{display:flex;gap:8px;justify-content:flex-end;margin-top:12px;flex-wrap:wrap}
.err{color:var(--red-text);font-weight:600;margin-top:8px}
label.chk{display:flex;gap:10px;align-items:flex-start;padding:9px 0;border-top:1px solid var(--line);line-height:1.3}
label.chk input{width:20px;height:20px;flex:none;margin-top:1px}
label.chk small{display:block;color:var(--dim)}
#cols{display:none}
#found{margin-top:8px;color:var(--dim);font-size:.95rem}
small.pid{font-family:var(--mono);font-size:.72rem;overflow-wrap:anywhere}
select{font:inherit;color:inherit;background:var(--field);border:1px solid var(--line);border-radius:6px;padding:9px;width:100%}

/* ---------- look: Multiviewer. Black, square, labels under each tile like a multiviewer's UMDs ---------- */
html[data-look=multiview]{color-scheme:dark;
  --bg:#000; --text:#f2f2f2; --dim:#9a9a9a; --box:#0c0c0c; --box2:#1c1c1c; --line:#3c3c3c; --field:#0c0c0c;
  --red:#e10600; --red-text:#ff6b66; --red-bg:#2a0000; --red-flash:#5c0000;
  --amber:#ffc400; --amber-ink:#000; --amber-text:#ffc400; --green:#00c853;
  --sans:"Avenir Next Condensed","Roboto Condensed","Arial Narrow","Helvetica Neue",Arial,sans-serif}
[data-look=multiview] :is(button,.deck,dialog,#banner,#link,textarea,input,select,.bar){border-radius:0}
[data-look=multiview] #wall{gap:3px;padding:6px}
[data-look=multiview] .umd{justify-content:center;text-align:center;text-transform:uppercase;letter-spacing:.04em}
[data-look=multiview] .umd span:last-child{display:none}
[data-look=multiview] .tc{font-family:var(--mono);font-size:1.35rem;font-weight:500}
[data-look=multiview] .state{font-size:.8rem;letter-spacing:.08em;text-transform:uppercase;color:var(--dim)}
[data-look=multiview] .dot{display:none}
[data-look=multiview] .state.rec{align-self:flex-start;background:var(--red);color:#fff;padding:1px 8px}
[data-look=multiview] button{text-transform:uppercase;letter-spacing:.05em;font-size:.85rem}
[data-look=multiview] .bar{height:4px}

/* ---------- look: Rack. Faceplates, an amber timecode window, and board tape for the names ---------- */
html[data-look=rack]{color-scheme:dark;
  --bg:#232527; --text:#e9e6df; --dim:#a3a097; --box:#35383b; --box2:#f3f0e6; --line:#131415; --field:#17181a;
  --red:#e5351f; --red-text:#ff8a78; --red-bg:#4a2320; --red-flash:#70302a;
  --amber:#ffb000; --amber-ink:#1d1400; --amber-text:#ffb000; --green:#46d160;
  --sans:"Avenir Next Condensed","Roboto Condensed","Arial Narrow","Helvetica Neue",Arial,sans-serif}
[data-look=rack] :is(button,.deck,dialog,#banner,#link,textarea,input,select){border-radius:3px}
[data-look=rack] button{background:linear-gradient(#474a4e,#34373a);box-shadow:inset 0 1px 0 rgba(255,255,255,.1);text-transform:uppercase;letter-spacing:.06em;font-size:.82rem}
[data-look=rack] button.on{background:var(--red)}
[data-look=rack] #banner button{background:#fff}
[data-look=rack] .deck{border-width:1px;background:linear-gradient(#3c3f43,#2e3033);box-shadow:inset 0 1px 0 rgba(255,255,255,.08)}
[data-look=rack] .deck.crit{background:var(--red-bg)}
[data-look=rack] .tc{font-family:var(--mono);font-weight:500;letter-spacing:.04em;color:#ffb000;background:#0b0b0a;border:1px solid #000;border-radius:2px;padding:4px 8px;box-shadow:inset 0 0 6px #000}
[data-look=rack] .state{text-transform:uppercase;font-size:.78rem;letter-spacing:.1em;color:var(--dim)}
[data-look=rack] .state.rec{color:var(--text)}
[data-look=rack] .dot{width:12px;height:12px;background:#4a1512;border:1px solid #000}
[data-look=rack] .rec .dot{background:#ff3b22;box-shadow:0 0 8px #ff3b22}
[data-look=rack] .bar{height:8px;border-radius:1px;background:#0b0b0a;border:1px solid #000}
[data-look=rack] .bar i{background-image:repeating-linear-gradient(90deg,transparent 0 6px,#0b0b0a 6px 8px)}
[data-look=rack] .umd{color:#141414;text-transform:uppercase;letter-spacing:.03em;font-weight:800;border-top-color:#000}
[data-look=rack] .umd span:last-child{color:#555}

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
[data-look=table] .state{grid-column:2;grid-row:1}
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
  <div id="counts">Connecting…</div>
  <button id="arm" aria-pressed="false">Arm</button>
  <button id="snd" aria-pressed="false">Sound off</button>
  <button id="pre" class="quiet">Pre-show check</button>
  <button id="edit" class="quiet">Decks</button>
</header>
<div id="link">Lost contact with the monitor computer. This screen is not live.</div>
<div id="banner"><span id="bmsg"></span><button id="ack">Acknowledge</button></div>
<div id="cols"><span>Deck</span><span>State</span><span>Timecode</span><span>Format</span><span>Clip</span><span>Media</span><span>Alerts</span></div>
<main id="wall"></main>
<div id="empty" hidden><p>No decks yet.</p><button id="find0">Find Ki Pros on this network</button></div>
<section><h2>Recent events</h2><div id="log"></div>
<p style="margin:12px 0 0"><a href="/report" style="color:var(--text)">Show report: every record and alert, by day</a></p></section>
<div id="ver"></div>

<dialog id="dlgDecks"><h3>Decks and settings</h3>
  <p>One deck per line: name, then IP address. Tiles appear in this order.</p>
  <textarea id="txt" spellcheck="false" placeholder="Ultra 1, 192.168.10.101&#10;Ultra 2, 192.168.10.102&#10;GO A, 192.168.10.121"></textarea>
  <div class="row" style="justify-content:flex-start;align-items:center;margin-top:8px">
    <button id="find">Find Ki Pros on this network</button>
    <input id="range" type="text" inputmode="decimal" placeholder="192.168.1" aria-label="Network to search, first three numbers" style="flex:1;min-width:8rem;background:var(--field);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:10px;font-size:16px">
  </div>
  <div id="found"></div>
  <p style="margin-top:16px">Warn when media drops to this percent left:</p>
  <input id="warn" type="number" min="1" max="90" inputmode="numeric">
  <p style="margin-top:12px">Warn when a drive has this many minutes of recording left (0 turns this off):</p>
  <input id="warnmin" type="number" min="0" max="600" inputmode="numeric">
  <p style="margin-top:12px">Planned record length, as hours:minutes such as 3:00. Each deck then says whether its drives will last. Leave blank to turn this off:</p>
  <input id="plan" type="text" placeholder="3:00" style="width:100%;background:var(--field);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:10px;font-family:var(--mono);font-size:16px">
  <label class="chk" style="margin-top:12px"><input type="checkbox" id="auto"><span>Arm automatically<small>Arms when the decks start recording and disarms when they all stop. A single deck that stops still alerts.</small></span></label>
  <p style="margin-top:12px">Look, for everyone viewing:</p>
  <select id="look"><option value="showpocket">Show Pocket</option><option value="multiview">Multiviewer</option><option value="rack">Rack</option><option value="table">Table</option></select>
  <h2>Save deck readings, for testing</h2>
  <p>Keeps a file on the monitor computer of everything the decks report, so the monitor can be tested later without them. It only reads. Each deck also gets one slow, complete read of all its settings, which waits while that deck is recording.</p>
  <div class="row" style="justify-content:flex-start;margin-top:0"><button id="rec" type="button">Start saving</button></div>
  <p id="recInfo" style="margin-top:8px"></p>
  <div id="recFiles"></div>
  <div class="err" id="err"></div>
  <div class="row"><button class="quiet" id="cancel">Cancel</button><button id="save">Save</button></div>
</dialog>
<dialog id="dlgDeck"><h3 id="dName"></h3><div id="dBody"></div>
  <div class="row"><button class="quiet" id="rescan">Re-read deck parameters</button><button id="close">Close</button></div>
</dialog>

<dialog id="dlgPre"><h3>Pre-show check</h3><div id="preBody"></div>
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

function tile(d,fresh){
  const waiting=d.online===null;
  const state=waiting?'Checking…':(d.online?(d.state||'Online'):'Offline');
  const m=d.media, warn=S.media_warn_pct;
  const mcls=m==null?'':(m<=warn/3?'out':(m<=warn?'low':''));
  const why=d.alerts.map(a=>esc(a.msg)).join('<br>');
  const fmt=(d.format||d.format_in||d.codec)?`<div class="fmtbox">${d.format?`<div class="fmt">${esc(d.format)}</div>`:''}${d.format_in?`<div class="codec">Input now ${esc(d.format_in)}</div>`:''}${d.codec?`<div class="codec">${esc(d.codec)}</div>`:''}</div>`:'';
  const left=d.eta==null?'':(d.eta>=3600?Math.floor(d.eta/3600)+'h '+String(Math.floor(d.eta%3600/60)).padStart(2,'0')+'m':Math.floor(d.eta/60)+' min')+' left';
  return `<button class="deck ${d.level==='ok'?'':d.level} ${fresh?'fresh':''} ${waiting?'wait':''}" data-id="${esc(d.id)}">
    <div class="body">
      <div class="state ${d.recording?'rec':''}"><span class="dot"></span>${esc(d.recording?'REC':state)}</div>
      ${d.tc?`<div class="tc">${esc(d.tc)}</div>`:''}
      ${d.clip?`<div class="clip">${esc(d.clip)}</div>`:''}
      ${fmt}
      ${m!=null?`<div class="media"><div class="bar ${mcls}"><i style="width:${Math.max(0,Math.min(100,m))}%"></i></div>${Math.round(m)}%</div>`:''}
      ${left?`<div class="note">${esc(left)}</div>`:''}
      ${d.fit?`<div class="note">${esc(d.fit)}</div>`:''}
      ${why?`<div class="why">${why}</div>`:''}
      ${d.hidden?`<div class="note hid">${d.hidden} alarm${d.hidden===1?'':'s'} hidden</div>`:''}
    </div>
    <div class="umd"><span>${esc(d.name)}</span><span>${esc(d.host.replace(/^\d+\.\d+\./,'.'))}</span></div>
  </button>`;
}

function render(){
  const n=S.decks.length, rec=S.decks.filter(d=>d.recording).length, off=S.decks.filter(d=>d.online===false).length;
  const crit=S.decks.filter(d=>d.level==='crit').length, warn=S.decks.filter(d=>d.level==='warn').length;
  $('counts').innerHTML=`${rec} of ${n} recording<small>${off?off+' offline, ':''}${crit} alert${crit===1?'':'s'}, ${warn} warning${warn===1?'':'s'}${S.armed?'':(S.auto_held?' (disarmed by hand until all decks stop)':(S.auto_arm?' (will arm when the decks roll)':' (not armed)'))}</small>`;
  document.documentElement.dataset.look=S.look;
  $('ver').textContent='Ki Pro Monitor v'+S.version+'. Watch-only: it never sends a command to a deck.'+(S.rec.on?' Saving deck readings to a file.':'');
  recInfo();
  $('arm').textContent=S.armed?'Armed':'Arm'; $('arm').classList.toggle('on',S.armed); $('arm').setAttribute('aria-pressed',S.armed);
  const keys=critKeys(); for(const k of [...acked]) if(!keys.includes(k)) acked.delete(k);
  const fresh=keys.filter(k=>!acked.has(k)); const freshIds=new Set(fresh.map(k=>k.split('|')[0]));
  $('wall').innerHTML=S.decks.map(d=>tile(d,freshIds.has(d.id))).join('');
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
    const r=await fetch('/api/status',{cache:'no-store'}); S=await r.json(); misses=0; $('link').style.display='none'; render();
  }catch(e){ if(++misses>=3){$('link').style.display='block'; window._alarm=true; document.title='(!) NOT LIVE - Ki Pro Monitor';} }
}
setInterval(tick,1000); tick();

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

$('edit').onclick=()=>{ $('txt').value=(S?S.decks:[]).map(d=>d.name+', '+d.host).join('\n'); $('warn').value=S?S.media_warn_pct:15; $('warnmin').value=S?S.media_warn_min:20; $('plan').value=(S&&S.show_minutes)?Math.floor(S.show_minutes/60)+':'+String(S.show_minutes%60).padStart(2,'0'):''; $('auto').checked=S?S.auto_arm:true; $('look').value=S?S.look:'showpocket'; $('found').textContent=''; $('err').textContent=''; recFiles(); $('dlgDecks').showModal(); };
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
  const box=$('found'), have=new Set($('txt').value.split('\n').map(l=>l.split(',').pop().trim()).filter(Boolean));
  const last=h=>+h.split(':')[0].split('.').pop();
  list.sort((a,b)=>a.host.localeCompare(b.host,undefined,{numeric:true}));
  if(!list.length){ box.textContent='No Ki Pros answered on '+pre.map(p=>p+'.x').join(' or ')+'. Check they are powered, on this network, and have web login turned off. If they use a different range, type its first three numbers in the box.'; return; }
  box.innerHTML=list.map((f,i)=>{const dup=have.has(f.host); return `<label class="chk"><input type="checkbox" class="fnd" data-i="${i}" ${dup?'disabled':'checked'}><span>${esc(f.name||f.model)}<small>${esc(f.host)}, ${esc(f.model)}${dup?', already in the list':''}</small></span></label>`;}).join('')
    +'<div class="row" style="justify-content:flex-start"><button id="addf">Add ticked decks to the list</button></div>';
  $('addf').onclick=()=>{ const lines=[...document.querySelectorAll('.fnd')].filter(c=>c.checked&&!c.disabled).map(c=>{const f=list[+c.dataset.i]; return (f.name||(f.model+' .'+last(f.host)))+', '+f.host;});
    const t=$('txt'); t.value=(t.value.trim()?t.value.trim()+'\n':'')+lines.join('\n'); box.textContent=lines.length+' added to the list. Rename them if you like, then press Save.'; };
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
$('pre').onclick=()=>{ $('dlgPre').showModal(); preCheck(); };
$('preAgain').onclick=preCheck; $('preClose').onclick=()=>$('dlgPre').close();
$('find').onclick=findDecks;
$('find0').onclick=()=>{ $('edit').onclick(); findDecks(); };
$('save').onclick=async()=>{ try{ await post('/api/devices',{text:$('txt').value}); await post('/api/settings',{media_warn_pct:$('warn').value,media_warn_min:$('warnmin').value,show_length:$('plan').value,auto_arm:$('auto').checked,look:$('look').value}); $('dlgDecks').close(); tick(); }catch(e){ $('err').textContent=e.message; } };

$('wall').onclick=e=>{const b=e.target.closest('.deck'); if(!b) return; openId=b.dataset.id; fillDeck(true); $('dlgDeck').showModal();};
$('close').onclick=()=>$('dlgDeck').close(); $('dlgDeck').addEventListener('close',()=>openId=null);
$('rescan').onclick=()=>post('/api/deck',{id:openId,rescan:true}).catch(e=>alert(e.message));
function fillDeck(force){
  const d=S.decks.find(x=>x.id===openId); if(!d){$('dlgDeck').close();return;}
  if(!force && $('dBody').contains(document.activeElement)) return;
  $('dName').textContent=d.name+'  ('+d.host+')';
  let h=`<p>${esc(d.online===false?'Offline':(d.state||'Checking…'))}${d.sysname?'. The deck calls itself “'+esc(d.sysname)+'”.':''}</p>`;
  h+=`<label class="chk"><input type="checkbox" id="exp" ${d.expect?'checked':''}><span>Alert if this deck is not recording while armed<small>Turn off for a spare or a playback deck.</small></span></label>`;
  h+=`<label class="chk"><input type="checkbox" id="tcc" ${d.tc_check?'checked':''}><span>Alert if timecode stops while this deck is recording<small>Turn off if this deck's timecode source does not run during a record.</small></span></label>`;
  h+=`<label class="chk"><input type="checkbox" id="cmpc" ${d.compare?'checked':''}><span>Compare this deck's format and codec with the other decks<small>Turn off for a deck that is meant to record something different.</small></span></label>`;
  if(d.can_hide||d.hidden){ h+='<h2>Alarms left over from earlier</h2><p>Hiding takes the alarms showing now off this tile. Each one comes back by itself if the deck clears it and raises it again.</p><div class="row" style="justify-content:flex-start;margin:0 0 6px">';
    if(d.can_hide) h+=`<button id="hide">Hide ${d.can_hide} current alarm${d.can_hide===1?'':'s'}</button>`;
    if(d.hidden) h+=`<button id="unhide" class="quiet">Show ${d.hidden} hidden</button>`;
    h+='</div>'; }
  if(d.params.length){ h+='<h2>Readouts found on this deck</h2><p>Untick any that give false alerts, such as an input you are not using.</p>';
    const what={status:'Alerts on a fault',input:'Alerts on no video',alarm:'Warns when active',media:'Media level',info:'Shown only, never alerts',slot:'Shown only',flag:'Alerts when the deck raises it'};
    for(const p of d.params) h+=`<label class="chk"><input type="checkbox" class="ign" value="${esc(p.id)}" ${p.ignored?'':'checked'} ${p.kind==='info'?'disabled':''}><span>${esc(p.label)}: <b>${esc(p.value==null?'no reading':p.value)}</b><small>${esc(what[p.kind]||'')}</small><small class="pid">${esc(p.id)}</small></span></label>`;
  } else h+=`<p>${esc(d.scan_note|| (d.scanned?'This deck lists no extra alarm or media readouts.':'Deck parameters have not been read yet.'))}</p>`;
  if(d.sources.length){ h+='<h2>Where the format and codec come from</h2><p>Every recording setting read from this deck. Compare with its front panel if the tile looks wrong.</p>';
    for(const q of d.sources) h+=`<div class="chk" style="display:block;padding:6px 0;border-top:1px solid var(--line)">${esc(q.label)}: <b>${esc(q.value||'blank')}</b><small class="pid" style="display:block;color:var(--dim)">${esc(q.id)}</small></div>`; }
  if(d.audio.length){ h+='<h2>Audio settings read from this deck</h2><p>Shown only. These never raise an alert, because nobody has yet checked them against a real deck.</p>';
    for(const q of d.audio) h+=`<div class="chk" style="display:block;padding:6px 0;border-top:1px solid var(--line)">${esc(q.label)}: <b>${esc(q.value||'blank')}</b><small class="pid" style="display:block;color:var(--dim)">${esc(q.id)}</small></div>`; }
  $('dBody').innerHTML=h;
  $('exp').onchange=e=>post('/api/deck',{id:d.id,expect:e.target.checked}).catch(x=>alert(x.message));
  $('cmpc').onchange=e=>post('/api/deck',{id:d.id,compare:e.target.checked}).catch(x=>alert(x.message));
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
