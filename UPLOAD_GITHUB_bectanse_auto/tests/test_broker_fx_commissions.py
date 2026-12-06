from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import pytest
from test_broker_affiliation import lab, automatic, FakeClient
from broker_affiliation import ProviderError
from broker_fx_commissions import read_commissions, observe, sync
from broker_fx_notifications import dispatch, message
from broker_trial import transaction

def row(cid='c1',amount=400,days=1):
    return dict(id=cid,trader='bw-1',broker='test-broker',type='CPA Tier 1',
                date=(datetime.now(timezone.utc)+timedelta(days=days)).isoformat(),amount=amount)

def snapshot(lab,rows):
    data=read_commissions(FakeClient([dict(rows=rows,total=len(rows))]),'test-broker','test-broker')
    with transaction(lab.conn) as c:observe(c,'test-broker',data)

def jobs(lab):
    c=lab.conn()
    try:return c.run("SELECT kind,status,details FROM broker_fx_notifications ORDER BY id")
    finally:c.close()

def test_independent_silent_baseline_and_new_commission_once(lab):
    # Existing registration baseline must not cause historical commissions to fire.
    c=lab.conn();c.run('INSERT INTO broker_fx_notification_baseline(id) VALUES(1)');c.close()
    snapshot(lab,[row('old',days=-3)])
    assert jobs(lab)==[]
    snapshot(lab,[row('old',days=-3),row('new')])
    snapshot(lab,[row('old',days=-3),row('new')])
    assert len(jobs(lab))==1 and jobs(lab)[0][:2]==['commission','pending']
    snapshot(lab,[]);snapshot(lab,[row('new',800)])
    assert len(jobs(lab))==1

def test_old_backfill_silent_and_zero_then_positive_once(lab):
    snapshot(lab,[row('zero',0,days=-2)])
    snapshot(lab,[row('old-backfill',400,days=-10),row('zero',0,days=-2),row('negative',-100)])
    assert jobs(lab)==[]
    snapshot(lab,[row('zero',400,days=-2)])
    snapshot(lab,[row('zero',0,days=-2)]);snapshot(lab,[row('zero',600,days=-2)])
    assert len(jobs(lab))==1

@pytest.mark.parametrize('change',[
    {'amount':True},{'amount':'NaN'},{'amount':None},{'date':'yesterday'},
    {'date':'2026-12-06'},{'id':''},{'broker':'wrong'}, {'trader':None}])
def test_malformed_entries_reject_snapshot(change):
    with pytest.raises(ProviderError):read_commissions(FakeClient([dict(rows=[dict(row(),**change)],total=1)]),'test-broker','test-broker')

def test_all_pages_and_no_partial_snapshot():
    client=FakeClient([dict(rows=[row('c1')],total=2),dict(rows=[row('c2')],total=2)])
    assert len(read_commissions(client,'test-broker','test-broker'))==2
    assert client.calls[1][1]['page']==2 and client.calls[0][0]=='commissions'
    for second in (dict(rows=[],total=2),dict(rows=[row('c1')],total=2),dict(rows=[row('c2')],total=3)):
        with pytest.raises(ProviderError):read_commissions(FakeClient([dict(rows=[row()],total=2),second]),'test-broker','test-broker')

def test_sync_off_throttle_and_failed_initialization(lab):
    service=automatic(lab)
    client=FakeClient([dict(rows=[],total=1)])
    service.client_factory=lambda:client
    with pytest.raises(ProviderError):sync(service)
    c=lab.conn();assert c.run('SELECT initialized_at FROM broker_fx_commission_state')==[[None]]
    c.run("UPDATE broker_fx_commission_state SET retry_at=NOW()-INTERVAL '1 minute'");c.close()
    client=FakeClient([dict(rows=[row('old')],total=1)])
    service.client_factory=lambda:client
    sync(service);sync(service)
    assert len(client.calls)==1 and jobs(lab)==[]
    c=lab.conn();c.run("UPDATE broker_affiliation_settings SET mode='off'");c.run("UPDATE broker_fx_commission_state SET checked_at=NULL");c.close()
    sync(service);assert len(client.calls)==1

def test_commission_dispatch_parallel_timeout_not_replayed(lab):
    automatic(lab);snapshot(lab,[]);snapshot(lab,[row()]);calls=[]
    def sender(text,chat):calls.append(text);return {'status':'uncertain','error':'delivery_uncertain'}
    with ThreadPoolExecutor(2) as pool:list(pool.map(lambda _:dispatch(lab.conn,'test-team',sender),range(2)))
    dispatch(lab.conn,'test-team',sender)
    assert len(calls)==1 and jobs(lab)[0][1]=='uncertain'
    assert '400' in calls[0] and 'versement est distinct' in calls[0] and 'devise non fournie' in calls[0]

def test_positive_deposit_alone_never_queues_commission(lab):
    from broker_fx_notifications import observe as deposits
    with transaction(lab.conn) as c:
        deposits(c,[])
        deposits(c,[dict(trader_id='bw-1',name='Jean',first_deposit=500,deposit_count=1)])
    assert all(j[0]!='commission' for j in jobs(lab))
