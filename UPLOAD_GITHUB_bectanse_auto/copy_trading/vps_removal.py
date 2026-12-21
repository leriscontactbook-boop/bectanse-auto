"""Administrative withdrawal only. No broker or trade operations."""
import hashlib
import secrets

DDL = """CREATE TABLE IF NOT EXISTS copy_vps_removals(
 account_id bigint PRIMARY KEY, member_code text NOT NULL, version bigint NOT NULL,
 terminal_key text UNIQUE NOT NULL, request_id text UNIQUE NOT NULL,
 state text NOT NULL CHECK(state IN ('WAIT_WORKER','WAIT_VPS','REMOVED')),
 requested_at timestamptz NOT NULL DEFAULT clock_timestamp(), confirmed_at timestamptz)"""


def request_removal(c,m,a,v,p,held,busy,reason):
    from .real_control import pending
    if pending(c,m) or busy:
        raise ValueError('Opération ou connexion en cours. Retrait refusé.')
    if not c.run("""SELECT 1 FROM trading_accounts a WHERE a.id=:a AND a.user_id=:m
        AND a.platform='MT5' AND a.provider='MT5' AND a.login::text=:login AND a.server=:server
        AND NOT EXISTS(SELECT 1 FROM trading_accounts b WHERE b.login::text=:login AND b.server=:server AND b.id<>a.id)
        AND NOT EXISTS(SELECT 1 FROM copy_admin_master WHERE login::text=:login AND server=:server)
        AND NOT EXISTS(SELECT 1 FROM copy_real_objective_latches WHERE member_code=:m
            AND evidence->>'settings_recheck_version'=CAST(:v AS text))""",
        a=a,m=m,login=str(p['login']),server=p['server'],v=v):
        raise ValueError('Compte partagé, maître ou contrôle financier en cours. Retrait refusé.')
    # An idle acknowledgement means the executor checked its local ticket ledger.
    # A missing heartbeat alone must never substitute for this check.
    if not held and reason!='EXECUTOR_IDLE' and c.run("""SELECT 1 FROM copy_real_operations
        WHERE account_id=:a AND state='CONFIRMED' LIMIT 1""",a=a):
        raise ValueError('Le worker doit confirmer la fin de gestion des tickets.')
    if c.run("""SELECT 1 FROM copy_real_observations WHERE account_id=:a AND
        (payload->'positions' IS DISTINCT FROM '[]'::jsonb OR
         payload->'pending_orders' IS DISTINCT FROM '[]'::jsonb)""",a=a):
        raise ValueError('Positions ou ordres présents, ou relevé incomplet. Retrait refusé.')
    if held and not c.run("""SELECT 1 FROM copy_real_sessions
            WHERE member_code=:m AND account_id=:a AND version=:v AND expires_at>clock_timestamp()""",m=m,a=a,v=v):
        raise ValueError('Le VPS conserve encore la session précédente. Réessayez après sa libération.')
    if held and not flat(c,m,a,v):
        raise ValueError('Relevé MT5 récent sans position ni ordre requis.')
    key=hashlib.sha256((str(p['login'])+'@'+p['server']).encode()).hexdigest()
    c.run("""INSERT INTO copy_vps_removals(account_id,member_code,version,terminal_key,request_id,state)
          VALUES(:a,:m,:v,:key,:token,:state)""",a=a,m=m,v=v,key=key,token=secrets.token_hex(16),
          state='WAIT_WORKER' if held else 'WAIT_VPS')


def flat(c,m,a,v):
    return bool(c.run("""SELECT 1 FROM copy_real_observations o WHERE member_code=:m AND account_id=:a
        AND version=:v AND received_at>clock_timestamp()-interval '15 seconds'
        AND payload->>'source'='MT5_TERMINAL' AND payload->'financial_consistent'='true'::jsonb
        AND payload->'positions'='[]'::jsonb AND payload->'pending_orders'='[]'::jsonb
        AND (payload->>'observed_at')::numeric BETWEEN extract(epoch FROM clock_timestamp())-15 AND extract(epoch FROM clock_timestamp())
        AND (payload->>'expires_at')::numeric>extract(epoch FROM clock_timestamp())
        AND NOT EXISTS(SELECT 1 FROM copy_real_operations WHERE account_id=:a AND
          (state IN ('RESERVED','UNKNOWN') OR updated_at>=o.received_at))""",a=a,m=m,v=v))


def exchange(c,actions):
    # Only the existing authenticated VPS can acknowledge a specific request.
    import re
    for line in actions:
        match=re.fullmatch(r'VPS_REMOVED ([a-f0-9]{32})',line)
        if match:
            c.run("""UPDATE copy_vps_removals SET state='REMOVED',confirmed_at=clock_timestamp()
               WHERE request_id=:token AND state='WAIT_VPS'""",token=match[1])
    rows=c.run("""SELECT d.request_id,d.terminal_key FROM copy_vps_removals d
        JOIN trading_accounts a ON a.id=d.account_id AND a.user_id=d.member_code
        WHERE d.state='WAIT_VPS'
        AND encode(sha256(convert_to(a.login::text||'@'||a.server,'UTF8')),'hex')=d.terminal_key
        AND NOT EXISTS(SELECT 1 FROM copy_admin_master WHERE login::text=a.login::text AND server=a.server)
        AND NOT EXISTS(SELECT 1 FROM trading_accounts b WHERE b.id<>a.id AND b.login::text=a.login::text AND b.server=a.server)
        AND NOT EXISTS(SELECT 1 FROM copy_real_sessions s WHERE s.account_id=a.id AND
            (s.expires_at>now() OR s.terminal_hold_until>now()))
        AND NOT EXISTS(SELECT 1 FROM copy_real_controls r WHERE r.account_id=a.id AND r.desired='ACTIVE')
        AND NOT EXISTS(SELECT 1 FROM copy_preparation_jobs j WHERE j.account_id=a.id AND j.lease_until>now())
        AND NOT EXISTS(SELECT 1 FROM copy_real_operations o WHERE o.account_id=a.id AND o.state IN ('RESERVED','UNKNOWN'))
        ORDER BY d.requested_at LIMIT 16""")
    return [dict(id=i,key=k) for i,k in rows]
