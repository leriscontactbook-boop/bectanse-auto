"""Bounded follow-up for two existing accounts; never submits a trade."""
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from .service import decoded
from .demo_policy import SafetyError
from .real_control import state, eligibility, current

TARGETS = ((42, 'BCT-VJDLMFDA'), (18, 'BCT-X26LUHM0'))

def same_number(a, b):
    try:
        return Decimal(str(a)) == Decimal(str(b))
    except (InvalidOperation, ValueError, TypeError):
        return False

def copy_proof(operation, evidence, deal):
    intent = evidence.get('intent', {})
    result = intent.get('broker_result', {})
    request = intent.get('request', {})
    # A returned MT5 ticket alone does not establish a filled, journaled copy.
    valid = (operation.get('kind') == intent.get('kind') == 'OPEN'
        and intent.get('state') == 'CONFIRMED' and evidence.get('reconciled') is True
        and result.get('retcode') == 10009 and result.get('deal', 0) > 0
        and result.get('order', 0) > 0 and bool(deal)
        and str(deal[0]) == str(result['deal']) and str(deal[1]) == str(result['order'])
        and deal[2] == operation.get('symbol') == request.get('symbol')
        and same_number(deal[3], operation.get('volume'))
        and same_number(deal[3], request.get('volume'))
        and str(deal[4]).upper() == str(operation.get('side')).upper()
        and str(deal[5]).upper() in {'IN', '0', 'DEAL_ENTRY_IN'}
        and str(deal[6]) == str(operation.get('magic')))
    return dict(broker_deal=result.get('deal'), broker_order=result.get('order'),
                journal_verified=bool(valid), symbol=operation.get('symbol'),
                source_symbol=operation.get('source_symbol'), source=operation.get('source'),
                volume=operation.get('volume'), side=operation.get('side'),
                executed_at=deal[7].isoformat() if deal and deal[7] else None)

def snapshot(conn, since, *, target_selection=None):
    result = {'at': time.time(), 'accounts': []}
    conn.run('BEGIN READ ONLY')
    try:
        conn.run("SET LOCAL statement_timeout='5s'")
        targets = TARGETS if target_selection is None else target_selection(conn)
        for account, member in targets:
            control = state(conn, member, reset_objective_latch=False)
            if control.get('account_id') != account:
                raise ValueError('FOLLOWUP_ACCOUNT_CHANGED')
            gates = {}
            for name, management in [('entry', False), ('management', True)]:
                try:
                    eligibility(conn, member, management=management, reset_objective_latch=False)
                    gates[name] = {'allowed': True}
                except (ValueError, SafetyError) as exc:
                    gates[name] = {'allowed': False, 'reason': str(exc)}
            observation = conn.run('SELECT payload,received_at FROM copy_real_observations WHERE member_code=:m AND account_id=:a AND version=:v', m=member,a=account,v=control['version'])
            obs = decoded(observation[0][0]) if observation else {}
            release = conn.run('SELECT expires_at,qualification_digest FROM copy_real_releases WHERE member_code=:m',m=member)
            operations = conn.run("""SELECT id,request,evidence,created_at FROM copy_real_operations
                WHERE member_code=:m AND account_id=:a AND version=:v AND state='CONFIRMED'
                AND request->>'kind'='OPEN' AND created_at>=:since ORDER BY created_at DESC LIMIT 100""",
                m=member,a=account,v=control['version'],since=datetime.fromtimestamp(since,timezone.utc))
            copies = []
            for op_id, raw_request, raw_evidence, created in operations:
                request, evidence = decoded(raw_request), decoded(raw_evidence)
                ticket = evidence.get('intent',{}).get('broker_result',{}).get('deal')
                deals = conn.run('''SELECT mt5_deal_ticket,mt5_order_ticket,symbol,volume,deal_type,entry_type,magic_number,executed_at
                    FROM trading_deals WHERE trading_account_id=:a AND mt5_deal_ticket=:t AND is_trading_deal=TRUE''',a=account,t=ticket) if type(ticket) is int and ticket>0 else []
                proof = copy_proof(request,evidence,deals[0] if len(deals)==1 else None)
                proof.update(operation_id=op_id,created_at=created.isoformat())
                copies.append(proof)
            result['accounts'].append(dict(account_id=account,version=control['version'],control=control,gates=gates,
                observation_at=obs.get('observed_at'), observation_expires_at=obs.get('expires_at'),
                position_tickets=[p.get('ticket') for p in obs.get('positions',[])],
                release_expires_at=release[0][0].timestamp() if release else None,
                release_digest=release[0][1] if release else None,copies=copies))
        return result
    finally:
        conn.run('ROLLBACK')

