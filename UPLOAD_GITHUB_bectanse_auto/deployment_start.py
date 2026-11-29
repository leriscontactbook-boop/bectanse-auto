"""One release, two roles: stateless web and persistent background/media runtime."""
import os,subprocess,sys
role=os.environ.get('BECTANSE_SERVICE_ROLE','combined')
if role not in ('web','runtime','combined'):raise SystemExit('Invalid service role')
if role!='web':
    for args in [['-m','trading_journal.migrate'],['campaign_release.py']]:
        subprocess.run([sys.executable,*args],check=True)
entry={'web':'web_entry:app','runtime':'runtime_entry:app','combined':'app:app'}[role]
os.execvp('gunicorn',['gunicorn',entry,'--bind','0.0.0.0:'+os.environ.get('PORT','8080'),
    '--workers','1','--threads','8','--worker-class','gthread','--keep-alive','10',
    '--timeout','180','--graceful-timeout','180'])
