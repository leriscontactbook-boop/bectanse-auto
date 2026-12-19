"""Read-only, paginated copy evidence for current and future eligible ON accounts."""
import math
import time
from datetime import datetime, timezone
from .access import copy_access, AUTO_MEMBER_PREFILTER
from .service import decoded
from .target_followup import snapshot

# Only membership fields are read; no credentials, profile or history is returned.
MEMBER_FIELDS = ('actif','admin_suspended','access_level','billing_status','date_fin',
    'billing_current_period_end','manual_access_until','broker_trial_id',
    'broker_trial_status','broker_trial_approved_at','broker_trial_until')
PAGE_SIZE = 25
SCAN_SIZE = 100


def select_targets(conn, cursor):
    profile = 'jsonb_build_object(' + ','.join(
        "'" + k + "',m." + k for k in MEMBER_FIELDS) + ')'
    rows = conn.run("""SELECT c.account_id,c.member_code,""" + profile + """
        FROM copy_real_controls c JOIN members m ON m.code=c.member_code
        JOIN trading_accounts a ON a.id=c.account_id AND a.user_id=c.member_code
        WHERE c.desired='ACTIVE' AND a.provider='MT5' AND a.platform='MT5'
          AND """ + AUTO_MEMBER_PREFILTER + """
          AND c.account_id>:cursor
          AND EXISTS(SELECT 1 FROM trading_credentials t WHERE t.trading_account_id=a.id)
          AND EXISTS(SELECT 1 FROM copy_configurations cfg WHERE cfg.member_code=c.member_code
              AND cfg.account_id=c.account_id AND cfg.version=c.version
              AND cfg.version=(SELECT MAX(version) FROM copy_configurations WHERE member_code=c.member_code))
        ORDER BY c.account_id LIMIT 101""", cursor=cursor)
    targets=[];processed=0;last=cursor
    for account, member, raw in rows[:SCAN_SIZE]:
        processed += 1;last=account
        if copy_access(decoded(raw))[0]:
            targets.append((account,member))
        if len(targets)==PAGE_SIZE:
            break
    more = processed < len(rows)
    return targets, (last if more else None)


def new_execution(proof, since, now):
    if proof.get('journal_verified') is not True or not proof.get('source') or not proof.get('source_symbol'):
        return False
    try:
        executed = datetime.fromisoformat(proof['executed_at'].replace('Z','+00:00'))
        if executed.tzinfo is None:
            return False
        return since <= executed.timestamp() <= now + 5
    except (ValueError,TypeError,KeyError,AttributeError):
        return False


def handle(conn, worker, data):
    # This endpoint cannot wake a worker, change an authorization, or send an order.
    if (not isinstance(data,dict) or set(data)-{'worker_id','action','since','cursor'}
        or data.get('action')!='status' or data.get('worker_id')!=worker):
        raise ValueError('FLEET_FOLLOWUP_SCOPE_INVALID')
    now=time.time();since=data.get('since');cursor=data.get('cursor',0)
    if type(since) not in (int,float) or not math.isfinite(since) or not now-30*86400<=since<=now:
        raise ValueError('FLEET_FOLLOWUP_TIME_INVALID')
    if type(cursor) is not int or cursor<0:
        raise ValueError('FLEET_FOLLOWUP_CURSOR_INVALID')
    page={}
    def select(conn):
        targets,following=select_targets(conn,cursor)
        page.update(next_cursor=following,coverage_complete=following is None)
        return targets
    result=snapshot(conn,since,target_selection=select)
    for account in result['accounts']:
        for proof in account['copies']:
            proof['new_execution_verified']=new_execution(proof,since,result['at'])
    return {**result,**page,'since':since,'scope':'ELIGIBLE_ON_WITH_CREDENTIALS',
            'readonly':True,'page_size':PAGE_SIZE}
