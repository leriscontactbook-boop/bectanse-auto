"""PostgreSQL regression tests. Run only against an explicitly supplied local test DB."""
import os,uuid,getpass,functools
from pathlib import Path
from datetime import datetime,timezone,timedelta
import pytest
import pg8000.native
from flask import Flask,session,abort
from broker_trial import BrokerTrialService,TrialError,STATES,ensure_trial_schema,register_broker_trial

PAYLOAD=dict(account_matches=True,documents_verified=True,affiliate_confirmed=True,
             deposit_reference='REAL-TRANSACTION-1',deposit_amount_cents=35000,deposit_currency='EUR',deposit_operations=1)

class Lab:
    def __init__(self):
        name=os.environ.get('BROKER_TRIAL_TEST_DB','')
        if not name.startswith('bct_deposit_audit'):pytest.skip('Dedicated local database required')
        self.db=name;self.schema='test_'+uuid.uuid4().hex
        c=self.raw();c.run('CREATE SCHEMA '+self.schema);c.close()
        c=self.conn()
        c.run('''CREATE TABLE members(code TEXT PRIMARY KEY,nom TEXT,email TEXT,access_level TEXT DEFAULT 'explorer',
            actif BOOLEAN DEFAULT FALSE,copy_actif BOOLEAN DEFAULT FALSE,admin_suspended BOOLEAN DEFAULT FALSE,
            stripe_subscription_id TEXT DEFAULT '',billing_status TEXT DEFAULT '',manual_access_until TIMESTAMPTZ,
            email_verified_at TIMESTAMPTZ DEFAULT NOW(),date_fin TIMESTAMP,created_at TIMESTAMPTZ DEFAULT NOW(),
            telephone TEXT DEFAULT '',first_name TEXT DEFAULT '',last_name TEXT DEFAULT '',merged_into TEXT)''')
        ensure_trial_schema(c)
        c.run('''CREATE TABLE campaign_mail_outbox(id BIGSERIAL PRIMARY KEY,status TEXT,kind TEXT,attempts INTEGER,
            created_at TIMESTAMPTZ DEFAULT NOW(),retry_at TIMESTAMPTZ)''');c.close()
        os.environ['BROKER_TRIAL_ENABLED']='1'
        self.app=Flask(__name__,template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
        self.app.secret_key='isolated-tests-only';self.app.config['TESTING']=True
        def admin(fn):
            @functools.wraps(fn)
            def wrapped(*a,**kw):
                if not session.get('admin_authenticated'):abort(403)
                return fn(*a,**kw)
            return wrapped
        self.service=register_broker_trial(self.app,get_conn=self.conn,get_member=lambda code:None,
            login_required=admin,admin_required=admin,send_email=lambda *a,**kw:False,
            send_telegram=lambda *a,**kw:False)['service']
        self.client=self.app.test_client()
        with self.client.session_transaction() as s:s.update(admin_authenticated=True,broker_trial_csrf='test-csrf')
    def raw(self):return pg8000.native.Connection(user=os.environ.get('BROKER_TRIAL_TEST_USER',getpass.getuser()),host='localhost',database=self.db)
    def conn(self):
        c=self.raw();c.run('SET search_path TO '+self.schema);return c
    def close(self):
        c=self.raw();c.run('DROP SCHEMA '+self.schema+' CASCADE');c.close()
    def seed(self,status='deposit_ready',code=None,reviewed=True):
        code=code or 'TEST-'+uuid.uuid4().hex[:12];tid=str(uuid.uuid4());c=self.conn()
        c.run('INSERT INTO members(code,nom,email,broker_trial_id,broker_trial_status) VALUES(:code,:name,:email,:id,:status)',
              code=code,name='Client '+code,email=code.lower()+'@example.invalid',id=tid,status=status)
        c.run('''INSERT INTO broker_trials(id,member_code,identity_key,status,invited_by,referral_reviewed_at,
            deposit_requested_at) VALUES(:id,:code,:code,:status,'test',:review,:requested)''',id=tid,code=code,status=status,
              review=datetime.now(timezone.utc) if reviewed else None,
              requested=datetime.now(timezone.utc) if status=='deposit_pending' else None)
        c.close();return code
    def post(self,code,action='activate',data=None):
        return self.client.post('/admin/api/essais-broker/'+code+'/'+action,json=PAYLOAD if data is None else data,
            headers={'X-CSRF-Token':'test-csrf'})

@pytest.fixture
def lab():
    l=Lab();yield l;l.close()

@pytest.mark.parametrize('status',['deposit_ready','deposit_pending','deposit_correction'])
def test_verified_deposit_opens_exactly_15_days_and_is_idempotent(lab,status):
    code=lab.seed(status);r=lab.post(code);assert r.status_code==200,r.json
    t=r.json['state'];assert t['status']=='active'
    assert datetime.fromisoformat(t['ends_at'])-datetime.fromisoformat(t['approved_at'])==timedelta(days=15)
    assert lab.post(code).json['state']==t
    c=lab.conn();assert c.run('SELECT access_level,actif,copy_actif FROM members WHERE code=:c',c=code)==[['broker_trial',True,False]]
    events=c.run("SELECT details FROM broker_trial_events WHERE event='activated'");assert len(events)==1
    assert events[0][0]['from']==status
    assert events[0][0]['review_source']==('member_request' if status=='deposit_pending' else 'team_review')
    assert c.run('SELECT count(*) FROM broker_trial_outbox')[0][0]==2;c.close()

@pytest.mark.parametrize('status',['invited','referral_pending','referral_correction','expired','revoked','rejected'])
def test_other_states_cannot_activate(lab,status):
    code=lab.seed(status);assert lab.post(code).status_code==409

@pytest.mark.parametrize('change',[{'account_matches':False},{'documents_verified':False},{'affiliate_confirmed':False},
    {'deposit_amount_cents':34999},{'deposit_amount_cents':True},{'deposit_currency':'USD'},{'deposit_operations':2},
    {'deposit_reference':''},{'deposit_reference':'\n'},{'deposit_amount_cents':35000.5}])
def test_incomplete_or_invalid_evidence_is_rejected(lab,change):
    code=lab.seed();assert lab.post(code,data=dict(PAYLOAD,**change)).status_code==400
    c=lab.conn();assert c.run('SELECT count(*) FROM broker_trial_events')[0][0]==0;c.close()

@pytest.mark.parametrize('status',['deposit_ready','deposit_pending','deposit_correction'])
def test_missing_referral_still_blocks_activation(lab,status):
    code=lab.seed(status,reviewed=False);assert lab.post(code).status_code==409

@pytest.mark.parametrize('field,value',[('admin_suspended',True),('access_level','member'),('stripe_subscription_id','sub_test'),
    ('manual_access_until',datetime.now(timezone.utc)+timedelta(days=1)),('email_verified_at',None)])
def test_ineligible_account_blocked(lab,field,value):
    code=lab.seed();c=lab.conn();c.run('UPDATE members SET '+field+'=:v WHERE code=:c',v=value,c=code);c.close()
    assert lab.post(code).status_code==409

def test_unique_transaction_rollback(lab):
    a=lab.seed();b=lab.seed();assert lab.post(a).status_code==200;assert lab.post(b).status_code==409
    c=lab.conn();assert c.run('SELECT status FROM broker_trials WHERE member_code=:c',c=b)==[['deposit_ready']];c.close()

def test_auth_and_csrf(lab):
    code=lab.seed();assert lab.app.test_client().post('/admin/api/essais-broker/'+code+'/activate',json=PAYLOAD).status_code==403
    assert lab.client.post('/admin/api/essais-broker/'+code+'/activate',json=PAYLOAD).status_code==403
    assert lab.client.get('/admin/api/essais-broker/'+code+'/activate').status_code==405

@pytest.mark.parametrize('status',['deposit_ready','deposit_pending','deposit_correction'])
def test_deposit_clarification_available_and_recoverable(lab,status):
    code=lab.seed(status);assert lab.post(code,'correct_deposit',{'note':'Référence à préciser'}).status_code==200
    assert lab.post(code).status_code==200

def test_filters_counts_search_and_pagination(lab):
    for i in range(55):lab.seed('deposit_ready',code='TEST-DEPOSIT-%03d'%i)
    lab.seed('deposit_correction',code='TEST-CORRECTION');lab.seed('deposit_pending');lab.seed('referral_pending');lab.seed('invited')
    r=lab.client.get('/admin/api/essais-broker?filter=deposit').json
    assert r['total']==56 and len(r['trials'])==50 and r['totals']['deposit_ready']==55
    second=lab.client.get('/admin/api/essais-broker?filter=deposit&page=2').json
    assert len(second['trials'])==6
    assert not set(t['id'] for t in r['trials'])&set(t['id'] for t in second['trials'])
    assert lab.client.get('/admin/api/essais-broker?filter=deposit&q=TEST-DEPOSIT-054').json['total']==1
    assert lab.client.get('/admin/api/essais-broker?filter=action').json['total']==2
    assert lab.client.get('/admin/api/essais-broker?filter=waiting').json['total']==1

def test_full_referral_deposit_correction_activation_expiry(lab):
    code=lab.seed('invited',reviewed=False)
    fields=dict(first_name='Test',last_name='Client',broker_email='client@example.invalid',broker_reference='ACCOUNT1',phone='+33612345678',documents_verified=True)
    assert lab.service.member_action(code,'request_referral',fields)['status']=='referral_pending'
    assert lab.post(code,'correct_referral',{'note':'Vérifie ton compte'}).status_code==200
    assert lab.service.member_action(code,'request_referral',fields)['status']=='referral_pending'
    checks={k:True for k in ('account_matches','documents_verified','affiliate_confirmed')}
    assert lab.post(code,'confirm_referral',checks).status_code==200
    assert lab.service.member_action(code,'request_deposit',{'deposit_confirmed':True})['status']=='deposit_pending'
    assert lab.post(code,'correct_deposit',{'note':'Référence à vérifier'}).status_code==200
    assert lab.service.member_action(code,'request_deposit',{'deposit_confirmed':True})['status']=='deposit_pending'
    assert lab.post(code).status_code==200
    c=lab.conn();c.run("UPDATE broker_trials SET approved_at=NOW()-INTERVAL '16 days',ends_at=NOW()-INTERVAL '1 day' WHERE member_code=:c",c=code);c.close()
    assert lab.service.state(code)['status']=='expired'
    lab.service.sweep();lab.service.sweep()
    c=lab.conn();assert c.run('SELECT access_level,broker_trial_status FROM members WHERE code=:c',c=code)==[['explorer','expired']]
    assert c.run("SELECT count(*) FROM broker_trial_events WHERE event='expired'")[0][0]==1;c.close()

def test_revoke_and_refuse_are_final(lab):
    code=lab.seed();assert lab.post(code).status_code==200
    assert lab.post(code,'revoke',{'note':'Fin de l’essai'}).status_code==200
    assert lab.post(code).status_code==409
    c=lab.conn();assert c.run('SELECT access_level,copy_actif FROM members WHERE code=:c',c=code)==[['explorer',False]];c.close()
    other=lab.seed();assert lab.post(other,'reject',{'note':'Dossier non conforme'}).status_code==200
    assert lab.post(other).status_code==409

def test_concurrent_reviews_do_not_extend_trial_or_duplicate_notifications(lab):
    from concurrent.futures import ThreadPoolExecutor
    code=lab.seed()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda n:lab.service.review(code,'activate',PAYLOAD,'admin-test-'+str(n)),range(2)))
    assert results[0]['ends_at']==results[1]['ends_at']
    c=lab.conn();assert c.run("SELECT count(*) FROM broker_trial_events WHERE event='activated'")[0][0]==1
    assert c.run('SELECT count(*) FROM broker_trial_outbox')[0][0]==2;c.close()
    with lab.client.session_transaction() as s:s['member_code']=code
    assert lab.client.get('/api/offre-decouverte').json['state']['status']=='active'
