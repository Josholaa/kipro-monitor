"""Saving deck readings to a file, and playing the file back. Needs sim_record.py and the monitor on port 8099."""
import json, os, subprocess, sys, tempfile, time, urllib.error, urllib.request
M = 'http://localhost:8099'; PORTS = [9411, 9412]
HERE = os.path.dirname(os.path.abspath(__file__))


def get(u): return urllib.request.urlopen(u, timeout=5).read().decode()
def post(p, b): return urllib.request.urlopen(urllib.request.Request(M + p, data=json.dumps(b).encode()), timeout=5).read()
def ctl(i, rec): get('http://127.0.0.1:%d/ctl?rec=%d' % (PORTS[i], rec))
def seen(i): return json.loads(get('http://127.0.0.1:%d/seen' % PORTS[i]))
def st(): return json.loads(get(M + '/api/status'))


ok = True
def check(name, cond, extra=''):
    global ok; ok &= bool(cond); print(('PASS ' if cond else 'FAIL ') + name, extra); sys.stdout.flush()


post('/api/devices', {'text': 'R1, 127.0.0.1:9411\nR2, 127.0.0.1:9412'}); time.sleep(6)
s = st()
check('R0 both simulated decks answering', all(d['online'] for d in s['decks']), [d['online'] for d in s['decks']])
if not ok: print('SOME FAILED: the simulated decks are not running, so nothing else was checked'); sys.exit(1)
check('R1 not saving until asked', not s['rec']['on'] and json.loads(get(M + '/api/recordings'))['files'] == [])

# deck 1 is already recording when saving starts: its complete read must wait
ctl(0, 1); time.sleep(5)
post('/api/record', {'on': True}); time.sleep(8); r = st()['rec']
check('R2 saving started', r['on'] and r['lines'] > 10, r)
check('R2 idle deck got its complete read', r['full_done'] == 1, r)
check('R2 recording deck: complete read waits', r['full_waiting'] == 1 and seen(0)['simonly_while_rec'] == 0, (r, seen(0)))
check('R2 the file is named for the date and time', st()['rec']['name'].startswith('kipro-readings-20'))
ctl(0, 0); time.sleep(8); r = st()['rec']
check('R3 complete read runs once the deck stops', r['full_done'] == 2 and r['full_waiting'] == 0, r)
ctl(0, 1); time.sleep(6); ctl(0, 0); time.sleep(6)
post('/api/record', {'on': False}); time.sleep(1); r = st()['rec']
check('R4 saving stopped', not r['on'])
files = json.loads(get(M + '/api/recordings'))['files']
check('R4 one file listed', len(files) == 1 and files[0]['bytes'] > 0, files)
raw = get(M + '/api/recording?name=' + files[0]['name'])
time.sleep(3)
check('R4 nothing is written after stopping', get(M + '/api/recording?name=' + files[0]['name']) == raw)
try:
    get(M + '/api/recording?name=../kipro_monitor_config.json'); check('R4 only readings files can be downloaded', False)
except urllib.error.HTTPError as e:
    check('R4 only readings files can be downloaded', e.code == 404)

rows = [json.loads(l) for l in raw.splitlines()]
kinds = [x['kind'] for x in rows]
check('R5 file starts and ends cleanly', kinds[0] == 'start' and kinds[-1] == 'stop' and rows[0]['version'] == s['version'], kinds[:3] + kinds[-2:])
names = {d['id']: d['name'] for x in rows if x['kind'] == 'decks' for d in x['decks']}
check('R5 deck names and addresses saved', sorted(names.values()) == ['R1', 'R2'], names)
ids = {n: i for i, n in names.items()}
for name, port in (('R1', 9411), ('R2', 9412)):
    mine = [x for x in rows if x.get('deck') == ids[name]]
    desc = [x for x in mine if x['kind'] == 'descriptors']
    check('R5 %s: its own parameter list saved as sent' % name, len(desc) == 1 and desc[0].get('text') == get('http://127.0.0.1:%d/descriptors' % port))
    full = {x['param']: x.get('text', '') for x in mine if x['kind'] == 'full'}
    check('R5 %s: complete read has all 14 parameters' % name, len(full) == 14 and '4.2.0.5' in full.get('eParamID_SimOnly_Firmware', ''), sorted(full)[:3])
tr = [json.loads(x['text'])['value_name'] for x in rows if x.get('deck') == ids['R1'] and x['kind'] == 'read' and x['param'] == 'eParamID_TransportState']
check('R5 R1: every record start and stop saved, once each', tr == ['Recording', 'Idle', 'Recording', 'Idle'], tr)
check('R5 timecode saved as it ran', len([x for x in rows if x['kind'] == 'read' and x['param'] == 'eParamID_TransportTimecode']) > 10)
check('R6 watch-only: the decks saw nothing but reads', seen(0)['other'] == [] and seen(1)['other'] == [], (seen(0)['other'], seen(1)['other']))
check('R6 no complete-read requests reached a recording deck', seen(0)['simonly_while_rec'] <= 20, seen(0))