def wake_stale(conn, worker, *, targets=None, guardian=False):
    """Only advance an unowned, stale preparation job; preserve all authority."""
    awakened=[]
    for account, member in (TARGETS if targets is None else targets):
        conn.run('BEGIN')
        try:
            conn.run("SET LOCAL lock_timeout='100ms'")
            conn.run("SET LOCAL statement_timeout='2s'")
            control=state(conn,member,reset_objective_latch=False)
            if control.get('account_id')!=account or control.get('desired')!='ACTIVE' or control.get('execution_enabled') or control.get('pending_operations'):
                conn.run('ROLLBACK');continue
            # Existing protections, account identity and membership still decide admission.
            try: eligibility(conn,member,require_release=False,reset_objective_latch=False)
            except (ValueError, SafetyError) as exc:
                if str(exc) not in {'CONNECTION_EVIDENCE_REQUIRED','CONNECTION_EVIDENCE_STALE_OR_CHANGED','OBJECTIVE_FINANCIAL_EVIDENCE_REQUIRED','TERMINAL_EXECUTION_NOT_READY'}:
                    conn.run('ROLLBACK');continue
            if guardian:
                # Never retry credential errors, positions, or unknown failures.
                job=conn.run("""SELECT reason FROM copy_preparation_jobs WHERE member_code=:m
                    AND account_id=:a AND version=:v FOR UPDATE""",m=member,a=account,v=control['version'])
                if (not job or job[0][0] not in {'TERMINAL_DISCONNECTED','NATIVE_READER_START_UNCONFIRMED',
                        'CONNECTION_EVIDENCE_STALE_OR_CHANGED','EXECUTOR_IDLE','NATIVE_SESSION_EVIDENCE_UNAVAILABLE'}
                        or not conn.run("""SELECT 1 FROM copy_real_observations WHERE member_code=:m
                            AND account_id=:a AND version=:v AND received_at>NOW()-interval '30 seconds' AND payload->'positions'='[]'::jsonb""",m=member,a=account,v=control['version'])):
                    conn.run('ROLLBACK');continue
            updated=conn.run("""UPDATE copy_preparation_jobs j SET due_at=NOW(),updated_at=NOW()
                WHERE j.member_code=:m AND j.account_id=:a AND j.version=:v AND j.state<>'UNASSIGNED'
                  AND EXISTS(SELECT 1 FROM copy_real_controls c WHERE c.member_code=:m
                      AND c.account_id=:a AND c.version=:v AND c.desired='ACTIVE')
                  AND NOT EXISTS(SELECT 1 FROM copy_real_operations p WHERE p.member_code=:m
                      AND p.state IN ('RESERVED','UNKNOWN'))
                  AND j.due_at>NOW() AND (j.lease_until IS NULL OR j.lease_until<NOW())
                  AND NOT EXISTS(SELECT 1 FROM copy_real_sessions s WHERE s.member_code=:m
                      AND (s.expires_at>NOW() OR s.terminal_hold_until>NOW()))
                  AND NOT EXISTS(SELECT 1 FROM copy_real_observations o WHERE o.member_code=:m
                      AND o.received_at>NOW()-INTERVAL '120 seconds')
                  AND NOT EXISTS(SELECT 1 FROM copy_real_objective_latches l WHERE l.member_code=:m)
                  AND NOT EXISTS(SELECT 1 FROM copy_admin_events e WHERE e.target=:m
                      AND e.action='TARGET_FOLLOWUP_WAKE' AND e.created_at>NOW()-INTERVAL '15 minutes')
                RETURNING j.account_id""",m=member,a=account,v=control['version'])
            if updated:
                conn.run("INSERT INTO copy_admin_events(action,target,actor)VALUES('TARGET_FOLLOWUP_WAKE',:m,:w)",m=member,w='worker:'+worker)
                awakened.append(account)
            conn.run('COMMIT')
        except Exception:
            conn.run('ROLLBACK');raise
    return awakened

def handle(conn,worker,data):
    if set(data)-{'worker_id','action','since'} or data.get('action') not in {'status','wake'}:
        raise ValueError('FOLLOWUP_SCOPE_INVALID')
    since=data.get('since')
    if type(since) not in (int,float) or not time.time()-30*86400 <= since <= time.time()+60:
        raise ValueError('FOLLOWUP_TIME_INVALID')
    awakened=wake_stale(conn,worker) if data['action']=='wake' else []
    return dict(snapshot(conn,since),awakened=awakened)
