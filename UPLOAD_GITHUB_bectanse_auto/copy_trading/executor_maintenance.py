"""Close real-copy admission on PostgreSQL while the Windows pool drains."""
import argparse
import json
from contextlib import contextmanager


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS copy_executor_maintenance (
        singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
        generation BIGINT NOT NULL DEFAULT 0 CHECK (generation >= 0),
        closed_at TIMESTAMPTZ
    )""",
    "INSERT INTO copy_executor_maintenance(singleton) VALUES(TRUE) ON CONFLICT DO NOTHING",
)

REASON = 'EXECUTOR_MAINTENANCE'


@contextmanager
def transaction(conn):
    conn.run('BEGIN')
    try:
        yield
        conn.run('COMMIT')
    except BaseException:
        conn.run('ROLLBACK')
        raise


def admitting(conn, *, hold_until_commit=False):
    # Claims and reservations take a shared lock before issuing authority.
    # The exclusive change waits for them and makes late arrivals see the fence.
    query = 'SELECT closed_at IS NULL FROM copy_executor_maintenance WHERE singleton'
    if hold_until_commit:
        query += ' FOR SHARE'
    return conn.run(query) == [[True]]


def status(conn):
    result = conn.run("""SELECT m.generation, m.closed_at,
        (SELECT COUNT(*) FROM copy_real_releases WHERE expires_at > statement_timestamp()),
        (SELECT COUNT(*) FROM copy_preparation_jobs WHERE lease_until > statement_timestamp()),
        (SELECT COUNT(*) FROM copy_real_sessions WHERE expires_at > statement_timestamp()),
        (SELECT COUNT(*) FROM copy_real_operations WHERE state IN ('RESERVED', 'UNKNOWN'))
        FROM copy_executor_maintenance m WHERE singleton""")
    if len(result) != 1:
        raise ValueError('EXECUTOR_MAINTENANCE_STATE_REQUIRED')
    generation, closed_at, releases, preparation, sessions, unresolved = result[0]
    return dict(generation=generation, admission_closed=closed_at is not None,
                closed_at=closed_at.isoformat() if closed_at else None,
                active_releases=releases, active_preparations=preparation,
                active_sessions=sessions, unresolved_operations=unresolved,
                database_drained=closed_at is not None and not (releases or preparation or unresolved))


def set_admission(conn, *, closed, expected_generation):
    with transaction(conn):
        rows = conn.run('SELECT generation, closed_at FROM copy_executor_maintenance WHERE singleton FOR UPDATE')
        if len(rows) != 1 or rows[0][0] != expected_generation:
            raise ValueError('EXECUTOR_MAINTENANCE_GENERATION_CHANGED')
        if closed == (rows[0][1] is not None):
            return status(conn)
        if closed and conn.run('SELECT 1 FROM copy_real_releases WHERE expires_at > statement_timestamp() LIMIT 1'):
            raise ValueError('EXECUTOR_MAINTENANCE_ACTIVE_RELEASES')
        conn.run("""UPDATE copy_executor_maintenance
            SET generation = generation + 1,
                closed_at = CASE WHEN :closed THEN statement_timestamp() ELSE NULL END
            WHERE singleton""", closed=closed)
        return status(conn)


def main():
    from trading_journal.migrate import connection_from_environment

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('status', 'close', 'open'))
    parser.add_argument('--expect-generation', type=int)
    args = parser.parse_args()
    if args.action != 'status' and args.expect_generation is None:
        parser.error('--expect-generation is required for an admission change')
    conn = connection_from_environment()
    try:
        result = status(conn) if args.action == 'status' else set_admission(
            conn, closed=args.action == 'close', expected_generation=args.expect_generation)
        print(json.dumps(result, sort_keys=True))
    finally:
        conn.close()


if __name__ == '__main__':
    main()
