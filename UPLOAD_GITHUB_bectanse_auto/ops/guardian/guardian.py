"""Windows local supervisor. Runs under the protected FleetCopyProof directory."""
import ctypes,hashlib,json,os,shutil,subprocess,sys,time
from pathlib import Path
ROOT=Path('C:/Bectanse/FleetCopyProof20261219')
HEALTH=ROOT.parent/'GlobalCopyHealth20261219'
TASKS=('BectanseGlobalCopyHealth','BectanseFleetCopyProof','BectanseCopyRealExecutor',
       'BectanseCopyMasterRead4264','BectanseAcademyMasterTelemetry4264','BectanseCopyFleetWatchdog','BectanseMT5Watchdog')
PINS={'BectanseGlobalCopyHealth':(HEALTH/'monitor.py','62f15d5ddcb4d4a46ea9820d998468d78cea78ec9805f4aa9fab5dfa006e6d75')}
PS=r'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
def run(script):
    return subprocess.check_output([PS,'-NonInteractive','-NoProfile','-Command',"$ErrorActionPreference='Stop';"+script],timeout=55,text=True,stderr=subprocess.DEVNULL).strip()
def read(p):
    try:return json.loads(p.read_bytes())
    except (ValueError,OSError):return {}
def store(p,d):
    t=p.with_suffix('.new')
    t.write_text(json.dumps(d,allow_nan=False));os.replace(t,p)
