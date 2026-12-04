"""Synthetic contract fixtures, not a claim about FX's undocumented JSON keys."""
import json
from datetime import datetime
import pytest
from broker_affiliation import FXClient,ProviderError,registrations,assess,cents,AffiliationService
from test_broker_trial_deposits import Lab

CONTRACT={'rows':'items','total':'total','trader_id':'id','name':'name','broker':'broker',
          'first_deposit':'first','currency':'currency','deposit_reference':'transaction','deposit_count':'count'}
ROW={'id':'bullwaves-123','name':'Jean Dupont','broker':'test-broker','first':'350.00','currency':'EUR','transaction':'TX-123','count':1}
NORMAL=dict(trader_id='bullwaves-123',name='Jean Dupont',broker='test-broker',first_deposit='350.00',currency='EUR',deposit_reference='TX-123',deposit_count=1)
TRIAL=dict(first_name='Jean',last_name='Dupont',broker_reference='')

class FakeClient:
    def __init__(self,pages):self.pages=iter(pages);self.calls=[]
    def get(self,route,**params):self.calls.append((route,params));return next(self.pages)


def test_exact_name_only():
    assert assess(TRIAL,[NORMAL],set())[0]=='deposit_observed'
    assert assess(TRIAL,[dict(NORMAL,name='Jeanne Dupont')],set())[0]=='not_found'
    assert assess(TRIAL,[dict(NORMAL,name='  JEAN   DUPONT ')],set())[0]=='deposit_observed'
    assert assess(dict(TRIAL,first_name='Jéan'),[NORMAL],set())[0]=='not_found'


def test_duplicate_names_and_account_reference():
    assert assess(TRIAL,[NORMAL,NORMAL],set())[0]=='ambiguous'
    assert assess(TRIAL,[NORMAL],{'jean dupont'})[0]=='ambiguous'
    assert assess(dict(TRIAL,broker_reference='123'),[NORMAL],set())[0]=='deposit_observed'
    assert assess(dict(TRIAL,broker_reference='bullwaves-123'),[NORMAL],set())[0]=='deposit_observed'


@pytest.mark.parametrize('change,verdict',[
    ({'currency':'USD'},'deposit_review'),({'currency':None},'deposit_review'),
    ({'first_deposit':'349.99'},'deposit_waiting'),({'first_deposit':'0'},'deposit_waiting'),
    ({'first_deposit':None},'deposit_review'),({'first_deposit':float('nan')},'deposit_review'),
    ({'first_deposit':True},'deposit_review'),({'first_deposit':'350.001'},'deposit_review'),
    ({'deposit_reference':None},'deposit_review'),({'deposit_reference':''},'deposit_review')])
def test_no_invented_deposit_evidence(change,verdict):
    assert assess(TRIAL,[dict(NORMAL,**change)],set())[0]==verdict


def test_complete_pagination_only():
    client=FakeClient([{'items':[ROW],'total':2},{'items':[dict(ROW,id='bullwaves-124')],'total':2}])
    assert len(registrations(client,CONTRACT,'test-broker'))==2
    assert client.calls[0][1]['preset']=='all'
    assert client.calls[1][1]['page']==2


@pytest.mark.parametrize('pages',[
    [{'items':[],'total':2}],
    [{'items':[ROW],'total':2},{'items':[ROW],'total':2}],
    [{'items':[ROW],'total':2},{'items':[],'total':1}],
    [{'items':[dict(ROW,broker='wrong')],'total':1}],
    [{'data':[ROW],'total':1}],
    [{'items':[ROW],'total':True}],
])
def test_partial_changed_or_foreign_data_rejected(pages):
    with pytest.raises(ProviderError):registrations(FakeClient(pages),CONTRACT,'test-broker')


def test_client_never_writes_or_guesses_endpoint():
    with pytest.raises(ProviderError):FXClient('fake').get('../anything')
    with pytest.raises(ProviderError):FXClient('').get('me')


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv('FX_AFFILIATION_CONTRACT',json.dumps(CONTRACT))
    monkeypatch.setenv('FX_AFFILIATION_BROKER','test-broker')
    l=Lab();yield l;l.close()


def service(lab):
    return AffiliationService(lab.conn,lambda:FakeClient([{'items':[ROW],'total':1}]))


def seed(lab):
    code=lab.seed('invited',reviewed=False);c=lab.conn()
    c.run("UPDATE broker_trials SET first_name='Jean',last_name='Dupont' WHERE member_code=:c",c=code)
    tid=c.run('SELECT id FROM broker_trials WHERE member_code=:c',c=code)[0][0];c.close()
    return code,tid


def test_off_by_default_no_provider_request(lab):
    s=service(lab);assert s.status()['mode']=='off'
    with pytest.raises(Exception):s.sync()
    assert not s.status()['runs']


def test_observation_never_modifies_members_trials_or_outbox(lab):
    code,tid=seed(lab);s=service(lab);s.settings('observe','test')
    c=lab.conn()
    before={t:c.run('SELECT * FROM '+t) for t in ('members','broker_trials','broker_trial_events','broker_trial_outbox')}
    s.sync()
    for t,rows in before.items():assert c.run('SELECT * FROM '+t)==rows
    assert c.run('SELECT verdict FROM broker_affiliation_cases WHERE trial_id=:id',id=tid)==[['deposit_observed']]
    assert s.status()['runs'][0][1]=='success';c.close()


