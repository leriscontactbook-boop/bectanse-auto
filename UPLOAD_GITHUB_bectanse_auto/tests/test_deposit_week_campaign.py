from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import pytest
from test_broker_affiliation import lab
from deposit_week_campaign import KEY, END, PARIS, ensure_schema, stage_now, render, cycle, eligible

NOW=datetime(2026,12,7,10,tzinfo=PARIS)

def setup(lab):
    code=lab.seed(); c=lab.conn();ensure_schema(c)
    c.run("UPDATE broker_affiliation_settings SET mode='observe'")
    c.run('''CREATE TABLE marketing_contacts(member_code TEXT,email TEXT,unsubscribed_at TIMESTAMP)''')
    c.run('''CREATE TABLE marketing_legacy_leads(email TEXT,status TEXT,unsubscribed_at TIMESTAMP)''')
    c.run('''CREATE TABLE marketing_email_log(id BIGSERIAL PRIMARY KEY,member_code TEXT,recipient_email TEXT,
        journey TEXT,stage TEXT,reference_key TEXT,subject TEXT,status TEXT,due_at TIMESTAMP,
        created_at TIMESTAMP DEFAULT NOW(),sent_at TIMESTAMP,provider_message_id TEXT,error TEXT)''')
    email=code.lower()+'@example.invalid'
    tid=c.run('SELECT id FROM broker_trials WHERE member_code=:code',code=code)[0][0]
    c.run('''INSERT INTO broker_affiliation_cases(trial_id,verdict,trader_id,details,checked_at)
        VALUES(:tid,'deposit_waiting','test-trader','{"deposit_seen":false,"amount_cents":0,"deposit_count":0}',:now)''',tid=tid,now=NOW)
    c.run('INSERT INTO deposit_week_audience(campaign,email,member_code,trial_id) VALUES(:key,:email,:code,:tid)',key=KEY,email=email,code=code,tid=tid)
    c.run('UPDATE deposit_week_campaign SET enabled=TRUE WHERE campaign=:key',key=KEY)
    c.close();return code,email,tid

def send(lab,fn=None,now=NOW):
    return cycle(lab.conn,lambda *a,**kw:'test-token',fn or (lambda *a:dict(ok=True,message_id='test-id')),now=now)

def test_schedule_and_expiry():
    assert stage_now(NOW)==0
    assert stage_now(datetime(2026,12,9,10,tzinfo=PARIS))==1
    assert stage_now(datetime(2026,12,11,10,tzinfo=PARIS))==2
    assert stage_now(datetime(2026,12,13,10,tzinfo=PARIS))==3
    for now in [NOW.replace(hour=8),END,END+timedelta(days=1),NOW.replace(day=6)]:assert stage_now(now) is None

def test_copy_links_spacing_and_no_character_icons():
    for i in range(4):
        subject,body=render('Jean <test>',i,'https://example.invalid/unsubscribe')
        assert '13 décembre' in body and 'https://portal.bullwaves.com/login' in body
        assert 'Jean &lt;test&gt;' in body and 'margin:0 0 22px' in body
        assert 'Me désinscrire' in body and 'ne le refais pas' in body
        assert not any(ord(char)>0xFFFF for char in body)

def test_single_delivery_and_parallel_dedup(lab):
    setup(lab);calls=[]
    with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(lambda _:send(lab,lambda *a:calls.append(a) or dict(ok=True)),range(2)))
    assert len(calls)==1
    assert send(lab)['sent']==0

@pytest.mark.parametrize('kind',['deposit','unknown','stale','paused','active','unsubscribe','duplicate_active','review_zero'])
def test_live_eligibility(lab,kind):
    code,email,tid=setup(lab);c=lab.conn()
    if kind=='deposit':c.run("UPDATE broker_affiliation_cases SET details=' {\"deposit_seen\":true,\"amount_cents\":35000,\"deposit_count\":1}'")
    if kind=='unknown':c.run("UPDATE broker_affiliation_cases SET details='{}'")
    if kind=='stale':c.run('UPDATE broker_affiliation_cases SET checked_at=:old',old=NOW-timedelta(minutes=6))
    if kind=='paused':c.run('UPDATE broker_affiliation_cases SET paused=TRUE')
    if kind=='active':c.run("UPDATE members SET access_level='broker_trial'")
    if kind=='unsubscribe':c.run('INSERT INTO marketing_contacts(email,unsubscribed_at) VALUES(:email,NOW())',email=email)
    if kind=='duplicate_active':c.run("INSERT INTO members(code,email,access_level) VALUES('duplicate',:email,'member')",email=email)
    if kind=='review_zero':c.run("UPDATE broker_affiliation_cases SET verdict='deposit_review'")
    c.close();assert send(lab)['sent']==(1 if kind=='review_zero' else 0)

def test_uncertain_send_never_replayed_even_next_stage(lab):
    setup(lab);calls=[]
    def timeout(*a):calls.append(a);raise TimeoutError()
    assert send(lab,timeout)['uncertain']==1
    assert send(lab,timeout)['sent']==0
    later=NOW.replace(day=9)
    c=lab.conn();c.run('UPDATE broker_affiliation_cases SET checked_at=:now',now=later);c.close()
    assert send(lab,timeout,now=later)['sent']==0 and len(calls)==1

def test_no_catchup_burst_and_stops_when_disabled(lab):
    setup(lab);later=NOW.replace(day=13)
    c=lab.conn();c.run('UPDATE broker_affiliation_cases SET checked_at=:now',now=later);c.close()
    calls=[];assert send(lab,lambda *a:calls.append(a) or dict(ok=True),now=later)['stage']==4
    assert len(calls)==1 and 'Dernier jour' in calls[0][2]
    c=lab.conn();c.run('UPDATE deposit_week_campaign SET enabled=FALSE');c.close()
    assert send(lab)['paused']

def test_four_distinct_stages_then_expiry(lab):
    setup(lab);calls=[]
    for day in (7,9,11,13):
        moment=NOW.replace(day=day)
        c=lab.conn();c.run('UPDATE broker_affiliation_cases SET checked_at=:now',now=moment);c.close()
        assert send(lab,lambda *a:calls.append(a) or dict(ok=True),now=moment)['sent']==1
        assert send(lab,now=moment)['sent']==0
    assert len(calls)==4 and len({a[2] for a in calls})==4
    assert send(lab,now=END)['outside_window']
