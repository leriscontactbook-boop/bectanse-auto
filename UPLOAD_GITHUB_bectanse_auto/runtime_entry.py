"""Keep a prepared runtime idle until its persistent volume has moved onto it."""
import os
from pathlib import Path
if not (os.environ.get('RAILWAY_VOLUME_MOUNT_PATH') and Path('/app/persistent').is_dir()):
    os.environ['BECTANSE_SKIP_STARTUP']='1'
    os.environ['BECTANSE_WEB_ONLY']='1'
from app import app