def capture():
    # No external input is ever interpolated in a PowerShell expression.
    stats=json.loads(run("""

$sch=New-Object -ComObject Schedule.Service
$sch.Connect()
$folder=$sch.GetFolder('\\')
$names=@('"""+"','".join(TASKS)+"""')
$states=@(foreach($n in $names){try{$n+' '+$folder.GetTask($n).State}catch{$n+' unknown'}})
$services=@(Get-Service -Name Schedule,Winmgmt,EventLog|ForEach-Object{$_.Name+' '+$_.Status})
[ordered]@{tasks=$states;services=$services;mt5=@(Get-Process terminal64 -ErrorAction SilentlyContinue).Count
}|ConvertTo-Json -Compress"""))
    kernel=ctypes.windll.kernel32
    def times():
        values=[ctypes.c_ulonglong() for _ in range(3)]
        if not kernel.GetSystemTimes(*(ctypes.byref(v) for v in values)):raise OSError()
        return [v.value for v in values]
    a=times();time.sleep(0.5);b=times()
    idle,k,u=[y-x for x,y in zip(a,b)]
    memory=(ctypes.c_ulonglong*8)()
    memory[0]=ctypes.sizeof(memory)
    if not kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):raise OSError()
    kernel.GetTickCount64.restype=ctypes.c_ulonglong
    stats.update(cpu=round(100*(1-idle/(k+u)),1) if k+u else None,ram=memory[0]>>32,uptime=kernel.GetTickCount64()//1000)
    now=time.time();disk=shutil.disk_usage('C:/')
    stats.update(at=now,disk=round(100*disk.used/disk.total,1),alerts=[],actions=[])
    health=read(HEALTH/'latest.json')
    age=now-health.get('at',0)
    if 0<=age<=60:
        fresh=[w for w in health['workers'] if w.get('age_seconds') is not None and 0<=w['age_seconds']+age<=65]
        stats['workers']=sum(w['state']=='ACTIVE' and w['execution_enabled'] is True for w in fresh)
        stats['versions']=sorted({w['code_digest'][:10] for w in fresh if w.get('code_digest')})
        master=health.get('master',{})
        if isinstance(master.get('source_age_seconds'),(float,int)):
            stats['master_age']=round(master['source_age_seconds']+age,1)
        if health.get('master_fresh') and stats.get('master_age',999)<30:
            stats['master_positions']=master.get('source_positions')
        else:stats['alerts'].append('MASTER_STALE')
        if health.get('errors'):stats['alerts'].append('COLLECTOR_ERROR')
    else:stats['alerts'].append('HEALTH_STALE')
    for key in ('cpu','ram','disk'):
        if (stats.get(key) or 0)>=90:stats['alerts'].append(key.upper()+'_HIGH')
    proof=read(ROOT/'task-health.json')
    if proof.get('state')!='CHECKED' or not 0<=now-proof.get('at',0)<180:stats['alerts'].append('PROOF_STALE')
    for task in stats['tasks']:
        if not task.endswith(' 4'):stats['alerts'].append(task.split()[0]+'_STOPPED')
    return stats

def decide(prior,failed,now):
    if not failed:return {},False
    state=dict(prior)
    if now-state.get('start',now)>=86400:state={}
    state.setdefault('start',now);state.setdefault('n',0)
    if state['n']>=3 or now<state.get('next',0):return state,False
    state.update(next=now+(120,600,3600)[state['n']],n=state['n']+1)
    return state,True

ALLOWED={'BectanseGlobalCopyHealth': ('C:\\Bectanse\\GlobalCopyHealth20261219\\monitor.py', '62f15d5ddcb4d4a46ea9820d998468d78cea78ec9805f4aa9fab5dfa006e6d75', '35EA7C31A556FB6315DE0F95A4564C774B18543A49732E8FA5744C1DD88329FA'), 'BectanseFleetCopyProof': ('C:\\Bectanse\\FleetCopyProof20261219\\watch.py', '5ee5255ac4b58dcd0f44e722f3dc9db2027de6431dcbbbf7662ee3594b25b445', '5D070E7BD8BBB0D393715EBF94FEF8488D54AD940CDD9A3A523B7CAEE830C4A9'), 'BectanseAcademyMasterTelemetry4264': ('C:\\Bectanse\\CopyPilot\\ReadOnly4264\\reporter-4264-start.py', '4bb25f4702acd519e957968cb3d5a0638eb63480240d3ed8b338e45daa89f76b', 'CDB726D2C0D5245C708CF77BE10CED36E9161C3CAA6E971241DCF1814767648F'), 'BectanseCopyMasterRead4264': ('C:\\Bectanse\\CopyPilot\\ReadOnly4264\\source-4264-start.py', 'd1827bf71cda1bbbde3801f51e25409d20ec0bf213186dd452e0c0965b9f35b7', '367842BEACC0CDDB5FA134193FF0108BAD5D4A8245E2984376A70ED0214FF6C7')}
def ensure_service(name):
    path,pin,xml=ALLOWED[name]
    if hashlib.sha256(Path(path).read_bytes()).hexdigest()!=pin:raise ValueError('FILE_CHANGED')
    return run(r"""
$s=New-Object -ComObject Schedule.Service;$s.Connect()
$t=$s.GetFolder('\').GetTask('NAME')
$hash=[BitConverter]::ToString([security.cryptography.sha256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($t.Xml))).Replace('-','')
if($hash -ne 'PIN' -or $t.State -ne 3 -or $t.Definition.Actions.Count -ne 1){throw 'invalid task'}
$script='SCRIPT'
if(-not $t.Definition.Actions.Item(1).Arguments.Contains($script)){throw 'wrong script'}
$active=@(Get-CimInstance Win32_Process -Filter "Name='python.exe'"|Where-Object{!$_.CommandLine -or $_.CommandLine.Contains($script)})
if($active.Count -or $t.State -ne 3){throw 'busy'}
$null=$t.Run($null);Start-Sleep -Seconds 2
if($s.GetFolder('\').GetTask('NAME').State -ne 4){throw 'unconfirmed'}
'RUNNING'
""".replace('NAME',name).replace('PIN',xml).replace('SCRIPT',path))

def service_evidence(name,started,now):
    master=ROOT.parent/'CopyPilot'/'ReadOnly4264'
    files={'BectanseFleetCopyProof':ROOT/'task-health.json',
           'BectanseGlobalCopyHealth':HEALTH/'latest.json',
           'BectanseCopyMasterRead4264':master/'health.json',
           'BectanseAcademyMasterTelemetry4264':master/'academy-dashboard-health.json'}
    row=read(files[name])
    at=row.get('at',0)
    if name=='BectanseFleetCopyProof':
        ok=row.get('state')=='CHECKED' and row.get('coverage_complete') is True
    elif name=='BectanseGlobalCopyHealth':
        ok=bool(row.get('workers')) and not row.get('errors')
    elif name=='BectanseCopyMasterRead4264':
        at=row.get('observed_at',0)
        ok=row.get('state')=='OBSERVING' and row.get('native_identity') is True and row.get('native_reconciled') is True
    else:
        try:at=datetime.fromisoformat(row['utc'].replace('Z','+00:00')).timestamp()
        except (KeyError,TypeError,ValueError,AttributeError):return False
        ok=row.get('state')=='REPORTING' and not row.get('reason')
    return ok and type(at) in (int,float) and started<at<=now and now-at<(150 if name=='BectanseFleetCopyProof' else 60)

def recover_services(stats,state,history,job):
    now=stats['at']
    key='AUTO' if not job else job['id'][:10]
    if job:history.append(str(int(now))+' '+key+' '+job['mode'])
    found=False
    for name in ALLOWED:
        if name+' 4' in stats['tasks']:
            prior=state.get(name,{})
            if prior:
                since=prior.get('requested',prior.get('start',now))
                if service_evidence(name,since,now):
                    if not prior.get('verified'):history.append(str(int(now))+' '+prior.get('key',key)+' '+name+' VERIFIED')
                    if now-since>=600:state.pop(name,None)
                    else:prior['verified']=True
                elif now-since>90:
                    stats['alerts'].append(name+'_OUTPUT_MISSING')
                    if not prior.get('warned'):
                        history.append(str(int(now))+' '+prior.get('key',key)+' '+name+' NO_NEW_OUTPUT')
                        prior['warned']=True
            continue
        if name+' 3' not in stats['tasks']:continue
        found=True
        state[name],allowed=decide(state.get(name,{}),True,now)
        if not allowed:event='DEFERRED'
        elif (stats.get('ram') or 100)>=90 or stats['disk']>=90:event='RESOURCE_LIMIT'
        else:
            store(ROOT/'guardian-state.json',state)
            try:event=ensure_service(name)
            except Exception as e:event='REFUSED_'+type(e).__name__
        history.append(str(int(now))+' '+key+' '+name+' '+event)
        if event=='RUNNING':
            state[name].update(requested=now,key=key,warned=False,verified=False)
            break
    if job and not found:history.append(str(int(now))+' '+key+' NO_STOPPED_SERVICE')

EXPECTED={'at': 1797709432.8606791, 'new_release': 'C:\\Bectanse\\P0TerminalStop20261118\\live-cutover-20261119\\release-identity-frame-v4-20261219', 'manifest_sha256': '55449c3bb28dbe74a451242afbb343373f201b434d6c19a03d7ba340beff3502', 'old_pointer_sha256': 'f38b2fb985bf6fea57c2ce842d330418c55ff5e791aa2f70baae66da8439857c', 'executor_digest': 'b31db767847c862c98715e25f708ae20303a0ce8d6e0cd696fe63e6d2d0c9be8', 'modified_files': ['copy_trading/instrument_collection.py', 'copy_trading/runtime_collection.py'], 'orders_sent': 0, 'process_actions': 0}
ROLLOUT={'52': '56e1f8ea6c3af79a20081f13b1fe8d2773f214f16d7c526d3569d8aeaabd3ca0', '56': 'b6abe930bc4b2dee8374551a902ee46f4fd0a2ce1d10a1b26fdf424e78e64635', '41': 'debb2a80b5466ae09a0fa7e63938df0e42c7de46c6d223b8496f54b960fef3e2', '50': '733a939b23577f8cc33c4f9c1606f1ccb903123c20099371ea2f1573f695b578'}
FROM_VERSIONS=['d5bec5eed95df8368c1db68f6875b27f08abe616db31f94cf4d5ee6716e41be1', '8fea650a61afe363bd77cb703ce86c24a8f12b054eb9ddc0904c10f5f80be38c']
def can_drain(row,now):
    c=row['control']
    return (c['desired']=='ACTIVE' and c['execution_enabled'] is False
            and c['reason']=='OPERATIONAL_RELEASE_REQUIRED' and c['pending_operations']==0
            and row['gates']['entry']['allowed'] is False and row['gates']['management']['allowed'] is False
            and row['gates']['entry']['reason']=='OPERATIONAL_RELEASE_REQUIRED'
            and not row['release_digest'] and str(c['account_id'])==str(row['account_id'])
            and not row['position_tickets'] and row['position_tickets']==[] and row['copies']==[]
            and 0<=now-row['observation_at']<25 and now<row['observation_expires_at']
            and (row['release_expires_at'] or 0)<now)

def pending_handover(state,history,now):
    # Only the pinned rollout, and only already disabled admission on flat accounts.
    pool=ROOT.parent/'CopyRealExecutor20261015'
    pointer=Path(EXPECTED['new_release']).parent/'release-automatic-on-c0398549a599'/'scripts/copy/rolling-release.json'
    if read(pointer).get('manifest_sha256')!=EXPECTED['manifest_sha256']:return
    release=Path(EXPECTED['new_release'])
    if Path(read(pointer)['release'])!=release or hashlib.sha256((release/'MANIFEST.json').read_bytes()).hexdigest()!=EXPECTED['manifest_sha256']:return
    if pool.is_symlink() or getattr(pool,"is_junction",lambda:False)() or pool.resolve()!=pool:return
    log=ROOT/'samples'/(datetime.now(timezone.utc).strftime('%Y%m%d')+'.jsonl')
    with log.open('rb') as fh:
        fh.seek(max(0,fh.seek(0,2)-262144))
        latest=json.loads(fh.read().splitlines()[-1])
    if not 0<=now-latest['at']<25:return
    if len({str(r['account_id']) for r in latest['accounts']})!=len(latest['accounts']):return
    candidates={str(r['account_id']) for r in latest['accounts'] if str(r['account_id']) in ROLLOUT and can_drain(r,now)}
    done=state.setdefault('v4_retired',[])
    if not candidates.difference(done):return
    for i in range(16):
        path=pool/f'health-slot-{i}.json'
        h=read(path)
        if (h.get('state')!='UNCONFIRMED' or h.get('execution_enabled') is not False or
            h.get('code_digest') not in FROM_VERSIONS or not 0<=now-h['at']<8):continue
        pid=h['pid']
        if type(pid)!=int or pid<=0:continue
        exe=run("$p=@(Get-CimInstance Win32_Process -Filter \"ParentProcessId="+str(pid)+" AND Name='terminal64.exe'\");if($p.Count -eq 1){$p[0].ExecutablePath}")
        ids=[a for a in candidates.difference(done) if Path(exe)==pool/'MainExecutorTerminals'/ROLLOUT[a]/'Terminal'/'terminal64.exe']
        if len(ids)!=1:continue
        ident=ids[0]
        marker=pool/f'runtime.json.executor-slot-{i}.json'
        if marker.is_symlink() or path.is_symlink() or marker.resolve()!=marker or path.resolve()!=path:continue
        token=h['slot_generation']
        if not isinstance(token,str) or not token:continue
        current=read(path)
        if any(current.get(k)!=h[k] for k in ('state','execution_enabled','pid','slot_generation','code_digest')):continue
        stamp=time.time()
        if not 0<=stamp-current['at']<8 or not 0<=stamp-latest['at']<25:continue
        if read(pointer).get('manifest_sha256')!=EXPECTED['manifest_sha256']:return
        if read(marker)!={'token':token,'retired':False}:continue
        # Use the pool's generation fence. No force-stop, no restart of a terminal.
        temp=marker.with_name(marker.name+'.'+secrets.token_hex(12)+'.tmp')
        try:
            with temp.open('xb') as f:f.write(json.dumps(dict(token=token,retired=True)).encode())
            if read(marker)!={'token':token,'retired':False} or read(path)!=current:return
            if not can_drain(next(r for r in latest['accounts'] if str(r['account_id'])==ident),time.time()):return
            if read(pointer).get('manifest_sha256')!=EXPECTED['manifest_sha256']:return
            os.replace(temp,marker)
        finally:temp.unlink(missing_ok=True)
        done.append(ident)
        history.append(str(int(stamp))+' VERSION_HANDOVER_REQUESTED '+ident)
        return

def tick(recover=False,job=None):
    import msvcrt
    with (ROOT/'guardian.lock').open('a+b') as lock:
        lock.seek(0);msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        stats=capture();now=stats['at']
        p=ROOT/'guardian-state.json';state=read(p)
        history=state.get('history',[])
        if recover:recover_services(stats,state,history,job)
        if recover and job is None:
            try:pending_handover(state,history,now)
            except Exception as e:stats['alerts'].append('VERSION_CHECK_'+type(e).__name__)
        stats['actions']=history[-12:]
        state.update(history=history[-12:],last=stats)
        store(p,state)
        return stats

"""Read-only server copy proofs. Never sends an MT5 or account-control command."""
import ctypes,hashlib,hmac,json,os,secrets,time,urllib.request
from ctypes import wintypes
from datetime import datetime,timezone
from pathlib import Path
ROOT=Path(__file__).parent
ENDPOINT='/internal/copy/real/guardian'
CREDENTIALS=Path(r'C:\Bectanse\TargetCopyFollowup20261213\credentials.dpapi')

class Blob(ctypes.Structure):
    _fields_=[('size',wintypes.DWORD),('data',ctypes.POINTER(ctypes.c_ubyte))]

def credentials():
    raw=CREDENTIALS.read_bytes();buffer=ctypes.create_string_buffer(raw)
    source=Blob(len(raw),ctypes.cast(buffer,ctypes.POINTER(ctypes.c_ubyte)));dest=Blob()
    crypt=ctypes.WinDLL('crypt32',use_last_error=True);kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    crypt.CryptUnprotectData.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(Blob)]
    crypt.CryptUnprotectData.restype=wintypes.BOOL
    kernel.LocalFree.argtypes=[ctypes.c_void_p];kernel.LocalFree.restype=ctypes.c_void_p
    if not crypt.CryptUnprotectData(ctypes.byref(source),None,None,None,None,0,ctypes.byref(dest)):
        raise RuntimeError('FLEET_CREDENTIAL_UNAVAILABLE')
    try:return json.loads(ctypes.string_at(dest.data,dest.size))
    finally:
        ctypes.memset(dest.data,0,dest.size);kernel.LocalFree(dest.data)

