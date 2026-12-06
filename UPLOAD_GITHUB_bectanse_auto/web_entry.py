"""HTTP entrypoint; trading and mail jobs stay on the separate runtime service.
The opt-in FX assistant runs alongside HTTP with independent email delivery."""
import os
os.environ['BECTANSE_SKIP_STARTUP']='1'
os.environ['MARKET_AGENT_RUN_ON_STARTUP']='false'
os.environ['BECTANSE_WEB_ONLY']='1'
from app import app, broker_trial_runtime

from broker_affiliation import start_observer
fx_observer_stop = start_observer(broker_trial_runtime['affiliation'],app.logger)

from app import _action_token
from broker_affiliation import send_fx_email
from deposit_week_campaign import start as start_deposit_campaign
deposit_campaign_stop = start_deposit_campaign(broker_trial_runtime['service'].get_conn, _action_token, send_fx_email, app.logger)
