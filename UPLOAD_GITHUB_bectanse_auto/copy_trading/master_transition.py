"""Rebind an opted-in follower after an approved platform master change.

Preparation may observe the old binding, but execution remains denied until a
fresh signed flat inventory and a new version have both been committed.
"""
import json
from .service import decoded,digest


def candidate(conn,job,payload,*,lock=False, activation_requested=False):
    if not payload.get('master_assignment') and not conn.run("SELECT 1 FROM copy_admin_events WHERE target=:m AND action=:event AND actor LIKE 'admin%' LIMIT 1",m=job['code'],event='INITIAL_MASTER_ON:'+str(job['version'])):
        raise ValueError('MASTER_CHANGED')
    rows=conn.run('SELECT revision,login,server,environment FROM copy_admin_master WHERE id=1'+(' FOR SHARE' if lock else ''))
    if not rows:raise ValueError('MASTER_CHANGED')
    revision,login,server,environment=rows[0]
    chosen=dict(login=login,server=server,environment=environment)
    if chosen==payload.get('master_assignment'):
        raise ValueError('MASTER_TRANSITION_NOT_REQUIRED')
    if (str(login),server)==(str(payload['login']),payload['server']):
        raise ValueError('MASTER_CHANGED')
    allowed=conn.run("SELECT 1 FROM copy_admin_controls WHERE member_code=:m AND version=:v AND decision='APPROVED'",m=job['code'],v=job['version'])
    if not activation_requested:
        allowed=allowed and conn.run("SELECT 1 FROM copy_real_controls WHERE member_code=:m AND account_id=:a AND version=:v AND desired='ACTIVE'",m=job['code'],a=job['account'],v=job['version'])
    if not allowed:raise ValueError('MASTER_CHANGED')
    return {'revision':revision,'master':chosen}


def apply(conn,job,observation):
    # Caller holds member and preparation lease locks and verified the signature.
    rows=conn.run('SELECT payload FROM copy_configurations WHERE member_code=:m AND account_id=:a AND version=:v',m=job['code'],a=job['account'],v=job['version'])
    if not rows:raise ValueError('CONFIGURATION_CHANGED')
    payload=decoded(rows[0][0]);chosen=candidate(conn,job,payload,lock=True)
    if observation.get('positions')!=[] or observation.get('pending_orders')!=[]:
        raise ValueError('MASTER_TRANSITION_NATIVE_FLAT_REQUIRED')
    if conn.run("SELECT 1 FROM copy_real_operations WHERE member_code=:m AND state IN ('RESERVED','UNKNOWN') LIMIT 1",m=job['code']):
        raise ValueError('MASTER_TRANSITION_UNSETTLED_OPERATION')
    new={**payload,'master_assignment':chosen['master']};version=job['version']+1
    conn.run("UPDATE copy_configurations SET status='SUPERSEDED',lease_token=NULL,lease_until=NULL WHERE member_code=:m AND status='PENDING'",m=job['code'])
    conn.run("""INSERT INTO copy_configurations(member_code,version,account_id,payload,digest,status)
      VALUES(:m,:v,:a,CAST(:p AS JSONB),:d,'PENDING')""",m=job['code'],v=version,a=job['account'],p=json.dumps(new),d=digest(new))
    conn.run("UPDATE copy_admin_controls SET version=:v,updated_at=NOW() WHERE member_code=:m",m=job['code'],v=version)
    conn.run("""UPDATE copy_real_controls SET version=:v,revision=revision+1,
      confirmed='REQUEST_RECEIVED',confirmed_at=NULL,activation_started_at=clock_timestamp()
      WHERE member_code=:m""",m=job['code'],v=version)
    # Queue without changing any financial latch or creating execution authority.
    conn.run("""UPDATE copy_preparation_jobs SET version=:v,state='PREPARING',reason='',
      attempts=0,due_at=clock_timestamp(),lease_token=NULL,lease_until=NULL,checked_at=NULL,updated_at=NOW()
      WHERE member_code=:m""",m=job['code'],v=version)
    conn.run("INSERT INTO copy_admin_events(action,target,actor) VALUES(:action,:m,'policy:APPROVED_MASTER_TRANSITION')",
      action='MASTER_TRANSITION:'+str(job['version'])+':'+str(version)+':'+str(chosen['revision']),m=job['code'])
    return version
