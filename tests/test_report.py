"""The show report, checked on made-up history: no decks or monitor needed."""
import os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import kipro_monitor as km

ok = True
def check(name, cond, extra=''):
    global ok; ok &= bool(cond); print(('PASS ' if cond else 'FAIL ') + name, extra)

day1 = time.mktime((2026, 11, 28, 14, 0, 0, 0, 0, -1)); day2 = day1 + 86400
rows = [
    {"kind": "boot", "t": day1},
    {"kind": "roll", "deck": "Ultra 1", "tc": "01:00:00:00", "late": False, "t": day1 + 10},
    {"kind": "roll", "deck": "GO 1", "tc": "00:00:00:00", "late": False, "t": day1 + 11},
    {"kind": "event", "deck": "Ultra 1", "level": "crit", "msg": "No video input", "t": day1 + 60},
    {"kind": "event", "deck": "Ultra 1", "level": "ok", "msg": "Cleared: No Video Input Alarm", "t": day1 + 70},
    {"kind": "event", "deck": "Ultra 1", "level": "info", "msg": "Idle -> Recording", "t": day1 + 71},
    {"kind": "event", "deck": "Monitor", "level": "info", "msg": "Armed", "t": day1 + 72},
    {"kind": "cut", "deck": "Ultra 1", "tc": "01:30:00:00", "clip": "Session_1", "t": day1 + 1810},
    {"kind": "event", "deck": "Ultra 1", "level": "crit", "msg": "Not recording", "t": day1 + 1820},
    {"kind": "boot", "t": day1 + 2000},                                    # the monitor was closed while GO 1 rolled
    {"kind": "roll", "deck": "GO 1", "tc": "00:33:00:00", "late": True, "t": day1 + 2010},
    {"kind": "cut", "deck": "GO 1", "tc": "00:40:00:00", "clip": "GO_2", "t": day1 + 2430},
    {"kind": "roll", "deck": "Ultra 1", "tc": "09:00:00:00", "late": False, "t": day2 + 5},
]
r = km.build_report(rows, time.strftime("%Y-%m-%d", time.localtime(day1)), ["GO 1", "Ultra 1"])
check('P1 both days offered, newest first', len(r["days"]) == 2 and r["days"][0] > r["days"][1], r["days"])
check('P1 decks in the order of the deck list', [d["name"] for d in r["decks"]] == ["GO 1", "Ultra 1"])
u = r["decks"][1]["takes"]; g = r["decks"][0]["takes"]
check('P2 Ultra 1: one record, 30 minutes, clip and timecode', len(u) == 1 and u[0]["secs"] == 1800 and u[0]["clip"] == "Session_1" and (u[0]["tc_in"], u[0]["tc_out"]) == ("01:00:00:00", "01:30:00:00"), u)
check('P2 only the alert raised during the record is listed with it', [a["msg"] for a in u[0]["alerts"]] == ["No video input"], u[0]["alerts"])
check('P3 GO 1: record cut short by closing the monitor says so', len(g) == 2 and g[0]["end"] is None and "closed" in g[0]["note"], g[0])
check('P3 GO 1: record picked up after restart says so', "Already recording" in g[1]["note"] and g[1]["secs"] == 420, g[1])
check('P4 alert list has raised and cleared, no chatter', [a["msg"] for a in r["alerts"]] == ["No video input", "Cleared: No Video Input Alarm", "Not recording"], r["alerts"])
r2 = km.build_report(rows, "")
check('P5 no day asked: newest day, record still running', r2["day"] == r["days"][0] and r2["decks"][0]["takes"][0]["note"] == "Still recording", r2["decks"])
csv = km.report_csv(r).splitlines()
check('P6 spreadsheet: heading and one line per record', len(csv) == 4 and csv[0].startswith("Deck,Clip,Started") and "0:30:00" in csv[3], csv)
check('P7 empty history gives an empty report', km.build_report([], "")["decks"] == [])
# marks and the show log
mrows = rows + [
    {"kind": "mark", "id": "a1", "label": "Speaker on", "note": "", "tc": "01:05:00:10", "src": "Ultra 1", "t": day1 + 310,
     "tcs": {"Ultra 1": "01:05:00:10", "GO 1": "00:04:59:00", "Ultra 2": "01:05:00:09"}, "rec": ["Ultra 1", "GO 1"]},
    {"kind": "mark_edit", "id": "a1", "note": "Dr Patel", "t": day1 + 320},
    {"kind": "mark", "id": "a2", "label": "Mark", "note": "", "tc": "01:06:00:00", "src": "Ultra 1", "tcs": {}, "rec": [], "t": day1 + 370},
    {"kind": "mark_del", "id": "a2", "t": day1 + 380},
    {"kind": "mark_edit", "id": "a2", "note": "too late", "t": day1 + 390},
]
lg = km.build_log(mrows, time.strftime("%Y-%m-%d", time.localtime(day1)), ["GO 1", "Ultra 1"])
mk = [x for x in lg["rows"] if x["kind"] == "mark"]
check('P8 one mark left, with its note; the removed one stays gone', len(mk) == 1 and (mk[0]["label"], mk[0]["note"], mk[0]["tc"]) == ("Speaker on", "Dr Patel", "01:05:00:10"), mk)
check('P8 a recording deck on its own timecode is listed beside the mark, a deck in step is not', mk[0]["others"] == [{"deck": "GO 1", "tc": "00:04:59:00"}], mk[0]["others"])
check('P9 the log holds marks only, no record starts or stops', [x["kind"] for x in lg["rows"]] == ["mark"], [x["kind"] for x in lg["rows"]])
lcsv = km.log_csv(lg, ["GO 1", "Ultra 1"]).splitlines()
check('P10 log spreadsheet: heading, one line per mark, a timecode column per deck', len(lcsv) == 2 and lcsv[0].startswith("Time,Timecode,What,Note,Timecode read from,GO 1 timecode,Ultra 1 timecode") and "Speaker on,Dr Patel,Ultra 1,00:04:59:00,01:05:00:10" in lcsv[1], lcsv)
check('P10 empty history gives an empty log', km.build_log([], "")["rows"] == [])
print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
