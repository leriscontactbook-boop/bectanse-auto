"""Stateless HTTP entrypoint; background jobs run on the separate runtime service."""
import os
os.environ['BECTANSE_SKIP_STARTUP']='1'
os.environ['MARKET_AGENT_RUN_ON_STARTUP']='false'
os.environ['BECTANSE_WEB_ONLY']='1'
from app import app
