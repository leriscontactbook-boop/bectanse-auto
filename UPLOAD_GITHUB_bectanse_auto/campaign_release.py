"""Apply additive campaign migrations and synchronize versioned presentation code."""
import os
from pathlib import Path
import shutil
os.environ['BECTANSE_SKIP_STARTUP']='1'
os.environ['MARKET_AGENT_RUN_ON_STARTUP']='false'
import app
from campaign_signup import ensure_schema
c=app.get_conn()
try:
    c.run('BEGIN');ensure_schema(c);c.run('COMMIT')
except Exception:
    c.run('ROLLBACK');raise
finally:c.close()
assets=Path('/app/persistent/broker-trial-assets')
if assets.is_dir():
    for p in Path(__file__).with_name('broker_trial_assets').iterdir():
        if p.is_file() and p.suffix in ('.js','.css'):shutil.copy2(p,assets/p.name)
print('Campaign schema and versioned assets ready')
