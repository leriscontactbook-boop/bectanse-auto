"""Persistent server preparation. Read-only checks; no execution/provisioning adapter.

The deployed MT5 copier is demo-only. This module must report that limitation,
never turn a journal login or an administrator assignment into real execution.
"""
import time
import secrets
import os
import re
from .service import decoded
from .settings import validate
from .access import trading_access_state

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS copy_preparation_jobs (
      member_code TEXT PRIMARY KEY REFERENCES members(code) ON DELETE CASCADE,
      version BIGINT NOT NULL,account_id BIGINT NOT NULL REFERENCES trading_accounts(id),
      state TEXT NOT NULL CHECK(state IN ('PREPARING','BLOCKED','UNASSIGNED','ERROR')),
      reason TEXT NOT NULL DEFAULT '',attempts INTEGER NOT NULL DEFAULT 0,
      due_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),lease_token TEXT,lease_until TIMESTAMPTZ,
      checked_at TIMESTAMPTZ,updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    "ALTER TABLE copy_preparation_jobs ADD COLUMN IF NOT EXISTS lease_started_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS copy_preparation_due_idx ON copy_preparation_jobs(due_at) WHERE state<>'UNASSIGNED'",
)
LABELS = {
    'ACCOUNT_DISCONNECTED':'Compte déconnecté à votre demande. Aucune nouvelle copie autorisée.',
    'REAL_EXECUTOR_UNAVAILABLE':'Le moteur installé ne prend pas encore en charge la copie réelle.',
    'ACCOUNT_NOT_VERIFIED_REAL':'Le terminal n’a pas confirmé que ce compte MT5 est réel.',
    'MEMBERSHIP_INACTIVE':'L’accès à l’Académie est inactif.',
    'ACCOUNT_IDENTITY_CHANGED':'Le compte MT5 ne correspond plus au rattachement.',
    'MASTER_CHANGED':'Le compte maître a changé : rattachement à vérifier.',
    'METADATA_STALE':'La connexion MT5 n’a pas été confirmée récemment.',
    'ACCOUNT_READ_ONLY':'Le compte ne dispose pas des autorisations de trading nécessaires.',
    'INVALID_SETTINGS':'Les paramètres de lots ou de risque sont invalides.',
    'CHECK_UNAVAILABLE':'La vérification serveur est momentanément indisponible.',
    'CONFIGURATION_CHANGED':'Les paramètres ont changé : nouvelle vérification nécessaire.',
    'REAL_ACCOUNT_REQUIRED':'Le compte suiveur doit être un compte MT5 réel.',
    'DEMO_FLEET_REQUIRED':'Ce compte doit être pris en charge par le moteur DEMO autorisé.',
    'CREDENTIAL_UNAVAILABLE':'Les identifiants de connexion sont indisponibles.',
    'TERMINAL_AUTH_FAILED':'La connexion au courtier a été refusée : identifiants à vérifier.',
    'TERMINAL_CONNECTION_FAILED':'Le terminal n’a pas pu établir la connexion au courtier.',
    'TERMINAL_DISCONNECTED':'Le terminal MT5 est déconnecté.',
    'TERMINAL_IDENTITY_CHANGED':'Le terminal connecté ne correspond pas au compte préparé.',
    'HEDGING_REQUIRED':'Le compte doit utiliser le mode hedging pris en charge par le moteur.',
    'FIFO_UNSUPPORTED':'Les contraintes FIFO de ce compte ne sont pas prises en charge.',
    'COLLECTION_FAILED':'Les données du courtier n’ont pas pu être vérifiées.',
}


def enqueue(conn, code, version, account, assigned):
    # Carry only existing decisions across unchanged account/master identities.
    from .version_continuity import synchronize
    synchronize(conn, code)
    if assigned:
        from .protection_recheck import schedule
        rows=conn.run('SELECT payload FROM copy_configurations WHERE member_code=:m AND account_id=:a AND version=:v',
                      m=code,a=account,v=version)
        if rows:
            schedule(conn,code,account,version,decoded(rows[0][0]))
    # Called inside the assignment transaction: no gap between assignment and job.
    conn.run("""INSERT INTO copy_preparation_jobs(member_code,version,account_id,state)
      VALUES(:code,:version,:account,:state) ON CONFLICT(member_code) DO UPDATE SET
      version=EXCLUDED.version,account_id=EXCLUDED.account_id,state=EXCLUDED.state,
      reason='',attempts=0,due_at=NOW(),lease_token=NULL,lease_until=NULL,checked_at=NULL,updated_at=NOW()
      WHERE copy_preparation_jobs.version<EXCLUDED.version
         OR (copy_preparation_jobs.version=EXCLUDED.version
             AND copy_preparation_jobs.state IN ('PREPARING','BLOCKED','ERROR')
             AND (copy_preparation_jobs.lease_until IS NULL
                  OR copy_preparation_jobs.lease_until<NOW()))""",
      code=code,version=version,account=account,state='PREPARING' if assigned else 'UNASSIGNED')


