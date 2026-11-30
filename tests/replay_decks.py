"""Plays a saved deck readings file back as pretend decks, so the monitor can be run against what real
Ki Pros actually said.

    python3 tests/replay_decks.py kipro-readings-20261130-141200.jsonl

Each deck in the file gets its own port on this computer, starting at 9600. The script prints the lines
to paste into the monitor's Decks box. Time runs as it did when the file was saved; --speed 4 runs it four
times faster and --from 600 skips the first ten minutes. After the end of the file the decks hold their
last readings. Stop it with Ctrl+C.

What it can answer: every parameter the monitor read while the file was being saved, and every parameter
from the complete read (those hold the one value they had at that moment).
"""
import argparse, bisect, json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


def load(path):
    start, names, decks = None, {}, {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue                    # a half-written last line, if the monitor was cut off
            kind = row.get("kind")
            if kind == "start" and start is None:
                start = row["t"]
            elif kind == "decks":
                for d in row["decks"]:
                    names[d["id"]] = d
            did = row.get("deck")
            if did is None:
                continue
            d = decks.setdefault(did, {"reads": {}, "full": {}, "descriptors": "[]", "events": []})
            if kind == "read":
                d["reads"].setdefault(row["param"], []).append((row["t"], row.get("text"), row.get("error")))
            elif kind == "full" and "text" in row:
                d["full"][row["param"]] = row["text"]
            elif kind == "descriptors" and "text" in row:
                d["descriptors"] = row["text"]
            elif kind == "event":
                d["events"].append((row["t"], row["events"]))
    if start is None:
        sys.exit("That file has no start line, so it is not a deck readings file.")
    return start, names, decks


def make(deck, clock):
    served = {"t": 0.0}

    class H(BaseHTTPRequestHandler):
        def log_message(s, *a): pass

        def out(s, raw, code=200):
            b = raw.encode(); s.send_response(code); s.send_header('Content-Length', str(len(b))); s.end_headers(); s.wfile.write(b)

        def do_GET(s):
            u = urlparse(s.path); q = parse_qs(u.query); now = clock()
            if u.path == '/descriptors':
                return s.out(deck["descriptors"])
            a = q.get('action', [''])[0]; p = q.get('paramid', [''])[0]
            if a == 'connect':
                return s.out('{"connectionid":1}')
            if a == 'wait_for_config_events':
                time.sleep(0.5); now = clock()
                due = [e for t, evs in deck["events"] if served["t"] < t <= now for e in evs]
                served["t"] = now
                return s.out(json.dumps(due))
            if a != 'get':
                return s.out('{}', 404)
            hist = deck["reads"].get(p)
            if hist:
                i = bisect.bisect_right([h[0] for h in hist], now) - 1
                t, text, error = hist[max(i, 0)]
                if error is None:
                    return s.out(text)
                if p not in deck["full"] or i >= 0:
                    return s.out('{}', 404 if error == "HTTP 404" else 503)
            if p in deck["full"]:
                return s.out(deck["full"][p])
            s.out('{}', 404)
    return H


def main():
    ap = argparse.ArgumentParser(description="Play a saved deck readings file back as pretend decks.")
    ap.add_argument("file")
    ap.add_argument("--port", type=int, default=9600, help="first port to use")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--from", dest="skip", type=float, default=0.0, help="seconds to skip at the start")
    args = ap.parse_args()
    start, names, decks = load(args.file)
    began = time.time()
    clock = lambda: start + args.skip + (time.time() - began) * args.speed
    print("Paste these lines into the monitor's Decks box:")
    for n, did in enumerate(sorted(decks, key=lambda x: (len(x), x))):
        port = args.port + n
        threading.Thread(target=ThreadingHTTPServer(('127.0.0.1', port), make(decks[did], clock)).serve_forever, daemon=True).start()
        print("%s, 127.0.0.1:%d" % (names.get(did, {}).get("name", "Deck " + did), port))
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
