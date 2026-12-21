"""Admin-only Bectanse Auto oversight. No order, credential or trading switch API."""
import json, os, time, re, secrets, hashlib
from . import fleet_followup as fleet, target_followup as follow
from .service import decoded

DDL="""CREATE TABLE IF NOT EXISTS copy_guardian_samples(
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
 at double precision NOT NULL, payload jsonb NOT NULL)"""
def accounts(c):
    cursor=0
    output=[]
    while True:
        targets,nxt=fleet.select_targets(c,cursor)
        if targets:
            snap=follow.snapshot(c,time.time()-86400,target_selection=lambda _:targets)
            for row in snap['accounts']:
                a=row['account_id']
                control=row['control']
                meta=c.run("""SELECT a.server, j.reason, m.nom FROM trading_accounts a
                    JOIN members m ON m.code=a.user_id LEFT JOIN copy_preparation_jobs j
                    ON j.account_id=a.id AND j.member_code=m.code AND j.version=:v WHERE a.id=:a""",
                    a=a,v=row['version'])
                if not meta:continue
                server,reason,name=meta[0]
                gates=row['gates']
                proofs=[]
                for op in row['copies']:
                    if fleet.new_execution(op,snap['at']-86400,snap['at']):
                        src=op['source']
                        if isinstance(src,dict):src=src.get('ticket')
                        if str(src).isdigit() and int(src)>0 and op.get('broker_deal'):
                            proofs.append(dict(master=str(src),deal=str(op['broker_deal']),at=op['executed_at']))
                code=reason if reason=='TERMINAL_AUTH_FAILED' else gates['entry'].get('reason') or control.get('reason')
                output.append(dict(ref=a,name=(name or 'Membre')[:45],server=server,
                    confirmed=bool(control.get('activation_confirmed_at')),observed=row['observation_at'],
                    expires=row['observation_expires_at'],until=row['release_expires_at'],
                    entry=gates['entry']['allowed'],manage=gates['management']['allowed'],
                    active=control.get('execution_enabled') is True,proofs=proofs[:5],
                    reason=code if code and re.fullmatch('[A-Z0-9_]{1,90}',code) else None))
        if nxt is None:break
        cursor=nxt
    return dict(at=time.time(),rows=output,version=os.getenv('RAILWAY_GIT_COMMIT_SHA','')[:8],
        role=os.getenv('BECTANSE_SERVICE_ROLE',''),db=c.run('SELECT 1')[0][0]==1)

RESOURCE_MODES = frozenset(verb+str(i) for i in range(1,16)
    for verb in ('PARK','DISABLE','ARCHIVE','ENABLE')) | {'CLEAN','RESERVE1','RESERVE2'}
GUARDIAN_MODES = RESOURCE_MODES | {'RECOVER','RESTART'}
PENDING = ','.join("'GUARDIAN_PENDING_"+v+"'" for v in sorted(GUARDIAN_MODES))

def reconcile_terminals(c, sample):
    """Match only observed terminal paths. An expired session or missing
    observation is never proof a terminal can be stopped."""
    rows=sample.get('bindings')
    if not isinstance(rows,list) or len(rows)>64:return []
    matched=[]
    for row in rows:
        if (not isinstance(row,list) or len(row)!=4 or not isinstance(row[0],str)
            or not re.fullmatch('[a-f0-9]{64}',row[0])
            or not all(type(n) is int and 0<=n<=4294967295 for n in row[1:])
            or not row[1] or row[3]>64 or bool(row[2])!=bool(row[3])):return []
        matched.append(row)
    if not matched:return []
    from .access import copy_access
    registry={}
    for key,ref,member,desired,lease,managed,uncertain in c.run("""
        SELECT encode(sha256(convert_to(a.login::text||'@'||a.server,'UTF8')),'hex'),a.id,
           to_jsonb(m)-'params'-'historique',r.desired,j.lease_until>now(),
           (s.expires_at>now() OR s.terminal_hold_until>now()),
           EXISTS (SELECT 1 FROM copy_real_operations o WHERE o.account_id=a.id
                    AND o.state IN ('RESERVED','UNKNOWN'))
        FROM trading_accounts a LEFT JOIN members m ON m.code=a.user_id
        LEFT JOIN copy_real_controls r ON r.account_id=a.id AND r.member_code=a.user_id
        LEFT JOIN copy_preparation_jobs j ON j.account_id=a.id AND j.member_code=a.user_id
        LEFT JOIN copy_real_sessions s ON s.account_id=a.id AND s.member_code=a.user_id
        WHERE a.provider='MT5' AND a.platform='MT5' AND
        encode(sha256(convert_to(a.login::text||'@'||a.server,'UTF8')),'hex')
        IN (SELECT jsonb_array_elements_text(CAST(:keys AS jsonb)))""",
        keys=json.dumps([item[0] for item in matched])):
        valid=bool(member and copy_access(decoded(member))[0])
        registry.setdefault(key,[]).append((ref,valid,desired,lease,managed,uncertain))
    result=[]
    for key,pid,worker,slot in matched:
        candidates=registry.get(key,[])
        reason='IDENTITY_UNKNOWN'
        ref=None
        if len(candidates)==1:
            ref,valid,desired,lease,managed,uncertain=candidates[0]
            if sum(item[0]==key for item in matched)>1:reason='DUPLICATE_REVIEW'
            elif uncertain:reason='MANAGEMENT_REVIEW'
            elif managed and not worker:reason='OWNER_REVIEW'
            elif lease:reason='PREPARING'
            elif valid and desired=='ACTIVE':reason='BOUND' if worker and managed else 'CONNECTION_REVIEW'
            elif managed or worker:reason='PRESERVE_MANAGEMENT'
            else:reason='NATIVE_CHECK_REQUIRED'
        result.append(dict(ref=ref,terminal=pid,worker=worker,slot=slot,state=reason))
    return result

