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
            db.test_socket=root+"/.s.PGSQL.5432"
            yield db
            db.close()
        finally:
            subprocess.run(ctl+['-m','fast','stop'],check=True)


def test_sample_refresh_does_not_admit_a_second_cold_start(local_db):
    db=local_db
    db.run("UPDATE copy_preparation_jobs SET state='PREPARING'")
    db.run("INSERT INTO copy_real_controls(member_code,account_id,version,revision,desired) VALUES('sample',1,2,1,'ACTIVE')")
    db.run("INSERT INTO copy_admin_controls(member_code,version,decision) VALUES('sample',2,'APPROVED')")
    db.run("""INSERT INTO copy_guardian_samples(at,payload)
              VALUES(extract(epoch from clock_timestamp()),'{"cpu":72,"assigned":4,"idle":1,"capacity":5,"free_mb":8000}')""")
    db.run("INSERT INTO members VALUES ('other',true,false,'admin_trading','active')")
    db.run("INSERT INTO trading_accounts VALUES(2,'other','Test-Demo','2345','CONNECTED','0','MT5','MT5')")
    db.run("INSERT INTO copy_configurations(member_code,version,account_id,payload,digest) SELECT 'other',1,2,payload,'other' FROM copy_configurations WHERE member_code='sample'")
    db.run("""INSERT INTO copy_preparation_jobs(member_code,version,account_id,state,lease_token,lease_started_at,lease_until)
              VALUES ('other',1,2,'PREPARING','held',now()-interval '30 seconds', now()+interval '60 seconds')""")
    def take():
        return claim_plan(db,lambda *_:'fixture','sample',role='executor',observation_modes=(0,2),activation_queue=True)
    assert not take()
    db.run("UPDATE copy_preparation_jobs SET lease_until=now()-interval '1 second' WHERE member_code='other'")
    assert take()

def test_guardian_transport_loss_and_expiry(local_db):
    import time
    from copy_trading.guardian import ingest
    c=local_db
    def send(worker='a',ack=None):
        actions=['RECEIPTS_V1']+([ack] if ack else [])
        return ingest(c,dict(worker_id=worker,sample=dict(at=time.time(),actions=actions)))['job']
    def put(key):
        c.run("INSERT INTO copy_admin_events(action,target,actor)VALUES('GUARDIAN_PENDING_RECOVER',:t,'test')",t=key)
    key='a'*32
    put(key)
    expected=dict(id=key,mode='RECOVER')
    assert send()==expected
    assert send('b') is None
    assert send()==expected
    assert send(ack='RECEIPT '+key+' HANDLED') is None
    assert c.run('SELECT action FROM copy_admin_events WHERE target=:k',k=key)==[['GUARDIAN_HANDLED_RECOVER']]
    put('b'*32)
    assert send()['id']=='b'*32
    c.run("UPDATE copy_admin_events SET created_at=now()-interval '7 minutes'")
    assert send() is None
    assert c.run("SELECT action FROM copy_admin_events WHERE target=:k",k='b'*32)==[['GUARDIAN_UNCONFIRMED_RECOVER']]

def test_guardian_concurrent_requests(local_db):
    import time
    from copy_trading.guardian import wake,ingest
    db=local_db
    wake(db,'test',0,'a'*32,mode='RESTART')
    job=ingest(db,dict(worker_id='sample',sample=dict(at=time.time(),actions=['RECEIPTS_V1'])))['job']
    assert job['mode']=='RESTART'
    db.run("UPDATE copy_admin_events SET created_at=now()-interval '2 minutes'")
    with pytest.raises(ValueError,match='BUSY'):
        wake(db,'test',0,'b'*32,mode='RESTART')

def test_quiet_disconnect_no_ambiguous_closure(local_db):
    from copy_trading.onboarding_server import _quiet_disconnect,complete
    db=local_db
    db.run("""INSERT INTO copy_real_controls(member_code,account_id,version,revision,desired) VALUES('sample',1,2,1,'STOPPED');
       INSERT INTO copy_admin_events(action,target,actor)VALUES('MT5_DISCONNECT','1/2','test');
       CREATE TABLE trading_deals(trading_account_id bigint,mt5_order_ticket bigint,mt5_position_id bigint,entry_type text,volume numeric);
       INSERT INTO trading_deals VALUES(1,12,22,'IN',0.02),(1,14,22,'OUT',0.01);
       UPDATE copy_real_observations SET payload='{"source":"MT5_TERMINAL","positions":[],"pending_orders":[]}';
       INSERT INTO copy_real_operations(id,member_code,account_id,version,revision,instance_id,request_digest,request,state,evidence,updated_at)
       VALUES('order','sample',1,2,1,'a','d','{"kind":"OPEN"}','CONFIRMED','{"intent":{"broker_result":{"order":12}}}',now()-interval '10 minutes');
       UPDATE copy_preparation_jobs SET state='PREPARING',lease_until=now()+interval '60 seconds',lease_token='test'""")
    job=dict(code='sample',account=1,version=2,token='test')
    assert not _quiet_disconnect(db,job)
    db.run("INSERT INTO trading_deals VALUES(1,15,22,'OUT',0.01)")
    assert _quiet_disconnect(db,job)
    db.run("UPDATE copy_real_operations SET state='UNKNOWN'")
    assert not _quiet_disconnect(db,job)
    db.run("UPDATE copy_real_operations SET state='CONFIRMED'")
    assert complete(db,job,'CHECK_UNAVAILABLE')
    assert db.run("SELECT due_at>now()+interval '29 minutes' FROM copy_preparation_jobs")==[[True]]
    db.run("UPDATE copy_real_controls SET desired='ACTIVE'")
    assert not _quiet_disconnect(db,job)

