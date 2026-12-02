"""Demo mode inside the monitor: pretend decks come and go, and the real deck list and history are untouched."""
import json, os, subprocess, sys, tempfile, time, urllib.error, urllib.request
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
M = 'http://127.0.0.1:8193'
def get(p): return json.loads(urllib.request.urlopen(M + p, timeout=5).read().decode())
def post(p, b):
    try: return json.loads(urllib.request.urlopen(urllib.request.Request(M + p, data=json.dumps(b).encode()), timeout=10).read())
    except urllib.error.HTTPError as e: return json.loads(e.read())
def st(): return get('/api/status')

ok = True
def check(name, cond, extra=''):
    global ok; ok &= bool(cond); print(('PASS ' if cond else 'FAIL ') + name, extra); sys.stdout.flush()

tmp = tempfile.mkdtemp(prefix='kipro-demomode-'); cfg = os.path.join(tmp, 'settings.json')
real = [{"id": "1", "name": "Real A", "host": "127.0.0.1:1", "expect": True, "ignore": []}]
with open(cfg, 'w') as f: json.dump({"devices": real, "auto_arm": False}, f)
mon = subprocess.Popen([sys.executable, os.path.join(ROOT, 'kipro_monitor.py'), '--port', '8193', '--no-browser', '--no-window'],
                       env=dict(os.environ, KIPRO_CONFIG=cfg, KIPRO_RECORDINGS=os.path.join(tmp, 'recs')), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(50):
        try: st(); break
        except Exception: time.sleep(0.2)
    post('/api/mark', {'label': 'Real mark'})
    s = st()
    check('M1 before: the real deck, demo off, one real mark', [d['name'] for d in s['decks']] == ['Real A'] and s['demo'] == {'on': False} and s['marks_today'] == 1, s['demo'])
    post('/api/record', {'on': True})
    check('M2 the demo will not start while deck readings are being saved', 'Stop saving' in post('/api/demo', {'on': True}).get('error', ''))
    post('/api/record', {'on': False})
    check('M3 the demo starts', post('/api/demo', {'on': True}) == {'ok': True})
    time.sleep(7); s = st()
    check('M3 six pretend decks answering, none recording, real deck gone from the page', len(s['decks']) == 6 and all(d['online'] for d in s['decks']) and not any(d['recording'] for d in s['decks']) and s['demo']['on'], [d['name'] for d in s['decks']])
    check('M3 the demo starts with a clean slate: no marks, no events from the real list', s['marks_today'] == 0 and not any(x['deck'] == 'Real A' for x in s['log']), s['log'][:3])
    check('M4 the settings file still holds the real deck list', json.load(open(cfg))['devices'] == real)
    check('M4 the deck list can not be changed in the demo', 'Leave the demo' in post('/api/devices', {'text': 'X, 10.0.0.1'}).get('error', ''))
    post('/api/demo', {'deck': 'all', 'what': 'rec', 'on': True}); time.sleep(6); s = st()
    check('M5 Roll all: all six recording, an Ultra on time of day, a GO counting from one hour', all(d['recording'] for d in s['decks']) and s['decks'][3]['tc'].startswith('01:00:0') and s['decks'][0]['tc'][:2] == time.strftime('%H'), [d['tc'] for d in s['decks']])
    def tc_rate(secs=4):
        seen, end = set(), time.time() + secs
        while time.time() < end: seen.add(get('/api/tc')['9001']); time.sleep(0.02)
        return len(seen) / secs
    fast = tc_rate(); post('/api/settings', {'gentle': True}); time.sleep(1); slow = tc_rate(); post('/api/settings', {'gentle': False})
    check('M5 timecode readings: several a second as normal, about two a second with the gentle setting', fast > 5 and 1 <= slow <= 3 and st()['gentle'] is False, (fast, slow))
    post('/api/demo', {'deck': '0', 'what': 'novid', 'on': True}); post('/api/demo', {'deck': '4', 'what': 'off', 'on': True}); time.sleep(10); s = st()
    check('M6 a fault on one pretend deck shows on that deck only', 'No video input' in [a['msg'] for a in s['decks'][0]['alerts']] and not s['decks'][1]['alerts'], [a['msg'] for a in s['decks'][0]['alerts']])
    check('M6 a pretend deck that stops answering alerts', 'No response from deck' in [a['msg'] for a in s['decks'][4]['alerts']], [a['msg'] for a in s['decks'][4]['alerts']])
    check('M6 the demo says which buttons are on', s['demo']['decks'][0]['on'] == ['novid', 'rec'] and s['demo']['decks'][4]['on'] == ['off', 'rec'], s['demo']['decks'])
    post('/api/mark', {'label': 'Demo mark'})
    check('M7 a mark in the demo works and stays in the demo', [x['label'] for x in get('/api/log')['rows']] == ['Demo mark'])
    post('/api/demo', {'deck': 'all', 'what': 'reset'}); time.sleep(6); s = st()
    check('M8 Reset: nothing recording, no alerts left on', not any(d['recording'] for d in s['decks']) and not any(x['on'] for x in s['demo']['decks']), [d['state'] for d in s['decks']])
    post('/api/settings', {'look': 'table'})
    check('M9 leaving the demo', post('/api/demo', {'on': False}) == {'ok': True})
    time.sleep(2); s = st()
    check('M9 the real deck list is back, with its real mark and no demo mark', [(d['id'], d['name'], d['host']) for d in s['decks']] == [('1', 'Real A', '127.0.0.1:1')] and [x['label'] for x in get('/api/log')['rows']] == ['Real mark'] and s['demo'] == {'on': False}, s['decks'])
    saved = json.load(open(cfg))
    check('M9 settings file: real decks, and the look chosen in the demo is kept', saved['devices'] == real and saved.get('look') == 'table' and not saved.get('armed'), {k: saved.get(k) for k in ('look', 'armed')})
    check('M10 demo buttons do nothing once the demo is off', 'not on' in post('/api/demo', {'deck': 'all', 'what': 'rec', 'on': True}).get('error', ''))
finally:
    mon.terminate()
print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
