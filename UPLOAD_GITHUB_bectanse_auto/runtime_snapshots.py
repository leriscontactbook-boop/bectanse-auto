"""Small shared runtime snapshots; media stay on the persistent runtime service."""
import json
DDL="""CREATE TABLE IF NOT EXISTS runtime_snapshots (
 name TEXT PRIMARY KEY,payload JSONB NOT NULL,updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"""

def read(name):
    from app import get_conn
    c=get_conn()
    try:
        rows=c.run('SELECT payload FROM runtime_snapshots WHERE name=:name',name=name)
        if not rows:return None
        return json.loads(rows[0][0]) if isinstance(rows[0][0],str) else rows[0][0]
    finally:c.close()

def write(name,value):
    from app import get_conn
    c=get_conn()
    try:
        c.run('''INSERT INTO runtime_snapshots(name,payload) VALUES(:name,CAST(:payload AS JSONB))
            ON CONFLICT(name) DO UPDATE SET payload=EXCLUDED.payload,updated_at=NOW()
            WHERE COALESCE((runtime_snapshots.payload->>'observed_at')::double precision,0)
                <= COALESCE((EXCLUDED.payload->>'observed_at')::double precision,0)''',name=name,payload=json.dumps(value))
    finally:c.close()
