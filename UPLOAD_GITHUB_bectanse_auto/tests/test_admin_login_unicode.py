"""Run the actual auth functions in an isolated Flask app; no production secrets or DB."""
import ast,hmac,threading,time
from pathlib import Path
from urllib.parse import urlparse
import pytest
from flask import Flask,request,session,redirect,url_for,render_template

@pytest.fixture
def auth():
 root=Path(__file__).resolve().parents[1]
 app=Flask(__name__,template_folder=str(root/'templates'));app.secret_key='isolated-test';app.config['TESTING']=True
 @app.get('/admin-panel')
 def admin_panel():return 'protected' if session.get('admin_authenticated') else 'login'
 names={'_admin_key_matches','_admin_session_valid','_admin_request_allowed','_safe_admin_next','admin_panel_login'}
 tree=ast.parse((root/'app.py').read_text());nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
 ns=dict(app=app,hmac=hmac,request=request,session=session,redirect=redirect,url_for=url_for,render_template=render_template,time=time,urlparse=urlparse,ADMIN_KEY='correct-secret',_ADMIN_LOGIN_LOCK=threading.Lock(),_ADMIN_LOGIN_ATTEMPTS={})
 exec(compile(ast.Module(body=nodes,type_ignores=[]),str(root/'app.py'),'exec'),ns)
 return app,ns

@pytest.mark.parametrize('bad',['clé incorrecte','🔑','mot de passe','\u200bsecret',''])
def test_invalid_unicode_shows_error_without_auth(auth,bad):
 app,ns=auth;client=app.test_client();r=client.post('/admin-panel/login',data={'key':bad});assert r.status_code==200
 assert 'Clé incorrecte' in r.get_data(as_text=True)
 with client.session_transaction() as s:assert not s.get('admin_authenticated')

@pytest.mark.parametrize('key',['correct-secret','clé-valide-é漢字'])
def test_exact_secret_authenticates_and_preserves_safe_destination(auth,key):
 app,ns=auth;ns['ADMIN_KEY']=key;client=app.test_client();r=client.post('/admin-panel/login',data={'key':key,'next':'/admin/essais-broker'})
 assert r.status_code==302 and r.location=='/admin/essais-broker'
 with client.session_transaction() as s:assert s['admin_authenticated']

def test_get_bookmark_does_not_grant_access(auth):
 app,_=auth;c=app.test_client();r=c.get('/admin-panel/login',follow_redirects=True);assert r.status_code==200 and r.data==b'login'

def test_rate_limit_retained_for_unicode_failures(auth):
 app,_=auth;c=app.test_client()
 for _ in range(5):assert c.post('/admin-panel/login',data={'key':'échec'}).status_code==200
 assert c.post('/admin-panel/login',data={'key':'correct-secret'}).status_code==429

def test_header_and_external_redirect(auth):
 app,ns=auth
 with app.test_request_context(headers={'X-Admin-Key':'clé erronée'}):assert ns['_admin_request_allowed']() is False
 r=app.test_client().post('/admin-panel/login',data={'key':'correct-secret','next':'https://elsewhere.invalid'})
 assert r.location=='/admin-panel'
