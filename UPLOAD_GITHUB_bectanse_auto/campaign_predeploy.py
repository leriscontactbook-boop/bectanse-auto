"""Fail the release if existing trading checks or isolated campaign tests fail."""
import os
import subprocess
import sys
from pathlib import Path
root=Path(__file__).resolve().parent
for script in ['deploy/copy-trading/status-release-preflight.py','tests/campaign/test_campaign.py','tests/campaign/test_legacy.py','tests/campaign/test_mail_worker.py','tests/campaign/test_origin_preflight.py','tests/campaign/test_web_continuity.py','tests/campaign/test_member_consolidation.py']:
    print('Release check: '+script,flush=True)
    subprocess.run([sys.executable,str(root/script)],cwd=root,env={**os.environ,'PYTHONPATH':str(root)},check=True)
print('CAMPAIGN_RELEASE_CHECKS_PASSED',flush=True)