def ingest(c,data):
    # The existing nonce and HMAC guard runs before this function.
    from math import isfinite
    s=data.get('sample',{})
    if not isinstance(s,dict) or len(json.dumps(s))>32000:raise ValueError('INVALID_SAMPLE')
    stamp=s.get('at')
    if type(stamp) not in (int,float) or not 0<=time.time()-stamp<=90:raise ValueError('STALE_SAMPLE')
    clean={'at':stamp}
    for k in ('cpu','ram','disk','uptime','workers','mt5','master_age','master_positions','ready_tasks','idle','parked','assigned','disabled','spares','free_mb','orphans','detached','updates','capacity','assigned_mt5'):
        v=s.get(k)
        if v is None:continue
        if type(v) not in (int,float) or not isfinite(v) or v<0:raise ValueError('INVALID_METRIC')
        clean[k]=v
    for k in ('tasks','versions','services','alerts','actions','slots','usage'):
        vals=s.get(k,[])
        if not isinstance(vals,list) or len(vals)>40 or not all(isinstance(x,str) and re.fullmatch('[A-Za-z0-9_ ./-]{1,120}',x) for x in vals):
            raise ValueError('INVALID_LIST')
        clean[k]=vals
    if 'bindings' in s:
        clean['terminal_owners']=reconcile_terminals(c,s)
    c.run("""INSERT INTO copy_guardian_samples(at,payload) VALUES(:t,CAST(:p AS jsonb))
      ON CONFLICT(singleton) DO UPDATE SET at=excluded.at,payload=excluded.payload
      WHERE copy_guardian_samples.at<excluded.at""",t=stamp,p=json.dumps(clean))
    # Bind retries to the signed worker. A missing reply is never success.
    capable='RECEIPTS_V1' in clean['actions']
    prefix='GUARDIAN_SENT'+hashlib.sha256(data['worker_id'].encode()).hexdigest()[:16]+'_' if capable else 'GUARDIAN_DISPATCHED_'
    if capable:
        for line in clean['actions']:
            ack=re.fullmatch(r'RECEIPT ([a-f0-9]{32}) (HANDLED|REFUSED|UNCERTAIN)',line)
            if ack:
                c.run("""UPDATE copy_admin_events SET action=replace(action,:prefix,:result)
                    WHERE target=:key AND starts_with(action,:prefix)""",
                    prefix=prefix,result='GUARDIAN_'+ack[2]+'_',key=ack[1])
    c.run("""UPDATE copy_admin_events SET action=CASE
             WHEN starts_with(action,'GUARDIAN_PENDING_') THEN replace(action,'PENDING','EXPIRED')
             ELSE 'GUARDIAN_UNCONFIRMED_'||split_part(action,'_',3) END
             WHERE created_at<=NOW()-interval '6 minutes' AND
             (starts_with(action,'GUARDIAN_PENDING_') OR action ~ '^GUARDIAN_SENT[a-f0-9]{16}_')""")
    job=c.run("""UPDATE copy_admin_events SET action=replace(action,'GUARDIAN_PENDING_',:prefix)
        WHERE id=(SELECT id FROM copy_admin_events WHERE (action IN
        ("""+PENDING+""") OR (:capable AND starts_with(action,:prefix)))
        AND created_at>NOW()-interval '6 minutes' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
        RETURNING action,target""",prefix=prefix,capable=capable)
    response={'received':True,'job':dict(mode=job[0][0].split('_')[-1],id=job[0][1]) if job else None}
    if 'VPS_RETIRE_V1' in clean['actions']:
        from .vps_removal import exchange
        response['retire']=exchange(c,clean['actions'])
    return response

