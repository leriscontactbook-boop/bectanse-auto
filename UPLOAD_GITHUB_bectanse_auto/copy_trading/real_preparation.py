"""Persistent handoff of preparation to a registered Windows node.

The master and follower modes are independent. DEMO preparation requires an
explicit read-only adapter capability; legacy execution remains real-only. Connection
observations never grant member consent or operational trading permission.
"""
import json
import time
from .service import decoded
from .onboarding_server import claim, complete
from .master_assignment import selection_allows
from .access import trading_access_state

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS copy_real_observations (
      member_code TEXT PRIMARY KEY REFERENCES members(code) ON DELETE CASCADE,
      account_id BIGINT NOT NULL REFERENCES trading_accounts(id),
      version BIGINT NOT NULL, worker_id TEXT NOT NULL,
      payload JSONB NOT NULL, received_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
)


def plan(conn, job, *, observation_modes=None, discover_mode=False, allow_master_transition=False):
    from .preparation_protocol import supported_observation_modes
    modes=supported_observation_modes(observation_modes)
    rows = conn.run("""SELECT c.payload,to_jsonb(m) AS member_data,to_jsonb(a) AS account_data
      FROM copy_configurations c JOIN members m ON m.code=c.member_code
      JOIN trading_accounts a ON a.id=c.account_id AND a.user_id=c.member_code
      WHERE c.member_code=:code AND c.version=:version AND c.account_id=:account
      AND c.version=(SELECT MAX(version) FROM copy_configurations WHERE member_code=:code)
      AND a.provider='MT5' AND a.platform='MT5'""",
      code=job['code'], version=job['version'], account=job['account'])
    if not rows:
        raise ValueError('CONFIGURATION_CHANGED')
    payload, member, account = map(decoded, rows[0])
    if not trading_access_state(member)[0]:
        raise ValueError('MEMBERSHIP_INACTIVE')
    transition=None
    if not payload.get('master_assignment') or not selection_allows(conn, payload):
        if not allow_master_transition:
            raise ValueError('MASTER_CHANGED')
        from .master_transition import candidate
        transition=candidate(conn,job,payload)
    if (str(account['login']), account['server']) != (str(payload['login']), payload['server']):
        raise ValueError('ACCOUNT_IDENTITY_CHANGED')
    if account.get('status')=='DISCONNECTED':
        raise ValueError('ACCOUNT_DISCONNECTED')
    declared=str(account.get('account_type', '')).upper()
    demo=declared in ('0','DEMO')
    if declared in ('1','CONTEST')or (demo and 0 not in modes):
        raise ValueError('REAL_ACCOUNT_REQUIRED')
    # Only an exact signed observation may supply an unknown account mode.
    native_mode=0 if demo else 2
    if discover_mode and declared not in ('0','DEMO','2','REAL'):
        native_mode=None
    result={'job': dict(job), 'identity': dict(member_code=job['code'], account_id=job['account'],
             version=job['version'], login=str(account['login']), server=account['server'], trade_mode=native_mode),
            'master': transition['master'] if transition else payload['master_assignment'], 'settings': payload['settings'],
            'execution_authorized': False}
    if transition:result['master_transition_required']=True
    if demo:result['preparation_adapter']='DEMO_OBSERVATION_ONLY'
    return result


def claim_plan(conn, decrypt, member_code=None, *, role='preparation', observation_modes=None, activation_queue=False):
    from .preparation_protocol import supported_observation_modes
    modes=supported_observation_modes(observation_modes)
    if member_code is not None and (not isinstance(member_code,str) or not 1<=len(member_code)<=100):
        raise ValueError('INVALID_MEMBER_FILTER')
    job = claim(conn,member_code,role=role,observation_modes=modes,activation_queue=activation_queue)
    if not job:
        return None
    try:
        result = plan(conn, job,observation_modes=modes,discover_mode=activation_queue,allow_master_transition=activation_queue)
        credentials = conn.run("""SELECT c.encrypted_password,c.nonce,c.auth_tag
          FROM trading_credentials c JOIN trading_accounts a ON a.id=c.trading_account_id
          WHERE a.id=:account AND a.user_id=:code""", account=job['account'], code=job['code'])
        if not credentials:
            raise ValueError('CREDENTIAL_UNAVAILABLE')
        result['password'] = decrypt(credentials[0], job['account'], job['code'])
        if not result['password']:
            raise ValueError('CREDENTIAL_UNAVAILABLE')
        return result
    except ValueError as error:
        reason = str(error)
        if reason not in {'CONFIGURATION_CHANGED', 'MEMBERSHIP_INACTIVE', 'MASTER_CHANGED',
                          'ACCOUNT_IDENTITY_CHANGED', 'REAL_ACCOUNT_REQUIRED', 'CREDENTIAL_UNAVAILABLE'}:
            reason = 'CHECK_UNAVAILABLE'
        complete(conn, job, reason)
        return None
    except Exception:
        complete(conn, job, 'CHECK_UNAVAILABLE')
        return None


