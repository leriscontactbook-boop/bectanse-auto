import uuid
import pytest
from test_broker_affiliation import lab,seed,automatic,age_sync
from broker_contacts import ContactService,phone_number,draft
from broker_trial import TrialError, BROKER_URL


def svc(lab):return ContactService(lab.conn,'https://example.invalid')
def payload(s,tid,**changes):
    ctx=s.context(tid)
    return dict(dict(id=str(uuid.uuid4()),phone='+33612345678',message=ctx['message'],version=ctx['version'],stage=ctx['stage'],override=False),**changes)

@pytest.mark.parametrize('bad',['0612345678','+3306123','https://evil.invalid','+33612345678?text=x','1234',''])
def test_invalid_phone(bad):
    with pytest.raises(TrialError):phone_number(bad)

def test_phone_format():
    assert phone_number('00 33 6 12 34 56 78')=='33612345678'
    assert phone_number('+1 (505) 649-7950')=='15056497950'

@pytest.mark.parametrize('state',['invited','referral_pending','referral_correction','deposit_ready','deposit_pending','deposit_correction','active','expired','revoked','rejected'])
def test_stage_drafts(state):
    stage,label,msg=draft({'status':state,'nom':'Jean'},None,'https://example.invalid')
    assert stage==state and label and 'Jean' in msg
    if state in ('invited','referral_pending'):
        assert BROKER_URL in msg and '/offre-decouverte' not in msg
    elif state in ('deposit_ready','deposit_pending','deposit_correction'):assert 'https://portal.bullwaves.com/login' in msg and '/offre-decouverte' not in msg
    else:assert '/offre-decouverte' in msg

def test_observed_deposit_never_asks_another_deposit():
    stage,_,msg=draft({'status':'deposit_ready','nom':'Jean'},{'details':{'deposit_seen':True}},'https://example.invalid')
    assert stage=='deposit_detected' and 'Tu n’as pas besoin d’effectuer un nouveau dépôt' in msg

def test_prepare_is_not_sent_and_edit_is_preserved(lab):
    _,tid=seed(lab);s=svc(lab);p=payload(s,tid,message='Bonjour Jean & merci !');r=s.prepare(tid,p,'alice')
    assert 'Bonjour%20Jean%20%26%20merci%20%21' in r['url']
    assert s.prepare(tid,p,'alice')==r
    assert s.context(tid)['summary']['sent_at'] is None
    assert s.context(tid)['summary']['prepared_at'] is not None
    s.finish(tid,r['id'],'sent','alice');s.finish(tid,r['id'],'sent','alice')
    assert s.context(tid)['summary']['sent_at'] is not None
    c=lab.conn();assert c.run("SELECT count(*) FROM broker_trial_events WHERE event='whatsapp_sent'")==[[1]]
    assert c.run('SELECT status FROM broker_trials')==[['invited']];c.close()

def test_team_reservation_and_owner(lab):
    _,tid=seed(lab);s=svc(lab);r=s.prepare(tid,payload(s,tid),'alice')
    with pytest.raises(TrialError,match='préparation'):s.prepare(tid,payload(s,tid,override=True),'bob')
    with pytest.raises(TrialError):s.open(tid,r['id'],'bob')
    with pytest.raises(TrialError):s.finish(tid,r['id'],'sent','bob')
    s.finish(tid,r['id'],'cancelled','alice')
    s.prepare(tid,payload(s,tid),'bob')

def test_recent_contact_requires_explicit_override(lab):
    _,tid=seed(lab);s=svc(lab);r=s.prepare(tid,payload(s,tid),'alice');s.finish(tid,r['id'],'sent','alice')
    with pytest.raises(TrialError,match='24 h'):s.prepare(tid,payload(s,tid),'alice')
    s.prepare(tid,payload(s,tid,override=True),'alice')