def test_per_case_pause(lab):
    code,tid=seed(lab);s=service(lab);s.settings('observe','test');s.pause(tid,True,'test');s.sync()
    c=lab.conn();assert c.run('SELECT checked_at,verdict FROM broker_affiliation_cases WHERE trial_id=:id',id=tid)==[[None,'not_checked']];c.close()


def test_global_pause_during_provider_call_wins(lab):
    seed(lab);s=service(lab);s.settings('observe','test')
    class PausingClient:
        def get(self,*a,**kw):
            s.settings('off','test');return {'items':[ROW],'total':1}
    s.client_factory=PausingClient
    with pytest.raises(Exception,match='paused_during_sync'):s.sync()
    c=lab.conn();assert c.run('SELECT count(*) FROM broker_affiliation_cases')[0][0]==0;c.close()
    assert s.status()['runs'][0][1]=='failed'


def test_schema_failure_does_not_replace_previous_observation(lab,monkeypatch):
    _,tid=seed(lab);s=service(lab);s.settings('observe','test');s.sync()
    c=lab.conn();before=c.run('SELECT * FROM broker_affiliation_cases')
    c.run("UPDATE broker_affiliation_runs SET started_at=NOW()-INTERVAL '3 minutes'")
    s.client_factory=lambda:FakeClient([{'unexpected':[]}])
    with pytest.raises(Exception):s.sync()
    assert c.run('SELECT * FROM broker_affiliation_cases')==before;c.close()
    assert s.status()['runs'][0][1]=='failed'


def test_auth_csrf_and_automatic_mode_locked(lab):
    base='/admin/api/essais-broker/affiliation'
    assert lab.app.test_client().get(base).status_code==403
    assert lab.client.post(base+'/mode',json={'mode':'observe'}).status_code==403
    headers={'X-CSRF-Token':'test-csrf'}
    assert lab.client.post(base+'/mode',json={'mode':'automatic'},headers=headers).status_code==400
    assert lab.client.post(base+'/mode',json={'mode':'observe'},headers=headers).status_code==200
    assert lab.client.get(base).json['mode']=='observe'
    assert lab.client.get('/admin/essais-broker/affiliation').status_code==200


def test_provider_retry_after_is_honored(lab):
    s=service(lab);s.settings('observe','test')
    class Limited:
        def get(self,*a,**kw):raise ProviderError('rate_limited',3600)
    s.client_factory=Limited
    with pytest.raises(Exception,match='rate_limited'):s.sync()
    c=lab.conn();c.run("UPDATE broker_affiliation_runs SET started_at=NOW()-INTERVAL '3 minutes'");c.close()
    with pytest.raises(Exception,match='Attends'):s.sync()
    assert len(s.status()['runs'])==1


def test_concurrent_sync_is_blocked_without_side_effects(lab):
    s=service(lab);s.settings('observe','test');c=lab.conn()
    try:
        c.run('SELECT pg_advisory_lock(726301,1)')
        with pytest.raises(Exception,match='déjà en cours'):s.sync()
        assert not s.status()['runs']
    finally:c.run('SELECT pg_advisory_unlock(726301,1)');c.close()


def test_bct_name_is_used_before_member_submits_broker_form():
    trial=dict(first_name='',last_name='',bct_name='Jean Dupont')
    assert assess(trial,[NORMAL],set())[0]=='deposit_observed'
    assert assess(dict(TRIAL,bct_name='Other Person'),[NORMAL],set())[0]=='deposit_observed'


def test_sync_finds_bct_identity_without_new_broker_form(lab):
    code=lab.seed('invited',reviewed=False)
    c=lab.conn();c.run("UPDATE members SET nom='Jean Dupont' WHERE code=:code",code=code);c.close()
    s=service(lab);s.settings('observe','test');s.sync()
    c=lab.conn()
    assert c.run('SELECT f.verdict FROM broker_affiliation_cases f JOIN broker_trials t ON t.id=f.trial_id WHERE t.member_code=:code',code=code)==[['deposit_observed']]
    assert c.run('SELECT first_name,last_name,status FROM broker_trials WHERE member_code=:code',code=code)==[['','','invited']]
    c.close()


def test_real_fx_contract_uses_broker_label_and_query_key():
    contract={'rows':'rows','total':'total','trader_id':'trader','name':'customerName','broker':'broker','broker_value':'BullWaves','first_deposit':'firstDeposit','deposit_count':'depositCount'}
    row={'id':'synthetic','trader':'bullwaves-test','customerName':'Jean Dupont','broker':'BullWaves','firstDeposit':380.07,'depositCount':1}
    client=FakeClient([{'rows':[row],'total':1}])
    rows=registrations(client,contract,'BULLWAVES')
    assert client.calls[0][1]['broker']=='BULLWAVES'
    assert assess(TRIAL,rows,set())[0]=='deposit_review'
    assert rows[0]['currency'] is None and rows[0]['deposit_reference'] is None


def test_zero_deposit_is_pending_even_without_currency():
    assert assess(TRIAL,[dict(NORMAL,first_deposit=0,currency=None)],set())[0]=='deposit_waiting'


def test_background_worker_is_opt_in(monkeypatch):
    from broker_affiliation import start_observer
    monkeypatch.delenv('FX_AFFILIATION_POLLING',raising=False)
    assert start_observer(None,None) is None