# audio settings a deck lists are shown, and never alert
d = st()['decks']
check('R8 audio setting from the deck list is shown', [(a['id'], a['value']) for a in d[0]['audio']] == [('eParamID_Sim_AudioSource', 'SDI')], d[0]['audio'])
check('R8 audio settings never alert and are not in the readouts list', not any('udio' in m for x in d for m in [a['msg'] for a in x['alerts']]) and not any('Audio' in p['id'] for p in d[0]['params']))
# the show report
rep = json.loads(get(M + '/api/report'))
t1 = [x for x in rep['decks'] if x['name'] == 'R1'][0]['takes'] if rep['decks'] else []
check('R9 show report: R1 has its two records, R2 none', [x['name'] for x in rep['decks']] == ['R1'] and len(t1) == 2, rep['decks'])
check('R9 show report: clip, timecode and length', all(x['clip'] == 'Show_A_Sim Ultra A' and x['tc_in'] < x['tc_out'] and 4 < x['secs'] < 20 for x in t1), t1)
check('R9 show report: spreadsheet has a heading and two lines', len(get(M + '/api/report.csv').strip().splitlines()) == 3)
check('R9 show report page loads', 'Show report' in get(M + '/report'))

# marks and the show log
import re
m = json.loads(post('/api/mark', {'label': 'Speaker on'}))['mark']
post('/api/mark', {'id': m['id'], 'note': 'Dr Patel'})
time.sleep(0.05)
m2 = json.loads(post('/api/mark', {'label': 'Oops'}))['mark']; post('/api/mark', {'id': m2['id'], 'delete': True})
lg = json.loads(get(M + '/api/log')); mk = [x for x in lg['rows'] if x['kind'] == 'mark']
check('R10 a mark keeps the timecode, the wording and the note; a removed mark is gone', len(mk) == 1 and (mk[0]['label'], mk[0]['note'], mk[0]['tc']) == ('Speaker on', 'Dr Patel', m['tc']) and re.match(r'^\d\d.\d\d.\d\d.\d\d$', m['tc'] or ''), (m, mk))
check('R10 the log holds marks only, no record starts or stops', [x['kind'] for x in lg['rows']] == ['mark'], [x['kind'] for x in lg['rows']])
s10 = st()
check('R10 the monitor page gets the mark and the buttons', [x['note'] for x in s10['marks']] == ['Dr Patel'] and s10['mark_buttons'] == ['In', 'Out', 'Mark'], (s10['marks'], s10['mark_buttons']))
for n in range(4): post('/api/mark', {'label': 'M%d' % n}); time.sleep(0.02)
s10 = st()
check('R10 the monitor page keeps to the newest four marks, the log keeps them all', [x['label'] for x in s10['marks']] == ['M0', 'M1', 'M2', 'M3'] and s10['marks_today'] == 5 and len([x for x in json.loads(get(M + '/api/log'))['rows'] if x['kind'] == 'mark']) == 5, s10['marks'])
check('R10 log spreadsheet and page load', len(get(M + '/api/log.csv').strip().splitlines()) == 6 and 'Show log' in get(M + '/log'))

# play the file back as pretend decks and watch the monitor follow it
tmp = tempfile.NamedTemporaryFile('w', suffix='.jsonl', delete=False, encoding='utf-8'); tmp.write(raw); tmp.close()
play = subprocess.Popen([sys.executable, os.path.join(HERE, 'replay_decks.py'), tmp.name, '--port', '9421'], stdout=subprocess.PIPE, text=True)
try:
    play.stdout.readline()
    lines = [play.stdout.readline().strip() for _ in names]
    check('R7 playback lists the decks to paste in', lines == ['R1, 127.0.0.1:9421', 'R2, 127.0.0.1:9422'], lines)
    post('/api/devices', {'text': '\n'.join(lines)})
    span = rows[-1]['t'] - rows[0]['t']; states = []; end = time.time() + span + 3
    while time.time() < end:
        time.sleep(1); d = st()['decks']
        if d[0]['online']:
            now = 'rec' if 'ecord' in d[0]['state'] else 'idle'
            if not states or states[-1] != now: states.append(now)
    d = st()['decks']
    check('R7 playback: R1 rolls and stops as it did', states == ['rec', 'idle', 'rec', 'idle'], states)
    check('R7 playback: R2 shows its saved clip and name', d[1]['clip'] == 'Show_A_Sim Ultra B' and d[1]['sysname'] == 'Sim Ultra B', (d[1]['clip'], d[1]['sysname']))
finally:
    play.kill(); os.unlink(tmp.name)
print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
