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
print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