def status(conn, code):
    rows=conn.run('SELECT version,state,reason,checked_at,updated_at,attempts FROM copy_preparation_jobs WHERE member_code=:code',code=code)
    if not rows:return None
    version,state,reason,checked,updated,attempts=rows[0]
    return dict(version=version,state=state,reason=reason,message=LABELS.get(reason,''),
                checked_at=checked.isoformat() if checked else None,updated_at=updated.isoformat(),
                attempts=attempts,execution_enabled=False)


def claim(conn, member_code=None, *, role='preparation', observation_modes=None, activation_queue=False):
    from .executor_maintenance import admitting, transaction
    from .preparation_protocol import supported_observation_modes
    modes=supported_observation_modes(observation_modes)

    with transaction(conn):
        if not admitting(conn, hold_until_commit=True):
            return None
        return _claim(conn, member_code, role, observation_modes=modes, activation_queue=activation_queue)


def _claim(conn, member_code, role, *, observation_modes=(2,), activation_queue=False):
    # Preparation and execution share one durable queue, but only the executor
    # may consume a verified preparation handoff.  The role is a transport
    # property, never a member setting: it prevents a second worker from
    # reopening the terminal between observation and executor attachment.
    if role not in {'preparation','executor'}:
        raise ValueError('INVALID_CLAIM_ROLE')
    token=secrets.token_hex(24)
    executor = role == 'executor'
    from .access import AUTO_MEMBER_PREFILTER
    # Serialize only first connections. Acquire before the claim statement
    # so a concurrent commit is visible in the READ COMMITTED snapshot.
    admit_new=not activation_queue or conn.run(
        "SELECT pg_try_advisory_xact_lock(hashtext('copy.preparation.cold_start'))")[0][0]
    rows=conn.run("""WITH candidate AS (
      SELECT j.member_code,COALESCE(j.lease_until>statement_timestamp(),FALSE) AS transferring
      FROM copy_preparation_jobs j
        WHERE (CAST(:member AS TEXT) IS NULL OR j.member_code=:member)
          AND j.state<>'UNASSIGNED'
          AND NOT EXISTS(SELECT 1 FROM copy_vps_removals d WHERE d.account_id=j.account_id
                AND d.state IN ('WAIT_VPS','REMOVED'))
          AND (NOT :activation_queue OR EXISTS (
            SELECT 1 FROM trading_accounts a JOIN members m ON m.code=a.user_id
            WHERE a.id=j.account_id AND a.user_id=j.member_code
              AND a.platform='MT5' AND a.provider='MT5'
              AND EXISTS (SELECT 1 FROM trading_credentials t WHERE t.trading_account_id=a.id)
              AND """ + AUTO_MEMBER_PREFILTER + """
          ))
          -- Gate new VPS connections, never a handoff or the recovery of
          -- an existing binding. capacity counts unreserved parked slots,
          -- not total clients. The polling worker is itself an available slot.
          AND (NOT :activation_queue OR j.lease_token LIKE 'executor-handoff:%'
              OR EXISTS(SELECT 1 FROM copy_real_sessions s WHERE s.member_code=j.member_code AND s.account_id=j.account_id)
              OR EXISTS(SELECT 1 FROM copy_real_operations o WHERE o.member_code=j.member_code
                      AND o.account_id=j.account_id AND o.state IN ('CONFIRMED','RESERVED','UNKNOWN'))
              OR EXISTS(SELECT 1 FROM copy_guardian_samples g WHERE :admit_new AND g.singleton
                 AND extract(epoch from clock_timestamp())-g.at BETWEEN 0 AND 270
                 AND (g.payload->>'cpu')::numeric >= 0 AND (g.payload->>'cpu')::numeric < 95
                 AND (g.payload->>'free_mb')::int >= 2048
                 AND ((g.payload->>'capacity')::int > 0 OR (g.payload->>'idle')::int > 0)
                 -- A newer sample does not end an outstanding cold start.
                 AND NOT EXISTS (SELECT 1 FROM copy_preparation_jobs starting
                     WHERE starting.lease_until>clock_timestamp()
                       AND starting.member_code<>j.member_code
                       AND NOT EXISTS (SELECT 1 FROM copy_real_sessions attached WHERE attached.member_code=starting.member_code AND attached.account_id=starting.account_id AND attached.version=starting.version AND attached.expires_at>clock_timestamp()))))
          -- A hard MT5 authentication rejection must not cause an endless
          -- password retry. A new credential or explicit enqueue can resume.
          AND ((j.reason='TERMINAL_AUTH_FAILED' AND EXISTS (
              SELECT 1 FROM trading_credentials t
              WHERE t.trading_account_id=j.account_id
                AND t.updated_at>COALESCE(j.lease_started_at,j.checked_at,j.updated_at)))
            OR (j.reason<>'TERMINAL_AUTH_FAILED' AND j.due_at<=NOW()) OR (
            :activation_queue AND j.reason='MASTER_CHANGED' AND EXISTS (
              SELECT 1 FROM copy_real_controls requested
              JOIN copy_admin_controls approved ON approved.member_code=requested.member_code AND approved.version=requested.version
              JOIN copy_configurations configured ON configured.member_code=requested.member_code AND configured.version=requested.version
              JOIN copy_admin_master chosen ON chosen.id=1
              WHERE requested.member_code=j.member_code AND requested.account_id=j.account_id AND requested.version=j.version
                AND requested.desired='ACTIVE' AND approved.decision='APPROVED'
                AND configured.payload->'master_assignment' IS NOT NULL
                AND configured.payload->'master_assignment'<>'null'::jsonb
                AND configured.payload->'master_assignment'<>jsonb_build_object('login',chosen.login,'server',chosen.server,'environment',chosen.environment))))
          AND (NOT :activation_queue OR (
              (SELECT e.action FROM copy_admin_events e WHERE e.target=concat(j.account_id,'/',j.version)
                 AND e.action IN ('MT5_CONNECT','MT5_DISCONNECT') ORDER BY e.id DESC LIMIT 1)='MT5_CONNECT'
              AND EXISTS(SELECT 1 FROM copy_admin_controls k WHERE k.member_code=j.member_code
                 AND k.version=j.version AND k.decision='APPROVED')
              AND NOT EXISTS(SELECT 1 FROM copy_real_controls u WHERE u.member_code=j.member_code
                 AND (u.desired='ACTIVE' OR u.account_id<>j.account_id OR u.version<>j.version))
              AND NOT EXISTS(SELECT 1 FROM copy_real_objective_latches l WHERE l.member_code=j.member_code)
              AND EXISTS(SELECT 1 FROM copy_guardian_samples g WHERE g.singleton
                 AND extract(epoch from now())-g.at BETWEEN 0 AND 270
                 AND (g.payload->>'cpu')::numeric < 95
                 AND ((g.payload->>'capacity')::int > 0 OR (g.payload->>'idle')::int > 0))
            ) OR EXISTS (
              SELECT 1 FROM copy_real_controls r
              LEFT JOIN copy_admin_controls d ON d.member_code=r.member_code AND d.version=r.version
              WHERE r.member_code=j.member_code AND r.account_id=j.account_id AND r.version=j.version
                AND ((r.desired='ACTIVE' AND COALESCE(d.decision,'APPROVED')='APPROVED')
                     OR (r.desired='PAUSED' AND COALESCE(d.decision,'APPROVED')='APPROVED' AND EXISTS (
                         SELECT 1 FROM copy_real_objective_latches l WHERE l.member_code=r.member_code
                           AND l.evidence->>'settings_recheck_version'=CAST(r.version AS text)))
                     OR (r.desired<>'ACTIVE' AND j.reason<>'EXECUTOR_IDLE' AND EXISTS (
                         SELECT 1 FROM copy_real_operations o
                         WHERE o.member_code=r.member_code AND o.account_id=r.account_id
                           AND o.state IN ('CONFIRMED','RESERVED','UNKNOWN')))))
          )
          AND (:observe_demo OR NOT EXISTS (SELECT 1 FROM trading_accounts a
              WHERE a.id=j.account_id AND UPPER(a.account_type) IN ('0','DEMO')))
          AND NOT (j.reason='REAL_ACCOUNT_REQUIRED' AND EXISTS (
              SELECT 1 FROM trading_accounts a WHERE a.id=j.account_id
              AND UPPER(a.account_type) IN ('0','1','DEMO','CONTEST')
              AND NOT (:observe_demo AND UPPER(a.account_type) IN ('0','DEMO'))))
          AND (j.lease_until IS NULL OR j.lease_until<=statement_timestamp()
               OR (:executor AND j.lease_token LIKE 'executor-handoff:%'))
          AND NOT EXISTS (SELECT 1 FROM copy_real_sessions s WHERE s.member_code=j.member_code
                          AND s.account_id=j.account_id AND s.version=j.version AND s.expires_at>NOW())
        ORDER BY transferring DESC,
          CASE WHEN :activation_queue THEN NOT EXISTS(
              SELECT 1 FROM copy_real_controls r WHERE r.member_code=j.member_code
                AND r.desired<>'ACTIVE' AND j.reason<>'EXECUTOR_IDLE')
              ELSE FALSE END,
          -- Preserve the original priority of session and trade recovery.
          -- A timed out first connection must yield its turn, without changing
          -- eligibility, retry deadlines, or active preparation leases.
          CASE WHEN :activation_queue AND j.lease_until<=statement_timestamp()
                 AND NOT EXISTS(SELECT 1 FROM copy_real_sessions s WHERE s.member_code=j.member_code AND s.account_id=j.account_id)
                 AND NOT EXISTS(SELECT 1 FROM copy_real_operations o WHERE o.member_code=j.member_code
                      AND o.account_id=j.account_id AND o.state IN ('CONFIRMED','RESERVED','UNKNOWN'))
               THEN GREATEST(j.due_at,j.lease_until) ELSE j.due_at END,j.member_code
        FOR UPDATE OF j SKIP LOCKED LIMIT 1
      )
      UPDATE copy_preparation_jobs j SET lease_token=:token,
        lease_started_at=CASE WHEN candidate.transferring THEN j.lease_started_at
                             ELSE statement_timestamp() END,
        lease_until=CASE WHEN candidate.transferring THEN j.lease_until
                    ELSE statement_timestamp()+INTERVAL '120 seconds' END,
        attempts=j.attempts+CASE WHEN candidate.transferring THEN 0 ELSE 1 END
      FROM candidate WHERE j.member_code=candidate.member_code
      RETURNING j.member_code,j.version,j.account_id""",token=token,member=member_code,executor=executor,admit_new=admit_new,observe_demo=0 in observation_modes,activation_queue=activation_queue)
    return dict(zip(('code','version','account'),rows[0]),token=token,role=role) if rows else None


