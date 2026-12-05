"""Exercise deployed signup code in a disposable schema, with all email transport captured."""
import os,sys,json,re,uuid,hashlib,io,urllib.request,smtplib,html
from pathlib import Path
from urllib.parse import urlparse
os.environ['BECTANSE_SKIP_STARTUP']='1'
os.environ['MARKET_AGENT_RUN_ON_STARTUP']='false'
sys.path.insert(0,'/app');test_root=os.environ.get('CAMPAIGN_TEST_ROOT','/app');sys.path.insert(0,test_root);os.chdir(test_root)
import pg8000.native
OriginalConnection=pg8000.native.Connection
u=urlparse(os.environ['DATABASE_URL'])
params=dict(user=u.username,password=u.password,host=u.hostname,port=u.port or 5432,database=u.path.lstrip('/'),ssl_context=True)
admin=OriginalConnection(**params)
schema='qa_signup_'+uuid.uuid4().hex[:12]
q=lambda x:'"'+x.replace('"','""')+'"'
results=[];outbound=[];mail_fail=False
class FakeResponse(io.BytesIO):
 status=201;status_code=201;ok=True
 def __init__(self):super().__init__(b'{"messageId":"qa-captured","ok":true,"id":1}')
 def json(self):return {'messageId':'qa-captured','ok':True,'id':1}
 def raise_for_status(self):pass
 def getcode(self):return 201

def capture(url,*args,**kwargs):
 target=getattr(url,'full_url',str(url)); data=getattr(url,'data',None) or kwargs.get('data') or kwargs.get('json')
 if isinstance(data,(bytes,str)):
  try:data=json.loads(data)
  except Exception:data={}
 outbound.append({'url':target,'data':data})
 if mail_fail:raise OSError('QA delivery failure')
 return FakeResponse()