def test_changed_stage_rejected_before_preparation_and_open(lab):
    _,tid=seed(lab);s=svc(lab);p=payload(s,tid);r=s.prepare(tid,p,'alice')
    c=lab.conn();c.run("UPDATE broker_trials SET status='deposit_pending',version=version+1");c.close()
    with pytest.raises(TrialError,match='étape'):s.open(tid,r['id'],'alice')
    s.finish(tid,r['id'],'cancelled','alice')
    with pytest.raises(TrialError,match='étape'):s.prepare(tid,dict(p,id=str(uuid.uuid4())),'alice')

def test_expired_reservation_cannot_open_but_can_be_confirmed_late(lab):
    _,tid=seed(lab);s=svc(lab);r=s.prepare(tid,payload(s,tid),'alice')
    c=lab.conn();c.run("UPDATE broker_trial_contacts SET expires_at=NOW()-INTERVAL '1 minute'");c.close()
    with pytest.raises(TrialError):s.open(tid,r['id'],'alice')
    s.finish(tid,r['id'],'sent','alice')

def test_auth_csrf_and_summary(lab):
    _,tid=seed(lab);url='/admin/api/essais-broker/'+tid+'/contact'
    assert lab.app.test_client().get(url).status_code==403
    assert lab.client.get(url).status_code==200
    assert lab.client.post(url+'/prepare',json={}).status_code==403
    r=lab.client.post('/admin/api/essais-broker/contacts/summary',json={'ids':[tid]},headers={'X-CSRF-Token':'test-csrf'})
    assert r.status_code==200 and tid in r.json['contacts']

def test_manual_contact_defers_automatic_deposit_reminder(lab):
    _,tid=seed(lab);a=automatic(lab);a.sync();age_sync(lab,1);a.sync()
    s=svc(lab);r=s.prepare(tid,payload(s,tid),'alice');s.finish(tid,r['id'],'sent','alice')
    lab.service.send_email=lambda *args:True
    a.dispatch()
    c=lab.conn();assert c.run("SELECT status,retry_at>NOW() FROM broker_affiliation_mail WHERE kind='deposit_1d'")==[['pending',True]];c.close()

def test_two_teammates_cannot_reserve_same_client(lab):
    from concurrent.futures import ThreadPoolExecutor
    _,tid=seed(lab);s=svc(lab);a=payload(s,tid);b=payload(s,tid)
    def run(p,actor):
        try:s.prepare(tid,p,actor);return True
        except TrialError:return False
    with ThreadPoolExecutor(2) as pool:
        one=pool.submit(run,a,'alice');two=pool.submit(run,b,'bob')
        assert sorted([one.result(),two.result()])==[False,True]

def test_recent_automatic_email_requires_override(lab):
    _,tid=seed(lab);a=automatic(lab);a.sync();lab.service.send_email=lambda *args:True;a.dispatch()
    s=svc(lab)
    with pytest.raises(TrialError,match='24 h'):s.prepare(tid,payload(s,tid),'alice')
    assert s.context(tid)['summary']['email_at']

def test_expired_unconfirmed_contact_still_warns_team(lab):
    _,tid=seed(lab);s=svc(lab);s.prepare(tid,payload(s,tid),'alice')
    c=lab.conn();c.run("UPDATE broker_trial_contacts SET expires_at=NOW()-INTERVAL '1 minute'");c.close()
    assert s.context(tid)['summary']['prepared_at'] is not None
    assert s.context(tid)['summary']['sent_at'] is None
    with pytest.raises(TrialError,match='24 h'):s.prepare(tid,payload(s,tid),'bob')
    s.prepare(tid,payload(s,tid,override=True),'bob')


