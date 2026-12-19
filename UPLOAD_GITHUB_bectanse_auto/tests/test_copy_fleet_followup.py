import json,time
from datetime import datetime,timezone,timedelta
from unittest.mock import Mock
import pytest
from copy_trading import fleet_followup as fleet,target_followup

def member(**extra):
    return {'actif':True,'billing_status':'active','date_fin':datetime.now(timezone.utc)+timedelta(days=2),**extra}

def test_dynamic_selection_only_access_on_credentials_with_bounded_page():
    conn=Mock();conn.run.return_value=[(1,'inactive',member(actif=False)),(2,'expired',member(date_fin=datetime.now(timezone.utc)-timedelta(seconds=1))),*[(i,'member'+str(i),member(billing_status='trialing'))for i in range(3,32)]]
    targets,cursor=fleet.select_targets(conn,0)
    assert len(targets)==25 and targets[0][0]==3 and targets[-1][0]==27 and cursor==27
    sql=conn.run.call_args.args[0]
    assert "c.desired='ACTIVE'" in sql and 'EXISTS(SELECT 1 FROM trading_credentials' in sql
    assert 'encrypted_password' not in sql and 'LIMIT 101' in sql
    assert conn.run.call_args.kwargs=={'cursor':0}

def test_scan_cursor_advances_over_ineligible_without_skipping_eligible():
    conn=Mock();conn.run.return_value=[(i,'inactive',member(actif=False))for i in range(1,102)]
    assert fleet.select_targets(conn,0)==([],100)
    conn.run.return_value=[(101,'trial',member(billing_status='trialing'))]
    assert fleet.select_targets(conn,100)==([(101,'trial')],None)

def test_old_or_unjournaled_execution_never_new():
    now=time.time();p={'journal_verified':True,'source':'event','source_symbol':'EURUSD','executed_at':datetime.fromtimestamp(now-5,timezone.utc).isoformat()}
    assert fleet.new_execution(p,now-10,now)
    assert not fleet.new_execution(p,now-2,now)
    assert not fleet.new_execution({**p,'journal_verified':False},now-10,now)
    assert not fleet.new_execution({**p,'executed_at':datetime.fromtimestamp(now+100,timezone.utc).isoformat()},now-10,now)
    assert not fleet.new_execution({**p,'executed_at':'2026-12-19T00:00:00'},now-10,now)

def test_fleet_is_readonly_and_does_not_change_hardcoded_wake_targets(monkeypatch):
    original=target_followup.TARGETS
    def select(conn,cursor):
        assert conn.run.call_args_list[0].args==('BEGIN READ ONLY',)
        return [(99,'new-member')],None
    monkeypatch.setattr(fleet,'select_targets',select)
    monkeypatch.setattr(target_followup,'state',lambda *a,**k:{'account_id':99,'version':1,'execution_enabled':False})
    monkeypatch.setattr(target_followup,'eligibility',lambda *a,**k:None)
    conn=Mock();conn.run.return_value=[]
    result=fleet.handle(conn,'worker',{'worker_id':'worker','action':'status','since':time.time()-60})
    assert result['readonly'] and result['coverage_complete'] and result['accounts'][0]['account_id']==99
    assert target_followup.TARGETS==original
    assert conn.run.call_args.args==('ROLLBACK',)
    assert not any(c.args[0].lstrip().startswith(('UPDATE','INSERT','DELETE'))for c in conn.run.call_args_list)

@pytest.mark.parametrize('changes',[{'action':'wake'},{'worker_id':'other'},{'cursor':True},{'cursor':-1},{'since':float('nan')},{'extra':'no'}])
def test_no_mutating_or_invalid_request_admitted(changes):
    conn=Mock();data={'worker_id':'worker','action':'status','since':time.time()-60,**changes}
    with pytest.raises(ValueError):fleet.handle(conn,'worker',data)
    conn.run.assert_not_called()

def test_new_route_requires_signature_and_only_accepts_status(monkeypatch):
    from flask import Flask
    from copy_trading import routes
    from copy_trading.service import CopyConfigurationService
    from trading_journal.security import canonical_worker_signature
    monkeypatch.setattr(routes,'enabled',lambda:True)
    monkeypatch.setenv('COPY_REAL_PREPARATION_SECRET','x'*40);monkeypatch.setenv('COPY_REAL_PREPARATION_NODE','worker')
    monkeypatch.setattr(fleet,'select_targets',lambda c,cursor:([],None))
    conn=Mock();conn.run.return_value=[]
    service=CopyConfigurationService(lambda:conn,None,None);service.accept_nonce=Mock(return_value=True)
    app=Flask(__name__);routes.register_copy_routes(app,service,lambda f:f);client=app.test_client();path='/internal/copy/real/fleet-followup'
    def call(action,signed=True):
        body=json.dumps({'worker_id':'worker','action':action,'since':time.time()-60}).encode();stamp=str(int(time.time()));nonce='fleet-test-nonce-value'
        headers={'Content-Type':'application/json','X-MT5-Worker-ID':'worker','X-MT5-Nonce':nonce,'X-MT5-Timestamp':stamp,'X-MT5-Signature':canonical_worker_signature('x'*40,'POST',path,stamp,body,nonce)if signed else 'invalid'}
        return client.post(path,data=body,headers=headers)
    assert call('status',False).status_code==401
    response=call('status');assert response.status_code==200 and response.json['result']['readonly']
    assert call('wake').status_code==409
