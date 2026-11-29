"""Exercise deployed signup code in a disposable schema, with all email transport captured."""
import os,sys,json,re,uuid,hashlib,io,urllib.request,smtplib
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
   return super().run(sql,*a,**kw)
 pg8000.native.Connection=IsolatedConnection
 import app as mod
 mod.app.config['TESTING']=True
 c=mod.get_conn()
 from campaign_signup import ensure_schema
 ensure_schema(c)

 from member_consolidation import consolidate,canonical_code
 import tempfile
 c.run("ALTER TABLE members DISABLE TRIGGER campaign_unique_email")
 c.run("INSERT INTO members(code,nom,capital,email,historique,access_level,actif,copy_actif) VALUES('QA-OLD','QA',0,'qa-merge@example.invalid','[{\"source\":1}]','member',FALSE,FALSE),('QA-KEEP','QA',0,'qa-merge@example.invalid','[{\"source\":2}]','member',FALSE,FALSE)")
 c.run("ALTER TABLE members ENABLE TRIGGER campaign_unique_email")
 for code in ['QA-OLD','QA-KEEP']:
  c.run("INSERT INTO marketing_contacts(member_code,email) VALUES(:code,'qa-merge@example.invalid')",code=code)
  c.run("INSERT INTO renewal_email_log(member_code,expiry_date,stage,status,recipient_email) VALUES(:code,'2026-08-29','expired','sent','qa-merge@example.invalid')",code=code)
 c.run("UPDATE marketing_contacts SET unsubscribed_at=NOW() WHERE member_code='QA-OLD'")
 c.run("INSERT INTO broker_trials(id,member_code,identity_key,invited_by) VALUES('qa-old-invitation','QA-OLD','qa-identity','qa')")
 c.run("INSERT INTO broker_trial_events(trial_id,actor,event) VALUES('qa-old-invitation','qa','invited')")
 from itsdangerous import URLSafeTimedSerializer
 invitation=URLSafeTimedSerializer(mod.app.secret_key,salt='private-broker-invitation-v1').dumps({'trial_id':'qa-old-invitation'})
 old_token=mod._action_token('marketing_preferences',{'member_code':'QA-OLD','email':'qa-merge@example.invalid'})
 old_action=mod._action_token('set_dates',{'code':'QA-OLD'})
 with tempfile.TemporaryDirectory() as directory:
  c.run('BEGIN')
  result=consolidate(c,[('QA-OLD','QA-KEEP')],backup_id='qa-merge',backup_directory=directory,encrypt=mod._encrypt_value,decrypt=mod._decrypt_value)
  c.run('COMMIT')
  assert canonical_code(c,'qa-old')=='QA-KEEP'
  assert c.run("SELECT COUNT(*) FROM members")[0][0]==2
  assert c.run("SELECT COUNT(*) FROM members WHERE email='qa-merge@example.invalid'")[0][0]==1
  assert c.run("SELECT COUNT(*) FROM renewal_email_log")[0][0]==2
  assert c.run("SELECT unsubscribed_at IS NOT NULL FROM marketing_contacts WHERE member_code='QA-KEEP'")[0][0]
  assert mod.get_member('QA-OLD')['code']=='QA-KEEP'
  assert not mod.get_member('QA-OLD')['actif']
  assert len(mod.get_member('QA-KEEP')['historique'])==2
  raw=mod._decrypt_value(Path(result['backup_file']).read_text())
  assert hashlib.sha256(raw.encode()).hexdigest()==result['sha256']
  assert json.loads(raw)['tables']['members']
  cl=mod.app.test_client();origin='https://acces.bectanse-academie.com'
  with cl.session_transaction(base_url=origin) as sess:sess['member_code']='QA-OLD'
  response=cl.get('/',base_url=origin)
  with cl.session_transaction(base_url=origin) as sess:assert sess['member_code']=='QA-KEEP'
  response=cl.get('/invitation-academie/'+invitation+'/connexion',base_url=origin,follow_redirects=False)
  assert response.status_code==302
  response=cl.get('/invitation-academie/'+invitation,base_url=origin)
  assert response.status_code==302 and response.location.endswith('/offre-decouverte')
  assert c.run("SELECT member_code,status,approved_at,ends_at FROM broker_trials WHERE id='qa-old-invitation'")[0]==['QA-KEEP','invited',None,None]
  response=cl.get('/email/preferences/'+old_token,base_url=origin)
  assert response.status_code==200,response.status_code
  response=cl.get('/set-dates/QA-OLD?token='+old_action,base_url=origin)
  assert response.status_code==200,response.status_code
  response=cl.get('/set-dates/QA-KEEP?token='+old_action,base_url=origin)
  assert response.status_code==403,response.status_code
  import time
  admin_client=mod.app.test_client()
  with admin_client.session_transaction(base_url=origin) as sess:
   sess['admin_authenticated']=True;sess['admin_authenticated_at']=time.time()
  response=admin_client.get('/admin/api/essais-broker/QA-OLD/history',base_url=origin)
  assert response.status_code==200 and len(response.json['events'])==1
  login_client=mod.app.test_client()
  response=login_client.post('/',data={'code':'QA-OLD'},base_url=origin,headers={'Origin':origin,'Sec-Fetch-Site':'same-origin'})
  assert response.status_code==302
  with login_client.session_transaction(base_url=origin) as sess:assert sess['member_code']=='QA-KEEP'
  assert not outbound,'Consolidation unexpectedly sent a message'
  print('QA_MERGE_TESTS_PASSED 20')
finally:
 try:admin.run('DROP SCHEMA '+q(schema)+' CASCADE')
 finally:admin.close()
