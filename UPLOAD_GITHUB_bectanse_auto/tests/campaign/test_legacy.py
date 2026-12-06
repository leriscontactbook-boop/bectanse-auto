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
 c.run("INSERT INTO broker_discovery_links(id,label,created_by,is_campaign) VALUES('campaign-accesgratuit','QA campaign','qa',TRUE)")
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


 rt=mod.campaign_signup_runtime
 data={'prenom':'QA','nom':'Legacy','capital':'500','email':'qa-legacy@example.invalid','telephone':'0612345678','phone_country':'FR','serveur':'QA-Test-Server','mt_login':'123456','mt_password':'qa-dummy'}
 r=client.post('/inscription',json={**data,'email':'a@@b.com'},base_url=origin,headers=headers);check('legacy_invalid_email',r.status_code==400)
 r=client.post('/inscription',json=data,base_url=origin,headers=headers);check('legacy_signup_queued',r.status_code==200 and r.json['ok'])
 first=json.loads(mod._decrypt_value(c.run("SELECT payload FROM campaign_mail_outbox WHERE kind='member_verification' ORDER BY id DESC LIMIT 1")[0][0]))[2]
 r=client.post('/inscription',json=data,base_url=origin,headers=headers);check('legacy_resend_queued',r.status_code==200)
 check('legacy_earlier_token_preserved',c.run('SELECT COUNT(*) FROM campaign_legacy_links')[0][0]==2)
 r=get(urlparse(first).path,cl=mod.app.test_client());check('legacy_first_link_works_after_resend',r.status_code==302)
 check('legacy_full_identity_saved',c.run("SELECT first_name,last_name,telephone FROM members WHERE email='qa-legacy@example.invalid'")[0]==['QA','Legacy','+33612345678'])
 # Older Explorer link requires full identity without silently discarding the existing token.
 raw='qa-older-link';th=hashlib.sha256(raw.encode()).hexdigest()
 c.run("INSERT INTO prospect_email_verifications(email,prenom,token_hash,source,status,payload,expires_at) VALUES('qa-old@example.invalid','QA',:th,'explorer','pending','{}',NOW()+INTERVAL '1 day')",th=th)
 cl=mod.app.test_client();r=get('/explorer/confirmer/'+raw,cl=cl);check('older_link_completion_form',r.status_code==200 and 'name="nom"' in r.text)
 r=post('/explorer/confirmer/'+raw,{'csrf':csrf(r),'prenom':'QA','nom':'Old','telephone':'0612345678','phone_country':'FR'},cl=cl);check('older_link_completion_succeeds',r.status_code==302)
 r=get('/explorer/confirmer/nonsense');check('invalid_link_rejected',r.status_code==400)
 print('QA_RESULT '+json.dumps({'tests':results,'passed':len(results)}));c.close()
except Exception:
 print('QA_PARTIAL '+json.dumps(results));print('QA_OUTBOUND '+json.dumps([{'url':x['url'],'keys':list(x['data']) if isinstance(x['data'],dict) else str(type(x['data']))} for x in outbound]));raise
finally:
 pg8000.native.Connection=OriginalConnection
 admin.run('DROP SCHEMA '+q(schema)+' CASCADE');admin.close()
 print('QA_SCHEMA_REMOVED')
