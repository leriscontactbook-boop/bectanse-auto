"""Coordinate claims during a controlled restart of one Journal worker pool."""

from contextlib import contextmanager
from uuid import uuid4


LOCK_KEY = "hashtextextended('bectanse:journal:claim:' || CAST(:pool AS TEXT), 0)"


class AdmissionControlError(RuntimeError):
    pass


@contextmanager
def transaction(connect):
    conn = connect()
    try:
        conn.run('BEGIN')
        try:
            yield conn
        except BaseException:
            conn.run('ROLLBACK')
            raise
        else:
            conn.run('COMMIT')
    finally:
        conn.close()


@contextmanager
def admit_claim(connect, pool, signed_at):
    # Hold this lock until enqueue and the lease transaction have completed.
    # A request cannot wait on a maintenance lock and start after it releases.
    with transaction(connect) as conn:
        available = conn.run(f'SELECT pg_try_advisory_xact_lock_shared({LOCK_KEY})', pool=pool)[0][0]
        if not available:
            yield False
            return
        rows = conn.run('SELECT pause_id, signed_after FROM trading_claim_admission WHERE pool_id=:pool', pool=pool)
        pause_id, signed_after = rows[0] if rows else (None, 0)
        yield pause_id is None and signed_at > signed_after


def exclusive(conn, pool):
    available = conn.run(f'SELECT pg_try_advisory_xact_lock({LOCK_KEY})', pool=pool)[0][0]
    if not available:
        raise AdmissionControlError('JOURNAL_CLAIMS_IN_FLIGHT')


def pause(connect, pool):
    """Stop new claims, leaving existing work to complete under its current lease."""
    with transaction(connect) as conn:
        exclusive(conn, pool)
        if not conn.run('SELECT 1 FROM trading_workers WHERE instance_id=:pool LIMIT 1', pool=pool):
            raise AdmissionControlError('JOURNAL_POOL_UNKNOWN')
        pause_id = uuid4().hex
        result = conn.run('''INSERT INTO trading_claim_admission(pool_id,pause_id,paused_at)
            VALUES(:pool,:id,clock_timestamp()) ON CONFLICT(pool_id) DO UPDATE
            SET pause_id=EXCLUDED.pause_id, paused_at=EXCLUDED.paused_at
            WHERE trading_claim_admission.pause_id IS NULL RETURNING pause_id''', pool=pool, id=pause_id)
        if not result:
            raise AdmissionControlError('JOURNAL_POOL_ALREADY_PAUSED')
        return pause_id


def drained(conn, pool):
    return conn.run('''SELECT NOT EXISTS (SELECT 1 FROM trading_sync_jobs
            WHERE instance_id=:pool AND status IN ('LEASED','RUNNING'))
        AND NOT EXISTS (SELECT 1 FROM trading_sync_runs r JOIN trading_sync_jobs j ON j.id=r.sync_job_id
            WHERE r.status='RUNNING' AND (j.instance_id=:pool OR EXISTS (
                SELECT 1 FROM trading_workers w WHERE w.instance_id=:pool AND w.worker_id=r.worker_id)))
        AND NOT EXISTS (SELECT 1 FROM trading_workers WHERE instance_id=:pool AND current_job_id<>'')''',
        pool=pool)[0][0]


def resume(connect, pool, pause_id, last_old_signed_second):
    """Resume after native idle and stop have been proved on the bounded Windows clock."""
    if type(last_old_signed_second) is not int or last_old_signed_second <= 0:
        raise AdmissionControlError('JOURNAL_OLD_GENERATION_CUTOFF_REQUIRED')
    with transaction(connect) as conn:
        exclusive(conn, pool)
        if not drained(conn, pool):
            raise AdmissionControlError('JOURNAL_LEASES_REMAIN')
        result = conn.run('''UPDATE trading_claim_admission
            SET pause_id=NULL, paused_at=NULL, signed_after=:cutoff
            WHERE pool_id=:pool AND pause_id=:id AND :cutoff > signed_after
            AND :cutoff >= FLOOR(EXTRACT(EPOCH FROM paused_at))
            AND :cutoff <= FLOOR(EXTRACT(EPOCH FROM clock_timestamp())) + 90 RETURNING pool_id''',
            pool=pool, id=pause_id, cutoff=last_old_signed_second)
        if not result:
            raise AdmissionControlError('JOURNAL_PAUSE_CHANGED_OR_CUTOFF_INVALID')
