"""Integration with an ephemeral PostgreSQL cluster on a private Unix socket."""
import getpass
import json
import os
import shutil
import subprocess
import tempfile
import uuid

import pytest

from copy_trading.real_control import command
from copy_trading.real_preparation import claim_plan
from copy_trading.schema import ensure_copy_schema
from copy_trading.settings import DEFAULTS


@pytest.fixture
def local_db():
    if os.name != 'posix' or os.getuid() == 0 or not all(shutil.which(x) for x in ('initdb','pg_ctl')):
        pytest.skip('Requires local non-root PostgreSQL binaries')
    from pg8000.native import Connection
    with tempfile.TemporaryDirectory(dir='/tmp') as root:
        data = root + '/cluster'
        subprocess.run(['initdb','-D',data,'-A','trust','-E','UTF8'],check=True,capture_output=True)
        ctl = ['pg_ctl','-D',data]
        subprocess.run(ctl+['-l',root+'/log','-o',f"-h '' -k {root} -p 5432",'start'],check=True)
        try:
            db=Connection(getpass.getuser(),database='postgres',unix_sock=root+'/.s.PGSQL.5432')
            db.run("""CREATE TABLE members(code text primary key,actif bool,admin_suspended bool,access_level text,billing_status text);
              CREATE TABLE trading_accounts(id bigint primary key,user_id text,server text,login text,status text,account_type text,platform text,provider text);
              CREATE TABLE trading_credentials(trading_account_id bigint,encrypted_password text,nonce text,auth_tag text,updated_at timestamptz);
              INSERT INTO members VALUES ('sample',true,false,'admin_trading','active');
              INSERT INTO trading_accounts VALUES(1,'sample','Test-Demo','1234','CONNECTED','0','MT5','MT5');
              INSERT INTO trading_credentials VALUES (1,'dummy','','',now());""")
            ensure_copy_schema(db)
            db.run("INSERT INTO copy_admin_master(id,revision,alias,login,server,environment) VALUES(1,1,'test','5001','Test-Demo','DEMO')")
            payload=dict(login='1234',server='Test-Demo',master_assignment=dict(login='5001',server='Test-Demo',environment='DEMO'),
                         settings={**DEFAULTS,'objectif_actif':True,'objectif_periode':'Quotidien'},requested_enabled=False)
            db.run("INSERT INTO copy_configurations(member_code,version,account_id,payload,digest) VALUES('sample',2,1,cast(:p as jsonb),'abc')",p=json.dumps(payload))
            db.run("INSERT INTO copy_preparation_jobs(member_code,version,account_id,state) VALUES ('sample',2,1,'UNASSIGNED')")
            db.run("""INSERT INTO copy_real_observations(member_code,version,account_id,worker_id,payload)
                      VALUES ('sample',2,1,'fixture','{"source":"MT5_TERMINAL","financial_consistent":false}')""")
            yield db
            db.close()
        finally:
            subprocess.run(ctl+['-m','fast','stop'],check=True)



def test_capacity_during_first_connection_and_recovery(local_db):
    from copy_trading.onboarding_server import complete
    db=local_db
    db.run("""INSERT INTO copy_real_controls(member_code,account_id,version,revision,desired)
          VALUES('sample',1,2,1,'ACTIVE');
          UPDATE copy_preparation_jobs SET state='PREPARING',attempts=4;
          DELETE FROM copy_real_observations;
          INSERT INTO copy_guardian_samples(at,payload)
          VALUES(extract(epoch from clock_timestamp()),'{"cpu":100,"assigned":8,"idle":0,"capacity":6,"free_mb":8000}')""")
    def take():
        return claim_plan(db,lambda *_:'fixture',role='executor',observation_modes=(0,2),activation_queue=True)
    assert not take()
    db.run("""UPDATE copy_guardian_samples SET payload=jsonb_set(payload,'{cpu}','72')""")
    job=take()
    assert job['identity']['trade_mode']==0 and not take()
    assert complete(db,job['job'],'NATIVE_READER_START_UNCONFIRMED')
    assert db.run("SELECT due_at > now()+interval '4 minutes' FROM copy_preparation_jobs")==[[True]]
    db.run("""UPDATE copy_guardian_samples SET payload=jsonb_set(payload,'{cpu}','100');
        UPDATE copy_preparation_jobs SET due_at=now();
        INSERT INTO copy_real_sessions VALUES('sample',1,2,'test','old','q',now()-interval '10 seconds')""")
    assert take()