def atomic(path,data):
    temp=path.with_suffix('.tmp');temp.write_text(json.dumps(data,separators=(',',':'),allow_nan=False));os.replace(temp,path)

def transmit(stats):
    c=credentials();origin=c['url'].rstrip('/')
    if origin!='https://bectanse-auto.up.railway.app':raise ValueError('FLEET_ORIGIN_CHANGED')
    stamp=str(int(time.time()));nonce=secrets.token_hex(24)
    body=json.dumps({'worker_id':c['node'],'sample':stats},separators=(',',':')).encode()
    canonical='\n'.join(('POST',ENDPOINT,stamp,nonce,hashlib.sha256(body).hexdigest())).encode()
    headers={'Content-Type':'application/json','X-MT5-Worker-ID':c['node'],'X-MT5-Timestamp':stamp,'X-MT5-Nonce':nonce,'X-MT5-Signature':hmac.new(c['secret'].encode(),canonical,hashlib.sha256).hexdigest()}
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs):return None
    opener=urllib.request.build_opener(NoRedirect())
    with opener.open(urllib.request.Request(origin+ENDPOINT,data=body,headers=headers),timeout=45) as response:
        raw=response.read(4*1024*1024+1)
    if len(raw)>4*1024*1024:raise ValueError('FLEET_RESPONSE_LIMIT')
    response=json.loads(raw)
    if response.get('received') is not True:raise ValueError('NOT_ACCEPTED')
    job=response.get('job')
    if job:
        import re
        if job.get('mode') not in ('RESTART','RECOVER') or not re.fullmatch('[a-f0-9]{32}',job.get('id','')):raise ValueError('INVALID_JOB')
    return job

