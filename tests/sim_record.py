"""Two simulated Ultras on 127.0.0.1 ports 9411 and 9412, for testing the saving of deck readings.
Unlike the other simulators, these list their parameters at /descriptors: the first as JSON, the second as
the text page a Ki Pro serves. Three of the parameters are made up. The monitor never watches the two SimOnly_ ones, so only the complete
read asks for them. Sim_AudioSource is there for the audio settings list.
/ctl?rec=1 starts a record. /seen reports every request that was not a plain read, and how many SimOnly
reads arrived while the deck was recording. Exits by itself after five minutes."""
import json, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

READS = ("get", "connect", "wait_for_config_events")


class Deck:
    def __init__(self, name, as_json):
        self.name, self.as_json = name, as_json
        self.rec, self.pct, self.tcv, self.last = False, 60.0, 3600.0, time.time()
        self.other, self.simonly_while_rec = [], 0

    def step(self):
        now = time.time(); dt = now - self.last; self.last = now
        self.tcv += dt
        if self.rec:
            self.pct -= dt / 12.0

    def values(self):
        t = self.tcv
        return {
            "eParamID_TransportState": ("2", "Recording") if self.rec else ("1", "Idle"),
            "eParamID_CurrentClip": ("Show_A_%s" % self.name, ""),
            "eParamID_SysName": (self.name, ""),
            "eParamID_TransportTimecode": ("%02d:%02d:%02d:%02d" % (t // 3600, t % 3600 // 60, t % 60, (t * 30) % 30), ""),
            "eParamID_RecordFormat": ("16", "1920x1080p 59.94"),
            "eParamID_CurrentMediaAvailable": (str(int(self.pct)), ""),
            "eParamID_DetectInputFormat": ("16", "1920x1080p 59.94"),
            "eParamID_MediaState": ("0", "Record-Play"),
            "eParamID_SelectedSlot": ("1", "S1"),
            "eParamID_EncodeType": ("1", "ProRes 422 (HQ)"),
            "eParamID_FileFormat": ("0", "MOV"),
            "eParamID_SimOnly_Firmware": ("4.2.0.5", ""),
            "eParamID_SimOnly_Reference": ("1", "Reference In"),
            "eParamID_Sim_AudioSource": ("0", "SDI"),
        }

    def descriptors(self):
        ids = list(self.values())
        if self.as_json:
            return json.dumps([{"param_id": p, "param_name": p[9:], "param_type": "enum"} for p in ids])
        return "<html><body>" + "".join(
            "<p>Paramid: %s</p><p>Name: %s</p><p>Type: enum</p><p>Access: Read Only</p>" % (p, p[9:]) for p in ids) + "</body></html>"


def make(d):
    class H(BaseHTTPRequestHandler):
        def log_message(s, *a): pass

        def out(s, raw, code=200):
            b = raw.encode(); s.send_response(code); s.send_header('Content-Length', str(len(b))); s.end_headers(); s.wfile.write(b)

        def anything_else(s):
            d.other.append(s.command + " " + s.path); s.out('{}', 405)
        do_POST = do_PUT = do_DELETE = do_PATCH = anything_else

        def do_GET(s):
            u = urlparse(s.path); q = parse_qs(u.query); d.step()
            if u.path == '/ctl':
                d.rec = q.get('rec', ['0'])[0] == '1'; return s.out('ok')
            if u.path == '/seen':
                return s.out(json.dumps({"other": d.other, "simonly_while_rec": d.simonly_while_rec}))
            if u.path == '/descriptors':
                return s.out(d.descriptors())
            a = q.get('action', [''])[0]; p = q.get('paramid', [''])[0]
            if u.path != '/config' or a not in READS:
                d.other.append("GET " + s.path); return s.out('{}', 404)
            if a == 'connect': return s.out('{"connectionid":3}')
            if a == 'wait_for_config_events': time.sleep(2); return s.out('[]')
            if 'SimOnly' in p and d.rec: d.simonly_while_rec += 1
            v = d.values()
            if p in v: return s.out(json.dumps({"paramid": "1", "name": p, "value": v[p][0], "value_name": v[p][1]}))
            s.out('{}', 404)
    return H


for port, deck in ((9411, Deck("Sim Ultra A", True)), (9412, Deck("Sim Ultra B", False))):
    threading.Thread(target=ThreadingHTTPServer(('127.0.0.1', port), make(deck)).serve_forever, daemon=True).start()
time.sleep(300)