def overview(c):
    result=accounts(c)
    data=c.run('SELECT payload FROM copy_guardian_samples WHERE singleton')
    result['vps']=decoded(data[0][0]) if data else {}
    result['events']=[[str(t),a] for t,a in c.run("""SELECT created_at,action FROM copy_admin_events
        WHERE action LIKE 'GUARDIAN_%' ORDER BY id DESC LIMIT 20""")]
    result["commands"]=bool(healthy(result["vps"]))
    return result

def healthy(sample):
    return 0<=time.time()-sample.get("at",0)<270 and len(sample.get("tasks",[]))==7

def wake(c,actor,ref,nonce,mode="RECOVER"):
    if not isinstance(mode,str) or mode not in GUARDIAN_MODES or mode!="RECOVER" and ref:raise ValueError("BAD_MODE")
    if type(ref)!=int or ref<0 or not isinstance(nonce,str) or not re.fullmatch('[0-9a-f]{32}',nonce):
        raise ValueError('INVALID_REQUEST')
    key=hashlib.sha256(nonce.encode()).hexdigest()[:32]
    if not c.run('SELECT pg_try_advisory_lock(191219,506)')[0][0]:raise ValueError('BUSY')
    try:
        if c.run("""SELECT 1 FROM copy_admin_events WHERE action='GUARDIAN_REQUEST'
                    AND (target=:id OR created_at>NOW()-interval '60 seconds') LIMIT 1""",id=key):
            raise ValueError('ALREADY_REQUESTED')
        c.run("INSERT INTO copy_admin_events(action,target,actor)VALUES('GUARDIAN_REQUEST',:id,:actor)",id=key,actor=actor)
        if not ref:
            if c.run("""SELECT 1 FROM copy_admin_events WHERE (action IN ("""+PENDING+""") OR action ~ '^GUARDIAN_SENT[a-f0-9]{16}_')
                     AND created_at>NOW()-interval '6 minutes' LIMIT 1"""):raise ValueError("BUSY")
            c.run("INSERT INTO copy_admin_events(action,target,actor)VALUES(:a,:id,:actor)",a='GUARDIAN_PENDING_'+mode,id=key,actor=actor)
            if mode!="RECOVER":return {'queued':0,'maintenance':True}
        cursor=0
        queued=[]
        while True:
            items,nxt=fleet.select_targets(c,cursor)
            selected=[x for x in items if not ref or x[0]==ref]
            if selected:queued.extend(follow.wake_stale(c,actor,targets=selected,guardian=True))
            if nxt is None or ref and selected:break
            cursor=nxt
        c.run("INSERT INTO copy_admin_events(action,target,actor)VALUES(:a,:id,:actor)",a='GUARDIAN_QUEUED_'+str(len(queued)),id=key,actor=actor)
        return {'queued':len(queued),'maintenance':not ref}
    finally:c.run('SELECT pg_advisory_unlock(191219,506)')

def register(app,service,secure):
    from flask import session,request,render_template,jsonify
    @app.get('/admin/vps')
    @secure
    def guardian_page():
        session.setdefault('copy_admin_csrf',secrets.token_urlsafe(32))
        return render_template('admin_guardian.html',csrf=session['copy_admin_csrf'],preview=bool(app.config.get('GUARDIAN_FIXTURE')))
    @app.get('/admin/api/vps')
    @secure
    def guardian_status():
        if app.config.get('GUARDIAN_FIXTURE'):return jsonify(app.config['GUARDIAN_FIXTURE'])
        c=service.get_conn()
        try:return jsonify(overview(c),)
        finally:c.close()
    @app.post('/admin/api/vps/recover')
    @secure
    def guardian_recover():
        body=request.get_json(silent=True)
        if app.config.get('GUARDIAN_FIXTURE') or not app.config.get('GUARDIAN_COMMANDS',True) or not isinstance(body,dict) or set(body)!={'ref','nonce','confirm','mode'} or body['confirm'] is not True:
            return jsonify(ok=False),403
        c=service.get_conn()
        try:
            sample=c.run('SELECT payload FROM copy_guardian_samples WHERE singleton')
            if not sample or not healthy(decoded(sample[0][0])):return jsonify(ok=False),409
            return jsonify(wake(c,'admin-'+hashlib.sha256(session['copy_admin_csrf'].encode()).hexdigest()[:12],body['ref'],body['nonce'],body['mode']))
        finally:c.close()
