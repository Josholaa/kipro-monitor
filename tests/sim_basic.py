"""Four simulated decks (two Ultras, two GOs) on 127.0.0.1 ports 9401-9404.
Each has a /ctl address the tests use to start and stop recording, freeze timecode, or raise an alarm.
Exits by itself after seven minutes."""
import json,threading,time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlparse,parse_qs
RAISED="CAEQABosChRJbnB1dCBGb3JtYXQgQ2hhbmdlZBIUSW5wdXQgRm9ybWF0IENoYW5nZWQaOQo3SW5wdXQgZm9ybWF0IGNoYW5nZWQgZHVyaW5nIHJlY29yZCwgcmVjb3JkaW5nIGNvbnRpbnVlZA=="
class St:
    def __init__(s,kind): s.kind=kind; s.rec=False; s.tc_run=True; s.flag=False; s.pct=60.0; s.kb=[2_000_000.0,9_000_000.0]; s.tcv=3600.0; s.last=time.time()
    def step(s):
        now=time.time(); dt=now-s.last; s.last=now
        if s.kind=='u': s.tcv+=dt if s.tc_run else 0          # free-run timecode
        elif s.rec and s.tc_run: s.tcv+=dt                    # record-run timecode
        if s.rec:
            s.pct-=dt/12.0; s.kb[0]-=2000*dt; s.kb[1]-=1500*dt
    def tc(s): t=s.tcv; return "%02d:%02d:%02d:%02d"%(t//3600,t%3600//60,t%60,(t*30)%30)
def make(st):
    class H(BaseHTTPRequestHandler):
        def log_message(s,*a): pass
        def out(s,raw,code=200):
            b=raw.encode(); s.send_response(code); s.send_header('Content-Length',str(len(b))); s.end_headers(); s.wfile.write(b)
        def do_GET(s):
            u=urlparse(s.path); q=parse_qs(u.query); st.step()
            if u.path=='/ctl':
                for k,v in q.items(): setattr(st,k,v[0]=='1')
                return s.out('ok')
            if u.path=='/descriptors': return s.out('[]')
            a=q.get('action',[''])[0]; p=q.get('paramid',[''])[0]
            if a=='connect': return s.out('{"connectionid":3}')
            if a=='wait_for_config_events': time.sleep(2); return s.out('[]')
            v={"eParamID_TransportState":("2","Recording") if st.rec else ("1","Idle"),"eParamID_CurrentClip":("Clip_001",""),"eParamID_SysName":("x",""),
               "eParamID_TransportTimecode":(st.tc(),""),"eParamID_RecordFormat":("4","1080p59.94")}
            if st.kind=='u':
                v.update({"eParamID_CurrentMediaAvailable":(str(int(st.pct)),""),"eParamID_DetectInputFormat":("16","1920x1080p 59.94"),"eParamID_MediaState":("0","Record-Play"),
                          "eParamID_SelectedSlot":("1","S1"),"eParamID_Input_Format_Changed_Alarm":(RAISED if st.flag else "CAAQAA==",""),"eParamID_Dropped_Frames_Alarm":("CAAQAA==","")})
            else:
                v.update({"eParamID_CurrentMediaAvailable":("0",""),"eParamID_MediaState":("0","Record-Play") if st.rec else ("1","Data - LAN")})
                for n in range(1,5): v["eParamID_Channel_%d_InputFormat"%n]=("20","1080p59.94"); v["eParamID_Ch%dEnable"%n]=("1","Enable")
                for n in range(1,6):
                    m=n<3; v["eParamID_Media_Slot_%d_State"%n]=(("3","MountedRW") if st.rec else ("2","MountedRO")) if m else ("5","UnMounted")
                    v["eParamID_Media_Slot_%d_Remaining_Capacity"%n]=(str(int(st.kb[n-1])) if m else "0",""); v["eParamID_Media_Slot_%d_Remaining_Percent"%n]=(str(int(st.kb[n-1]/100000)) if m else "0","")
            if p in v: return s.out(json.dumps({"paramid":"1","name":p,"value":v[p][0],"value_name":v[p][1]}))
            s.out('{}',404)
    return H
for i,k in enumerate('uugg'): threading.Thread(target=ThreadingHTTPServer(('127.0.0.1',9401+i),make(St(k))).serve_forever,daemon=True).start()
time.sleep(420)
