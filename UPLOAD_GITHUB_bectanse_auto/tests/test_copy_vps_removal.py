import getpass,json,time
from flask import Flask
from test_copy_admission_overlap import local_db
from copy_trading.admin import AdminCopyService,register_admin_copy
from copy_trading.guardian import ingest
from copy_trading.real_control import release_idle
from copy_trading.onboarding_server import _claim

def test_live_removal(local_db):
    db=local_db
    db.run("""ALTER TABLE copy_real_sessions ADD COLUMN IF NOT EXISTS terminal_hold_until timestamptz;
      UPDATE copy_preparation_jobs SET state='PREPARING';
      INSERT INTO copy_real_controls(member_code,account_id,version,revision,desired) VALUES('sample',1,2,1,'ACTIVE');
      INSERT INTO copy_real_sessions(member_code,account_id,version,worker_id,instance_id,qualification_digest,expires_at)
      VALUES('sample',1,2,'fixture','first','live',now()+interval '60 seconds');
      INSERT INTO copy_admin_controls(member_code,version,decision) VALUES('sample',2,'APPROVED')""")
    app=Flask(__name__);app.secret_key='abc';app.testing=True
    connect=lambda:type(db)(getpass.getuser(),database='postgres',unix_sock=db.test_socket)
    register_admin_copy(app,AdminCopyService(connect,None),lambda:True)
    client=app.test_client()
    with client.session_transaction() as s:s['copy_admin_csrf']='test'
    def click(action='remove_vps',version=2):
        return client.post('/admin/api/copy-trading/connection',json=dict(action=action,account=1,version=version,code='sample'),headers={'X-CSRF-Token':'test'})
    def observe(**kw):
        body=dict(source='MT5_TERMINAL',financial_consistent=True,positions=[],pending_orders=[],observed_at=time.time()-1,expires_at=time.time()+12)
        db.run("UPDATE copy_real_observations SET payload=CAST(:data AS jsonb),received_at=now()",data=json.dumps({**body,**kw}))
    def report():
        return release_idle(db,'fixture',dict(member_code='sample',account_id=1,version=2,instance_id='first'))
    def check(*lines):
        return ingest(db,dict(worker_id='fixture',sample=dict(at=time.time(),actions=['VPS_RETIRE_V1',*lines])))['retire']
    observe()
    assert click().status_code==409
    db.run("UPDATE copy_real_controls SET desired='STOPPED'")
    assert click(version=1).status_code==409
    for kw in [dict(positions=[{}]),dict(pending_orders=[{}]),dict(observed_at=0)]:
        observe(**kw)
        assert click().status_code==409
    observe()
    assert click().status_code==200 and click().status_code==200
    assert check()==[] and click('connect').status_code==409
    observe(positions=[{}])
    assert not report()
    observe()
    assert report()
    job,=check()
    assert _claim(db,None,'executor') is None
    assert check('VPS_REMOVED '+'a'*32)==[job]
    assert check('VPS_REMOVED '+job['id'])==[]
    assert db.run("SELECT state FROM copy_vps_removals")==[['REMOVED']]
    assert db.run("SELECT count(*) FROM trading_credentials")==[[1]]
    assert click('connect').status_code==200
    assert not db.run("SELECT * FROM copy_vps_removals")
