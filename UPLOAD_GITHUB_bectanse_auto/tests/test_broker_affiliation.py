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


def automatic(lab, row=None):
    s=AffiliationService(lab.conn,lambda:FakeClient([{'items':[row or dict(ROW,first=0,count=0)],'total':1}]),lab.service)
    s.settings('observe','test');s.automation(True,'test')
    return s


def age_sync(lab,days=0):
    c=lab.conn();c.run("UPDATE broker_affiliation_runs SET started_at=NOW()-INTERVAL '3 minutes'")
    if days:
        c.run("UPDATE broker_affiliation_settings SET automation_started_at=NOW()-(:d*INTERVAL '1 day')",d=days)
        c.run("UPDATE broker_trials SET referral_reviewed_at=NOW()-(:d*INTERVAL '1 day')",d=days)
    c.close()


def test_automatic_referral_idempotent_no_access_or_legacy_messages(lab):
    code,tid=seed(lab);s=automatic(lab);s.sync();age_sync(lab);s.sync()
    c=lab.conn()
    assert c.run('SELECT status,referral_reviewed_by FROM broker_trials')==[['deposit_ready','system:fx-affiliation']]
    assert c.run('SELECT access_level,actif,copy_actif FROM members')==[['explorer',False,False]]
    assert c.run('SELECT event FROM broker_trial_events')==[['referral_confirmed_api']]
    assert c.run('SELECT kind FROM broker_affiliation_mail')==[['confirmation']]
    assert c.run('SELECT count(*) FROM broker_trial_outbox')==[[0]]
    c.close()


@pytest.mark.parametrize('status',['referral_correction','deposit_correction','rejected','revoked','expired'])
def test_automatic_preserves_manual_corrections(lab,status):
    code,tid=seed(lab);c=lab.conn();c.run('UPDATE broker_trials SET status=:s',s=status);c.close()
    s=automatic(lab);s.sync();c=lab.conn()
    assert c.run('SELECT status FROM broker_trials')==[[status]]
    assert c.run('SELECT count(*) FROM broker_affiliation_mail')==[[0]];c.close()


def test_automatic_pause_and_ambiguity(lab):
    _,tid=seed(lab);s=automatic(lab);s.pause(tid,True,'test');s.sync()
    c=lab.conn();assert c.run('SELECT status FROM broker_trials')==[['invited']];c.close()
    s.pause(tid,False,'test');seed(lab);age_sync(lab);s.sync()
    c=lab.conn();assert c.run('SELECT DISTINCT status FROM broker_trials')==[['invited']];c.close()


def test_automatic_ineligible_never_moves(lab):
    code,tid=seed(lab);c=lab.conn();c.run('UPDATE members SET admin_suspended=TRUE');c.close()
    automatic(lab).sync();c=lab.conn();assert c.run('SELECT status FROM broker_trials')==[['invited']];c.close()


def test_reminders_limited_and_stop_on_deposit(lab):
    _,tid=seed(lab);s=automatic(lab);s.sync();age_sync(lab,1);s.sync()
    age_sync(lab,3);s.sync();age_sync(lab,10);s.sync()
    c=lab.conn();assert c.run('SELECT kind FROM broker_affiliation_mail ORDER BY id')==[['confirmation'],['deposit_1d'],['deposit_3d']];c.close()
    sent=[];lab.service.send_email=lambda *args:sent.append(args) or True
    s.client_factory=lambda:FakeClient([{'items':[ROW],'total':1}]);age_sync(lab);s.sync();s.dispatch()
    assert len(sent)==1 # neutral confirmation only, no deposit request
    c=lab.conn();assert c.run("SELECT count(*) FROM broker_affiliation_mail WHERE status='skipped'")==[[2]];c.close()


@pytest.mark.parametrize('change',["UPDATE broker_trials SET status='deposit_pending',deposit_requested_at=NOW()","UPDATE broker_trials SET status='deposit_correction'","UPDATE members SET admin_suspended=TRUE"])
def test_pending_mail_rechecks_manual_changes(lab,change):
    seed(lab);s=automatic(lab);s.sync();c=lab.conn();c.run(change);c.close()
    lab.service.send_email=lambda *args:pytest.fail('Must not send')
    assert s.dispatch()==0


