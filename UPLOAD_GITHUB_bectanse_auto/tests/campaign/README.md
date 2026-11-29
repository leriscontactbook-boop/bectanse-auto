# Campaign regression checks

Run inside the application image with `python tests/campaign/test_campaign.py`, `python tests/campaign/test_legacy.py` and `python tests/campaign/test_mail_worker.py`.

Each script disables background startup, clones table definitions into a disposable `qa_signup_*` schema, replaces every application connection with that schema, blocks explicit public-schema SQL, captures HTTP mail transport and disables SMTP. No production records or sequences are used. The schema is dropped in `finally`. Do not remove these isolation safeguards.

`CAMPAIGN_TEST_ROOT` can point at an isolated staged code directory. By default the tests import `/app`.

The lifecycle test covers BCT signup, old links, name/phone validation, transaction rollback, concurrent confirmation, shared rate limits, queue recovery, admin authentication and CSRF, referral correction/approval, deposit validation, 15-day activation and expiry, and pagination beyond 200 records. Worker tests cover concurrent leasing, provider deferral and crash recovery.
