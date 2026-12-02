"""Six simulated decks on 127.0.0.11-16 port 9500 (four Ultras, two GOs), plus two non-Ki-Pro web
devices on .20 and .21 for testing the network search. /ctl sets state; s_fmt and s_enc set format and codec.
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
                for k,v in q.items(): setattr(st,k[2:],v[0]) if k.startswith('s_') else setattr(st,k,v[0]=='1')
                return s.out('ok')
            if u.path=='/descriptors': return s.out('[]')
            a=q.get('action',[''])[0]; p=q.get('paramid',[''])[0]
            if a=='connect': return s.out('{"connectionid":3}')
            if a=='wait_for_config_events':
                # a real Ultra reports the timecode arriving at it; with the feed pulled the value holds still
                time.sleep(0.03)     # a real deck sends timecode about 12 times a second
                if st.kind!='u': return s.out('[]')
                if not getattr(st,"noltc",False): t=time.time()%86400; st.tcin="%02d:%02d:%02d:%02d"%(t//3600,t%3600//60,t%60,(t*30)%30)
                return s.out(json.dumps([{"param_id":"eParamID_InputTimecode","str_value":getattr(st,"tcin","01:00:00:00")},{"param_id":"eParamID_DisplayTimecode","str_value":st.tc()}]))
            v={"eParamID_TransportState":("2","Recording") if st.rec else ("1","Idle"),"eParamID_CurrentClip":("Clip_001",""),"eParamID_SysName":(getattr(st,"sys","x"),""),
               "eParamID_TransportTimecode":(st.tc(),""),"eParamID_RecordFormat":("16",getattr(st,"fmt","1920x1080p 59.94")) if st.kind=="u" else ("0","Unknown"),"eParamID_FileType":("0","mp4"),"eParamID_TimecodeIn":("3","LTC") if st.kind=="u" else ("0","Timecode Value")}
            if st.kind=='u':
                v.update({"eParamID_CurrentMediaAvailable":(str(int(st.pct)),""),"eParamID_DetectInputFormat":("0","No Input") if getattr(st,"novid",False) else ("3","1920x1080i 59.94") if st.flag else ("16","1920x1080p 59.94"),"eParamID_MediaState":("0","Record-Play"),
                          "eParamID_SelectedSlot":("0","No Media") if getattr(st,"nomedia",False) else ("1","S1"),"eParamID_AudioChannels":("1",getattr(st,"ach","8 Channels")),"eParamID_AudioInSelect":("0",getattr(st,"ain","SDI/Fiber")),"eParamID_EncodeType":("1",getattr(st,"enc","ProRes 422 (HQ)")),"eParamID_Media_Unformatted_Alarm":(RAISED if getattr(st,"unf",False) else "CAAQAA==",""),"eParamID_FileFormat":("0","MOV"),"eParamID_Input_Format_Changed_Alarm":(RAISED if st.flag else "CAAQAA==",""),"eParamID_Dropped_Frames_Alarm":("CAAQAA==","")})
            else:
                v.update({"eParamID_CurrentMediaAvailable":("0",""),"eParamID_MediaState":("0","Record-Play") if st.rec else ("1","Data - LAN")})
                for n in range(1,5): v["eParamID_Channel_%d_InputFormat"%n]=("0","Unknown") if n==1 and getattr(st,"novid",False) else ("20",getattr(st,"fmt","1080p59.94")); v["eParamID_Ch%dEnable"%n]=("0","Disable") if n==3 and getattr(st,"ch3off",False) else ("1","Enable"); v["eParamID_Channel_%d_Main_Record_Destination"%n]=(str(n+4),"USB Port %d"%n); v["eParamID_Channel_%d_Backup_Record_Destination"%n]=("0","None"); v["eParamID_AudioInput_%d"%n]=("0","Follows Video"); v["eParamID_Channel_%d_Encode_Profile"%n]=("2",getattr(st,"enc","Medium")); v["eParamID_Channel_%d_Encode_BitDepth"%n]=("0","8-bit"); v["eParamID_Channel_%d_Chroma_Subsampling"%n]=("0","4:2:0")
                for n in range(1,6):
                    m=n<3; v["eParamID_Media_Slot_%d_State"%n]=(("3","MountedRW") if st.rec else ("2","MountedRO")) if m else ("5","UnMounted")
                    if str(n)==getattr(st,"err",""): v["eParamID_Media_Slot_%d_State"%n]=("9","Error")
                    v["eParamID_Media_Slot_%d_Remaining_Capacity"%n]=(str(int(st.kb[n-1])) if m else "0",""); v["eParamID_Media_Slot_%d_Remaining_Percent"%n]=(str(int(st.kb[n-1]/100000)) if m else "0","")
            if p in v: return s.out(json.dumps({"paramid":"1","name":p,"value":v[p][0],"value_name":v[p][1]}))
            s.out('{}',404)
    return H
NAMES={11:"KP Ultra 1 Main",12:"KP Ultra 2 Backup",13:"KP Ultra 3 ISO",14:"KP GO 1",15:"KP GO 2",16:""}
class Other(BaseHTTPRequestHandler):
    def log_message(s,*a): pass
    def do_GET(s):
        b=b'{"status":"ok","value":1}' if s.server.server_address[0].endswith('.21') else b'<html>printer</html>'
        s.send_response(200); s.send_header('Content-Length',str(len(b))); s.end_headers(); s.wfile.write(b)
if __name__=="__main__":
    for n,k in zip((11,12,13,14,15,16),'uuuggu'):
        st=St(k); st.sys=NAMES[n]; threading.Thread(target=ThreadingHTTPServer(('127.0.0.%d'%n,9500),make(st)).serve_forever,daemon=True).start()
    for n in (20,21): threading.Thread(target=ThreadingHTTPServer(('127.0.0.%d'%n,9500),Other).serve_forever,daemon=True).start()
    time.sleep(420)