def accept_observation(conn, worker, job, envelope, key, *, now=None, demo_execution=False, discover_mode=False, master_transition=False):
    from .account_observation import verify
    conn.run('BEGIN')
    try:
        # Serialize against ON/OFF/configuration changes before taking the job row.
        if not conn.run('SELECT code FROM members WHERE code=:m FOR UPDATE',m=job['code']):
            raise ValueError('MEMBER_NOT_FOUND')
        rows = conn.run("""SELECT 1 FROM copy_preparation_jobs WHERE member_code=:code
          AND account_id=:account AND version=:version AND lease_token=:token
          AND lease_until>clock_timestamp() FOR UPDATE""", **job)
        if not rows:
            raise ValueError('PREPARATION_LEASE_EXPIRED')
        # The signed native mode is verified against the current account record,
        # never inferred from the broker name or the master's mode.
        observed_mode=envelope['body']['identity']['trade_mode']
        modes=(0,2)if type(observed_mode)is int and observed_mode==0 else (2,)
        if discover_mode and (job.get('role')!='executor' or type(observed_mode) is not int
                              or observed_mode not in (0,2)):
            raise ValueError('UNSUPPORTED_PREPARATION_ROUTE')
        if master_transition and job.get('role')!='executor':
            raise ValueError('UNSUPPORTED_PREPARATION_ROUTE')
        prepared_plan=plan(conn,job,observation_modes=modes,discover_mode=discover_mode,allow_master_transition=master_transition)
        expected=prepared_plan['identity']
        registering_mode=expected['trade_mode'] is None
        if registering_mode:
            expected['trade_mode']=observed_mode
        if demo_execution and (expected['trade_mode']!=0 or job.get('role')!='executor'):
            raise ValueError('DEMO_EXECUTION_SCOPE_REQUIRED')
        # The authenticated node chooses its dedicated terminal path. It cannot
        # choose another owner/account/version or mark a demo account as real.
        expected['terminal'] = envelope['body']['identity']['terminal']
        if not isinstance(expected['terminal'], str) or not expected['terminal']:
            raise ValueError('TERMINAL_IDENTITY_REQUIRED')
        observation = verify(envelope, expected, key, now=now)
        if registering_mode:
            updated=conn.run("""UPDATE trading_accounts SET account_type=:mode
              WHERE id=:account AND user_id=:code
                AND UPPER(COALESCE(account_type,'')) NOT IN ('0','1','2','DEMO','CONTEST','REAL')
              RETURNING id""",mode=str(observed_mode),account=job['account'],code=job['code'])
            if not updated and plan(conn,job,observation_modes=modes)['identity']['trade_mode']!=observed_mode:
                raise ValueError('ACCOUNT_MODE_CHANGED')
        conn.run("""INSERT INTO copy_real_observations(member_code,account_id,version,worker_id,payload)
          VALUES(:code,:account,:version,:worker,CAST(:payload AS JSONB))
          ON CONFLICT(member_code) DO UPDATE SET account_id=EXCLUDED.account_id,
          version=EXCLUDED.version,worker_id=EXCLUDED.worker_id,payload=EXCLUDED.payload,received_at=NOW()""",
          code=job['code'], account=job['account'], version=job['version'], worker=worker,
          payload=json.dumps(observation, allow_nan=False))
        if prepared_plan.get('master_transition_required'):
            from .master_transition import apply as transition_master
            next_version=transition_master(conn,job,observation)
            conn.run('COMMIT')
            return {'connected':True,'execution_authorized':False,'handoff':False,
                    'reprepare':True,'version':next_version}
        # A preparation-only worker hands this exact binding to an executor.
        # An executor which collected the observation itself keeps its lease:
        # changing its token here used to make a later failure acknowledgement
        # fail silently and leave the account waiting for the old lease.
        if expected['trade_mode']==0 and not demo_execution:
            # Read-only DEMO evidence cannot become a real executor handoff.
            updated=conn.run("""UPDATE copy_preparation_jobs SET state='BLOCKED',
              reason='DEMO_FLEET_REQUIRED',lease_token=NULL,lease_until=NULL,
              checked_at=NOW(),updated_at=NOW(),due_at=NOW()+INTERVAL '60 seconds'
              WHERE member_code=:code AND account_id=:account AND version=:version
                AND lease_token=:token AND lease_until>clock_timestamp()
              RETURNING member_code""",**job)
            if not updated:raise ValueError('PREPARATION_LEASE_EXPIRED')
            conn.run('COMMIT')
            return {'connected':True,'execution_authorized':False,'handoff':False,
                    'execution_adapter':'DEMO_FLEET'}
        from .protection_recheck import apply
        apply(conn,job['code'],job['account'],job['version'],observation,time.time() if now is None else now)
        _resume_pending_activation(conn,job)
        handoff = job.get('role', 'preparation') == 'preparation'
        next_token = 'executor-handoff:' + job['token'] if handoff else job['token']
        # A report may wait for a row lock; PostgreSQL NOW() stays at BEGIN.
        updated = conn.run("""UPDATE copy_preparation_jobs SET state='PREPARING',reason='',
          lease_token=:next_token,checked_at=NOW(),updated_at=NOW(),due_at=NOW()
          WHERE member_code=:code AND account_id=:account AND version=:version
            AND lease_token=:token AND lease_until>clock_timestamp()
          RETURNING member_code""", next_token=next_token, **job)
        if not updated:
            raise ValueError('PREPARATION_LEASE_EXPIRED')
        conn.run('COMMIT')
        result={'connected': True, 'execution_authorized': False, 'handoff': handoff}
        if demo_execution:
            result['execution_adapter']='DEMO_NATIVE'
        return result
    except Exception:
        conn.run('ROLLBACK')
        raise



