import json
import time

from .demo_policy import SafetyError
from .financial_objective import evaluate
from .service import decoded

LIMITS = {
    'DRAWDOWN_LOSS_REACHED': ('drawdown_actif', 'drawdown_pct'),
    'DRAWDOWN_GAIN_REACHED': ('drawdown_gain_actif', 'drawdown_gain_pct'),
    'LOSS_LIMIT_REACHED': ('objectif_actif', 'objectif_perte_pct', 'objectif_periode'),
    'GAIN_TARGET_REACHED': ('objectif_actif', 'objectif_gain_pct', 'objectif_periode'),
}

ENABLED_FLAGS = ('objectif_actif', 'drawdown_actif', 'drawdown_gain_actif')
BALANCE_RULE = 'ACCOUNT_FLOATING_OVER_CURRENT_BALANCE_V1'
FINANCIAL_EVIDENCE_REQUIRED = {
    'DRAWDOWN_FINANCIAL_EVIDENCE_REQUIRED', 'OBJECTIVE_FINANCIAL_EVIDENCE_REQUIRED',
}


def changed_limit(previous, current, reason):
    fields = LIMITS.get(reason)
    if not fields or previous.get(fields[0]) is not True:
        return False
    return tuple(previous.get(key) for key in fields) != tuple(current.get(key) for key in fields)


def current_latch(conn, member):
    rows = conn.run('SELECT evidence FROM copy_real_objective_latches WHERE member_code=:m', m=member)
    return decoded(rows[0][0]) if rows else None


def can_recheck(latch, settings):
    """Keep the old period lock for an unchanged periodic rule."""
    reason = latch.get('reason')
    fields = LIMITS.get(reason)
    return (latch.get('rule') == BALANCE_RULE or
            bool(fields and settings.get(fields[0]) is not True) or
            changed_limit((latch.get('proof') or {}).get('settings') or {}, settings, reason))


def queue_resume(conn, member, version):
    conn.run("""UPDATE copy_real_objective_latches SET evidence=
        evidence || jsonb_build_object('settings_recheck_version',CAST(:v AS bigint),
                                      'resume_requested_version',CAST(:v AS bigint))
        WHERE member_code=:m""", m=member, v=version)


def _intent(conn, member, version, at):
    """An explicit OFF or an administrator veto survives every settings edit."""
    approvals = conn.run('SELECT version,decision FROM copy_admin_controls WHERE member_code=:m', m=member)
    if approvals and tuple(approvals[0]) != (version, 'APPROVED'):
        return False
    previous = conn.run("""SELECT response->>'desired' FROM copy_member_commands
        WHERE member_code=:m AND created_at<=:at ORDER BY created_at DESC LIMIT 1""", m=member, at=at)
    if not previous or previous[0][0]!='ACTIVE':
        return False
    return not conn.run("""SELECT 1 FROM copy_member_commands
        WHERE member_code=:m AND created_at>:at
          AND response->>'desired' IN ('PAUSED','STOPPED') LIMIT 1""", m=member, at=at)


def _candidate(conn, member, account, version, payload):
    rows = conn.run("""SELECT l.evidence,l.created_at,r.desired FROM copy_real_objective_latches l
        JOIN copy_real_controls r ON r.member_code=l.member_code
        WHERE l.member_code=:m AND r.account_id=:a AND r.version=:v
          AND r.desired IN ('ACTIVE','PAUSED')""", m=member, a=account, v=version)
    if not rows:
        return None
    raw, at, desired = rows[0]
    latch = decoded(raw)
    proof = latch.get('proof', {})
    identity = proof.get('observation', {}).get('body', {}).get('identity', {})
    original = identity.get('version')
    expected = {'member_code': member, 'account_id': account,
                'login': str(payload.get('login')), 'server': payload.get('server')}
    if (type(original) is not int or not 0<original<version
            or any(identity.get(key)!=value for key,value in expected.items())
            or not changed_limit(proof.get('settings', {}), payload['settings'], latch.get('reason'))):
        return None
    old = conn.run("""SELECT payload FROM copy_configurations WHERE member_code=:m
        AND account_id=:a AND version=:v AND created_at<=:at""",
        m=member, a=account, v=original, at=at)
    if not old or decoded(old[0][0]).get('master_assignment') != payload.get('master_assignment'):
        return None
    if desired=='PAUSED' and (latch.get('close_copies') is not True or not _intent(conn,member,version,at)):
        return None
    return latch, at, desired


