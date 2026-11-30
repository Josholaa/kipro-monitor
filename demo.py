#!/usr/bin/env python3
"""Ki Pro Monitor demo: the real monitor, watching six pretend decks on this computer.

    python3 demo.py

Opens one page with the monitor in it and a row of buttons above it that make the pretend decks roll,
stop, freeze timecode, lose video, run low on space or stop answering. Nothing here can reach a real
Ki Pro: the pretend decks live inside this script. The demo uses its own throwaway settings, so your real
deck list is not touched. Stop it with Ctrl+C.

The pretend decks behave the way tests/sim_show.py says a Ki Pro behaves. They show that the monitor
reacts correctly. They cannot show that a real deck reports things that way.
"""
import argparse, json, os, shutil, signal, socket, subprocess, sys, tempfile, threading, time, urllib.request, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "tests"))
import sim_show as sim                                   # the same pretend decks the tests use

DECKS = [("Ultra 1 Main", "u"), ("Ultra 2 Backup", "u"), ("Ultra 3 ISO", "u"), ("GO 1", "g"), ("GO 2", "g"), ("Ultra 4 Spare", "u")]
FIRST_DECK_PORT = 9701
# what each button does to a pretend deck, and which kinds of deck have it
ACTIONS = [("rec", "Recording", "ug"), ("freeze", "Timecode frozen", "ug"), ("video", "Video hit", "u"), ("low", "Drive nearly full", "ug"),
           ("unformatted", "Media unformatted", "u"), ("odd", "Different format or codec", "ug"), ("off", "Not answering", "ug")]
AUDIO = "eParamID_Demo_AudioSource"         # not a real Ki Pro parameter
states = []


def fresh(st, name):
    kind = st.kind
    st.__dict__.clear()
    st.__init__(kind)
    st.sys, st.on = name, set()


def apply(st, what, on):
    (st.on.add if on else st.on.discard)(what)
    if what == "rec": st.rec = on
    elif what == "freeze": st.tc_run = not on
    elif what == "video": st.flag = on
    elif what == "unformatted": st.unf = on
    elif what == "off": st.off = on
    elif what == "low":
        st.pct, st.kb = (6.0, [300000.0, 9000000.0]) if on else (60.0, [2000000.0, 9000000.0])
    elif what == "odd":
        if st.kind == "u": st.fmt = "1920x1080i 59.94" if on else "1920x1080p 59.94"
        else: st.enc = "High" if on else "Medium"