def _resume_pending_activation(conn, job):
    """Start the confirmation window after the first verified native preparation.

    Keep the existing ON intent and revision. Only an expired, never-confirmed
    activation for this exact account/version can retry, once per fresh lease.
    This function is called after signed native REAL evidence has been verified,
    under the same member/job transaction; it creates no execution confirmation.
    """
    rows=conn.run("""UPDATE copy_real_controls r
      SET activation_started_at=clock_timestamp(),confirmed='REQUEST_RECEIVED',confirmed_at=NULL
      FROM copy_preparation_jobs p
      WHERE r.member_code=:code AND r.account_id=:account AND r.version=:version
        AND r.desired='ACTIVE' AND r.activation_confirmed_at IS NULL
        AND (r.activation_started_at IS NULL OR
             r.activation_started_at + INTERVAL '120 seconds'<=clock_timestamp())
        AND p.member_code=r.member_code AND p.account_id=r.account_id AND p.version=r.version
        AND p.lease_token=:token AND p.lease_until>clock_timestamp()
        AND p.lease_started_at<=clock_timestamp()
        AND (p.checked_at IS NULL OR p.checked_at<p.lease_started_at)
      RETURNING r.member_code""",code=job['code'],account=job['account'],version=job['version'],token=job['token'])
    return bool(rows)


def public_observation(conn, code, account, version, *, now=None, cached=None):
    import time
    from datetime import datetime, timezone
    from .admin_statistics import financials
    now=time.time() if now is None else now
    rows=([[cached[(code,account,version)]]] if (code,account,version) in cached else []) if cached is not None else conn.run("""SELECT payload FROM copy_real_observations WHERE member_code=:code
      AND account_id=:account AND version=:version""",code=code,account=account,version=version)
    if not rows:return None
    body=decoded(rows[0][0])
    fresh=body['observed_at']<=now<body['expires_at']
    stats=financials({'balance':body['balance'],'equity':body['equity'],'currency':body['currency'],
                      'last_successful_sync_at':datetime.fromtimestamp(body['observed_at'],timezone.utc).isoformat()},
                     now=datetime.fromtimestamp(now,timezone.utc))
    from decimal import Decimal
    open_pnl=(sum((Decimal(p['profit'])+Decimal(p['swap']) for p in body['positions']),Decimal(0))
              if fresh else None)
    stats.update(source='Terminal MT5 — copie',fresh=fresh,
                 open_pnl=float(open_pnl) if open_pnl is not None else None,
                 equity_percent=(float(100*open_pnl/Decimal(body['balance']))
                                 if open_pnl is not None and Decimal(body['balance'])>0 else None),
                 unrealized_profit=body['unrealized_profit'],
                 realized_net_in_window=body['realized_net_in_window'],
                 history_from=body['history_from'],history_to=body['history_to'])
    native_mode=body.get('identity',{}).get('trade_mode')
    mode={0:'DEMO',2:'REAL'}.get(native_mode) if type(native_mode) is int else None
    return {'connected':fresh,'state':'CONNECTED' if fresh else 'STALE','account_mode':mode,
            'execution_authorized':False,'reconciled':False,'statistics':stats,
            'positions':body['positions'] if fresh else [],'observed_at':body['observed_at']}
