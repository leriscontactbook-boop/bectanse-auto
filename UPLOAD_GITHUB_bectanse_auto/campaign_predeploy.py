"""Run the release checks appropriate to the Railway service being deployed."""
import os
import subprocess
import sys
from pathlib import Path
root=Path(__file__).resolve().parent

# The public HTTP service never owns MT5 execution or position management.
# Its visual releases must still run campaign and continuity checks, but a
# live broker position is not a reason to block that isolated web rollout.
# Any non-web role keeps the full trading preflight unchanged.
checks=['tests/campaign/test_campaign.py','tests/campaign/test_legacy.py','tests/campaign/test_mail_worker.py','tests/campaign/test_origin_preflight.py','tests/campaign/test_web_continuity.py','tests/campaign/test_member_consolidation.py']
if os.environ.get('BECTANSE_SERVICE_ROLE') != 'web':
    checks.insert(0,'deploy/copy-trading/status-release-preflight.py')
else:
    print('Web-only release: copy-trading position preflight remains owned by the runtime service.',flush=True)

for script in checks:
    print('Release check: '+script,flush=True)
    subprocess.run([sys.executable,str(root/script)],cwd=root,env={**os.environ,'PYTHONPATH':str(root)},check=True)
print('CAMPAIGN_RELEASE_CHECKS_PASSED',flush=True)
