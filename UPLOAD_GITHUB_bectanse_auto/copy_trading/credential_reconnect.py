"""Wake an opted-in copier after credentials are replaced in the portal.

Caller owns the member row and credential transaction. A live preparation owner
keeps its lease; its eventual failure schedules an immediate retry separately.
"""
def wake(conn,member,account):
    if not conn.run("SELECT to_regclass('copy_real_controls')")[0][0]:return False
    rows=conn.run("""SELECT r.version FROM copy_real_controls r
      JOIN copy_configurations c ON c.member_code=r.member_code AND c.version=r.version AND c.account_id=r.account_id
      JOIN trading_accounts a ON a.id=c.account_id AND a.user_id=c.member_code
      WHERE r.member_code=:m AND r.account_id=:a AND r.desired='ACTIVE'
        AND r.version=(SELECT MAX(version) FROM copy_configurations WHERE member_code=:m)
        AND c.payload->>'login'=a.login::text AND c.payload->>'server'=a.server""",m=member,a=account)
    if not rows:return False
    updated=conn.run("""INSERT INTO copy_preparation_jobs(member_code,account_id,version,state)
      VALUES(:m,:a,:v,'PREPARING') ON CONFLICT(member_code) DO UPDATE
      SET state='PREPARING',reason='',due_at=clock_timestamp(),updated_at=clock_timestamp()
      WHERE copy_preparation_jobs.account_id=EXCLUDED.account_id AND copy_preparation_jobs.version=EXCLUDED.version
        AND (copy_preparation_jobs.lease_until IS NULL OR copy_preparation_jobs.lease_until<clock_timestamp())
      RETURNING member_code""",m=member,a=account,v=rows[0][0])
    return bool(updated)
