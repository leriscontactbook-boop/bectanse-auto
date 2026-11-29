"""Fail deployment before serving a regressed free-signup flow; no DB or network."""
import ast,os
from pathlib import Path
from html.parser import HTMLParser
from flask import Flask,request,jsonify
root=Path(os.environ.get('SIGNUP_PREFLIGHT_ROOT','/app'))
class Document(HTMLParser):
 def __init__(self):super().__init__();self.meta=[];self.forms=0;self.csrf=0
 def handle_starttag(self,tag,attrs):
  a=dict(attrs)
  if tag=='meta' and a.get('name','').lower()=='referrer':self.meta.append(a.get('content',''))
  if tag=='form' and a.get('method','get').lower()=='post':self.forms+=1
  if tag=='input' and a.get('name')=='csrf':self.csrf+=1
notice=(root/'templates/broker_trial_invitation_notice.html').read_text()
doc=Document();doc.feed(notice)
assert doc.meta==['same-origin'],'Invitation referrer policy must preserve same-origin POSTs'
assert doc.forms==1 and doc.csrf==1,'Invitation account switch must keep its CSRF field'
assert 'broker_trial_invitation_login' in notice,'Invitation form must use the validated route'
discovery=(root/'broker_discovery.py').read_text()
trial=(root/'broker_trial.py').read_text()
for label,source in [('discovery',discovery),('trial',trial)]:
 assert "response.headers['Referrer-Policy']='same-origin'" in source,label+' referrer header regressed'
source=(root/'app.py').read_text();tree=ast.parse(source)
funcs={n.name:n for n in tree.body if isinstance(n,ast.FunctionDef)}
for required in ('confirm_explorer_email','_create_or_reuse_explorer','login','explorer_home'):
 assert required in funcs,'Missing signup route/helper: '+required
node=funcs['reject_cross_origin_mutations'];node.decorator_list=[]
origin=os.environ.get('PUBLIC_APP_URL','https://acces.bectanse-academie.com').rstrip('/')
ns={'request':request,'jsonify':jsonify,'PUBLIC_ORIGINS':{origin,'https://acces.bectanse-academie.com','https://bectanse-auto.up.railway.app'},'WEBHOOK_PATHS':set()}
exec(compile(ast.Module(body=[node],type_ignores=[]),str(root/'app.py'),'exec'),ns)
app=Flask('signup_preflight');guard=ns['reject_cross_origin_mutations']
for method,headers,status in [
 ('POST',{'Origin':origin,'Sec-Fetch-Site':'same-origin'},None),
 ('POST',{'Origin':'null'},403),
 ('POST',{'Origin':'https://external.invalid'},403),
 ('POST',{'Sec-Fetch-Site':'cross-site'},403),
 ('GET',{'Origin':'https://external.invalid','Sec-Fetch-Site':'cross-site'},None),
]:
 with app.test_request_context('/invitation-academie/preflight/connexion',method=method,headers=headers):
  result=guard();actual=None if result is None else result[1]
  assert actual==status,(method,headers,actual,status)
print('Free signup preflight: PASS (template, CSRF, privacy headers, routes, origin guard)')