def inspect(conn, job):
    from .master_assignment import selection_allows
    rows=conn.run("""SELECT c.version,c.payload,to_jsonb(m),
      jsonb_build_object('login',a.login,'server',a.server,'account_type',to_jsonb(a)->'account_type',
      'access_mode',to_jsonb(a)->'access_mode','status',to_jsonb(a)->'status',
      'last_successful_sync_at',to_jsonb(a)->'last_successful_sync_at',
      'recent',CAST(to_jsonb(a)->>'last_successful_sync_at' AS TIMESTAMPTZ) BETWEEN NOW()-INTERVAL '30 seconds' AND NOW())
      FROM copy_configurations c JOIN members m ON m.code=c.member_code
      JOIN trading_accounts a ON a.id=c.account_id AND a.user_id=c.member_code
      WHERE c.member_code=:code AND c.account_id=:account
      ORDER BY c.version DESC LIMIT 1""",code=job['code'],account=job['account'])
    if not rows or rows[0][0]!=job['version']:return 'CONFIGURATION_CHANGED'
    _,payload,member,account=rows[0];payload=decoded(payload);account=decoded(account)
    if not trading_access_state(decoded(member))[0]:return 'MEMBERSHIP_INACTIVE'
    if (payload.get('login'),payload.get('server'))!=(account.get('login'),account.get('server')):return 'ACCOUNT_IDENTITY_CHANGED'
    if not selection_allows(conn,payload):return 'MASTER_CHANGED'
    try:validate(payload['settings'])
    except (ValueError,KeyError,TypeError):return 'INVALID_SETTINGS'
    # MT5 ACCOUNT_TRADE_MODE_REAL=2, or explicit REAL from an established collector.
    if str(account.get('account_type')).upper() not in ('2','REAL'):return 'ACCOUNT_NOT_VERIFIED_REAL'
    if account.get('access_mode')!='TRADING_ALLOWED':return 'ACCOUNT_READ_ONLY'
    if account.get('recent') is not True or account.get('status')!='SYNCED':return 'METADATA_STALE'
    # No real-capable execution adapter exists. There is deliberately no flag to
    # bypass this result, and no call to initialize, login, order_check or order_send.
    return 'REAL_EXECUTOR_UNAVAILABLE'