def schedule(conn, member, account, version, payload):
    """Queue one signed MT5 recheck for a changed limit under the member lock."""
    candidate = _candidate(conn, member, account, version, payload)
    latch = candidate[0] if candidate else current_latch(conn, member)
    if latch is None:
        return False
    fields = LIMITS.get(latch.get('reason'))
    if fields and not any(payload['settings'].get(key) is True for key in ENABLED_FLAGS):
        # A disabled rule cannot hold the account. Only a proved automatic
        # financial pause may restore its prior ON intent in this save path.
        return _finish(conn, member, account, version, candidate[2] if candidate else None)
    if not candidate and type(latch.get('resume_requested_version')) is int:
        prior_version = latch['resume_requested_version']
        if prior_version < version and conn.run("""SELECT 1 FROM copy_real_controls r
            JOIN copy_configurations old ON old.member_code=r.member_code AND old.account_id=r.account_id
              AND old.version=:old
            JOIN copy_configurations current ON current.member_code=r.member_code
              AND current.account_id=r.account_id AND current.version=r.version
            WHERE r.member_code=:m AND r.account_id=:a AND r.version=:v AND r.desired='ACTIVE'
              AND old.payload->'master_assignment'=current.payload->'master_assignment'
              AND old.payload->>'login'=current.payload->>'login'
              AND old.payload->>'server'=current.payload->>'server'""",m=member,a=account,v=version,old=prior_version):
            queue_resume(conn,member,version)
            return True
    if not candidate:
        return False
    if latch.get('settings_recheck_version')==version or latch.get('settings_checked_version')==version:
        return False
    conn.run("""UPDATE copy_real_objective_latches SET
        evidence=jsonb_set(evidence,'{settings_recheck_version}',to_jsonb(CAST(:v AS bigint)))
        WHERE member_code=:m""", m=member, v=version)
    # Broker balances and history can be read again across settings versions
    # for the same account and master. The observation itself stays attached
    # to its old version and cannot authorize an execution on the new one.
    rows = conn.run("""SELECT o.version,o.payload FROM copy_real_observations o
        JOIN copy_configurations q ON q.member_code=o.member_code AND q.account_id=o.account_id
          AND q.version=o.version AND q.payload->'master_assignment'=CAST(:master AS JSONB)
        WHERE o.member_code=:m AND o.account_id=:a AND o.version<=:v""",
        m=member,a=account,v=version,master=json.dumps(payload['master_assignment']))
    if rows:
        observed_version, raw = rows[0]
        observation = decoded(raw)
        now = time.time()
        if _matches_observation(observation,member,account,observed_version,payload,now):
            _evaluate(conn,member,account,version,payload,observation,candidate[2],now)
    return True


def apply(conn, member, account, version, observation, now):
    """Use the same verified financial sample as the existing admission path."""
    rows = conn.run("""SELECT q.payload,l.evidence,r.desired FROM copy_configurations q
        JOIN copy_real_objective_latches l ON l.member_code=q.member_code
        JOIN copy_real_controls r ON r.member_code=q.member_code AND r.account_id=q.account_id AND r.version=q.version
        WHERE q.member_code=:m AND q.account_id=:a AND q.version=:v
          AND l.evidence->>'settings_recheck_version'=CAST(:v AS text)""", m=member,a=account,v=version)
    if not rows:
        return False
    raw_payload,raw_latch,desired = rows[0]
    payload = decoded(raw_payload)
    if not _matches_observation(observation,member,account,version,payload,now):
        return False
    if decoded(raw_latch).get('resume_requested_version') == version:
        if desired != 'ACTIVE':
            return False
    else:
        candidate = _candidate(conn, member, account, version, payload)
        if not candidate:
            conn.run("""UPDATE copy_real_objective_latches SET evidence=evidence-'settings_recheck_version'
                WHERE member_code=:m""",m=member)
            return False
    return _evaluate(conn,member,account,version,payload,observation,desired,now)


def _matches_observation(observation, member, account, version, payload, now):
    if not isinstance(observation,dict):
        return False
    identity = observation.get('identity', {})
    observed_at,expires_at=observation.get('observed_at'),observation.get('expires_at')
    if not isinstance(identity,dict) or type(observed_at) not in (int,float) or type(expires_at) not in (int,float):
        return False
    return ((identity.get('member_code'),identity.get('account_id'),identity.get('version'),
             identity.get('login'),identity.get('server'))==
            (member,account,version,str(payload.get('login')),payload.get('server'))
            and observation.get('trade_allowed') is True and observation.get('financial_consistent') is True
            and observed_at<=now<expires_at)


def _evaluate(conn, member, account, version, payload, observation, desired, now):
    try:
        decision = evaluate(payload['settings'], observation, now)
    except (SafetyError, ValueError, TypeError, KeyError):
        return False
    if decision['blocked']:
        conn.run("""UPDATE copy_real_objective_latches SET evidence=
            (evidence-'settings_recheck_version'-'resume_requested_version') ||
            jsonb_build_object('settings_checked_version',CAST(:v AS bigint),'settings_checked_reason',CAST(:r AS text))
            WHERE member_code=:m""",m=member,v=version,r=decision.get('reason'))
        return False
    return _finish(conn,member,account,version,desired)


def _finish(conn, member, account, version, desired):
    if desired=='PAUSED':
        updated = conn.run("""UPDATE copy_real_controls SET desired='ACTIVE',revision=revision+1,
            confirmed='REQUEST_RECEIVED',confirmed_at=NULL,
            activation_started_at=CASE WHEN activation_confirmed_at IS NULL THEN clock_timestamp()
                                       ELSE activation_started_at END
            WHERE member_code=:m AND account_id=:a AND version=:v AND desired='PAUSED'
            RETURNING member_code""",m=member,a=account,v=version)
        if not updated:
            return False
    conn.run('DELETE FROM copy_real_objective_latches WHERE member_code=:m',m=member)
    conn.run("""INSERT INTO copy_admin_events(action,target,actor)
        VALUES('FINANCIAL_PROTECTION_REEVALUATED',:m,'policy:FINANCIAL_PROTECTION_SETTINGS')""",m=member)
    return True