def test_expired_cold_attempt_yields_to_waiting_client(local_db):
    from copy_trading.onboarding_server import _claim
    db=local_db
    db.run("""UPDATE copy_preparation_jobs SET state='PREPARING',attempts=16,
       due_at=now()-interval '10 hours',lease_started_at=now()-interval '3 minutes',
       lease_token='expired',lease_until=now()-interval '1 minute';
       INSERT INTO members VALUES ('other',true,false,'admin_trading','active');
       INSERT INTO trading_accounts VALUES(2,'other','Test-Demo','2345','CONNECTED','0','MT5','MT5');
       INSERT INTO trading_credentials SELECT 2,encrypted_password,nonce,auth_tag,updated_at FROM trading_credentials WHERE trading_account_id=1;
       INSERT INTO copy_configurations(member_code,version,account_id,payload,digest) SELECT 'other',1,2,payload,'other' FROM copy_configurations WHERE member_code='sample';
       INSERT INTO copy_preparation_jobs(member_code,version,account_id,state,due_at)
         VALUES ('other',1,2,'PREPARING',now()-interval '2 hours');
       INSERT INTO copy_real_controls(member_code,account_id,version,revision,desired)
         VALUES('sample',1,2,1,'ACTIVE'),('other',2,1,1,'ACTIVE');
       INSERT INTO copy_guardian_samples(at,payload)
         VALUES(extract(epoch from clock_timestamp()),'{"cpu":72,"assigned":4,"idle":1,"capacity":5,"free_mb":8000}')""")
    def take():
        return _claim(db,None,'executor',observation_modes=(0,2),activation_queue=True)
    assert take()['account']==2
    assert take() is None
    db.run("UPDATE copy_preparation_jobs SET lease_until=now()-interval '1 second' WHERE account_id=2")
    assert take()['account']==1

def test_manual_empty_worker_release(local_db):
    import time
    from flask import Flask
    from copy_trading.real_control import release_idle
    local_db.run("ALTER TABLE copy_real_sessions ADD COLUMN IF NOT EXISTS terminal_hold_until timestamptz")
    from copy_trading.admin import AdminCopyService,register_admin_copy
    db=local_db
    db.run("""UPDATE copy_preparation_jobs SET state='PREPARING';
       INSERT INTO copy_real_controls(member_code,account_id,version,revision,desired) VALUES('sample',1,2,1,'STOPPED');
       INSERT INTO copy_real_sessions(member_code,account_id,version,worker_id,instance_id,qualification_digest,expires_at)
       VALUES('sample',1,2,'fixture','first','live',now()+interval '60 seconds');
       INSERT INTO copy_admin_events(action,target,actor)VALUES('MT5_CONNECT','1/2','test')""")
    def observe(**override):
        body=dict(source='MT5_TERMINAL',financial_consistent=True,positions=[],pending_orders=[],
            balance='0.00',equity='0',unrealized_profit='0',observed_at=time.time()-1,expires_at=time.time()+9)
        db.run("UPDATE copy_real_observations SET payload=CAST(:data AS jsonb),received_at=now()",data=json.dumps({**body,**override}))
    app=Flask(__name__);app.secret_key='test';app.testing=True
    connect=lambda: type(db)(getpass.getuser(),database='postgres',unix_sock=db.test_socket)
    register_admin_copy(app,AdminCopyService(connect,None),lambda:True)
    client=app.test_client()
    with client.session_transaction() as s:s['copy_admin_csrf']='test'
    def click():
        return client.post('/admin/api/copy-trading/connection',json=dict(action='release_zero',account=1,version=2,code='sample'),headers={'X-CSRF-Token':'test'})
    def report():
        return release_idle(db,'fixture',dict(member_code='sample',account_id=1,version=2,instance_id='first'))
    for arg in [dict(balance=None),dict(equity='5'),dict(credit=3),dict(positions=[{}]),dict(pending_orders=[{}]),dict(observed_at=0)]:
        observe(**arg)
        assert not click().json['ok']
    observe()
    assert click().json['requested']
    observe(balance='1')
    assert not report()
    observe()
    assert click().json['requested']
    assert report()
    assert not db.run("SELECT 1 FROM copy_real_sessions")
    assert db.run("SELECT reason FROM copy_preparation_jobs")==[['EXECUTOR_IDLE']]
