"""Mismatch warnings, the pre-show check and space for the planned record. Needs sim_show.py and the monitor on port 8099."""
import json,time,urllib.request,urllib.parse,sys
M='http://localhost:8099'; IPS=[11,12,13,14,15,16]
def get(u): return urllib.request.urlopen(u,timeout=5).read().decode()
def post(p,b): return urllib.request.urlopen(urllib.request.Request(M+p,data=json.dumps(b).encode()),timeout=5).read()
def ctl(n,**k): get('http://127.0.0.%d:9500/ctl?'%n+urllib.parse.urlencode(k))
def st(): return json.loads(get(M+'/api/status'))
def al(s,i): return [a['msg'] for a in s['decks'][i]['alerts']]
def mis(s,i): return [m for m in al(s,i) if 'differ' in m or 'disagree' in m]
ok=True
def check(name,cond,extra=''):
    global ok; ok&=bool(cond); print(('PASS ' if cond else 'FAIL ')+name,extra); sys.stdout.flush()
post('/api/devices',{'text':'\n'.join('D%d, 127.0.0.%d:9500'%(n,n) for n in IPS)}); time.sleep(11)
s=st(); dead=['D%d'%n for i,n in enumerate(IPS) if 'No response from deck' in al(s,i)]
check('0 all six simulated decks answering', not dead, 'no answer from: '+', '.join(dead) if dead else '')
if dead: print('SOME FAILED: the simulated decks are not running, so nothing else was checked'); sys.exit(1)
check('1 matching decks: no mismatch', all(not mis(s,i) for i in range(6)), [al(s,i) for i in range(6)])
ctl(12,s_fmt='1920x1080i 59.94'); time.sleep(11); s=st()
check('2 odd format flagged', mis(s,1)==['Format differs: 1080i59.94 here, 1080p59.94 on the other decks'] and not any(mis(s,i) for i in (0,2,3,4,5)), mis(s,1))
ctl(13,s_enc='ProRes 422'); ctl(15,s_enc='High'); time.sleep(11); s=st()
check('3 odd Ultra codec flagged', mis(s,2)==['Codec differs: ProRes 422 here, ProRes 422 (HQ) on the other decks'], mis(s,2))
check('4 two GOs disagree', mis(s,3)==['Decks disagree on codec: Medium, 8-bit 4:2:0 here'] and mis(s,4)==['Decks disagree on codec: High, 8-bit 4:2:0 here'], (mis(s,3),mis(s,4)))
check('4b level is amber', s['decks'][1]['level']=='warn')
post('/api/deck',{'id':'2','compare':False}); time.sleep(4); s=st(); check('5 compare off clears it', not mis(s,1), mis(s,1))
ctl(16,unf=1); time.sleep(11); p=json.loads(get(M+'/api/preflight'))
for d in p['decks']: print('    ',d['name'],'| FAILS',d['fails'],'| notes',d['notes'])
by={d['name']:d for d in p['decks']}
check('6 preflight: clean deck ready', by['D11']['fails']==[] and by['D12']['notes']==['Not compared with the other decks'])
check('6 preflight: codec + unformatted listed', any('Codec differs' in f for f in by['D13']['fails']) and len(by['D16']['fails'])==1, by['D16']['fails'])
check('6 preflight: GO timecode note', any('Timecode is not running' in n for n in by['D14']['notes']))
# space for the show
post('/api/deck',{'id':'2','compare':True}); ctl(12,s_fmt='1920x1080p 59.94'); ctl(13,s_enc='ProRes 422 (HQ)'); ctl(15,s_enc='Medium'); ctl(16,unf=0)
r=post('/api/settings',{'show_length':'0:20'}); 
try: post('/api/settings',{'show_length':'abc'}); check('7 bad length rejected',False)
except Exception as e: check('7 bad length rejected',True)
time.sleep(10)
for n in IPS: ctl(n,rec=1)
time.sleep(6); s=st(); check('7 early: says it is still judging', 'judged after' in s['decks'][3]['fit'], s['decks'][3]['fit'])
time.sleep(44); s=st()
check('7 Ultra short of a 0:20 plan', any('Space runs out about' in m for m in al(s,0)), al(s,0))
check('7 GO short of a 0:20 plan', any('Space runs out about' in m for m in al(s,3)), al(s,3))
post('/api/settings',{'show_length':'0:08'}); time.sleep(4); s=st()
check('7 fits a 0:08 plan', s['decks'][0]['fit'].startswith('Enough space for the plan') and not any('Space runs out' in m for m in al(s,0)), s['decks'][0]['fit'])
time.sleep(22)
for n in IPS: ctl(n,rec=0)
time.sleep(11); s=st()
check('8 idle GO judged from last rate', s['decks'][3]['fit'].startswith('Space for about') and 'same size' not in s['decks'][3]['fit'], s['decks'][3]['fit'])
check('8 idle Ultra judged, with caveat', 'same size as last time' in s['decks'][0]['fit'], s['decks'][0]['fit'])
post('/api/settings',{'show_length':'1'}); time.sleep(4); s=st()
check('8 too short for a 1h plan (bare 1 = 1 hour)', s['show_minutes']==60 and any('the plan is 1h 00m' in m for m in al(s,3)), al(s,3))
ctl(13,s_enc='DNxHD SQ (145)'); time.sleep(11); s=st(); check('9 codec changed: old rate not reused', 'judged once this deck records' in s['decks'][2]['fit'], (s['decks'][2]['fit'],al(s,2)))
print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
