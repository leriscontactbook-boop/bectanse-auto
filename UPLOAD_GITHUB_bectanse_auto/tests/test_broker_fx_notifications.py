from concurrent.futures import ThreadPoolExecutor
from test_broker_affiliation import lab,seed,automatic,age_sync,ROW
from broker_fx_notifications import observe,dispatch,message
from broker_trial import transaction

def row(count=0,amount=0,trader='bw-1'):
 return dict(trader_id=trader,name='Jean Dupont',deposit_count=count,first_deposit=amount,currency=None)
def snapshot(lab,rows):
 with transaction(lab.conn) as c:observe(c,rows)
def jobs(lab):
 c=lab.conn();r=c.run('SELECT kind,status FROM broker_fx_notifications ORDER BY id');c.close();return r

def test_baseline_silent_then_new_registration_and_deposit_once(lab):
 snapshot(lab,[row(1,400)]);assert jobs(lab)==[]
 snapshot(lab,[row(1,400),row(1,350,'bw-2')]);snapshot(lab,[row(1,400),row(1,350,'bw-2')])
 assert jobs(lab)==[['registration','pending'],['deposit','pending']]
 snapshot(lab,[row(2,400),row(1,350,'bw-2')]);assert len(jobs(lab))==3
 snapshot(lab,[row(0,0)]);snapshot(lab,[row(2,400)]);assert len(jobs(lab))==3

def test_existing_zero_to_positive_without_currency(lab):
 snapshot(lab,[row()]);snapshot(lab,[row(1,378.49)]);snapshot(lab,[row(1,378.49)])
 assert jobs(lab)==[['deposit','pending']]

def test_unknown_count_then_count_backfill_not_second_alert(lab):
 snapshot(lab,[row(None,0)]);snapshot(lab,[row(None,350)]);snapshot(lab,[row(1,350)])
 assert jobs(lab)==[['deposit','pending']]

def test_parallel_dispatch_claim_and_uncertain_never_retried(lab):
 automatic(lab);snapshot(lab,[]);snapshot(lab,[row()]);calls=[]
 def send(text,chat):calls.append(text);return {'status':'uncertain','error':'delivery_uncertain'}
 with ThreadPoolExecutor(2) as pool:list(pool.map(lambda _:dispatch(lab.conn,'test-team',send),range(2)))
 dispatch(lab.conn,'test-team',send)
 assert len(calls)==1 and jobs(lab)==[['registration','uncertain']]
 assert 'Jean Dupont' in calls[0]

def test_sent_once_and_mode_off_preserves_pending(lab):
 snapshot(lab,[]);snapshot(lab,[row()]);calls=[]
 def send(text,chat):calls.append(text);return {'status':'sent','message_id':'123'}
 assert dispatch(lab.conn,'test-team',send)==0
 automatic(lab);assert dispatch(lab.conn,'test-team',send)==1
 assert dispatch(lab.conn,'test-team',send)==0 and len(calls)==1

def test_sync_surfaces_deposit_without_activating_access(lab):
 code,tid=seed(lab);a=automatic(lab,dict(ROW,first=378.49,currency=None,count=1));a.sync();age_sync(lab);a.sync()
 c=lab.conn();assert c.run('SELECT status FROM broker_trials')==[['deposit_ready']]
 assert c.run('SELECT access_level FROM members')==[['explorer']];c.close()
 response=lab.client.get('/admin/api/essais-broker?filter=action').json
 assert response['detected_count']==1 and response['trials'][0]['affiliation']['details']['deposit_seen']

def test_first_amount_not_mislabelled_latest_or_eur():
 text=message({'kind':'deposit','name':'Jean Dupont','trader_id':'bw-1','details':{'first_deposit':378.49,'currency':None,'deposit_count':2}})
 assert 'Premier dépôt' in text and 'devise non fournie' in text and 'pas nécessairement' in text