def deck_handler(st):
    Base = sim.make(st)

    class H(Base):
        def do_GET(s):
            if getattr(st, "off", False):
                s.close_connection = True            # says nothing, like a deck with its cable pulled
                return
            if s.path.startswith("/descriptors"):    # one made-up audio setting, so the audio list has something to show
                return s.out(json.dumps([{"param_id": AUDIO, "param_name": "Audio source (pretend)", "param_type": "enum"}]))
            if s.path.endswith("paramid=" + AUDIO):
                return s.out(json.dumps({"paramid": "1", "name": AUDIO, "value": "0", "value_name": "SDI embedded"}))
            Base.do_GET(s)
    return H


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ki Pro Monitor demo</title><style>
body{margin:0;background:#1d1a17;color:#f2efe9;font:15px/1.35 system-ui,-apple-system,"Segoe UI",sans-serif}
#top{padding:10px 12px;border-bottom:2px solid #f0b24a}
h1{font-size:1.05rem;margin:0 0 2px} p{margin:0 0 8px;color:#b9b2a6}
.row{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin:4px 0}
.name{width:8.5rem;font-weight:600}
button{font:inherit;font-size:.85rem;background:transparent;color:#f2efe9;border:1px solid #5a534a;border-radius:6px;padding:5px 9px;cursor:pointer}
button.on{background:#f0b24a;color:#1d1a17;border-color:#f0b24a}
iframe{display:block;width:100%;height:1400px;border:0}
</style></head><body><div id="top">
<h1>Demo: six pretend decks on this computer</h1>
<p>The monitor below is the real one. The buttons change what the pretend decks report. Nothing here can reach a real Ki Pro.</p>
<div class="row"><button data-d="all" data-w="rec" data-v="1">Roll all</button><button data-d="all" data-w="rec" data-v="0">Stop all</button><button data-d="all" data-w="reset" data-v="1">Put everything back to normal</button></div>
<div id="decks"></div></div>
<iframe id="mon" title="Ki Pro Monitor"></iframe>
<script>
const A=__ACTIONS__;
document.getElementById('mon').src='http://'+location.hostname+':__MONITOR__/';
async function draw(){
  const s=await (await fetch('/state',{cache:'no-store'})).json();
  document.getElementById('decks').innerHTML=s.map((d,i)=>'<div class="row"><span class="name">'+d.name+'</span>'+A.filter(a=>a[2].includes(d.kind)).map(a=>'<button class="'+(d.on.includes(a[0])?'on':'')+'" data-d="'+i+'" data-w="'+a[0]+'" data-v="'+(d.on.includes(a[0])?0:1)+'">'+a[1]+'</button>').join('')+'</div>').join('');
}
document.addEventListener('click',async e=>{const b=e.target.closest('button[data-w]'); if(!b) return;
  await fetch('/do',{method:'POST',body:JSON.stringify({deck:b.dataset.d,what:b.dataset.w,on:b.dataset.v==='1'})}); draw();});
draw(); setInterval(draw,3000);
</script></body></html>"""


def control_handler(monitor_port):
    page = PAGE.replace("__ACTIONS__", json.dumps(ACTIONS)).replace("__MONITOR__", str(monitor_port)).encode()

    class C(BaseHTTPRequestHandler):
        def log_message(s, *a): pass

        def out(s, body, ctype="application/json"):
            s.send_response(200); s.send_header("Content-Type", ctype); s.send_header("Content-Length", str(len(body)))
            s.send_header("Cache-Control", "no-store"); s.end_headers(); s.wfile.write(body)

        def do_GET(s):
            if s.path == "/state":
                return s.out(json.dumps([{"name": st.sys, "kind": st.kind, "on": sorted(st.on)} for st in states]).encode())
            s.out(page, "text/html; charset=utf-8")

        def do_POST(s):
            body = json.loads(s.rfile.read(int(s.headers.get("Content-Length") or 0)) or b"{}")
            which = states if body.get("deck") == "all" else [states[int(body["deck"])]]
            for st in which:
                if body.get("what") == "reset": fresh(st, st.sys)
                elif any(body.get("what") == a[0] and st.kind in a[2] for a in ACTIONS): apply(st, body["what"], bool(body.get("on")))
            s.out(b"{}")
    return C


def free_port(start, host="127.0.0.1"):
    """The first port from start that nothing is listening on, checked the way the server will bind it."""
    for port in range(start, start + 50):
        with socket.socket() as c:
            c.settimeout(0.3)
            if c.connect_ex(("127.0.0.1", port)) == 0:       # something already answers there
                continue
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)     # a port the last demo just let go of is fine
            try:
                s.bind((host, port)); return port
            except OSError:
                continue
    sys.exit("Could not find a free port near %d." % start)


def main():
    ap = argparse.ArgumentParser(description="Run the Ki Pro Monitor against six pretend decks.")
    ap.add_argument("--port", type=int, default=8090, help="port for the demo page")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    ports = []
    for name, kind in DECKS:
        st = sim.St(kind); fresh(st, name); states.append(st)
        ports.append(free_port(ports[-1] + 1 if ports else FIRST_DECK_PORT))     # a second demo, or a test, may hold the usual ones
        threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", ports[-1]), deck_handler(st)).serve_forever, daemon=True).start()
    page_port = free_port(args.port, "0.0.0.0")
    monitor_port = free_port(page_port + 1, "0.0.0.0")
    tmp = tempfile.mkdtemp(prefix="kipro-demo-")
    with open(os.path.join(tmp, "settings.json"), "w") as f:
        f.write("{}")
    env = dict(os.environ, KIPRO_CONFIG=os.path.join(tmp, "settings.json"), KIPRO_RECORDINGS=os.path.join(tmp, "recordings"))
    monitor = subprocess.Popen([sys.executable, os.path.join(HERE, "kipro_monitor.py"), "--port", str(monitor_port), "--no-browser", "--no-window"],
                               env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)              # closing the demo any way at all also closes its monitor
    try:
        url = "http://127.0.0.1:%d" % monitor_port
        for _ in range(50):
            try:
                urllib.request.urlopen(url + "/api/status", timeout=1).read(); break
            except Exception:
                time.sleep(0.2)
        else:
            sys.exit("The monitor did not start.")
        if monitor.poll() is not None:               # something else answered on that port, not the demo's own monitor
            sys.exit("The monitor did not start.")
        text = "\n".join("%s, 127.0.0.1:%d" % (name, ports[i]) for i, (name, _) in enumerate(DECKS))
        urllib.request.urlopen(urllib.request.Request(url + "/api/devices", data=json.dumps({"text": text}).encode()), timeout=5).read()
        srv = ThreadingHTTPServer(("0.0.0.0", page_port), control_handler(monitor_port))
        print("Ki Pro Monitor demo is running with six pretend decks.")
        print("  Open:  http://localhost:%d" % page_port)
        print("Press Ctrl+C to stop. Nothing from the demo is kept.")
        sys.stdout.flush()
        if not args.no_browser:
            threading.Timer(0.5, lambda: webbrowser.open("http://localhost:%d" % page_port)).start()
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        monitor.terminate()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