urllib.request.urlopen=capture
import requests
requests.sessions.Session.request=lambda self,method,url,**kw:capture(url,**kw)
smtplib.SMTP=lambda *a,**k:(_ for _ in ()).throw(RuntimeError('QA SMTP disabled'))
smtplib.SMTP_SSL=smtplib.SMTP
try:
 admin.run('CREATE SCHEMA '+q(schema))
 tables=admin.run("SELECT tablename FROM pg_tables WHERE schemaname='public'")
 for (table,) in tables:
  admin.run('CREATE TABLE '+q(schema)+'.'+q(table)+' (LIKE public.'+q(table)+' INCLUDING ALL)')
 # Give cloned serial defaults their own sequences; never increment production sequences.
 serials=admin.run("SELECT table_name,column_name,column_default FROM information_schema.columns WHERE table_schema=:s AND column_default LIKE 'nextval(%'",s=schema)
 for table,col,default in serials:
  seq=table+'_'+col+'_qa_seq'
  admin.run('CREATE SEQUENCE '+q(schema)+'.'+q(seq))
  admin.run('ALTER TABLE '+q(schema)+'.'+q(table)+' ALTER COLUMN '+q(col)+" SET DEFAULT nextval('"+q(schema)+'.'+q(seq)+"'::regclass)")
 class IsolatedConnection(OriginalConnection):
  def __init__(self,*a,**kw):
   super().__init__(*a,**kw)
   super().run('SET search_path TO '+q(schema))
   super().run("SET statement_timeout='10s'")
  def run(self,sql,*a,**kw):
   if re.search(r'\bpublic\s*\.',sql,re.I):raise RuntimeError('QA blocks explicitly public SQL')
   # Advisory locks are database-wide, unlike the disposable QA schema.
   # Keep the real locking behavior without contending with the live FX worker.
   for function in ('pg_try_advisory_lock','pg_advisory_unlock'):
    sql=sql.replace(function+'(726301,1)',function+"(hashtext('"+schema+"'),1)")
   return super().run(sql,*a,**kw)
 pg8000.native.Connection=IsolatedConnection
 import app as mod
 mod.app.config['TESTING']=True
 c=mod.get_conn()
 from campaign_signup import ensure_schema
 ensure_schema(c)
 from broker_trial import ensure_trial_schema,BROKER_URL
 ensure_trial_schema(c)
 c.run("INSERT INTO broker_discovery_links(id,label,created_by,is_campaign) VALUES('campaign-accesgratuit','QA campaign','qa',TRUE) ON CONFLICT(id) DO NOTHING")
 origin='https://acces.bectanse-academie.com';headers={'Origin':origin,'Sec-Fetch-Site':'same-origin'}
 client=mod.app.test_client()
 def check(label,ok,**detail):
  results.append({'test':label,'passed':bool(ok),**detail})
  if not ok:raise AssertionError(label+': '+str(detail))
 def get(path,cl=client,**kw):return cl.get(path,base_url=origin,**kw)
 def post(path,data,cl=client,**kw):
  if path=='/decouverte/commencer' and data.get('consent')=='yes':data={'telephone':'06 12 34 56 78','phone_country':'FR',**data}
  return cl.post(path,data=data,base_url=origin,headers=headers,**kw)
 def csrf(r):return re.search(r'name="csrf" value="([^"]+)"',r.text).group(1)
 def verification_url():
  emails=[x for x in outbound if isinstance(x['data'],dict) and '/explorer/confirmer/' in (x['data'].get('htmlContent') or x['data'].get('html',''))]
  check('confirmation_email_generated',bool(emails))
  return re.search(r'https://[^/]+/explorer/confirmer/[A-Za-z0-9_-]+',(emails[-1]['data'].get('htmlContent') or emails[-1]['data'].get('html',''))).group(0)

 from concurrent.futures import ThreadPoolExecutor
 import time
 rt=mod.campaign_signup_runtime
 def submit(email='qa-campaign@example.invalid',**extra):
  cl=mod.app.test_client();r=get('/decouverte/commencer',cl=cl)
  check('direct_signup_works',r.status_code==200)
  fields={'csrf':csrf(r),'prenom':'Élodie','nom':"D’Angelo",'email':email,'consent':'yes','telephone':'0612345678','phone_country':'FR',**extra}
  return cl,post('/decouverte/commencer',fields,cl=cl)
 def token_for(email):
  row=c.run("SELECT payload FROM campaign_mail_outbox WHERE kind='verification' ORDER BY id DESC")
  return next(urlparse(json.loads(mod._decrypt_value(x[0]))[2]).path for x in row if json.loads(mod._decrypt_value(x[0]))[0]==email)
 cl,r=submit(nom='');check('surname_required',r.status_code==400)
 cl,r=submit(telephone='123');check('invalid_phone_rejected',r.status_code==400)
 cl,r=submit(email='qa@@example.invalid');check('email_rejected',r.status_code==400)
 cl,r=submit();check('queued_signup',r.status_code==200 and 'en cours' in r.text)
 check('no_sync_transport',not outbound)
 check('no_member_before_confirmation',c.run('SELECT COUNT(*) FROM members')[0][0]==0)
 first=token_for('qa-campaign@example.invalid')
 cl,r=submit();second=token_for('qa-campaign@example.invalid')
 mail_fail=True;rt['tick']();mail_fail=False
 check('failed_mail_retained',c.run("SELECT COUNT(*) FROM campaign_mail_outbox WHERE status='pending' AND attempts=1")[0][0]==1)
 owner=mod.app.test_client();r=get(first,cl=owner);check('prior_link_survives_failed_resend',r.status_code==302)
 m=c.run("SELECT code,first_name,last_name,telephone,access_level,copy_actif FROM members WHERE email='qa-campaign@example.invalid'")[0];code=m[0]
 check('identity_saved',m[1:]==['Élodie',"D’Angelo",'+33612345678','explorer',False])
 r=get(first,cl=owner);check('same_session_retry',r.status_code==302)
 r=get(first,cl=mod.app.test_client());check('consumed_link_guides_login',r.status_code==200 and 'déjà confirmé' in r.text)
 r=get(second,cl=mod.app.test_client());check('other_valid_token_reuses_account',r.status_code==302 and c.run('SELECT COUNT(*) FROM members')[0][0]==1)
 # Marketing failures never break confirmation or consume the token prematurely.
 old_marketing=mod.upsert_marketing_contact_for_member
 mod.upsert_marketing_contact_for_member=lambda *a,**k:(_ for _ in ()).throw(RuntimeError('QA marketing outage'))
 cl,r=submit(email='qa-marketing@example.invalid');r=get(token_for('qa-marketing@example.invalid'),cl=cl)
 check('marketing_outage_does_not_break_confirmation',r.status_code==302)
 mod.upsert_marketing_contact_for_member=old_marketing
 cl,r=submit(email='qa-rollback@example.invalid');path=token_for('qa-rollback@example.invalid');old_create=mod._create_or_reuse_explorer
 def crash(*a,**kw):old_create(*a,**kw);raise RuntimeError('QA crash after insert')
 mod._create_or_reuse_explorer=crash;r=get(path,cl=cl);mod._create_or_reuse_explorer=old_create
 check('confirmation_rolls_back',r.status_code==503 and c.run("SELECT COUNT(*) FROM members WHERE email='qa-rollback@example.invalid'")[0][0]==0)
 r=get(path,cl=cl);check('confirmation_retry_recovers',r.status_code==302)
 cl,r=submit(email='qa-race@example.invalid');path=token_for('qa-race@example.invalid')
 with ThreadPoolExecutor(max_workers=8) as pool:responses=list(pool.map(lambda _:get(path,cl=mod.app.test_client()),range(8)))
 check('eight_concurrent_confirmations_one_account',c.run("SELECT COUNT(*) FROM members WHERE email='qa-race@example.invalid'")[0][0]==1 and all(r.status_code in (200,302) for r in responses))
 # Per-address limit applies across the root and campaign forms.
 for i in range(5):
  r=post('/',{'code':'BCT-DEMO2026','demo_prenom':'QA','demo_nom':'Rate','demo_email':'qa-limit@example.invalid','demo_consent':'yes','telephone':'0612345678','phone_country':'FR'},cl=mod.app.test_client())
  check('root_request_'+str(i),r.status_code==200)
 cl,r=submit(email='qa-limit@example.invalid');check('shared_email_rate_limit',r.status_code==429)
 r=post('/',{'code':'BCT-DEMO2026','demo_prenom':'QA','demo_nom':'Rate','demo_email':'qa@@example.invalid','demo_consent':'yes','telephone':'0612345678','phone_country':'FR'},cl=mod.app.test_client());check('root_email_validation',r.status_code==400)
 # Worker delivery resumes after transport outage, no sending lease is left stuck.
 c.run("UPDATE campaign_mail_outbox SET retry_at=NOW()")
 rt['tick'](50)
 check('mail_recovery',c.run("SELECT COUNT(*) FROM campaign_mail_outbox WHERE kind='verification' AND status='sent'")[0][0]>0)
 check('no_stuck_lease',c.run("SELECT COUNT(*) FROM campaign_mail_outbox WHERE status='sending'")[0][0]==0)
 # Duplicate writes outside the signup handler are rejected by the DB.
 try:
  c.run("INSERT INTO members(code,nom,email,capital) VALUES('BCT-QA-DUPLICATE','QA','qa-campaign@example.invalid','0')");blocked=False
 except Exception as exc:blocked='23505' in str(exc)
 check('database_rejects_duplicate_email',blocked)
 # Real HTTP progression on isolated DB, with transports captured.
 r=get('/decouverte/commencer',cl=owner)
 r=post('/decouverte/commencer',{'csrf':csrf(r),'action':'claim'},cl=owner);check('claim_creates_trial',r.status_code==302)

 svc_live=mod.broker_trial_runtime['service']
 original_trial=svc_live.state(code)
 original_path=urlparse(svc_live.invitation_url(original_trial)).path
 def check_links(expected):
  fresh=mod.app.test_client()
  with fresh.session_transaction(base_url=origin) as sess:sess['member_code']=code
  for path in [original_path,original_path+'/connexion','/offre-decouverte','/decouverte/commencer']:
   r=get(path,cl=fresh,follow_redirects=True)
   check('link_'+expected+'_'+path.split('/')[1],r.status_code==200)
  r=get('/api/offre-decouverte',cl=fresh)
  check('current_stage_'+expected,r.status_code==200 and r.json['state']['status']==expected)
  # Actual login preserves a direct dossier destination across session.clear().
  logged_out=mod.app.test_client();r=get('/offre-decouverte',cl=logged_out)
  check('login_required_'+expected,r.status_code==302 and r.location=='/')
  r=post('/',{'code':code},cl=logged_out,follow_redirects=True)
  check('login_resumes_'+expected,r.status_code==200 and r.request.path=='/offre-decouverte')
 check_links('invited')
 for page_path in ['/explorer','/accueil','/offre-decouverte']:
  r=get(page_path,cl=owner,follow_redirects=True)
  check('explorer_page_'+page_path,r.status_code==200)
 r=get('/api/offre-decouverte',cl=owner);check('prefilled_identity',r.json['state']['first_name']=='Élodie' and r.json['state']['phone']=='+33612345678');mt=r.json['csrf']
 r=owner.post('/offre-decouverte/ouvrir-broker',data={},base_url=origin,headers=headers,follow_redirects=False)
 check('broker_link_missing_csrf_denied',r.status_code==403)
 r=owner.post('/offre-decouverte/ouvrir-broker',data={'csrf':mt},base_url=origin,headers=headers,follow_redirects=False)
 check('broker_link_is_csrf_protected_post',r.status_code==303 and r.location==BROKER_URL)
 opened=c.run('SELECT broker_opened_at FROM broker_trials WHERE member_code=:code',code=code)[0][0]
 check('broker_link_click_is_audited',opened is not None)
 subject,mail=svc_live.email_content(svc_live.state(code),'invited')
 check('broker_invitation_email_has_direct_link','Créer mon compte broker' in mail and BROKER_URL in html.unescape(mail))
 c.run("UPDATE broker_trials SET invited_at=NOW()-INTERVAL '25 hours' WHERE member_code=:code",code=code)
 svc_live.sweep()
 queued=c.run("SELECT 1 FROM broker_trial_outbox WHERE trial_id=:id AND event='broker_reminder_1d'",id=original_trial['id'])
 check('broker_reminder_queued_after_one_day',bool(queued))
 def member_action(action,data):return owner.post('/api/offre-decouverte/'+action,json=data,base_url=origin,headers={**headers,'X-CSRF-Token':mt})
 r=member_action('request_deposit',{'deposit_confirmed':True});check('deposit_before_referral_denied',r.status_code==409)
 ref={'first_name':'Élodie','last_name':"D’Angelo",'broker_email':'qa-campaign@example.invalid','broker_reference':'QA-REF-CAMPAIGN','phone':'+33612345678','documents_verified':True}
 r=member_action('request_referral',ref);check('http_referral_submission',r.status_code==200)
 c.run("UPDATE broker_trials SET invited_at=NOW()-INTERVAL '4 days' WHERE member_code=:code",code=code)
 svc_live.sweep()
 stopped=c.run("SELECT 1 FROM broker_trial_outbox WHERE trial_id=:id AND event='broker_reminder_3d'",id=original_trial['id'])
 check('broker_reminders_stop_after_referral',not stopped)
 check_links('referral_pending')
 anon=mod.app.test_client();r=get('/admin/api/essais-broker',cl=anon);check('anonymous_admin_denied',r.status_code==403)
 r=get('/admin/api/essais-broker',cl=owner);check('member_admin_denied',r.status_code==403)
 adm=mod.app.test_client()
 with adm.session_transaction(base_url=origin) as sess:sess['admin_authenticated']=True;sess['admin_authenticated_at']=time.time()
 r=get('/admin/essais-broker',cl=adm);check('admin_template_renders',r.status_code==200)
 for page_path in ['/admin-panel','/admin/essais-broker','/admin/candidatures']:
  r=get(page_path,cl=adm,follow_redirects=True)
  check('admin_page_'+page_path,r.status_code==200)
 admin_fresh=mod.app.test_client()
 target='/admin/essais-broker?dossier='+original_trial['id']
 r=get(target,cl=admin_fresh,headers={'Accept':'text/html'},follow_redirects=True)
 check('admin_login_preserves_dossier_destination',r.status_code==200 and original_trial['id'] in r.text)
 r=post('/admin-panel/login',{'key':mod.ADMIN_KEY,'next':target},cl=admin_fresh,follow_redirects=True)
 check('admin_authenticated_returns_to_dossier',r.status_code==200 and r.request.args.get('dossier')==original_trial['id'])
 with adm.session_transaction(base_url=origin) as sess:at=sess['broker_trial_csrf']
 def admin_action(action,data):return adm.post('/admin/api/essais-broker/'+code+'/'+action,json=data,base_url=origin,headers={**headers,'X-CSRF-Token':at})
 r=adm.post('/admin/api/essais-broker/'+code+'/activate',json={},base_url=origin,headers=headers);check('admin_missing_csrf_denied',r.status_code==403)
 r=admin_action('confirm_referral',{'account_matches':True,'affiliate_confirmed':False,'documents_verified':True});check('missing_admin_check_denied',r.status_code==400)
 r=admin_action('correct_referral',{'note':'QA corriger la référence'});check('admin_correction',r.status_code==200)
 check_links('referral_correction')
 r=member_action('request_referral',ref);check('resubmit_correction',r.status_code==200)
 r=admin_action('confirm_referral',{'account_matches':True,'affiliate_confirmed':True,'documents_verified':True});check('admin_referral_confirmed',r.status_code==200 and r.json['state']['status']=='deposit_ready')
 check_links('deposit_ready')
 r=member_action('request_deposit',{'deposit_confirmed':True});check('http_deposit_request',r.status_code==200)
 check_links('deposit_pending')
 activation={'account_matches':True,'affiliate_confirmed':True,'documents_verified':True,'deposit_reference':'QA-DEP-TEST','deposit_amount_cents':35000,'deposit_currency':'EUR','deposit_operations':1}
 for key,value in [('deposit_amount_cents',34999),('deposit_operations',2),('deposit_currency','USD')]:
  r=admin_action('activate',{**activation,key:value});check('reject_'+key,r.status_code==400)
 r=admin_action('activate',activation);check('admin_activation',r.status_code==200 and r.json['state']['status']=='active')
 check_links('active')
 for page_path in ['/accueil','/offre-decouverte']:
  r=get(page_path,cl=owner,follow_redirects=True)
  check('active_page_'+page_path,r.status_code==200)
 times=c.run('SELECT approved_at,ends_at FROM broker_trials WHERE member_code=:code',code=code)[0]
 check('exact_fifteen_days',(times[1]-times[0]).total_seconds()==15*86400)
 r=admin_action('activate',activation);check('duplicate_activation_no_extension',c.run('SELECT ends_at FROM broker_trials WHERE member_code=:code',code=code)[0][0]==times[1])
 check('academy_unlocked',mod._member_has_academy_access(mod.get_member(code)))
 check('trading_not_enabled',mod.get_member(code)['copy_actif'] is False)
 # More than 200 accounts: the last one remains searchable and accessible via pagination.
 for i in range(230):
  c.run("INSERT INTO members(code,nom,email,capital,access_level,actif,copy_actif,email_verified_at) VALUES(:code,:nom,:email,'0','explorer',TRUE,FALSE,NOW())",code='BCT-QAPAGE'+str(i),nom='Pagination '+str(i),email='qa-page-'+str(i)+'@example.invalid')
 r=get('/admin/api/essais-broker?candidate_page=5',cl=adm);check('candidate_pagination_over_200',r.status_code==200 and len(r.json['candidates'])>0 and r.json['candidate_total']>=230)
 r=get('/admin/api/essais-broker?candidate_q=qa-page-229',cl=adm);check('server_candidate_search',r.json['candidate_total']==1)
 from broker_trial import BrokerTrialService
 svc=BrokerTrialService(mod.get_conn,lambda *a,**k:{'ok':True},lambda *a,**k:True,origin=origin)
 for i in range(205):svc.invite('BCT-QAPAGE'+str(i),'qa-admin')
 r=get('/admin/api/essais-broker?page=5',cl=adm);check('trial_pagination_over_200',r.status_code==200 and r.json['total']>=206 and len(r.json['trials'])>0)
 r=get('/admin/api/essais-broker?q=BCT-QAPAGE204',cl=adm);check('server_trial_search',r.json['total']==1)
 last_id=svc.state('BCT-QAPAGE204')['id']
 r=get('/admin/api/essais-broker?filter=action&page=5&trial_id='+last_id,cl=adm)
 check('admin_deep_link_ignores_page_filter',r.status_code==200 and len(r.json['trials'])==1 and r.json['trials'][0]['id']==last_id)
 # Team-reviewed deposits must not depend on a member clicking request_deposit.
 # This suite runs inside a disposable schema and captures all outbound mail.
 for index,deposit_stage in enumerate(('deposit_ready','deposit_correction')):
  deposit_code='BCT-QAPAGE'+str(index)
  def deposit_review(action,data):
   return adm.post('/admin/api/essais-broker/'+deposit_code+'/'+action,json=data,base_url=origin,headers={**headers,'X-CSRF-Token':at})
  evidence={**activation,'deposit_reference':'QA-TEAM-DEPOSIT-'+str(index)}
  r=deposit_review('activate',evidence);check('team_deposit_requires_referral_'+deposit_stage,r.status_code==409)
  svc.member_action(deposit_code,'request_referral',{**ref,'broker_email':'qa-page-'+str(index)+'@example.invalid','broker_reference':'QA-TEAM-ACCOUNT-'+str(index)})
  r=deposit_review('confirm_referral',{'account_matches':True,'affiliate_confirmed':True,'documents_verified':True})
  check('team_referral_ready_'+deposit_stage,r.status_code==200)
  if deposit_stage=='deposit_correction':
   r=deposit_review('correct_deposit',{'note':'QA préciser la référence du dépôt'})
   check('team_can_request_deposit_clarification',r.status_code==200)
  r=get('/admin/api/essais-broker?filter=deposit&q='+deposit_code,cl=adm)
  check('pending_deposit_filter_'+deposit_stage,r.status_code==200 and r.json['total']==1 and r.json['trials'][0]['status']==deposit_stage)
  check('no_member_declaration_'+deposit_stage,svc.state(deposit_code)['deposit_requested_at'] is None)
  r=deposit_review('activate',{**evidence,'deposit_amount_cents':34999})
  check('team_deposit_minimum_'+deposit_stage,r.status_code==400)
  r=deposit_review('activate',evidence)
  check('team_deposit_activation_'+deposit_stage,r.status_code==200 and r.json['state']['status']=='active')
  end=svc.state(deposit_code)['ends_at']
  r=deposit_review('activate',evidence)
  check('team_deposit_no_extension_'+deposit_stage,r.status_code==200 and svc.state(deposit_code)['ends_at']==end)
  audit=c.run("SELECT details FROM broker_trial_events WHERE trial_id=:id AND event='activated'",id=svc.state(deposit_code)['id'])
  check('team_deposit_audited_'+deposit_stage,len(audit)==1 and audit[0][0]['from']==deposit_stage and audit[0][0]['review_source']=='team_review')
  r=get('/admin/api/essais-broker?filter=deposit&q='+deposit_code,cl=adm)
  check('activated_leaves_pending_deposits_'+deposit_stage,r.json['total']==0)
 # Ownership is enforced even when the visitor carries another invitation.
 wrong=mod.app.test_client()
 with wrong.session_transaction(base_url=origin) as sess:sess['member_code']='BCT-QAPAGE204'
 r=get(original_path,cl=wrong)
 check('other_account_cannot_open_personal_link',r.status_code==403 and 'personnelle' in r.text)
 with wrong.session_transaction(base_url=origin) as sess:wrong_csrf=sess['broker_trial_csrf']
 r=post(original_path+'/connexion',{'csrf':wrong_csrf},cl=wrong)
 check('explicit_account_switch',r.status_code==302 and r.location=='/')
 r=post('/',{'code':code},cl=wrong,follow_redirects=True)
 check('switch_returns_to_original_dossier',r.status_code==200 and r.request.path=='/offre-decouverte')
 for stage in ['deposit_correction','rejected','revoked']:
  c.run('UPDATE broker_trials SET status=:stage WHERE member_code=:code',stage=stage,code=code)
  check_links(stage)
 c.run("UPDATE broker_trials SET status='active' WHERE member_code=:code",code=code)

 c.run("UPDATE broker_trials SET approved_at=NOW()-INTERVAL '16 days',ends_at=NOW()-INTERVAL '1 day' WHERE member_code=:code",code=code)
 c.run("UPDATE members SET broker_trial_until=NOW()-INTERVAL '1 second' WHERE code=:code",code=code)
 check('expired_access_denied',not mod._member_has_academy_access(mod.get_member(code)))
 svc.sweep();check('expired_returns_explorer',mod.get_member(code)['access_level']=='explorer')
 check_links('expired')
 from runtime_snapshots import DDL as snapshot_ddl,read as snapshot_read,write as snapshot_write
 c.run(snapshot_ddl)
 snapshot_write('qa-only',{'observed_at':2,'events':[]})
 snapshot_write('qa-only',{'observed_at':1,'events':[{'title':'obsolete'}]})
 check('shared_snapshot_does_not_regress',snapshot_read('qa-only')['observed_at']==2)
 # FX observation is additive: never changes eligibility, access or delivery intents.
 from broker_affiliation import AffiliationService,assess
 check('fx_default_off',c.run('SELECT mode FROM broker_affiliation_settings WHERE id=1')==[['off']])
 before_fx={table:c.run('SELECT * FROM '+table+' ORDER BY 1') for table in ('members','broker_trials','broker_trial_events','broker_trial_outbox')}
 os.environ['FX_AFFILIATION_CONTRACT']=json.dumps({'rows':'rows','total':'total','trader_id':'id','name':'name','broker':'broker'})
 os.environ['FX_AFFILIATION_BROKER']='qa-only'
 class FakeFX:
  def get(self,*a,**kw):return {'rows':[],'total':0}
 fx=AffiliationService(mod.get_conn,FakeFX)
 fx.settings('observe','qa');fx.sync('qa')
 check('fx_observation_changes_no_business_data',all(c.run('SELECT * FROM '+table+' ORDER BY 1')==rows for table,rows in before_fx.items()))
 check('fx_observation_logged',fx.status()['runs'][0][1]=='success')
 fx.settings('off','qa')
 check('fx_manual_mode_restored',fx.status()['mode']=='off')
 fx_trial={'first_name':'Jean','last_name':'Dupont','broker_reference':''}
 fx_row={'trader_id':'qa-123','name':'Jean Dupont','first_deposit':'350.00','currency':'USD','deposit_reference':'qa-tx'}
 check('fx_usd_never_counts_as_eur',assess(fx_trial,[fx_row],set())[0]=='deposit_review')
 check('fx_homonyms_require_manual',assess(fx_trial,[fx_row,fx_row],set())[0]=='ambiguous')
 print('QA_RESULT '+json.dumps({'tests':results,'passed':len(results)},ensure_ascii=False))
 c.close()
except Exception:
 print('QA_PARTIAL '+json.dumps(results));print('QA_OUTBOUND '+json.dumps([{'url':x['url'],'keys':list(x['data']) if isinstance(x['data'],dict) else str(type(x['data']))} for x in outbound]));raise
finally:
 pg8000.native.Connection=OriginalConnection
 admin.run('DROP SCHEMA '+q(schema)+' CASCADE');admin.close()
 print('QA_SCHEMA_REMOVED')
