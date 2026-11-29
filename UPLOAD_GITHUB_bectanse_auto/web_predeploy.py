"""Validate then migrate while the old HTTP deployment continues serving."""
import subprocess,sys
for args in [['campaign_predeploy.py'],['-m','trading_journal.migrate'],['campaign_release.py']]:
    subprocess.run([sys.executable,*args],check=True)
