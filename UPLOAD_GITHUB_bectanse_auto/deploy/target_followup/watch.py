"""Server-only scoped recovery and evidence verification. No MT5/order API."""
import ctypes
from ctypes import wintypes
import hashlib,hmac,json,os,time,uuid
from pathlib import Path
import requests
ROOT=Path(__file__).resolve().parent
ENDPOINT='/internal/copy/real/target-followup'
TARGETS={18,42}

class Blob(ctypes.Structure):
    _fields_=[('size',wintypes.DWORD),('data',ctypes.POINTER(ctypes.c_ubyte))]

def unprotect(raw):
    buffer=ctypes.create_string_buffer(raw);source=Blob(len(raw),ctypes.cast(buffer,ctypes.POINTER(ctypes.c_ubyte)));dest=Blob()
    api=ctypes.WinDLL('crypt32',use_last_error=True)
    api.CryptUnprotectData.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(Blob)]
    if not api.CryptUnprotectData(ctypes.byref(source),None,None,None,None,0,ctypes.byref(dest)):
        raise RuntimeError('FOLLOWUP_CREDENTIAL_UNAVAILABLE')
    try:return ctypes.string_at(dest.data,dest.size)
    finally:ctypes.windll.kernel32.LocalFree(dest.data)

def atomic(path,data):
    tmp=path.with_name(path.name+'.tmp');tmp.write_text(json.dumps(data,ensure_ascii=True,allow_nan=False),encoding='utf-8');os.replace(tmp,path)

def request(credentials,since,action):
    if action not in {'status','wake'}:raise ValueError('FOLLOWUP_ACTION_INVALID')
    url=credentials['url'].rstrip('/')
    if url!='https://bectanse-auto.up.railway.app':raise ValueError('FOLLOWUP_ORIGIN_CHANGED')
    worker=credentials['node'];timestamp=str(int(time.time()));nonce=uuid.uuid4().hex
    body=json.dumps(dict(worker_id=worker,since=since,action=action),separators=(',',':')).encode()
    signed='\n'.join(('POST',ENDPOINT,timestamp,nonce,hashlib.sha256(body).hexdigest())).encode()
    headers={'Content-Type':'application/json','X-MT5-Worker-ID':worker,'X-MT5-Timestamp':timestamp,'X-MT5-Nonce':nonce,'X-MT5-Signature':hmac.new(credentials['secret'].encode(),signed,hashlib.sha256).hexdigest()}
    response=requests.post(url+ENDPOINT,data=body,headers=headers,timeout=(8,30),allow_redirects=False)
    response.raise_for_status();body=response.json()
    if body.get('ok')is not True or {a['account_id']for a in body['result']['accounts']}!=TARGETS:
        raise RuntimeError('FOLLOWUP_RESPONSE_INVALID')
    return body['result']

def progress(previous,snapshot,since):
    now=snapshot['at'];out={}
    for a in snapshot['accounts']:
        key=str(a['account_id']);old=previous.get(key,{})
        if old.get('version')!=a['version']:old={}
        p={'version':a['version'],'copies':dict(old.get('copies',{})),'renewed':False}
        for copy in a['copies']:
            if copy['journal_verified'] and copy.get('source') and copy.get('source_symbol'):
                p['copies'][copy['operation_id']]=copy
        fresh=type(a.get('observation_at'))in(int,float) and 0<=now-a['observation_at']<=30
        healthy=(fresh and a['control'].get('execution_enabled')is True
            and a['gates']['entry']['allowed'] and a['gates']['management']['allowed'])
        # A missed scheduled sample cannot establish uninterrupted continuity.
        continuous=healthy and old.get('healthy') and 0<=now-old.get('at',0)<=150
        p.update(at=now,healthy=healthy,consecutive=old.get('consecutive',0)+1 if continuous else int(healthy))
        expires=a.get('release_expires_at')
        if healthy and type(expires)in(int,float) and expires>now:
            baseline=old.get('initial_expiry') if continuous else None
            p['initial_expiry']=baseline or expires
            p['renewed']=bool(continuous and (old.get('renewed') or now>=p['initial_expiry'] and expires>p['initial_expiry']))
        p['verified']=bool(healthy and p['consecutive']>=3 and p['renewed'] and p['copies'])
        out[key]=p
    return out

def main():
    config=json.loads((ROOT/'config.json').read_text());data=ROOT/'data';state_file=data/'state.json'
    prior=json.loads(state_file.read_text())if state_file.exists()else{}
    if prior.get('complete'):
        atomic(data/'task-health.json',dict(at=time.time(),state='COMPLETE',network_requests=0));return
    credentials=json.loads(unprotect((ROOT/'credentials.dpapi').read_bytes()))
    now=time.time();action='wake' if now>=config['not_before'] else 'status'
    snapshot=request(credentials,config['since'],action)
    p=progress(prior.get('progress',{}),snapshot,config['since'])
    complete=all(a['verified']for a in p.values())and len(p)==2
    result=dict(at=snapshot['at'],phase='VERIFIED' if complete else 'MONITORING' if action=='wake' else 'WAITING_FOR_REOPEN',complete=complete,progress=p,snapshot=snapshot)
    atomic(state_file,result)
    atomic(data/'task-health.json',dict(at=time.time(),state=result['phase'],network_requests=1))
    # Durable evidence, bounded to the newest 24 hours of one-minute samples.
    archive=data/'samples';archive.mkdir(exist_ok=True)
    atomic(archive/(str(int(snapshot['at']))+'.json'),result)
    for old in sorted(archive.glob('*.json'))[:-1440]:old.unlink()
    if complete:atomic(data/'verified.json',result)

if __name__=='__main__':
    try:main()
    except Exception as exc:
        atomic(ROOT/'data/task-health.json',dict(at=time.time(),state='CHECK_FAILED',error_type=type(exc).__name__))
        raise SystemExit(1)