def test_pause_blocks_email_and_resume_rechecks(lab):
    _,tid=seed(lab);s=automatic(lab);s.sync();s.pause(tid,True,'test')
    lab.service.send_email=lambda *args:pytest.fail('Must not send')
    assert s.dispatch()==0
    s.pause(tid,False,'test');s.automation(False,'test');assert s.dispatch()==0


def test_delivery_crash_intent_prevents_duplicate(lab):
    seed(lab);s=automatic(lab);s.sync();c=lab.conn()
    c.run("INSERT INTO broker_affiliation_delivery(mail_id,status) SELECT id,'started' FROM broker_affiliation_mail");c.close()
    lab.service.send_email=lambda *args:pytest.fail('Must not resend uncertain email')
    assert s.dispatch()==0;c=lab.conn();assert c.run('SELECT status,last_error FROM broker_affiliation_mail')==[['failed','delivery_uncertain']];c.close()


def test_successful_mail_only_once_and_audited(lab):
    seed(lab);s=automatic(lab);s.sync();sent=[];lab.service.send_email=lambda *args:sent.append(args) or True
    assert s.dispatch()==1;assert s.dispatch()==0;assert len(sent)==1
    assert '350 €' in sent[0][3] and 'wa.me/15056497950' in sent[0][3]
    c=lab.conn();assert c.run("SELECT count(*) FROM broker_affiliation_audit WHERE event='mail_sent'")==[[1]];c.close()


def test_api_automation_requires_auth_csrf_boolean(lab):
    url='/admin/api/essais-broker/affiliation/automation'
    assert lab.client.post(url,json={'enabled':True}).status_code==403
    h={'X-CSRF-Token':'test-csrf'}
    assert lab.client.post(url,json={'enabled':'true'},headers=h).status_code==400
    assert lab.client.post(url,json={'enabled':True},headers=h).status_code==200


def test_manual_350_validation_still_works_after_api_referral(lab):
    code,_=seed(lab);automatic(lab).sync()
    r=lab.post(code);assert r.status_code==200,r.json
    assert r.json['state']['status']=='active'


def test_bct_name_can_confirm_before_broker_form(lab):
    code,tid=seed(lab);c=lab.conn()
    c.run("UPDATE broker_trials SET first_name='',last_name=''")
    c.run("UPDATE members SET nom='Jean Dupont'");c.close()
    automatic(lab).sync();c=lab.conn();assert c.run('SELECT status FROM broker_trials')==[['deposit_ready']];c.close()


def test_automation_disabled_during_read_wins(lab):
    seed(lab);s=automatic(lab)
    class Pausing:
        def get(self,*a,**kw):s.automation(False,'test');return {'items':[ROW],'total':1}
    s.client_factory=Pausing;s.sync()
    c=lab.conn();assert c.run('SELECT status FROM broker_trials')==[['invited']];assert c.run('SELECT count(*) FROM broker_affiliation_mail')==[[0]];c.close()


def test_failed_provider_response_never_retries_uncertain_delivery(lab):
    seed(lab);s=automatic(lab);s.sync();sent=[]
    lab.service.send_email=lambda *args:sent.append(args) or {'ok':False}
    assert s.dispatch()==0;assert s.dispatch()==0;assert len(sent)==1


def test_strict_mail_transport_has_no_fallback(monkeypatch):
    import urllib.request
    from broker_affiliation import send_fx_email
    monkeypatch.setenv('BREVO_KEY','test-only')
    calls=[]
    def timeout(*a,**kw):calls.append(1);raise TimeoutError()
    monkeypatch.setattr(urllib.request,'urlopen',timeout)
    assert send_fx_email('test@example.invalid','Test','Subject','Body','test')=={'ok':False}
    assert len(calls)==1


def test_previous_deposit_never_restarts_reminders(lab):
    seed(lab);s=automatic(lab,ROW);s.sync();age_sync(lab,3)
    s.client_factory=lambda:FakeClient([{'items':[dict(ROW,first=0,count=0)],'total':1}]);s.sync()
    c=lab.conn();assert c.run('SELECT kind FROM broker_affiliation_mail')==[['confirmation']];c.close()
