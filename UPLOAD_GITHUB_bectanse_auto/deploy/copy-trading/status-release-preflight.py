"""Close the standard copy-admission gate only in a verified empty window.

A valid grant may remain stored. Neither its scope nor its expiration is
altered. The ordinary reservation and authorization paths stay fenced.
"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time


def dry_positions(conn, required, now):
    rows=conn.run("""
        SELECT a.user_id, a.id, a.login::text,a.server,q.version,o.payload,
          EXISTS(SELECT 1 FROM copy_real_releases r WHERE r.member_code=a.user_id AND r.expires_at>NOW())
        FROM trading_accounts a JOIN LATERAL (
          SELECT account_id,version FROM copy_configurations WHERE member_code=a.user_id ORDER BY version DESC LIMIT 1
        ) q ON q.account_id=a.id
        LEFT JOIN copy_real_observations o ON o.member_code=a.user_id AND o.account_id=a.id AND o.version=q.version
        WHERE a.platform='MT5' AND a.provider='MT5'
    """)
    observations={}
    scopes={}
    for member,account,login,server,version,payload,has_grant in rows:
        body=json.loads(payload) if isinstance(payload,str) else payload or {}
        identity=body.get('identity',{})
        facts=tuple(identity.get(key) for key in ('member_code','account_id','login','server','version'))
        fresh=(facts==(member,account,login,server,version) and
               0<=now-body.get('observed_at',now+1)<15 and now<body.get('expires_at',0))
        positions=body.get('positions')
        authority=False
        if has_grant:
            from copy_trading import real_control as rc
            sessions=conn.run('SELECT qualification_digest FROM copy_real_sessions WHERE member_code=:m AND account_id=:a AND version=:v AND expires_at>NOW()',m=member,a=account,v=version)
            if sessions:
                try:
                    *_,qualified=rc.eligibility(conn,member,management=True,reset_objective_latch=False)
                    authority=sessions[0][0]==qualified
                except (ValueError,RuntimeError):
                    pass
        if authority or login[-4:] in required:
            if not fresh or not isinstance(positions,list):
                raise ValueError('FRESH_POSITION_EVIDENCE_REQUIRED:'+login[-4:])
        if fresh and positions:
            raise ValueError('OPEN_BROKER_POSITION_REQUIRES_MANAGEMENT:'+login[-4:])
        if fresh:
            observations[login[-4:]]=dict(age_seconds=round(now-body['observed_at'],2),exposure=0)
            scopes[login[-4:]]=hashlib.sha256(f'{member}|{account}|{version}'.encode()).hexdigest()
    if not required<=observations.keys():
        raise ValueError('REQUIRED_ACCOUNTS_MISSING')
    return observations,scopes


def quiescent_positions(conn, required, now):
    # Fallback only for an already non-operational fleet. No currently usable
    # trading or management session may be taken away by this maintenance gate.
    from copy_trading import real_control as rc
    rows=conn.run("""SELECT a.user_id,right(a.login::text,4),r.account_id,r.version,
        s.expires_at,s.qualification_digest,o.payload FROM copy_real_controls r
        JOIN trading_accounts a ON a.id=r.account_id
        LEFT JOIN copy_real_sessions s ON s.member_code=r.member_code AND s.account_id=r.account_id AND s.version=r.version
        LEFT JOIN copy_real_observations o ON o.member_code=r.member_code AND o.account_id=r.account_id AND o.version=r.version""")
    evidence={};scopes={}
    for member,suffix,account,version,session_expiry,session_digest,payload in rows:
        for management in (False,True):
            try:
                *_,digest=rc.eligibility(conn,member,management=management,reset_objective_latch=False)
                if session_expiry and session_expiry.timestamp()>now and digest==session_digest:
                    raise RuntimeError('ACTIVE_AUTHORITY_REQUIRES_FRESH_FLAT_PROOF:'+suffix)
            except ValueError:
                pass
        if suffix in required:
            body=rc.decoded(payload) if payload else {}
            age=now-body.get('observed_at',now+1)
            ident=body.get('identity',{})
            if not (0<=age<600 and body.get('positions')==[] and ident.get('member_code')==member
                    and ident.get('account_id')==account and ident.get('version')==version):
                raise ValueError('QUIESCENT_FLAT_BASELINE_REQUIRED:'+suffix)
            evidence[suffix]={'age_seconds':round(age,2),'exposure':0,'already_without_execution_or_management_authority':True}
            scopes[suffix]=hashlib.sha256(f'{member}|{account}|{version}'.encode()).hexdigest()
    if not required<=evidence.keys():raise ValueError('REQUIRED_ACCOUNTS_MISSING')
    return evidence,scopes


def fence(conn, *, expected, required, close, now=time.time):
    conn.run('BEGIN')
    try:
        conn.run("SET LOCAL lock_timeout='1800ms'")
        conn.run("SET LOCAL statement_timeout='4s'")
        row=conn.run('SELECT generation,closed_at FROM copy_executor_maintenance WHERE singleton FOR UPDATE')
        if len(row)!=1 or row[0][0]!=expected:
            raise ValueError('MAINTENANCE_GENERATION_CHANGED')
        if bool(row[0][1])==close:
            raise ValueError('UNEXPECTED_ADMISSION_STATE')
        if close:
            try:
                observations,scopes=dry_positions(conn,required,now())
            except ValueError as error:
                if not str(error).startswith('FRESH_POSITION_EVIDENCE_REQUIRED:'):
                    raise
                observations,scopes=quiescent_positions(conn,required,now())
            if conn.run("SELECT id FROM copy_real_operations WHERE state IN ('UNKNOWN','RESERVED') LIMIT 1"):
                raise ValueError('UNRESOLVED_COPY_OPERATION')
        else:
            observations,scopes={},{}
        result=conn.run("""
            UPDATE copy_executor_maintenance SET generation=generation+1,
              closed_at=CASE WHEN :close THEN clock_timestamp() ELSE NULL END
            WHERE singleton AND generation=:expected RETURNING generation,closed_at
        """,close=close,expected=expected)
        if len(result)!=1:
            raise ValueError('MAINTENANCE_GENERATION_CHANGED')
        conn.run('COMMIT')
        return dict(generation=result[0][0],closed_at=result[0][1],accounts=observations,
                    canary={s:scopes[s] for s in scopes.keys() & {'1266','4469'}})
    except BaseException:
        conn.run('ROLLBACK')
        raise






from trading_journal.migrate import connection_from_environment
import signal
signal.alarm(20)
with closing(connection_from_environment()) as c:
    c.run('BEGIN READ ONLY')
    try:
        c.run("SET LOCAL statement_timeout='4s'")
        dry_positions(c,set(),time.time())
        if c.run("SELECT 1 FROM copy_real_operations WHERE state IN ('UNKNOWN','RESERVED') LIMIT 1"):
            raise SystemExit('UNRESOLVED_COPY_OPERATION')
    finally:c.run('ROLLBACK')
print('COPY_RELEASE_FLAT_WINDOW_VERIFIED',flush=True)