@pytest.mark.parametrize('state', ['invited', 'referral_pending', 'deposit_ready'])
def test_campaign_unicode_paragraphs_and_links_survive_preparation(lab,state):
    from urllib.parse import urlsplit, parse_qs
    _,tid=seed(lab)
    c=lab.conn()
    c.run("UPDATE broker_trials SET status=:s,first_name='Élodie' WHERE id=:id",s=state,id=tid)
    c.close()
    s=svc(lab);p=payload(s,tid)
    message=p['message']
    assert message.startswith('Hello Élodie 👋 Comment vas-tu ?\n\n')
    assert len(message.split('\n\n'))==12
    assert '\n' not in message.replace('\n\n','')
    assert all(emoji in message for emoji in ('👋','🎉','🎁','🤝','😊','👉'))
    assert 'L’équipe Bectanse Académie' not in message
    assert len(message)<3000
    assert 'dimanche 13 décembre' in message and '*7 jours pour profiter' in message
    assert 'dimanche 6 décembre' not in message and '13 heures' not in message and '24 heures' not in message
    prepared=s.prepare(tid,p,'alice')
    for url in (prepared['url'],s.open(tid,prepared['id'],'alice')):
        assert urlsplit(url).netloc=='web.whatsapp.com'
        assert urlsplit(url).path=='/send'
        assert parse_qs(urlsplit(url).query)=={'phone':['33612345678'],'text':[message]}
        assert '%0A%0A' in url and '%F0%9F%91%8B' in url
        assert '%25F0' not in url
    assert s.context(tid)['summary']['sent_at'] is None


def test_campaign_uses_full_explicit_first_name():
    _,_,message=draft({'status':'referral_pending','first_name':'Jean Marc','nom':'Jean Marc Dupont'},None,'https://example.invalid')
    assert message.startswith('Hello Jean Marc 👋')
    _,_,message=draft({'status':'referral_pending','member_first_name':'Élodie','nom':'Élodie Dupont'},None,'https://example.invalid')
    assert message.startswith('Hello Élodie 👋')


@pytest.mark.parametrize('state',['deposit_ready','deposit_pending','deposit_correction'])
@pytest.mark.parametrize('details',[{},None,{'deposit_seen':False,'amount_cents':0,'deposit_count':0}])
def test_no_broker_deposit_uses_waiting_message(state,details):
    from broker_contacts import DEPOSIT_MESSAGE
    stage,label,msg=draft({'status':state,'first_name':'Élodie'}, {'details':details}, 'https://example.invalid')
    assert stage==state and label=='Dépôt en attente'
    assert msg==DEPOSIT_MESSAGE.format(first_name='Élodie')


@pytest.mark.parametrize('state',['deposit_ready','deposit_pending','deposit_correction'])
@pytest.mark.parametrize('details',[{'deposit_seen':True},{'amount_cents':32484},{'deposit_count':1}])
def test_any_broker_deposit_evidence_uses_detected_message(state,details):
    from broker_contacts import DEPOSIT_DETECTED_MESSAGE,whatsapp_url
    from urllib.parse import urlsplit,parse_qs
    stage,label,msg=draft({'status':state,'first_name':'Élodie'}, {'details':details}, 'https://example.invalid')
    assert stage=='deposit_detected' and label=='Dépôt détecté, contrôle manuel en attente'
    assert msg==DEPOSIT_DETECTED_MESSAGE.format(first_name='Élodie')
    assert 'effectuer ton premier dépôt' not in msg
    assert len(msg.split('\n\n'))==9
    assert parse_qs(urlsplit(whatsapp_url('33612345678',msg)).query)['text']==[msg]


def test_new_broker_deposit_blocks_previously_prepared_waiting_message(lab):
    import json
    _,tid=seed(lab)
    c=lab.conn();c.run("UPDATE broker_trials SET status='deposit_pending' WHERE id=:id",id=tid);c.close()
    s=svc(lab);p=payload(s,tid);prepared=s.prepare(tid,p,'alice')
    c=lab.conn()
    c.run("INSERT INTO broker_affiliation_cases(trial_id,details) VALUES(:id,CAST(:d AS JSONB)) ON CONFLICT(trial_id) DO UPDATE SET details=EXCLUDED.details",d=json.dumps({'deposit_seen':True}),id=tid)
    c.close()
    assert s.context(tid)['stage']=='deposit_detected'
    with pytest.raises(TrialError,match='étape'):s.open(tid,prepared['id'],'alice')
