"""Local disposable DB: real admin controls, no external FX request or delivery."""
import os,sys,threading
from pathlib import Path
root=Path(__file__).resolve().parents[1];sys.path[:0]=[str(root),str(root/'tests')]
from test_broker_trial_deposits import Lab
from flask import session,redirect
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright
lab=Lab();lab.seed('invited',code='TEST-FX-OBSERVATION')
@lab.app.get('/test-login')
def login():
    session.update(admin_authenticated=True,broker_trial_csrf='browser-test')
    return redirect('/admin/essais-broker/affiliation')
server=make_server('127.0.0.1',0,lab.app,threaded=True)
threading.Thread(target=server.serve_forever,daemon=True).start()
output=Path(os.environ.get('BROKER_TRIAL_TEST_OUTPUT','/tmp/broker-affiliation-browser'));output.mkdir(parents=True,exist_ok=True)
try:
    with sync_playwright() as p:
        browser=p.chromium.launch();page=browser.new_page(viewport={'width':1440,'height':1000})
        errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
        page.goto('http://127.0.0.1:'+str(server.server_port)+'/test-login')
        page.get_by_role('heading',name='Client TEST-FX-OBSERVATION',exact=True).wait_for()
        assert page.locator('#mode').input_value()=='off'
        assert page.locator('#sync').is_disabled()
        page.locator('#mode').select_option('observe');page.locator('#automation').check();page.locator('#save').click()
        page.get_by_text('Réglage enregistré.',exact=True).wait_for()
        page.reload();page.wait_for_function("document.querySelector('#mode').value==='observe' && document.querySelector('#automation').checked")
        page.get_by_role('button',name='Garder en manuel',exact=True).click()
        page.get_by_role('button',name='Reprendre l’assistance',exact=True).wait_for()
        page.reload();page.get_by_role('button',name='Reprendre l’assistance',exact=True).wait_for()
        for width in [1440,390,320]:
            page.set_viewport_size({'width':width,'height':950})
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            page.screenshot(path=str(output/('fx-'+str(width)+'.png')),full_page=True)
        page.get_by_role('link',name='Ouvrir la fiche et valider').click()
        page.get_by_role('heading',name='Client TEST-FX-OBSERVATION',exact=True).wait_for()
        assert not errors,errors
        print('FX browser: persisted mode and per-case pause, manual return, 1440/390/320 widths, zero JS errors')
        browser.close()
finally:server.shutdown();lab.close()
