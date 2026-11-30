"""Starts demo.py and checks its buttons drive the pretend decks and the monitor follows."""
import json, os, re, subprocess, sys, time, urllib.request
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
PAGE = MON = ''            # read from what the demo prints and serves, since it moves to free ports
def get(u): return urllib.request.urlopen(u, timeout=5).read().decode()
def do(deck, what, on=True): urllib.request.urlopen(urllib.request.Request(PAGE + '/do', data=json.dumps({"deck": deck, "what": what, "on": on}).encode()), timeout=5).read()
def decks(): return json.loads(get(MON + '/api/status'))['decks']
def al(d): return [a['msg'] for a in d['alerts']]

ok = True
def check(name, cond, extra=''):
    global ok; ok &= bool(cond); print(('PASS ' if cond else 'FAIL ') + name, extra); sys.stdout.flush()

demo = subprocess.Popen([sys.executable, os.path.join(ROOT, 'demo.py'), '--port', '8190', '--no-browser'], stdout=subprocess.PIPE, text=True)
try:
    first, second = demo.stdout.readline(), demo.stdout.readline()
    where = re.search(r'http://localhost:(\d+)', second)
    check('D1 demo says where to open it', 'demo is running' in first and where, (first, second))
    if not where: print('SOME FAILED: the demo did not start, so nothing else was checked'); sys.exit(1)
    PAGE = 'http://127.0.0.1:' + where.group(1); page = get(PAGE)
    check('D1 demo page loads with its warning', 'Nothing here can reach a real Ki Pro' in page)
    MON = 'http://127.0.0.1:' + re.search(r"location\.hostname\+':(\d+)/'", page).group(1)
    time.sleep(7); d = decks()
    check('D2 six pretend decks answering, none recording', len(d) == 6 and all(x['online'] for x in d) and not any(x['recording'] for x in d), [x['online'] for x in d])
    do('all', 'rec'); time.sleep(6); d = decks()
    check('D3 Roll all: all six recording', all(x['recording'] for x in d), [x['state'] for x in d])
    do('0', 'off'); do('3', 'rec', False); time.sleep(10); d = decks()
    check('D4 Not answering: that deck alerts', 'No response from deck' in al(d[0]), al(d[0]))
    check('D4 one deck stopped: it alerts while the rest roll', 'Not recording' in al(d[3]), al(d[3]))
    do('all', 'reset'); time.sleep(7); d = decks()
    check('D5 Back to normal: all answering, none recording', all(x['online'] for x in d) and not any(x['recording'] for x in d))
    rep = json.loads(get(MON + '/api/report'))
    check('D6 the show report has the records just made', len(rep['decks']) == 6 and all(len(x['takes']) == 1 for x in rep['decks']), [(x['name'], len(x['takes'])) for x in rep['decks']])
finally:
    demo.terminate(); demo.wait(5)
print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