if __name__=='__main__':
    if len(sys.argv)!=2 or sys.argv[1] not in ('check','recover','restart','auto'):raise SystemExit(2)
    cmd=sys.argv[1]
    if cmd in ('restart','recover') and input('Confirmer la reprise des services arretes avec OUI : ')!='OUI':raise SystemExit(1)
    if cmd=='restart':print('Redemarrage general interdit. Seule une tache arretee et verifiee peut etre relancee.')
    try:result=tick(cmd!='check',None if cmd in ('auto','check') else dict(id='LOCAL',mode=cmd.upper()))
    except Exception as exc:
        store(ROOT/'guardian-failure.json',dict(at=time.time(),error=type(exc).__name__))
        raise
    if cmd=='auto':
        try:
            job=transmit(result)
            if job:
                # The next signed sample includes the result. Never run a remote shell.
                result=tick(True,job)
            delivery='RECEIVED'
        except Exception as exc:delivery=type(exc).__name__+str(getattr(exc,'code',''))
        store(ROOT/'guardian-delivery.json',dict(at=time.time(),delivery=delivery))
        print(delivery)
    else:print(json.dumps(result,indent=2))
    if cmd in ('restart','recover') and result['actions'] and result['actions'][-1].endswith(' RUNNING'):
        print('Demande transmise. Verification du nouveau releve.');time.sleep(22)
        print(json.dumps(tick(),indent=2))