def preparation_binding(job):
    """Validate only the fields used to prove ownership of a specific lease."""
    if not isinstance(job, dict):
        raise ValueError('PREPARATION_LEASE_REQUIRED')
    code, account = job.get('code'), job.get('account')
    version, token = job.get('version'), job.get('token')
    if (not isinstance(code, str) or not 1 <= len(code) <= 100
            or type(account) is not int or account < 1
            or type(version) is not int or version < 1
            or not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{48}', token)):
        raise ValueError('PREPARATION_LEASE_REQUIRED')
    return dict(code=code, account=account, version=version, token=token)


def preparation_is_current(conn, binding):
    """Acknowledge a live lease without refreshing its absolute expiration."""
    return bool(conn.run("""SELECT 1 FROM copy_preparation_jobs WHERE member_code=:code
      AND account_id=:account AND version=:version AND lease_token=:token
      AND lease_until>NOW()""", **binding))



def renew_preparation_lease(conn, binding):
    """Keep the same read-only preparation owner, bounded to ten minutes.

    No expired lease, handoff token, changed configuration, or historical lease
    lacking a start time can be revived. This does not confirm activation or
    grant execution: observation, qualification and execution gates still apply.
    """
    return bool(conn.run("""UPDATE copy_preparation_jobs
      SET lease_until=LEAST(lease_started_at + INTERVAL '10 minutes',
                            statement_timestamp() + INTERVAL '120 seconds')
      WHERE member_code=:code AND account_id=:account AND version=:version
        AND lease_token=:token AND lease_until>statement_timestamp()
        AND lease_started_at<=statement_timestamp()
        AND lease_started_at + INTERVAL '10 minutes'>statement_timestamp()
      RETURNING member_code""", **binding))


def _quiet_disconnect(conn,job):
    # This can delay another offline check. It cannot change a session, grant
    # a release, clear a link or provide evidence of a position closure.
    args={k:job[k] for k in ('code','account','version')}
    if not conn.run("""SELECT 1 FROM copy_real_controls r
       JOIN copy_real_observations obs USING(member_code,account_id,version)
       WHERE r.member_code=:code AND r.account_id=:account AND r.version=:version
       AND r.desired='STOPPED' AND obs.payload->>'source'='MT5_TERMINAL'
       AND obs.payload->'positions'='[]'::jsonb AND obs.payload->'pending_orders'='[]'::jsonb
       AND (SELECT action FROM copy_admin_events WHERE target=concat(r.account_id,'/',r.version)
            AND action IN ('MT5_CONNECT','MT5_DISCONNECT') ORDER BY id DESC LIMIT 1)='MT5_DISCONNECT'
       AND NOT EXISTS (SELECT 1 FROM copy_real_operations op WHERE op.account_id=r.account_id
           AND (op.state IN ('UNKNOWN','RESERVED') OR op.updated_at>=obs.received_at))
       AND NOT EXISTS (SELECT 1 FROM copy_real_sessions s WHERE s.account_id=r.account_id
           AND s.expires_at>now())
       AND to_regclass('trading_deals') IS NOT NULL""",**args):return False
    rows=conn.run("""SELECT op.request->>'kind',op.evidence#>>'{intent,broker_result,order}'
       FROM copy_real_operations op WHERE op.account_id=:account AND op.state='CONFIRMED'""",account=job['account'])
    if any(kind not in ('OPEN','MODIFY','CLOSE') for kind,_ in rows):return False
    orders=[ticket for kind,ticket in rows if kind=='OPEN']
    if not orders or any(not t or not t.isdigit() or not 0<int(t)<2**63 for t in orders):return False
    deals=conn.run("""WITH bound AS (
        SELECT DISTINCT mt5_order_ticket,mt5_position_id FROM trading_deals
        WHERE trading_account_id=:account AND mt5_order_ticket=ANY(CAST(:orders AS bigint[]))
        AND entry_type='IN' AND mt5_position_id>0)
        SELECT b.mt5_order_ticket,b.mt5_position_id, bool_and(d.entry_type IS NOT NULL AND d.entry_type IN ('IN','OUT') AND d.volume IS NOT NULL AND d.volume>0) AND SUM(CASE WHEN d.entry_type='IN' THEN d.volume ELSE -d.volume END)=0 AS flat FROM bound b JOIN trading_deals d
          ON d.trading_account_id=:account AND d.mt5_position_id=b.mt5_position_id
        GROUP BY 1,2""",
        account=job['account'],orders=list(map(int,orders)))
    return all(r[2] is True for r in deals) and len(deals)==len(orders) and len({r[1] for r in deals})==len(orders) and {str(r[0]) for r in deals}==set(orders)


def complete(conn, job, reason):
    quiet=reason in ('TERMINAL_STOP_UNCONFIRMED','CHECK_UNAVAILABLE','NATIVE_READER_START_UNCONFIRMED') and _quiet_disconnect(conn,job)
    state='ERROR' if reason=='CHECK_UNAVAILABLE' else 'BLOCKED'
    credentials_changed='FALSE'
    if reason=='TERMINAL_AUTH_FAILED' and conn.run("SELECT to_regclass('trading_credentials')")[0][0]:
        credentials_changed="""EXISTS(SELECT 1 FROM trading_credentials credentials
          WHERE credentials.trading_account_id=copy_preparation_jobs.account_id
            AND credentials.updated_at>copy_preparation_jobs.lease_started_at)"""
    return bool(conn.run(f"""UPDATE copy_preparation_jobs SET state=:state,reason=:reason,
      lease_token=NULL,lease_until=NULL,checked_at=NOW(),updated_at=NOW(),
      due_at=NOW()+CASE WHEN {credentials_changed}
          THEN INTERVAL '0 seconds'
          WHEN :quiet AND EXISTS (SELECT 1 FROM copy_real_controls rc
            WHERE rc.member_code=:code AND rc.account_id=:account AND rc.version=:version AND rc.desired='STOPPED')
            AND NOT EXISTS (SELECT 1 FROM copy_real_operations op WHERE op.account_id=:account
                            AND (op.state IN ('UNKNOWN','RESERVED') OR op.updated_at>=copy_preparation_jobs.lease_started_at))
          THEN INTERVAL '30 minutes'
          WHEN :reason IN ('NATIVE_READER_START_UNCONFIRMED','TERMINAL_STOP_UNCONFIRMED','ACCOUNT_IDENTITY_CHANGED')
            AND attempts>=3
            AND NOT EXISTS (SELECT 1 FROM copy_real_sessions s WHERE s.account_id=:account)
            AND NOT EXISTS (SELECT 1 FROM copy_real_operations op WHERE op.account_id=:account)
            AND NOT EXISTS (SELECT 1 FROM copy_real_observations obs WHERE obs.account_id=:account)
          THEN LEAST(attempts,10)*INTERVAL '1 minute'
          WHEN :reason IN ('TERMINAL_AUTH_FAILED','MASTER_CHANGED','MEMBERSHIP_INACTIVE')
          THEN INTERVAL '15 minutes' ELSE INTERVAL '60 seconds' END
      WHERE member_code=:code AND account_id=:account AND version=:version
        AND lease_token=:token AND lease_until>NOW()
      RETURNING member_code""",quiet=quiet,state=state,reason=reason,code=job['code'],account=job['account'],
      version=job['version'],token=job['token']))


def run_once(get_conn):
    # A registered Windows node owns the same persistent queue when configured.
    # Local checks must not consume its leases before it can connect the terminal.
    if os.environ.get('COPY_REAL_PREPARATION_NODE') and len(os.environ.get('COPY_REAL_PREPARATION_SECRET','')) >= 32:
        return False
    conn=get_conn()
    try:
        job=claim(conn)
        if not job:return False
        try:reason=inspect(conn,job)
        except Exception:reason='CHECK_UNAVAILABLE'
        complete(conn,job,reason)
        return True
    finally:conn.close()


def main():
    # Explicit separate process; no implicit background thread in web requests.
    from trading_journal.migrate import connection_from_environment
    import argparse
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--watch',action='store_true')
    args=parser.parse_args()
    while True:
        try:worked=run_once(connection_from_environment)
        except Exception:
            worked=False
            print('Préparation : service indisponible, reprise au prochain cycle.',flush=True)
        if not args.watch:return
        time.sleep(1 if worked else 5)


if __name__=='__main__':main()
